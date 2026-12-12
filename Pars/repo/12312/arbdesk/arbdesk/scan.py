# arbdesk/scan.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# Orquestração: liga -> catálogo de moedas -> consultas /exchange -> books -> oportunidades.
from __future__ import annotations

import itertools
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable, Sequence

from .book import OrderBook
from .catalog import (Cache, filter_currencies, list_currencies, list_leagues, make_cache,
                      pick_active_league, resolve_universe)
from .config import Config, PairConfig
from .http import ApiError, TradeClient
from .listings import ShapeReport, parse_fetch_payload
from .profit import (Opportunity, evaluate_spread, find_cycles, maker_advice, rank_opportunities)

log = logging.getLogger("arbdesk.scan")

Progress = Callable[[str], None]


def _noop(_: str) -> None:
    return None


@dataclass
class MarketSnapshot:
    league: str
    ts: datetime
    books: dict[tuple[str, str], OrderBook] = field(default_factory=dict)
    report: ShapeReport = field(default_factory=ShapeReport)
    warnings: list[str] = field(default_factory=list)
    calls: int = 0
    errors: int = 0
    duration_ms: float = 0.0
    universe: list[str] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)

    def book(self, base: str, quote: str) -> OrderBook | None:
        return self.books.get((base, quote))

    def opportunities(self, pairs: Sequence[PairConfig], t_config) -> list[Opportunity]:
        out: list[Opportunity] = []
        for pair in pairs:
            book = self.books.get((pair.base, pair.quote))
            if book is None:
                continue
            opp = evaluate_spread(book, pair, t_config)
            if opp:
                out.append(opp)
        return rank_opportunities(out, min_net=0.0)

    def makers(self, pairs: Sequence[PairConfig], t_config) -> list:
        out = []
        for pair in pairs:
            book = self.books.get((pair.base, pair.quote))
            if book is None:
                continue
            adv = maker_advice(book, t_config)
            if adv:
                out.append(adv)
        out.sort(key=lambda a: a.edge_pct, reverse=True)
        return out


def plan_requests(pairs: Sequence[PairConfig], both_sides: bool = True,
                  max_listings: int = 60, ids_per_fetch: int = 20) -> dict[str, int]:
    sides = 2 if both_sides else 1
    searches = len(pairs) * sides
    fetches = searches * max(1, -(-max_listings // ids_per_fetch))
    return {"search": searches, "fetch": fetches, "total": searches + fetches}


def resolve_league(client: TradeClient, cfg: Config, cache: Cache | None) -> str:
    if cfg.api.league:
        leagues = list_leagues(client, cache)
        return pick_active_league(leagues, cfg.api.league).id
    leagues = list_leagues(client, cache)
    return pick_active_league(leagues).id


def resolve_currencies(client: TradeClient, cfg: Config, cache: Cache | None,
                       wanted: Sequence[str]) -> tuple[list[str], list[str]]:
    if not cfg.universe.auto_discover:
        return list(wanted), []
    try:
        catalog = list_currencies(client, cache)
    except ApiError as exc:
        log.warning("catálogo de moedas indisponível (%s); usando ids do config sem validar", exc)
        return list(wanted), []
    ok, missing = resolve_universe(list(wanted), catalog)
    return ok, missing


def fetch_side(client: TradeClient, league: str, base: str, quote: str, side: str,
               cfg: Config, report: ShapeReport) -> list:
    """side='ask': eu pago quote e recebo base. side='bid': eu pago base e recebo quote."""
    if side == "ask":
        have, want = [quote], [base]
    else:
        have, want = [base], [quote]
    payload = client.exchange_search(league, have, want, online_only=False)
    if not isinstance(payload, dict):
        raise ApiError(200, f"exchange/{league}", str(payload)[:200], "resposta de /exchange não é objeto")
    ids = payload.get("result")
    total = payload.get("total")
    if not isinstance(ids, list):
        raise ApiError(200, f"exchange/{league}", str(payload)[:200],
                       "resposta de /exchange sem 'result' em lista (payload mudou?)")
    limit = cfg.api.max_listings_per_side
    ids = ids[:limit]
    if isinstance(total, int) and total > limit:
        log.debug("%s/%s %s: %d listings no total, usando %d", base, quote, side, total, limit)
    if not ids:
        return []
    raw_items = client.fetch_listings(ids)
    return parse_fetch_payload(raw_items, expected_pay=have[0], expected_get=want[0],
                               base=base, quote=quote, report=report)


def fetch_book(client: TradeClient, league: str, base: str, quote: str, cfg: Config,
               report: ShapeReport, progress: Progress = _noop) -> OrderBook:
    progress(f"  {base}/{quote}: lado ask")
    asks = fetch_side(client, league, base, quote, "ask", cfg, report)
    progress(f"  {base}/{quote}: lado bid")
    bids = fetch_side(client, league, base, quote, "bid", cfg, report)
    book = OrderBook(base, quote, asks, bids)
    return book.filtered(require_online=cfg.trading.require_online,
                         max_age_minutes=cfg.trading.max_listing_age_minutes,
                         min_amount=cfg.trading.min_amount_per_listing)


def build_snapshot(client: TradeClient, cfg: Config, pairs: Sequence[PairConfig],
                   progress: Progress = _noop, with_universe: bool = True) -> MarketSnapshot:
    started = time.monotonic()
    cache = make_cache(cfg.api)
    report = ShapeReport()
    warnings: list[str] = []
    league = resolve_league(client, cfg, cache)
    progress(f"liga: {league}")

    universe: list[str] = []
    missing: list[str] = []
    if with_universe:
        wanted = sorted({c for p in pairs for c in (p.base, p.quote)})
        universe, missing = resolve_currencies(client, cfg, cache, wanted)
        if missing:
            warnings.append("ids de moeda não encontrados em /data/static: " + ", ".join(missing))
        known = set(universe)
        pairs = [p for p in pairs if p.base in known and p.quote in known]
        if not pairs:
            warnings.append("nenhum par sobreviveu à validação de catálogo")

    books: dict[tuple[str, str], OrderBook] = {}
    for pair in pairs:
        try:
            book = fetch_book(client, league, pair.base, pair.quote, cfg, report, progress)
        except ApiError as exc:
            warnings.append(f"{pair.base}/{pair.quote}: {exc}")
            log.warning("falha no par %s/%s: %s", pair.base, pair.quote, exc)
            continue
        books[(pair.base, pair.quote)] = book
        for w in book.sanity_warnings():
            warnings.append(f"{pair.base}/{pair.quote}: {w}")
        progress(f"  {pair.base}/{pair.quote}: ask={len(book.asks)} bid={len(book.bids)} "
                 f"spread={'n/d' if book.spread_pct is None else f'{book.spread_pct:+.3f}%'}")

    if not report.shapes and report.rejected:
        warnings.append(f"nenhum listing parseado ({report.rejected} rejeitados) — {UNKNOWN_SHAPE_MSG}")
    return MarketSnapshot(league=league, ts=datetime.now(timezone.utc), books=books, report=report,
                          warnings=warnings, calls=client.calls, errors=client.errors,
                          duration_ms=(time.monotonic() - started) * 1000,
                          universe=universe, missing_ids=missing)


UNKNOWN_SHAPE_MSG = "verifique out/unknown_shapes/ e rode `arbdesk doctor --dump-raw out/raw`"


def pair_matrix(currencies: Sequence[str], quote_first: bool = True) -> list[PairConfig]:
    """Todos os pares não ordenados do universo (para ciclos e matriz de câmbio)."""
    out: list[PairConfig] = []
    for a, b in itertools.combinations(sorted(set(currencies)), 2):
        out.append(PairConfig(base=b, quote=a))
    return out


def scan_matrix(client: TradeClient, cfg: Config, currencies: Sequence[str],
                progress: Progress = _noop,
                pairs: Sequence[PairConfig] | None = None) -> MarketSnapshot:
    """Uma passada pela matriz. `pairs` permite ao CLI truncar --max-pairs sem que a lista
    seja regenerada a partir do universo completo (antes a truncagem era ignorada)."""
    if pairs is None:
        pairs = pair_matrix(currencies)
    snap = build_snapshot(client, cfg, list(pairs), progress=progress, with_universe=False)
    snap.universe = list(currencies)
    return snap


def cycles_from_snapshot(snap: MarketSnapshot, cfg: Config, start: str,
                         max_len: int = 4, limit: int = 10) -> list[Opportunity]:
    return find_cycles(snap.books, cfg.trading, start_currency=start,
                       start_amount=cfg.trading.capital_quote, max_len=max_len,
                       min_net=1.0, limit=limit)
