#!/usr/bin/env python3
"""Signaltest - papirhandel paa de signaler Trade agent mobil sender.

Koeres hver nat af .github/workflows/kurser.yml (efter global_export.py).
Nyhedsmaerker saettes af den planlagte Claude-koersel "Signaltest" direkte paa siden
(data/news/<signaldato>.json), ikke her.

Brug:
  python3 -I signaltest.py signals global.json [state.json]
      -> printer JSON-liste over nye signaler (til nyhedstjek)
  python3 -I signaltest.py run global.json state.json [news.json]
      -> opdaterer state.json og printer en kort dansk opsummering

Regler (samme som Trade agent mobil):
  Breakout: close > high20_prev og volume > volume_prev. Styrke = close/high20_prev - 1
  RSI-vending: forrige rsi14 < 30 og nu >= 30. Styrke = rsi-stigning
  Breakouts foer vendinger, efter styrke. Hoejst 2 nye pr. dag.
  Limit = close, stop = limit*0.98, maal = limit*1.04.
Simulering:
  Signalet skal vaere i datafilen, foer boersen aabner paa koebsdagen; ellers springes det over.
  Dagsordre naeste handelsdag: aabner > limit*1.01 -> springes over;
  aabner <= limit -> koeb til aabning; low <= limit -> koeb til limit; ellers ikke udfyldt.
  Stop og maal ligger som ordrer (low/high). Rammer begge samme dag -> stop.
  Koebt under stop -> stopordren udloeses straks til koebskursen.
  RSI14 > 70 eller tidsstop (max_hold dage) ved luk -> salg ved naeste aabning (som naar du faar morgenpushen).
  Omkostning cost_pct pr. handel (koeb og salg) af beloebet i kr.
"""
import json, math, sys, os
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

# Marked -> (tidszone, aabningstid) til kontrol af, om et signal var klar foer aabning
AABNING = {
    "USA": ("America/New_York", 9, 30),
    "London": ("Europe/London", 8, 0),
    "Helsinki": ("Europe/Helsinki", 10, 0),
}
AABNING_STD = ("Europe/Copenhagen", 9, 0)  # Norden og resten af Europa

DEFAULT_CFG = {
    "start_capital_dkk": 100000,
    "pos_size_dkk": 20000,
    "max_open": 5,
    "max_new_per_day": 2,
    "cost_pct": 0.25,
    "max_hold": 20,
    "stop_pct": 2.0,
    "target_pct": 4.0,
    "skip_gap_pct": 1.0,
    "benchmark": "ACWI",
}


def load(p, default=None):
    if p and os.path.exists(p) and os.path.getsize(p) > 0:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return default


def rows_of(g, t):
    cols = g["cols"]
    info = g["tickers"][t]
    rows = [dict(zip(cols, r)) for r in info["rows"]]
    if t in (g.get("synthetic_last_bar") or []) and rows:
        rows = rows[:-1]  # syntetisk sidste bar: vent paa den rigtige
    return rows


def final_cutoff(g):
    """Seneste dato hvis bar er endelig. Koeres eksporten foer 21.00 UTC (fx en forsinket
    GitHub-koersel midt paa dagen), kan dagens bar vaere ufaerdig - den venter til naeste koersel."""
    gen = g.get("generated_utc") or ""
    try:
        d = datetime.strptime(gen[:16], "%Y-%m-%dT%H:%M")
    except ValueError:
        return "9999-12-31"
    if d.hour >= 21:
        return d.strftime("%Y-%m-%d")
    return (d - timedelta(days=1)).strftime("%Y-%m-%d")


def ready_before_open(o, d):
    """Var signalet i datafilen, foer boersen aabnede paa dato d? Ordrer uden
    ready_utc (fra foer reglen kom til) regnes som klar."""
    rdy = o.get("ready_utc")
    if not rdy:
        return True
    tz, h, m = AABNING.get(o.get("market"), AABNING_STD)
    aabner = datetime.strptime(d, "%Y-%m-%d").replace(hour=h, minute=m, tzinfo=ZoneInfo(tz))
    klar = datetime.strptime(rdy[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    return klar < aabner


def ccy(info):
    c = info.get("c", "USD")
    return c


def fx_of(g, c):
    fx = g.get("fx", {})
    if c in fx:
        return fx[c]
    raise KeyError("mangler valutakurs for " + c)


def r2(x, n=2):
    return None if x is None else round(x, n)


def new_state(g, cfg):
    st = {"version": 1, "config": dict(cfg), "created_utc": now(), "start_date": g["as_of"],
          "cash_dkk": cfg["start_capital_dkk"], "seen": {}, "pending": [], "open": [],
          "closed": [], "skipped": [], "history": [], "bench_start": None, "log": []}
    return st


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def detect(g, t, a, b):
    """Returnerer (type, styrke) eller None for bar b med forrige bar a."""
    if b.get("high20_prev") is not None and b.get("volume") is not None and b.get("volume_prev") is not None \
            and b.get("close") is not None:
        if b["close"] > b["high20_prev"] and b["volume"] > b["volume_prev"]:
            return ("Breakout", b["close"] / b["high20_prev"] - 1)
    if a is not None and a.get("rsi14") is not None and b.get("rsi14") is not None:
        if a["rsi14"] < 30 and b["rsi14"] >= 30:
            return ("RSI-vending", b["rsi14"] - a["rsi14"])
    return None


class Engine:
    def __init__(self, g, st):
        self.g = g
        self.st = st
        self.cfg = st["config"]
        self.rows = {}
        cutoff = final_cutoff(g)
        for t in g["tickers"]:
            try:
                self.rows[t] = [r for r in rows_of(g, t) if r["date"] <= cutoff]
            except Exception:
                pass
        self.events = []  # til opsummering

    def px(self, t, d):
        for r in self.rows.get(t, []):
            if r["date"] == d:
                return r
        return None

    def prev_row(self, t, d):
        prev = None
        for r in self.rows.get(t, []):
            if r["date"] >= d:
                break
            prev = r
        return prev

    def fx(self, t):
        return fx_of(self.g, ccy(self.g["tickers"][t]))

    def equity(self):
        val = self.st["cash_dkk"]
        for p in self.st["open"]:
            val += p["shares"] * p["last_close"] * self.fx(p["ticker"])
        return val

    def candidates(self, d, tickers_on_d):
        """Signaler paa dato d blandt tickers med bar paa d (samme regler som mobil-agenten)."""
        g = self.g
        stale = set(g.get("stale") or [])
        held = {p["ticker"] for p in self.st["open"]} | {p["ticker"] for p in self.st["pending"]}
        brk, rsi = [], []
        for t in g.get("universe", []):
            if t in stale or t not in tickers_on_d or t in held:
                continue
            b = self.px(t, d)
            a = self.prev_row(t, d)
            s = detect(g, t, a, b)
            if not s:
                continue
            info = g["tickers"][t]
            lim = b["close"]
            item = {"ticker": t, "name": info.get("n", t), "region": info.get("r"), "market": info.get("m"),
                    "currency": ccy(info), "signal_date": d, "type": s[0], "strength": round(s[1], 4),
                    "trend": "med trend" if (b.get("sma50") is not None and b["close"] > b["sma50"]) else "mod trend",
                    "limit": lim, "stop": lim * (1 - self.cfg["stop_pct"] / 100),
                    "target": lim * (1 + self.cfg["target_pct"] / 100), "rsi14": b.get("rsi14")}
            (brk if s[0] == "Breakout" else rsi).append(item)
        brk.sort(key=lambda x: -x["strength"])
        rsi.sort(key=lambda x: -x["strength"])
        room = self.cfg["max_open"] - len(self.st["open"]) - len(self.st["pending"])
        n = max(0, min(self.cfg["max_new_per_day"], room))
        return (brk + rsi)[:n], (brk + rsi)[n:]

    def seen_of(self, t):
        # nye tickers i universet og huller i data: start aldrig foer forrige koersels
        # laveste regiondato ("floor"), saa gamle bars ikke giver gamle signaler
        return max(self.st["seen"].get(t, ""), self.st.get("floor") or "")

    def new_dates(self):
        dates = set()
        for t, rows in self.rows.items():
            for r in rows:
                if r["date"] > self.seen_of(t):
                    dates.add(r["date"])
        return sorted(dates)

    def run(self, news=None, collect_only=False):
        news = news or {}
        st, cfg = self.st, self.cfg
        cost = cfg["cost_pct"] / 100
        new_signals = []
        for d in self.new_dates():
            on_d = {t for t, rows in self.rows.items()
                    if any(r["date"] == d for r in rows) and d > self.seen_of(t)}
            # 1) Udfyld ventende ordrer
            still = []
            for o in st["pending"]:
                t = o["ticker"]
                if t not in on_d or d <= o["signal_date"]:
                    still.append(o)
                    continue
                b = self.px(t, d)
                lim = o["limit"]
                reason, fill = None, None
                if not ready_before_open(o, d):
                    reason = "signal kom efter aabning"
                elif b["open"] > lim * (1 + cfg["skip_gap_pct"] / 100):
                    reason = "aabnede over limit +1 %"
                elif b["open"] <= lim:
                    fill = b["open"]
                elif b["low"] <= lim:
                    fill = lim
                else:
                    reason = "limit ikke ramt"
                if fill is not None:
                    fx = self.fx(t)
                    shares = math.floor(cfg["pos_size_dkk"] / (lim * fx))
                    amt = shares * fill * fx
                    fee = amt * cost
                    if shares < 1:
                        reason = "aktien er for dyr til positionsstoerrelsen"
                    elif st["cash_dkk"] < amt + fee:
                        reason = "ikke nok fiktive kontanter"
                    else:
                        st["cash_dkk"] -= amt + fee
                        p = dict(o)
                        p.update({"fill_date": d, "fill": fill, "shares": shares, "cost_dkk": round(amt + fee, 2),
                                  "fees_dkk": round(fee, 2), "last_close": b["close"], "days": 0,
                                  "fx_at_fill": fx})
                        st["open"].append(p)
                        self.events.append(("KOEB", p))
                        self.exit_check(p, b, d, first_day=True)
                        continue
                sk = dict(o)
                sk.update({"date": d, "reason": reason})
                st["skipped"].append(sk)
                self.events.append(("SKIP", sk))
            st["pending"] = still
            # 2) Exits for aabne positioner (ikke dem koebt i dag, de er tjekket)
            for p in list(st["open"]):
                t = p["ticker"]
                if t in on_d and d > p["fill_date"]:
                    b = self.px(t, d)
                    p["days"] += 1
                    p["last_close"] = b["close"]
                    self.exit_check(p, b, d, first_day=False)
            # 3) Nye signaler paa d's luk
            take, rest = self.candidates(d, on_d)
            for o in take:
                o["id"] = o["ticker"] + "@" + d
                o["ready_utc"] = self.g.get("generated_utc")
                nt = news.get(o["id"]) or news.get(o["ticker"])
                if isinstance(nt, dict):
                    o["news"] = nt.get("tag", "ingen")
                    o["news_note"] = nt.get("note", "")
                elif isinstance(nt, str):
                    o["news"] = nt
                else:
                    o["news"] = "ikke tjekket"
                st["pending"].append(o)
                new_signals.append(o)
            for t in on_d:
                st["seen"][t] = d
            # 4) Historik
            bt = cfg["benchmark"]
            bb = self.px(bt, d)
            if bb is not None:
                if st["bench_start"] is None:
                    st["bench_start"] = bb["close"]
                eq = self.equity()
                h = {"date": d, "equity_dkk": round(eq, 2), "bench_close": bb["close"]}
                if st["history"] and st["history"][-1]["date"] == d:
                    st["history"][-1] = h
                else:
                    st["history"].append(h)
        st["updated_utc"] = now()
        st["as_of"] = max(st["seen"].values() or [self.g["as_of"]])
        reg = [v for v in (self.g.get("as_of_region") or {}).values() if v]
        st["floor"] = min(min(reg), final_cutoff(self.g)) if reg else st.get("floor")
        return new_signals

    def exit_check(self, p, b, d, first_day):
        cfg = self.cfg
        price, reason = None, None
        stop, tgt = p["stop"], p["target"]
        if not first_day and p.get("exit_pending"):
            price, reason = b["open"], p.pop("exit_pending") + " (solgt ved aabning)"
        elif not first_day and b["open"] <= stop:
            price, reason = b["open"], "stop ramt (gap)"
        elif not first_day and b["open"] >= tgt:
            price, reason = b["open"], "maal naaet (gap)"
        elif b["low"] <= stop:
            # koebt under stop: stopordren udloeses straks til koebskursen
            price, reason = (min(stop, p["fill"]) if first_day else stop), "stop ramt"
        elif b["high"] >= tgt:
            price, reason = tgt, "maal naaet"
        elif b.get("rsi14") is not None and b["rsi14"] > 70:
            p["exit_pending"] = "RSI over 70"  # salgssignal i morgenpush -> saelges ved naeste aabning
        elif p["days"] >= cfg["max_hold"]:
            p["exit_pending"] = "tidsstop"
        if price is None:
            return
        fx = self.fx(p["ticker"])
        amt = p["shares"] * price * fx
        fee = amt * cfg["cost_pct"] / 100
        self.st["cash_dkk"] += amt - fee
        pnl = amt - fee - p["cost_dkk"]
        c = dict(p)
        c.update({"exit_date": d, "exit": price, "reason": reason, "pnl_dkk": round(pnl, 2),
                  "pnl_pct": round(pnl / p["cost_dkk"] * 100, 2), "fees_dkk": round(p["fees_dkk"] + fee, 2),
                  "last_close": b["close"]})
        self.st["open"] = [x for x in self.st["open"] if x is not p]
        self.st["closed"].append(c)
        self.events.append(("SALG", c))


def stats(st):
    def grp(key):
        out = {}
        for c in st["closed"]:
            k = c.get(key) or "-"
            s = out.setdefault(k, {"n": 0, "wins": 0, "pnl_dkk": 0.0, "pnl_pct_sum": 0.0})
            s["n"] += 1
            s["wins"] += 1 if c["pnl_dkk"] > 0 else 0
            s["pnl_dkk"] += c["pnl_dkk"]
            s["pnl_pct_sum"] += c["pnl_pct"]
        for k, s in out.items():
            s["hit_pct"] = round(s["wins"] / s["n"] * 100, 1)
            s["avg_pct"] = round(s["pnl_pct_sum"] / s["n"], 2)
            s["pnl_dkk"] = round(s["pnl_dkk"], 2)
            del s["pnl_pct_sum"]
        return out
    tot = grp("_all") if False else None
    allc = st["closed"]
    n = len(allc)
    total = {"n": n, "wins": sum(1 for c in allc if c["pnl_dkk"] > 0),
             "pnl_dkk": round(sum(c["pnl_dkk"] for c in allc), 2),
             "avg_pct": round(sum(c["pnl_pct"] for c in allc) / n, 2) if n else None,
             "avg_days": round(sum(c["days"] for c in allc) / n, 1) if n else None}
    total["hit_pct"] = round(total["wins"] / n * 100, 1) if n else None
    h = st["history"]
    cap = st["config"]["start_capital_dkk"]
    port = (h[-1]["equity_dkk"] / cap - 1) * 100 if h else 0.0
    bench = (h[-1]["bench_close"] / st["bench_start"] - 1) * 100 if h and st["bench_start"] else 0.0
    sk = {}
    for s in st["skipped"]:
        sk[s["reason"]] = sk.get(s["reason"], 0) + 1
    return {"total": total, "by_type": grp("type"), "by_trend": grp("trend"), "by_news": grp("news"),
            "by_reason": grp("reason"), "by_region": grp("region"), "skipped": sk,
            "return_pct": round(port, 2), "bench_pct": round(bench, 2), "edge_pp": round(port - bench, 2)}


def dk(x, n=1):
    s = f"{x:+.{n}f}" if n is not None else str(x)
    return s.replace(".", ",")


def fmtp(x):
    if x is None:
        return "-"
    if abs(x) >= 1000:
        return f"{x:,.0f}".replace(",", ".")
    return f"{x:.2f}".replace(".", ",")


def summary(eng, st, new_signals):
    s = st["stats"]
    lines = [f"📒 SIGNALTEST (kurser fra {st['as_of']})"]
    buys = [e[1] for e in eng.events if e[0] == "KOEB"]
    sells = [e[1] for e in eng.events if e[0] == "SALG"]
    skips = [e[1] for e in eng.events if e[0] == "SKIP"]
    if not (buys or sells or skips or new_signals):
        lines.append("Ingen nye handelsdage siden sidst.")
    for p in buys:
        lines.append(f"✅ Købt {p['shares']} {p['name']} til {fmtp(p['fill'])} {p['currency']} ({p['type']})")
    for c in sells:
        lines.append(f"{'🟢' if c['pnl_dkk'] > 0 else '🔴'} Solgt {c['name']} – {c['reason']}: {dk(c['pnl_pct'])} % ({dk(c['pnl_dkk'], 0)} kr)")
    for k in skips:
        lines.append(f"⏭️ {k['name']} ikke købt – {k['reason']}")
    for o in new_signals:
        nyh = "" if o.get("news") in (None, "ikke tjekket") else f", nyheder: {o['news']}"
        lines.append(f"🎯 Nyt signal: {o['name']} ({o['type']}, {o['trend']}{nyh}) – limit {fmtp(o['limit'])} {o['currency']}")
    t = s["total"]
    lines.append(f"Åbne: {len(st['open'])}/{st['config']['max_open']} · Lukkede: {t['n']}" +
                 (f" · Træf {str(t['hit_pct']).replace('.', ',')} % · Snit {dk(t['avg_pct'], 2)} %" if t["n"] else ""))
    lines.append(f"Portefølje {dk(s['return_pct'], 2)} % · Verden (ACWI) {dk(s['bench_pct'], 2)} % · Edge {dk(s['edge_pp'], 2)} pct.point")
    return "\n".join(lines)


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    cmd, gpath = sys.argv[1], sys.argv[2]
    spath = sys.argv[3] if len(sys.argv) > 3 else None
    g = load(gpath)
    st = load(spath)
    if st is None:
        st = new_state(g, DEFAULT_CFG)
        # start live: kun nyeste bar pr. ticker behandles
        D = min(g["as_of"], final_cutoff(g))
        for t in g["tickers"]:
            older = [r["date"] for r in rows_of(g, t) if r["date"] < D]
            if older:
                st["seen"][t] = older[-1]
    if cmd == "signals":
        eng = Engine(g, json.loads(json.dumps(st)))
        sig = eng.run(collect_only=True)
        print(json.dumps([{"ticker": o["ticker"], "name": o["name"], "type": o["type"]} for o in sig],
                         ensure_ascii=False))
        return
    if cmd == "run":
        news = load(sys.argv[4]) if len(sys.argv) > 4 else {}
        eng = Engine(g, st)
        sig = eng.run(news=news)
        st["stats"] = stats(st)
        st["last_summary"] = summary(eng, st, sig)
        with open(spath, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
        print(st["last_summary"])
        return
    print("ukendt kommando")
    sys.exit(2)


if __name__ == "__main__":
    main()
