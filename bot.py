#!/usr/bin/env python3
"""Signal-Bot: schickt Kauf- und Verkaufssignale aufs Handy. Handelt NICHT selbst.

Regeln (4-Stunden-Kerzen, nur Long, kein Hebel):
  Marktfilter  Bitcoin-Tagesschluss ueber dem Schnitt der letzten 100 Tage, sonst keine Kaeufe
  Kauf         EMA 20 steigt ueber EMA 50; bei mehreren Signalen gewinnt der staerkste Coin
  Stop         3 x ATR(14) unter dem Kaufkurs
  Verkauf      EMA 20 faellt unter EMA 50, oder der Stop wird erreicht
  Groesse      rund 1 % des Kontos als Verlust beim Stop, hoechstens 30 % je Coin, hoechstens 4 Coins

Aufruf:  python bot.py             einrichten (beim ersten Mal) und laufen lassen
         python bot.py test        Kursdaten und Handy-Nachricht pruefen
         python bot.py bilanz      Ergebnis des Testkontos anzeigen
         python bot.py cloud       ein einzelner Lauf fuer GitHub Actions, schreibt daten.json fuer die App
Braucht nur Python 3.9 oder neuer, keine Zusatzpakete.
"""
import csv
import json
import math
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ORDNER = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(ORDNER, "config.json")
STATE = os.path.join(ORDNER, "stand.json")
TRADES = os.path.join(ORDNER, "testkonto.csv")
APP = os.path.join(ORDNER, "daten.json")

H4, TAG = 4 * 3600, 24 * 3600
EMA_KURZ, EMA_LANG, ATR_N, STOP_ATR, FILTER_TAGE = 20, 50, 14, 3.0, 100
MAX_ALTER = 3          # Kaufsignal gilt hoechstens 3 Kerzen lang (falls der PC aus war)
MAX_AUFSCHLAG = 0.5    # hoechstens 0,5 ATR ueber dem Signalkurs kaufen
SLIPPAGE = 0.0005

STANDARD = {
    "budget_eur": 500,
    "risiko_prozent": 1.0,
    "max_anteil_prozent": 30,
    "max_positionen": 4,
    "gebuehr_prozent": 0.25,
    "mindestorder_eur": 25,
    # Ohne BTC, ETH und SOL: die liegen schon privat bei Bitpanda. Bitcoin dient nur dem Marktfilter.
    "coins": ["BNB", "XRP", "ADA", "DOGE", "AVAX", "LINK", "DOT"],
    "bitpanda_api_key": "",
    "ntfy_topic": "",
    "tagesbericht_uhr": 9,
}
KRAKEN = {"BTC": "XBTEUR", "DOGE": "XDGEUR"}


# ---------- Kursdaten ----------
def http(url, headers=None, daten=None):
    kopf = {"User-Agent": "signal-bot/1.0", "Accept": "application/json"}
    kopf.update(headers or {})
    req = urllib.request.Request(url, data=daten, headers=kopf)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def kerzen_bitpanda(coin, sekunden, key):
    q = urllib.parse.urlencode({"interval": "4h" if sekunden == H4 else "1d", "limit": 400})
    roh = http(f"https://api.fusion.bitpanda.com/v1/candles/{coin}-EUR?{q}", {"x-api-key": key})
    aus = []
    for k in roh:
        t = int(float(k["timestamp"]))
        aus.append((t // 1000 if t > 10**11 else t, *(float(k[f]) for f in ("open", "high", "low", "close"))))
    return aus


def kerzen_kraken(coin, sekunden):
    q = urllib.parse.urlencode({"pair": KRAKEN.get(coin, coin + "EUR"), "interval": sekunden // 60})
    antwort = http(f"https://api.kraken.com/0/public/OHLC?{q}")
    if antwort.get("error"):
        raise RuntimeError(f"Kraken: {antwort['error']}")
    reihe = next(v for k, v in antwort["result"].items() if k != "last")
    time.sleep(1.1)  # Kraken erlaubt etwa eine Anfrage pro Sekunde
    return [(int(k[0]), *(float(x) for x in k[1:5])) for k in reihe]


def lade(cfg, coin, sekunden):
    """Kerzen als (startzeit, open, high, low, close), aelteste zuerst. Die letzte kann noch laufen."""
    key = cfg["bitpanda_api_key"]
    letzter = None
    for versuch in range(3):
        try:
            k = kerzen_bitpanda(coin, sekunden, key) if key else kerzen_kraken(coin, sekunden)
            if not k:
                raise RuntimeError("keine Kerzen erhalten")
            return sorted(k)
        except urllib.error.HTTPError as e:
            letzter = e
            if e.code in (401, 403, 404):
                break  # Wiederholen hilft hier nicht
        except Exception as e:  # Netzaussetzer sind normal, naechster Versuch
            letzter = e
        time.sleep(2 * (versuch + 1))
    raise RuntimeError(f"{coin}: {letzter}")


# ---------- Indikatoren ----------
def ema(werte, n):
    a, aus = 2 / (n + 1), []
    for w in werte:
        aus.append(w if not aus else a * w + (1 - a) * aus[-1])
    return aus


def atr(k, n=ATR_N):
    aus = []
    for i, (_, _, hoch, tief, _) in enumerate(k):
        vor = k[i - 1][4] if i else None
        tr = hoch - tief if vor is None else max(hoch - tief, abs(hoch - vor), abs(tief - vor))
        aus.append(tr if not aus else aus[-1] + (tr - aus[-1]) / n)
    return aus


def markt_offen(btc_tage, zeitpunkt):
    """True, wenn der letzte fertige BTC-Tag vor `zeitpunkt` ueber dem 100-Tage-Schnitt schloss."""
    fertig = [k[4] for k in btc_tage if k[0] + TAG <= zeitpunkt]
    if len(fertig) < FILTER_TAGE:
        raise RuntimeError("zu wenig BTC-Tageskerzen fuer den Marktfilter")
    schnitt = sum(fertig[-FILTER_TAGE:]) / FILTER_TAGE
    return fertig[-1] > schnitt, fertig[-1], schnitt


# ---------- Texte ----------
def zahl(x, stellen=2):
    return f"{x:,.{stellen}f}".replace(",", " ").replace(".", ",").replace(" ", ".")


def kurs(x):
    return zahl(x, 2 if x >= 100 else 3 if x >= 10 else 4 if x >= 1 else 5) + " €"


def stueck(menge, coin):
    """Menge mit rund vier gueltigen Stellen, z. B. 0,3522 SOL"""
    return f"{zahl(menge, min(8, max(0, 3 - math.floor(math.log10(menge)))))} {coin}"


def uhr(ts):
    return datetime.fromtimestamp(ts).strftime("%d.%m. %H:%M")


# ---------- Herzstueck: eine Runde ----------
def neuer_stand(cfg):
    return {"cash": float(cfg["budget_eur"]), "positionen": {}, "zuletzt": {}, "markt": None,
            "post": [], "bericht_tag": "", "preise": {}, "trades": [], "auftraege": [], "verlauf": []}


def melde(st, titel, text, prio=4, tag="bell"):
    st["post"].append({"title": titel, "message": text, "priority": prio, "tags": [tag]})


def auftrag(st, art, coin, zeit, **felder):
    """Eintrag fuer die App. Die id verbindet Kauf und spaeteren Verkauf."""
    st.setdefault("auftraege", []).append({"art": art, "coin": coin, "zeit": int(zeit), **felder})
    st["auftraege"] = st["auftraege"][-80:]


def kontowert(st):
    return st["cash"] + sum(p["menge"] * st["preise"].get(c, p["kauf"]) for c, p in st["positionen"].items())


def schliesse(cfg, st, coin, preis, ts, grund):
    p = st["positionen"].pop(coin)
    geb = cfg["gebuehr_prozent"] / 100
    preis *= 1 - SLIPPAGE
    erloes = p["menge"] * preis * (1 - geb)
    gewinn = erloes - p["kosten"]
    st["cash"] += erloes
    st["trades"].append({"coin": coin, "kauf_zeit": p["zeit"], "verkauf_zeit": ts, "kauf": p["kauf"],
                         "verkauf": preis, "einsatz": p["kosten"], "gewinn": gewinn, "grund": grund})
    auftrag(st, "stop" if grund == "stop" else "verkauf", coin, ts, id=p.get("id", coin), kurs=preis, stop=p["stop"],
            menge=p["menge"], gewinn=gewinn, prozent=gewinn / p["kosten"] * 100)
    erg = f"Testkonto bei diesem Trade: {'+' if gewinn >= 0 else ''}{zahl(gewinn)} € ({zahl(gewinn / p['kosten'] * 100, 1)} %)"
    if grund == "stop":
        melde(st, f"STOP {coin}", f"{coin}/EUR hat den Stop bei {kurs(p['stop'])} erreicht.\n"
              f"Prüf in Bitpanda Fusion, ob deine Stop-Order ausgeführt wurde. Wenn nicht: Order löschen und sofort rund {stueck(p['menge'], coin)} verkaufen.\n{erg}", 5, "octagonal_sign")
    else:
        melde(st, f"VERKAUF {coin}", f"Der Trend hat gedreht. Zuerst die Stop-Order löschen, dann rund {stueck(p['menge'], coin)} verkaufen.\n"
              f"Nur die Menge aus diesem Kauf, nicht deinen übrigen Bestand.\nKurs: {kurs(preis)}\n{erg}", 5, "red_circle")


def oeffne(cfg, st, coin, k, preis, a, jetzt, kerzenstart):
    """Berechnet die Positionsgroesse und schreibt das Kaufsignal. False, wenn kein Platz ist."""
    if coin in st["positionen"] or len(st["positionen"]) >= cfg["max_positionen"]:
        return False
    geb = cfg["gebuehr_prozent"] / 100
    kauf = preis * (1 + SLIPPAGE)
    stop = kauf - STOP_ATR * a
    if stop <= 0:
        return False
    wert = kontowert(st)
    betrag = min(wert * cfg["risiko_prozent"] / 100 / ((kauf - stop) / kauf + 2 * geb),
                 wert * cfg["max_anteil_prozent"] / 100, st["cash"] / (1 + geb))
    if betrag < cfg["mindestorder_eur"]:
        return False
    # Direkt nach Kerzenschluss gekauft: Tiefs der neuen Kerze zaehlen. Spaeter gekauft: erst ab der naechsten.
    ab = kerzenstart if jetzt - kerzenstart <= 900 else kerzenstart + H4
    st["cash"] -= betrag * (1 + geb)
    st["positionen"][coin] = {"menge": betrag / kauf, "kauf": kauf, "stop": stop, "kosten": betrag * (1 + geb),
                              "zeit": jetzt, "ab": ab, "id": f"{coin}-{int(jetzt)}"}
    verlust = betrag * ((kauf - stop) / kauf + 2 * geb)
    auftrag(st, "kauf", coin, jetzt, id=f"{coin}-{int(jetzt)}", betrag=round(betrag), menge=betrag / kauf, kurs=preis, stop=stop,
            hoechst=k["signal"] + MAX_AUFSCHLAG * a, stop_prozent=(kauf - stop) / kauf * 100, verlust=verlust,
            gueltig_bis=k["zeit"] + H4 * (1 + MAX_ALTER))
    melde(st, f"KAUF {coin}", f"{coin}/EUR kaufen für {zahl(betrag, 0)} € (rund {stueck(betrag / kauf, coin)})\n"
          f"Kurs jetzt: {kurs(preis)}\nHöchstens zahlen: {kurs(k['signal'] + MAX_AUFSCHLAG * a)}\n"
          f"Stop-Loss: {kurs(stop)} (−{zahl((kauf - stop) / kauf * 100, 1)} %), gleich nach dem Kauf als Stop-Market-Order setzen, nur für diese Menge\n"
          f"Verlust, wenn der Stop greift: rund {zahl(verlust, 2)} €\n"
          f"Verkauft wird, wenn der Bot VERKAUF schickt.", 5, "green_circle")
    return True


def runde(cfg, st, daten, btc_tage, jetzt):
    """Verarbeitet alle neuen Kerzen. `daten`: coin -> Kerzen. Rein rechnend, ohne Netz, daher testbar."""
    R, neu = {}, set()
    for c, k in daten.items():
        fertig = [x for x in k if x[0] + H4 <= jetzt]
        if len(fertig) < 150:
            continue
        schluss = [x[4] for x in fertig]
        R[c] = {"k": fertig, "kurz": ema(schluss, EMA_KURZ), "lang": ema(schluss, EMA_LANG), "atr": atr(fertig),
                "ort": {x[0]: i for i, x in enumerate(fertig)}, "laufend": k[-1] if k[-1][0] + H4 > jetzt else None}
        st["preise"][c] = schluss[-1]
        if c not in st["zuletzt"]:
            st["zuletzt"][c] = fertig[-1][0]  # Erster Start: keine alten Signale nachschicken
        neu |= {x[0] for x in fertig if x[0] > st["zuletzt"][c]}

    offen, btc, schnitt = markt_offen(btc_tage, jetzt)
    if st["markt"] is not None and st["markt"] != offen:
        if offen:
            melde(st, "Markt: Kaufphase", "Bitcoin schließt wieder über dem 100-Tage-Schnitt. Ab jetzt sind Kaufsignale möglich.", 4, "sunny")
        else:
            melde(st, "Markt: Pause", "Bitcoin ist unter den 100-Tage-Schnitt gefallen. Keine neuen Käufe. Offene Positionen laufen weiter bis VERKAUF oder Stop.", 4, "cloud")
    st["markt"] = offen

    letzte = max((r["k"][-1][0] for r in R.values()), default=0)
    kandidaten = {}
    for t in sorted(neu):
        for c, r in R.items():
            i = r["ort"].get(t)
            if i is None or t <= st["zuletzt"][c]:
                continue
            _, auf, _, tief, zu = r["k"][i]
            kreuz_ab = r["kurz"][i] < r["lang"][i]
            p = st["positionen"].get(c)
            if p and t >= p["ab"]:
                if tief <= p["stop"]:
                    schliesse(cfg, st, c, min(auf, p["stop"]), t + H4, "stop")
                elif kreuz_ab:
                    schliesse(cfg, st, c, zu, t + H4, "trend")
            if kreuz_ab:
                kandidaten.pop(c, None)
            elif i and r["kurz"][i] > r["lang"][i] and r["kurz"][i - 1] <= r["lang"][i - 1] and markt_offen(btc_tage, t)[0]:
                kandidaten[c] = (t, i)
            st["zuletzt"][c] = t

    reihung = []
    for c, (t, i) in kandidaten.items():
        r = R[c]
        a, signal, preis = r["atr"][i], r["k"][i][4], (r["laufend"] or r["k"][-1])[4]
        if (letzte - t) // H4 < MAX_ALTER and preis <= signal + MAX_AUFSCHLAG * a:
            reihung.append((signal / r["k"][i - 50][4] - 1, c, {"signal": signal, "zeit": t}, preis, a))
    for _, c, k, preis, a in sorted(reihung, key=lambda x: (-x[0], x[1])):
        oeffne(cfg, st, c, k, preis, a, jetzt, letzte + H4)

    # Stop auch zwischen den Kerzenschluessen melden
    for c in list(st["positionen"]):
        lauf = R.get(c, {}).get("laufend")
        if lauf:
            p = st["positionen"][c]
            st["preise"][c] = lauf[4]
            if (lauf[3] if lauf[0] >= p["ab"] else lauf[4]) <= p["stop"]:
                schliesse(cfg, st, c, min(p["stop"], lauf[1]) if lauf[0] >= p["ab"] else lauf[4], int(jetzt), "stop")
    return offen, btc, schnitt


# ---------- Ablage und Versand ----------
def speichere(pfad, inhalt):
    with open(pfad + ".neu", "w", encoding="utf-8") as f:
        json.dump(inhalt, f, ensure_ascii=False, indent=1)
    os.replace(pfad + ".neu", pfad)


def lies(pfad):
    with open(pfad, encoding="utf-8") as f:
        return json.load(f)


def app_adresse():
    """Adresse der App auf GitHub Pages, damit ein Tipp auf die Nachricht sie oeffnet."""
    name, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    if not repo:
        return ""
    return f"https://{name.lower()}.github.io/" + ("" if repo.lower() == f"{name.lower()}.github.io" else repo + "/")


def sende(cfg, nachricht):
    klick = {"click": app_adresse()} if app_adresse() else {}
    daten = json.dumps({"topic": cfg["ntfy_topic"], **klick, **nachricht}).encode("utf-8")
    http("https://ntfy.sh/", {"Content-Type": "application/json"}, daten)


def verschicke(cfg, st):
    """Schickt die Warteschlange. Was nicht rausgeht, bleibt liegen und wird spaeter erneut versucht."""
    if not cfg["ntfy_topic"]:
        print("  Kein ntfy-Thema hinterlegt, es gehen keine Nachrichten aufs Handy")
        st["post"].clear()
        speichere(STATE, st)
    while st["post"]:
        try:
            sende(cfg, st["post"][0])
        except Exception as e:
            print(f"  Nachricht noch nicht gesendet ({e}), neuer Versuch in der nächsten Runde")
            return
        n = st["post"].pop(0)
        speichere(STATE, st)
        print(f"  gesendet: {n['title']}")


def schreibe_trades(st):
    with open(TRADES, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Coin", "Kauf", "Verkauf", "Kaufkurs", "Verkaufskurs", "Einsatz EUR", "Gewinn EUR", "Grund"])
        for t in st["trades"]:
            w.writerow([t["coin"], uhr(t["kauf_zeit"]), uhr(t["verkauf_zeit"]), kurs(t["kauf"]), kurs(t["verkauf"]),
                        zahl(t["einsatz"]), zahl(t["gewinn"]), t["grund"]])


def bilanztext(cfg, st):
    tr, wert = st["trades"], kontowert(st)
    plus = [t for t in tr if t["gewinn"] > 0]
    zeilen = [f"Testkonto: {zahl(wert)} € (Start {zahl(cfg['budget_eur'])} €, {zahl((wert / cfg['budget_eur'] - 1) * 100, 1)} %)",
              f"Abgeschlossen: {len(tr)} Trades, davon {len(plus)} im Plus"]
    for c, p in st["positionen"].items():
        zeilen.append(f"Offen: {c}, {zahl((st['preise'].get(c, p['kauf']) / p['kauf'] - 1) * 100, 1)} %, Stop {kurs(p['stop'])}")
    return "\n".join(zeilen)


def tagesbericht(cfg, st, offen, btc, schnitt):
    heute = datetime.now()
    if heute.hour >= cfg["tagesbericht_uhr"] and st["bericht_tag"] != heute.strftime("%Y-%m-%d"):
        st["bericht_tag"] = heute.strftime("%Y-%m-%d")
        lage = "Kaufphase" if offen else "Pause, keine neuen Käufe"
        melde(st, "Tagesbericht", f"Markt: {lage} (BTC {kurs(btc)}, 100-Tage-Schnitt {kurs(schnitt)})\n{bilanztext(cfg, st)}", 2, "bar_chart")


def schreibe_app(cfg, st, btc_tage, jetzt, offen, btc, schnitt):
    """Alles, was die App anzeigt. Enthaelt keine Zugangsdaten."""
    tag, wert = int(jetzt // TAG * TAG), round(kontowert(st), 2)
    verlauf = st.setdefault("verlauf", [])
    if verlauf and verlauf[-1][0] == tag:
        verlauf[-1][1] = wert
    else:
        verlauf.append([tag, wert])
    schluss = [(k[0], k[4]) for k in btc_tage if k[0] + TAG <= jetzt]
    btc_reihe = [[schluss[i][0], round(schluss[i][1], 2), round(sum(x[1] for x in schluss[i + 1 - FILTER_TAGE:i + 1]) / FILTER_TAGE, 2)]
                 for i in range(max(FILTER_TAGE - 1, len(schluss) - 180), len(schluss))]
    speichere(APP, {
        "geprueft": int(jetzt), "kaufphase": offen, "btc": btc, "schnitt": schnitt, "btc_reihe": btc_reihe,
        "budget": cfg["budget_eur"], "wert": wert, "verlauf": verlauf, "auftraege": st.get("auftraege", []),
        "positionen": [{"coin": c, "id": p.get("id", c), "zeit": int(p["zeit"]), "kauf": p["kauf"], "stop": p["stop"],
                        "kosten": p["kosten"], "preis": st["preise"].get(c, p["kauf"]),
                        "wert": p["menge"] * st["preise"].get(c, p["kauf"])} for c, p in st["positionen"].items()],
        "trades": st["trades"][-200:]})


# ---------- Befehle ----------
def hole_alles(cfg):
    btc_tage = lade(cfg, "BTC", TAG)
    daten = {}
    for c in cfg["coins"]:
        try:
            daten[c] = lade(cfg, c, H4)
        except Exception as e:
            print(f"  {e} (Coin in dieser Runde ausgelassen)")
    if not daten:
        raise RuntimeError("keine Kursdaten")
    return daten, btc_tage


def einrichten():
    print("Einrichtung\n-----------")
    cfg = dict(STANDARD)
    cfg["ntfy_topic"] = "signalbot-" + secrets.token_hex(8)
    print("1) Bitpanda-Fusion-API-Key mit dem Recht 'Read' einfügen (Rechtsklick), dann Enter.")
    print("   Ohne Key einfach Enter: Der Bot nimmt dann die Euro-Kurse von Kraken.")
    cfg["bitpanda_api_key"] = input("   Key: ").strip()
    speichere(CONFIG, cfg)
    print("\n2) Am Handy die App 'ntfy' installieren, auf + tippen und dieses Thema abonnieren:\n")
    print(f"      {cfg['ntfy_topic']}\n")
    input("   Fertig? Dann Enter drücken, es kommt eine Testnachricht. ")
    test(cfg)


def test(cfg):
    print("Kursquelle:", "Bitpanda Fusion" if cfg["bitpanda_api_key"] else "Kraken (Euro-Kurse)")
    try:
        daten, tage = hole_alles(cfg)
        for c, k in daten.items():
            print(f"  {c:5} {len(k)} Kerzen, Kurs {kurs(k[-1][4])}")
        offen, btc, schnitt = markt_offen(tage, time.time())
        print(f"Marktfilter: BTC {kurs(btc)}, 100-Tage-Schnitt {kurs(schnitt)} -> {'Kaufphase' if offen else 'Pause, keine Käufe'}")
    except Exception as e:
        print("FEHLER bei den Kursdaten:", e)
        if "401" in str(e) or "403" in str(e):
            print("Der API-Key passt nicht. Er muss im Reiter 'Fusion' erstellt sein und das Recht 'Read' haben.")
    try:
        sende(cfg, {"title": "Signal-Bot verbunden", "message": "Hier kommen ab jetzt deine Signale an.", "priority": 4, "tags": ["white_check_mark"]})
        print("Testnachricht gesendet.")
    except Exception as e:
        print("FEHLER beim Senden der Nachricht:", e)


def laufen(cfg):
    st = lies(STATE) if os.path.exists(STATE) else neuer_stand(cfg)
    print("Signal-Bot läuft. Fenster offen lassen, beenden mit Strg+C.")
    fehler_seit, gewarnt = None, False
    while True:
        jetzt = time.time()
        try:
            daten, tage = hole_alles(cfg)
            vorher = len(st["trades"])
            offen, btc, schnitt = runde(cfg, st, daten, tage, jetzt)
            tagesbericht(cfg, st, offen, btc, schnitt)
            speichere(STATE, st)
            if len(st["trades"]) != vorher:
                schreibe_trades(st)
            print(f"{datetime.now():%d.%m. %H:%M}  {'Kaufphase' if offen else 'Pause'}  offen: {', '.join(st['positionen']) or '-'}")
            fehler_seit, gewarnt = None, False
        except Exception as e:
            fehler_seit = fehler_seit or jetzt
            print(f"{datetime.now():%d.%m. %H:%M}  Fehler: {e}")
            if jetzt - fehler_seit > 3600 and not gewarnt:
                melde(st, "Bot ohne Kursdaten", f"Seit über einer Stunde keine Kurse. Bitte am PC nachsehen.\n{e}", 5, "warning")
                gewarnt = True
        verschicke(cfg, st)
        time.sleep(300 - (time.time() - 20) % 300)  # alle 5 Minuten, 20 Sekunden nach der vollen Minute


def cloud():
    """Ein Lauf fuer GitHub Actions. Scheitert er, bleibt der alte Stand und GitHub meldet den Fehler per Mail."""
    cfg = {**STANDARD, **(lies(CONFIG) if os.path.exists(CONFIG) else {})}
    cfg["ntfy_topic"] = os.environ.get("NTFY_TOPIC", "").strip() or cfg["ntfy_topic"]
    cfg["bitpanda_api_key"] = os.environ.get("BITPANDA_KEY", "").strip() or cfg["bitpanda_api_key"]
    erster_lauf = not os.path.exists(STATE)
    st = neuer_stand(cfg) if erster_lauf else lies(STATE)
    jetzt = time.time()
    daten, tage = hole_alles(cfg)
    offen, btc, schnitt = runde(cfg, st, daten, tage, jetzt)
    if erster_lauf:
        melde(st, "Signal-Bot verbunden", "Hier kommen ab jetzt deine Signale an. Tippe darauf, um die App zu öffnen.", 4, "white_check_mark")
    else:
        tagesbericht(cfg, st, offen, btc, schnitt)
    schreibe_app(cfg, st, tage, jetzt, offen, btc, schnitt)
    schreibe_trades(st)
    speichere(STATE, st)
    print(f"{'Kaufphase' if offen else 'Pause'}, BTC {kurs(btc)}, Schnitt {kurs(schnitt)}, {len(daten)} Coins geprüft, offen: {', '.join(st['positionen']) or '-'}")
    verschicke(cfg, st)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    befehl = sys.argv[1] if len(sys.argv) > 1 else ""
    if befehl == "cloud":
        return cloud()
    if not os.path.exists(CONFIG):
        einrichten()
        if befehl == "test":
            return
    cfg = {**STANDARD, **lies(CONFIG)}
    if befehl == "test":
        test(cfg)
    elif befehl == "bilanz":
        print(bilanztext(cfg, lies(STATE)) if os.path.exists(STATE) else "Der Bot ist noch nicht gelaufen.")
    elif befehl == "":
        laufen(cfg)
    else:
        print(__doc__)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nBeendet.")
