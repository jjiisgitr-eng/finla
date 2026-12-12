# arbdesk/history.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib (sqlite3)
# Persistência de snapshots e oportunidades: sem histórico não há como separar
# oportunidade real de ruído de um segundo.
from __future__ import annotations

import csv
import json
import logging
import sqlite3
import statistics
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from .book import OrderBook
from .profit import Opportunity

log = logging.getLogger("arbdesk.history")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    league TEXT NOT NULL,
    pairs INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    errors INTEGER NOT NULL,
    duration_ms REAL NOT NULL,
    shapes TEXT
);
CREATE TABLE IF NOT EXISTS levels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    base TEXT NOT NULL,
    quote TEXT NOT NULL,
    side TEXT NOT NULL,
    lvl INTEGER NOT NULL,
    rate REAL NOT NULL,
    amount REAL NOT NULL,
    accounts INTEGER NOT NULL,
    listings INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_levels_pair_ts ON levels(base, quote, ts);
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    route TEXT NOT NULL,
    units REAL, cost REAL, revenue REAL, net REAL,
    roi_pct REAL, spread_pct REAL, net_per_hour REAL,
    risks TEXT, ticket TEXT
);
CREATE INDEX IF NOT EXISTS idx_opp_route_ts ON opportunities(route, ts);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    route TEXT NOT NULL,
    net REAL,
    channel TEXT
);
"""


@dataclass
class PairStats:
    base: str
    quote: str
    samples: int
    spread_min: float | None
    spread_median: float | None
    spread_max: float | None
    spread_p90: float | None
    net_median: float | None
    net_max: float | None
    opportunities: int
    hit_rate_pct: float | None
    last_seen: str | None


class History:
    def __init__(self, db_path: str):
        self.path = Path(db_path)
        if self.path.parent and str(self.path.parent) not in ("", "."):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as con:
            con.executescript(SCHEMA)
            con.commit()

    # ---------------------------------------------------------------- escrita
    def record(self, league: str, books: Sequence[OrderBook], opps: Sequence[Opportunity],
               calls: int, errors: int, duration_ms: float, shapes: str = "",
               max_levels: int = 5) -> int:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.path)) as con:
            cur = con.cursor()
            cur.execute("INSERT INTO runs(ts, league, pairs, calls, errors, duration_ms, shapes) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (ts, league, len(books), calls, errors, duration_ms, shapes))
            run_id = int(cur.lastrowid or 0)
            for book in books:
                for side, levels in (("ask", book.ask_levels(limit=max_levels)),
                                     ("bid", book.bid_levels(limit=max_levels))):
                    for i, lv in enumerate(levels):
                        cur.execute("INSERT INTO levels(run_id, ts, base, quote, side, lvl, rate, amount, "
                                    "accounts, listings) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    (run_id, ts, book.base, book.quote, side, i, lv.rate, lv.amount,
                                     lv.accounts, lv.quotes))
            for opp in opps:
                cur.execute("INSERT INTO opportunities(run_id, ts, kind, route, units, cost, revenue, net, "
                            "roi_pct, spread_pct, net_per_hour, risks, ticket) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (run_id, ts, opp.kind, opp.route, opp.units, opp.cost, opp.revenue, opp.net,
                             opp.roi_pct, opp.spread_pct, opp.net_per_hour,
                             json.dumps(opp.risks, ensure_ascii=False), opp.ticket))
            con.commit()
        return run_id

    def record_alert(self, route: str, net: float, channel: str) -> None:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.path)) as con:
            con.execute("INSERT INTO alerts(ts, route, net, channel) VALUES (?,?,?,?)",
                        (ts, route, net, channel))
            con.commit()

    def last_alert_ts(self, route: str) -> datetime | None:
        with closing(sqlite3.connect(self.path)) as con:
            row = con.execute("SELECT ts FROM alerts WHERE route=? ORDER BY id DESC LIMIT 1",
                              (route,)).fetchone()
        if not row:
            return None
        try:
            return datetime.fromisoformat(row[0])
        except ValueError:
            return None

    # ----------------------------------------------------------------- leitura
    def stats(self, hours: float = 24.0) -> list[PairStats]:
        since = datetime.now(timezone.utc).timestamp() - hours * 3600
        out: list[PairStats] = []
        with closing(sqlite3.connect(self.path)) as con:
            rows = con.execute(
                "SELECT base, quote, side, run_id, ts, rate FROM levels WHERE lvl=0 "
                "ORDER BY base, quote, run_id").fetchall()
            opp_rows = con.execute(
                "SELECT route, ts, net FROM opportunities").fetchall()
        # agrupa best_ask/best_bid por (par, run_id): o ts tem resolução de segundo e colapsaria
        # rodadas distintas no mesmo segundo (hit% chegava a passar de 100%)
        grouped: dict[tuple[str, str], dict[str, dict[int, float]]] = {}
        run_ts: dict[int, str] = {}
        for base, quote, side, run_id, ts, rate in rows:
            try:
                t = datetime.fromisoformat(ts).timestamp()
            except ValueError:
                continue
            if t < since:
                continue
            grouped.setdefault((base, quote), {}).setdefault(side, {})[int(run_id)] = rate
            run_ts[int(run_id)] = ts
        opp_by_route: dict[str, list[float]] = {}
        for route, ts, net in opp_rows:
            try:
                t = datetime.fromisoformat(ts).timestamp()
            except ValueError:
                continue
            if t < since:
                continue
            opp_by_route.setdefault(route, []).append(float(net))
        for (base, quote), sides in sorted(grouped.items()):
            asks = sides.get("ask", {})
            bids = sides.get("bid", {})
            spreads = []
            last_seen = None
            for run_id in sorted(set(asks) | set(bids)):
                last_seen = run_ts.get(run_id, last_seen)
                if run_id in asks and run_id in bids and asks[run_id] > 0:
                    spreads.append((bids[run_id] - asks[run_id]) / asks[run_id] * 100)
            route = f"{base}/{quote}"
            nets = opp_by_route.get(route, [])
            samples = len(spreads)
            out.append(PairStats(
                base=base, quote=quote, samples=samples,
                spread_min=min(spreads) if spreads else None,
                spread_median=statistics.median(spreads) if spreads else None,
                spread_max=max(spreads) if spreads else None,
                spread_p90=_percentile(spreads, 90),
                net_median=statistics.median(nets) if nets else None,
                net_max=max(nets) if nets else None,
                opportunities=len(nets),
                hit_rate_pct=(len(nets) / samples * 100) if samples else None,
                last_seen=last_seen,
            ))
        return out

    def decay_report(self, hours: float = 24.0) -> list[tuple[str, int, int, float]]:
        """Quantas oportunidades apareceram e quantas sobreviveram ao snapshot seguinte."""
        since = datetime.now(timezone.utc).timestamp() - hours * 3600
        with closing(sqlite3.connect(self.path)) as con:
            rows = con.execute(
                "SELECT route, ts FROM opportunities ORDER BY ts").fetchall()
        by_route: dict[str, list[float]] = {}
        for route, ts in rows:
            try:
                t = datetime.fromisoformat(ts).timestamp()
            except ValueError:
                continue
            if t >= since:
                by_route.setdefault(route, []).append(t)
        out = []
        for route, times in sorted(by_route.items()):
            times.sort()
            survived = sum(1 for a, b in zip(times, times[1:]) if b - a < 120)
            rate = (survived / len(times) * 100) if times else 0.0
            out.append((route, len(times), survived, rate))
        return out

    def export_csv(self, out_dir: str, hours: float = 24.0) -> list[Path]:
        since = datetime.now(timezone.utc).timestamp() - hours * 3600
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        with closing(sqlite3.connect(self.path)) as con:
            for table, cols in (("levels", ("ts", "base", "quote", "side", "lvl", "rate", "amount",
                                            "accounts", "listings")),
                                ("opportunities", ("ts", "kind", "route", "units", "cost", "revenue",
                                                   "net", "roi_pct", "spread_pct", "net_per_hour", "risks"))):
                rows = con.execute(f"SELECT {','.join(cols)} FROM {table} ORDER BY ts").fetchall()
                rows = [r for r in rows if _within(r[0], since)]
                if not rows:
                    continue
                p = d / f"{table}.csv"
                with p.open("w", newline="", encoding="utf-8") as fh:
                    w = csv.writer(fh)
                    w.writerow(cols)
                    w.writerows(rows)
                written.append(p)
        return written

    def prune(self, keep_days: int) -> int:
        cutoff = datetime.now(timezone.utc).timestamp() - keep_days * 86400
        iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.path)) as con:
            cur = con.cursor()
            cur.execute("DELETE FROM runs WHERE ts < ?", (iso,))
            cur.execute("DELETE FROM levels WHERE ts < ?", (iso,))
            cur.execute("DELETE FROM opportunities WHERE ts < ?", (iso,))
            cur.execute("DELETE FROM alerts WHERE ts < ?", (iso,))
            con.commit()
            return cur.rowcount

    def run_count(self) -> int:
        with closing(sqlite3.connect(self.path)) as con:
            row = con.execute("SELECT COUNT(*) FROM runs").fetchone()
        return int(row[0]) if row else 0


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    data = sorted(values)
    k = (len(data) - 1) * (pct / 100)
    lo, hi = int(k), min(int(k) + 1, len(data) - 1)
    return data[lo] + (data[hi] - data[lo]) * (k - lo)


def _within(ts: str, since: float) -> bool:
    try:
        return datetime.fromisoformat(ts).timestamp() >= since
    except (ValueError, TypeError):
        return False
