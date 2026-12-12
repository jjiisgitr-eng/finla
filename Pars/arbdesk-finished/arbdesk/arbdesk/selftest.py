# arbdesk/selftest.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# Verificação isolada da matemática e do parser, sem rede e sem jogo.
# Os books aqui são SINTÉTICOS (feitos para ter valor exato conhecido) — não são dados de mercado.
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import alerts as alerts_mod
from .alerts import make_alerter
from .book import OrderBook
from .config import (AlertConfig, ApiConfig, Config, ConfigError, PairConfig, TradingConfig,
                     load_config)
from .history import History
from .http import TokenBucket, TradeClient
from .listings import ShapeReport, parse_listing, to_quote
from .profit import (Opportunity, build_edges, enumerate_cycles, evaluate_spread, find_cycles,
                     maker_advice)
from .scan import build_snapshot, scan_matrix

NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)


def q(side: str, rate: float, amount: float, account: str = "acc", age_s: float = 60.0,
      online: bool = True, listing_id: str = ""):
    from .listings import Quote
    return Quote(side=side, base="b", quote="q", rate=rate, amount=amount, total=rate * amount,
                 account=account, online=online, age_seconds=age_s,
                 listing_id=listing_id or f"{side}-{rate}", whisper=None, shape="synthetic")


def bq(side: str, base: str, quote: str, rate: float, amount: float, account: str = "acc",
       age_s: float = 60.0, online: bool = True):
    from .listings import Quote
    return Quote(side=side, base=base, quote=quote, rate=rate, amount=amount, total=rate * amount,
                 account=account, online=online, age_seconds=age_s, listing_id=f"{base}{quote}{rate}",
                 whisper=None, shape="synthetic")


def trading(**kw) -> TradingConfig:
    base = dict(capital_quote=100_000.0, fee_pct=0.0, slippage_bps=0.0, exec_minutes=2.0,
                max_units_per_leg=1_000.0, integer_units=True, min_amount_per_listing=0.0,
                max_listing_age_minutes=60.0, require_online=True, maker_tick_bps=25.0)
    base.update(kw)
    return TradingConfig(**base)


def approx(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(a - b) <= tol * max(1.0, abs(b))


# ------------------------------------------------------------------- testes
def t_book_basics() -> str | None:
    book = OrderBook("b", "q",
                     asks=[q("ask", 100.0, 5), q("ask", 101.0, 5)],
                     bids=[q("bid", 105.0, 4), q("bid", 104.0, 10)])
    checks = [
        ("best_ask", book.best_ask.rate, 100.0),
        ("best_bid", book.best_bid.rate, 105.0),
        ("spread_pct", book.spread_pct, 5.0),
        ("mid", book.mid, 102.5),
        ("ask_depth", book.ask_depth, 10.0),
        ("bid_depth", book.bid_depth, 14.0),
    ]
    for name, got, want in checks:
        if not approx(got, want):
            return f"{name}: obtido {got}, esperado {want}"
    fill = book.fill("ask", 7)
    if not approx(fill.cost, 702.0):
        return f"fill ask cost: {fill.cost} != 702.0"
    if not approx(fill.vwap, 702.0 / 7.0):
        return f"fill ask vwap: {fill.vwap} != {702.0 / 7.0}"
    if fill.levels_used != 2 or approx(fill.unfilled, 0.0) is False:
        return f"fill ask levels/unfilled: {fill.levels_used}/{fill.unfilled}"
    if not approx(book.max_affordable(702.0, "ask"), 7.0):
        return f"max_affordable: {book.max_affordable(702.0, 'ask')} != 7.0"
    if not approx(book.max_affordable(500.0, "ask"), 5.0):
        return f"max_affordable(500): {book.max_affordable(500.0, 'ask')} != 5.0"
    sell = book.fill("bid", 6)
    if not approx(sell.cost, 628.0):
        return f"fill bid cost: {sell.cost} != 628.0"
    return None


def t_book_filters() -> str | None:
    book = OrderBook("b", "q",
                     asks=[q("ask", 100.0, 5, account="a", age_s=10.0, online=True),
                           q("ask", 99.0, 5, account="off", age_s=10.0, online=False),
                           q("ask", 98.0, 5, account="old", age_s=10 * 3600, online=True)],
                     bids=[q("bid", 105.0, 4)])
    f = book.filtered(require_online=True, max_age_minutes=20.0, min_amount=0.0)
    if len(f.asks) != 1 or f.asks[0].account != "a":
        return f"filtro deixou {[x.account for x in f.asks]}, esperado ['a']"
    g = book.filtered(require_online=False, max_age_minutes=None)
    if len(g.asks) != 3:
        return f"sem filtro: {len(g.asks)} asks, esperado 3"
    return None


def t_spread_math() -> str | None:
    book = OrderBook("b", "q",
                     asks=[q("ask", 100.0, 5), q("ask", 101.0, 5)],
                     bids=[q("bid", 105.0, 4), q("bid", 104.0, 10)])
    pair = PairConfig(base="b", quote="q", min_spread_pct=1.5, min_net_quote=10.0)
    t = trading(capital_quote=702.0, max_units_per_leg=1000.0)
    opp = evaluate_spread(book, pair, t, NOW)
    if opp is None:
        return "oportunidade não detectada com spread de 5%"
    if not approx(opp.units, 7.0):
        return f"units {opp.units} != 7.0"
    if not approx(opp.cost, 702.0):
        return f"cost {opp.cost} != 702.0"
    if not approx(opp.revenue, 732.0):
        return f"revenue {opp.revenue} != 732.0 (4@105 + 3@104)"
    if not approx(opp.net, 30.0):
        return f"net {opp.net} != 30.0"
    if not approx(opp.roi_pct, 30.0 / 702.0 * 100):
        return f"roi {opp.roi_pct} != {30.0 / 702.0 * 100}"
    if not approx(opp.net_per_hour, 30.0 / 2.0 * 60):
        return f"net/h {opp.net_per_hour} != 900"
    if not opp.ticket.startswith("TICKET"):
        return "ticket ausente"
    return None


def t_spread_fees_and_slippage() -> str | None:
    book = OrderBook("b", "q", asks=[q("ask", 100.0, 10)], bids=[q("bid", 110.0, 10)])
    pair = PairConfig(base="b", quote="q", min_spread_pct=1.0, min_net_quote=0.0)
    t = trading(capital_quote=1000.0, fee_pct=1.0, slippage_bps=50.0)
    opp = evaluate_spread(book, pair, t, NOW)
    if opp is None:
        return "sem oportunidade"
    # 10 unidades: custo 1000 * (1 + 1% + 0.5%) = 1015; receita 1100 * (1 - 1.5%) = 1083.5
    if not approx(opp.cost, 1015.0, 1e-9):
        return f"cost com fricção {opp.cost} != 1015.0"
    if not approx(opp.revenue, 1083.5, 1e-9):
        return f"revenue com fricção {opp.revenue} != 1083.5"
    if not approx(opp.net, 68.5, 1e-9):
        return f"net {opp.net} != 68.5"
    if not approx(opp.fees, 15.0 + 16.5, 1e-9):
        return f"fees {opp.fees} != 31.5"
    return None


def t_spread_rejections() -> str | None:
    inverted = OrderBook("b", "q", asks=[q("ask", 105.0, 5)], bids=[q("bid", 100.0, 5)])
    pair = PairConfig(base="b", quote="q", min_spread_pct=1.0, min_net_quote=1.0)
    if evaluate_spread(inverted, pair, trading(), NOW) is not None:
        return "book normal (bid<ask) não pode gerar oportunidade de spread"
    thin = OrderBook("b", "q", asks=[q("ask", 100.0, 5)], bids=[q("bid", 101.0, 5)])
    strict = PairConfig(base="b", quote="q", min_spread_pct=5.0, min_net_quote=1.0)
    if evaluate_spread(thin, strict, trading(), NOW) is not None:
        return "min_spread_pct não respeitado"
    one_sided = OrderBook("b", "q", asks=[q("ask", 100.0, 5)], bids=[])
    if evaluate_spread(one_sided, pair, trading(), NOW) is not None:
        return "book sem bid não pode gerar oportunidade"
    small = OrderBook("b", "q", asks=[q("ask", 100.0, 5)], bids=[q("bid", 100.4, 5)])
    net_floor = PairConfig(base="b", quote="q", min_spread_pct=0.1, min_net_quote=50.0)
    if evaluate_spread(small, net_floor, trading(capital_quote=100.0), NOW) is not None:
        return "min_net_quote não respeitado"
    return None


def t_spread_risks() -> str | None:
    book = OrderBook("b", "q",
                     asks=[q("ask", 100.0, 5, account="one", age_s=45 * 60, online=False)],
                     bids=[q("bid", 110.0, 2, account="one", age_s=45 * 60, online=False)])
    pair = PairConfig(base="b", quote="q", min_spread_pct=1.0, min_net_quote=0.0)
    t = trading(capital_quote=10_000.0, max_listing_age_minutes=20.0, require_online=False)
    opp = evaluate_spread(book, pair, t, NOW)
    if opp is None:
        return "oportunidade deveria existir mesmo com risco"
    joined = " | ".join(opp.risks)
    for expected in ("mais velho", "offline", "contraparte única", "venda limitada"):
        if expected not in joined:
            return f"risco '{expected}' ausente em: {joined}"
    return None


def t_listing_shapes() -> str | None:
    listing_common = {"indexed": "2026-12-12T11:00:00Z",
                      "whisper": "@Seller Hi, I would like to buy",
                      "account": {"name": "Seller", "online": {"status": "online"}}}
    shape_a = {"id": "A1", "item": {"name": "Divine Orb", "typeLine": "Divine Orb"},
               "listing": {**listing_common, "price": {"type": "~price", "amount": 180,
                                                       "currency": "chaos"},
                           "stack": {"amount": 10}}}
    shape_b = {"id": "B1", "item": {"name": "Divine Orb", "typeLine": "Divine Orb"},
               "listing": {**listing_common,
                           "price": {"item": {"amount": 8, "currency": "divine"},
                                     "exchange": {"amount": 200, "currency": "chaos"}}}}
    inverted = {"id": "C1", "item": {"name": "Divine Orb"},
                "listing": {**listing_common, "price": {"amount": 10, "currency": "divine"},
                            "stack": {"amount": 180}}}
    report = ShapeReport()
    a = parse_listing(shape_a, "chaos", "divine", report)
    b = parse_listing(shape_b, "chaos", "divine", report)
    c = parse_listing(inverted, "chaos", "divine", report)
    if a is None or b is None or c is None:
        return f"parser recusou shape conhecido: a={a is not None} b={b is not None} c={c is not None}"
    if a.shape != "price+listing.stack.amount":
        return f"shape A rotulado '{a.shape}'"
    if b.shape != "price.exchange+price.item.amount":
        return f"shape B rotulado '{b.shape}'"
    if (a.pay_id, a.get_id, a.pay_amount, a.get_amount) != ("chaos", "divine", 180.0, 10.0):
        return f"shape A normalizado errado: {a}"
    if a.orientation != "as_requested" or c.orientation != "inverted":
        return f"orientação: A={a.orientation} C={c.orientation}"
    qa = to_quote(a, "divine", "chaos", NOW)
    qb = to_quote(b, "divine", "chaos", NOW)
    qc = to_quote(c, "divine", "chaos", NOW)
    if qa is None or qa.side != "ask" or not approx(qa.rate, 18.0) or not approx(qa.amount, 10.0):
        return f"quote A: {qa}"
    if qb is None or qb.side != "ask" or not approx(qb.rate, 25.0):
        return f"quote B: {qb}"
    if qc is None or qc.side != "bid" or not approx(qc.rate, 18.0) or not approx(qc.amount, 10.0):
        return f"quote C (invertido): {qc}"
    if qa.account != "Seller" or qa.online is not True or qa.whisper is None:
        return f"metadados do listing perdidos: {qa}"
    if qa.age_seconds is None or not approx(qa.age_seconds, 3600.0, 1e-3):
        return f"idade calculada errada: {qa.age_seconds} (esperado 3600s)"
    return None


def t_listing_unknown_shape() -> str | None:
    report = ShapeReport()
    bogus = {"id": "X", "item": {}, "listing": {"price": {"type": "~price"}}}
    with tempfile.TemporaryDirectory() as tmp:
        cwd = os.getcwd()
        os.chdir(tmp)
        try:
            got = parse_listing(bogus, "chaos", "divine", report)
        finally:
            os.chdir(cwd)
    if got is not None:
        return "listing sem preço/quantidade deveria ser rejeitado"
    if report.rejected != 1:
        return f"rejeição não contabilizada: {report.rejected}"
    return None


def t_listing_third_currency() -> str | None:
    report = ShapeReport()
    raw = {"id": "Y", "item": {"name": "Divine Orb"},
           "listing": {"price": {"amount": 3, "currency": "exalted"}, "stack": {"amount": 10}}}
    got = parse_listing(raw, "chaos", "divine", report)
    if got is not None:
        return "listing precificado em terceira moeda deveria ser descartado"
    if report.rejected != 1:
        return "rejeição não contabilizada"
    return None


def _triangle(bid_ca: float) -> dict:
    """a -> b -> c -> a. Ganho teórico = bid_ca / (ask_ab * ask_bc)."""
    return {
        ("b", "a"): OrderBook("b", "a", asks=[bq("ask", "b", "a", 1.9, 100)],
                              bids=[bq("bid", "b", "a", 2.0, 100)]),
        ("c", "b"): OrderBook("c", "b", asks=[bq("ask", "c", "b", 2.9, 100)],
                              bids=[bq("bid", "c", "b", 3.0, 100)]),
        ("c", "a"): OrderBook("c", "a", asks=[bq("ask", "c", "a", 6.5, 100)],
                              bids=[bq("bid", "c", "a", bid_ca, 100)]),
    }


def t_cycle_edges() -> str | None:
    books = _triangle(6.0)
    edges = build_edges(books)
    got = {}
    for src, items in edges.items():
        for dst, factor, pair, side in items:
            got[(src, dst)] = (factor, side)
    if not approx(got[("a", "b")][0], 1 / 1.9):
        return f"aresta a->b (ask) fator {got[('a', 'b')][0]} != {1 / 1.9}"
    if not approx(got[("b", "a")][0], 2.0):
        return f"aresta b->a (bid) fator {got[('b', 'a')][0]} != 2.0"
    if not approx(got[("c", "a")][0], 6.0):
        return f"aresta c->a (bid) fator != 6.0"
    cycles = enumerate_cycles(["a", "b", "c"], edges, max_len=4)
    gains = [math.prod(f for (_, f, _, _) in c) for c in cycles]
    if not any(approx(g, 6.0 / (1.9 * 2.9), 1e-9) for g in gains):
        return f"ciclo a->b->c->a não enumerado; ganhos={gains}"
    if len(cycles) != 2:
        return f"triângulo deveria enumerar os 2 sentidos, veio {len(cycles)}"
    return None


def t_cycle_profit() -> str | None:
    books = _triangle(6.0)
    opps = find_cycles(books, trading(capital_quote=1000.0, max_units_per_leg=1000.0),
                       start_currency="a", start_amount=1000.0, max_len=4, limit=5)
    if not opps:
        return "ciclo lucrativo não encontrado (ganho teórico 8.9%)"
    best = opps[0]
    if best.kind != "cycle":
        return f"kind={best.kind}"
    if best.route != "a->b->c->a":
        return f"rota={best.route}, esperado a->b->c->a"
    # 1000 a: ask de b só tem 100 un -> gasta 190 a e devolve 810 ao caixa.
    # 100 b -> floor(100/2.9) = 34 c (sobra 1.4 b presa). 34 c * 6.0 = 204 a.
    if not approx(best.cost, 190.0, 1e-9):
        return f"capital mobilizado {best.cost} != 190.0"
    if not approx(best.revenue, 204.0, 1e-9):
        return f"receita {best.revenue} != 204.0"
    if not approx(best.net, 14.0, 1e-9):
        return f"net {best.net} != 14.0"
    if not any("preso em b" in r for r in best.risks):
        return f"sobra em moeda intermediária não reportada: {best.risks}"
    if len(best.legs) != 3:
        return f"pernas {len(best.legs)} != 3"
    return None


def t_cycle_no_profit() -> str | None:
    books = _triangle(5.0)  # 5.0 / 5.51 = 0.907 -> perda
    opps = find_cycles(books, trading(capital_quote=1000.0), start_currency="a", max_len=4)
    if opps:
        return f"ciclo sem ganho reportado como lucro: {opps[0].route} net={opps[0].net}"
    return None


def t_cycle_depth_limits() -> str | None:
    books = {
        ("b", "a"): OrderBook("b", "a", asks=[bq("ask", "b", "a", 1.9, 1000)],
                              bids=[bq("bid", "b", "a", 2.0, 1000)]),
        ("c", "b"): OrderBook("c", "b", asks=[bq("ask", "c", "b", 2.9, 1000)],
                              bids=[bq("bid", "c", "b", 3.0, 1000)]),
        ("c", "a"): OrderBook("c", "a", asks=[bq("ask", "c", "a", 6.5, 1000)],
                              bids=[bq("bid", "c", "a", 6.0, 1000)]),
    }
    opps = find_cycles(books, trading(capital_quote=5000.0, max_units_per_leg=100_000.0),
                       start_currency="a", start_amount=5000.0, max_len=4)
    if not opps:
        return "ciclo com profundidade rasa deveria existir"
    opp = opps[0]
    buy_leg = opp.legs[0]
    if not approx(buy_leg.units, 1000.0, 1e-9):
        return f"profundidade não limitou a perna: units={buy_leg.units}, esperado 1000"
    if not approx(opp.cost, 1900.0, 1e-9):
        return f"capital mobilizado {opp.cost} != 1900.0 (1000 * 1.9)"
    # 1000 b -> floor(1000/2.9) = 344 c -> 344 * 6.0 = 2064 a
    if not approx(opp.revenue, 2064.0, 1e-9):
        return f"receita {opp.revenue} != 2064.0"
    if not approx(opp.net, 164.0, 1e-9):
        return f"net {opp.net} != 164.0"
    return None


def t_maker_advice() -> str | None:
    book = OrderBook("b", "q", asks=[q("ask", 101.0, 20)], bids=[q("bid", 100.9, 20)])
    adv = maker_advice(book, trading(capital_quote=2000.0, maker_tick_bps=25.0))
    if adv is None:
        return "sem advice para book com dois lados"
    if not approx(adv.buy_limit, round(101.0 * 0.9975, 4)):
        return f"buy_limit {adv.buy_limit} != {round(101.0 * 0.9975, 4)}"
    if not approx(adv.sell_limit, round(100.9 * 1.0025, 4)):
        return f"sell_limit {adv.sell_limit} != {round(100.9 * 1.0025, 4)}"
    if adv.edge_per_unit <= 0:
        return f"edge deveria ser positivo: {adv.edge_per_unit}"
    if not approx(adv.units, math.floor(2000.0 / adv.buy_limit), 1e-9):
        return f"units {adv.units} != floor(2000/{adv.buy_limit})"
    wide = OrderBook("b", "q", asks=[q("ask", 101.0, 20)], bids=[q("bid", 100.0, 20)])
    adv2 = maker_advice(wide, trading(maker_tick_bps=25.0))
    if adv2 is None or adv2.buy_limit is not None:
        return "spread largo demais deveria devolver advice sem preços (sem edge)"
    if adv2 is not None and not adv2.notes:
        return "advice sem edge precisa explicar o motivo"
    arb = OrderBook("b", "q", asks=[q("ask", 100.0, 5)], bids=[q("bid", 105.0, 5)])
    adv3 = maker_advice(arb, trading(maker_tick_bps=25.0))
    if adv3 is None or not any("arbitragem" in n for n in adv3.notes):
        return "book invertido (bid>ask) deveria avisar que há arbitragem direta"
    return None


def t_token_bucket() -> str | None:
    bucket = TokenBucket(rps=50.0, burst=1)
    started = time.monotonic()
    for _ in range(6):
        bucket.acquire()
    elapsed = time.monotonic() - started
    if elapsed < 0.08:
        return f"bucket não limitou: 6 aquisições a 50rps em {elapsed:.3f}s"
    if elapsed > 1.5:
        return f"bucket lento demais: {elapsed:.3f}s"
    free = TokenBucket(rps=0.0, burst=1)
    started = time.monotonic()
    for _ in range(50):
        free.acquire()
    if time.monotonic() - started > 0.05:
        return "rps<=0 deveria desativar o limite"
    return None


def t_history_roundtrip() -> str | None:
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "h.sqlite3")
        h = History(db)
        book = OrderBook("divine", "chaos", asks=[q("ask", 180.0, 10)], bids=[q("bid", 185.0, 10)])
        pair = PairConfig(base="divine", quote="chaos", min_spread_pct=0.5, min_net_quote=1.0)
        opp = evaluate_spread(book, pair, trading(capital_quote=10_000.0), NOW)
        if opp is None:
            return "oportunidade sintética não gerada para gravar"
        run_id = h.record("Test", [book], [opp], calls=4, errors=0, duration_ms=10.0,
                          shapes="shape=test")
        if run_id <= 0:
            return "run_id inválido"
        stats = h.stats(hours=24)
        if len(stats) != 1:
            return f"stats devolveu {len(stats)} pares"
        s = stats[0]
        if (s.base, s.quote) != ("divine", "chaos") or s.samples < 1:
            return f"stats erradas: {s}"
        if s.spread_median is None or not approx(s.spread_median, (185 - 180) / 180 * 100, 1e-6):
            return f"spread mediano {s.spread_median}"
        if s.opportunities != 1 or s.net_max is None or not approx(s.net_max, opp.net, 1e-6):
            return f"oportunidades no histórico: {s.opportunities}/{s.net_max}"
        h.record("Test", [book], [opp], calls=4, errors=0, duration_ms=10.0)
        decay = h.decay_report(hours=24)
        if not decay or decay[0][1] != 2:
            return f"decay report: {decay}"
        files = h.export_csv(str(Path(tmp) / "out"), hours=24)
        if not files:
            return "export_csv não gravou nada"
        h.record_alert("divine/chaos", opp.net, "test")
        if h.last_alert_ts("divine/chaos") is None:
            return "alerta não gravado"
        if h.prune(keep_days=0) < 0:
            return "prune inválido"
        if h.run_count() < 1:
            return "run_count zerou"
    return None


def t_config_loader() -> str | None:
    with tempfile.TemporaryDirectory() as tmp:
        good = Path(tmp) / "good.toml"
        good.write_text("""
verbose = true
[api]
league = "Test League"
requests_per_second = 2.0
[trading]
capital_quote = 500.0
exec_minutes = 3.0
[universe]
currencies = ["divine", "chaos"]
quote_default = "chaos"
[[pairs]]
base = "divine"
quote = "chaos"
min_spread_pct = 2.5
""", encoding="utf-8")
        cfg = load_config(str(good))
        if cfg.api.league != "Test League" or not approx(cfg.api.requests_per_second, 2.0):
            return f"api não carregada: {cfg.api}"
        if not approx(cfg.trading.capital_quote, 500.0) or not approx(cfg.trading.exec_minutes, 3.0):
            return f"trading não carregado: {cfg.trading}"
        if len(cfg.pairs) != 1 or not approx(cfg.pairs[0].min_spread_pct, 2.5):
            return f"pairs não carregados: {cfg.pairs}"
        if cfg.universe.currencies != ["divine", "chaos"]:
            return f"universe: {cfg.universe.currencies}"

        bad_field = Path(tmp) / "bad.toml"
        bad_field.write_text("[api]\nnao_existe = 1\n", encoding="utf-8")
        try:
            load_config(str(bad_field))
            return "campo desconhecido deveria falhar"
        except ConfigError:
            pass

        bad_value = Path(tmp) / "bad2.toml"
        bad_value.write_text("[trading]\ncapital_quote = 0\n", encoding="utf-8")
        try:
            load_config(str(bad_value))
            return "capital_quote=0 deveria falhar"
        except ConfigError:
            pass

        dup = Path(tmp) / "dup.toml"
        dup.write_text('[[pairs]]\nbase="a"\nquote="b"\n[[pairs]]\nbase="a"\nquote="b"\n',
                       encoding="utf-8")
        try:
            load_config(str(dup))
            return "par duplicado deveria falhar"
        except ConfigError:
            pass

        # overrides de CLI
        cfg2 = load_config(str(good), {"api.league": "Outra", "trading.capital_quote": 999.0})
        if cfg2.api.league != "Outra" or not approx(cfg2.trading.capital_quote, 999.0):
            return f"override falhou: {cfg2.api.league}/{cfg2.trading.capital_quote}"
    return None


def t_replay_pipeline() -> str | None:
    """Pipeline completo offline: replay -> exchange -> fetch -> book -> oportunidade."""
    now_iso = NOW.isoformat(timespec="seconds").replace("+00:00", "Z")

    def listing(lid, account, pay_amount, pay_currency, stack_amount):
        return {"id": lid,
                "item": {"name": "Divine Orb", "typeLine": "Divine Orb"},
                "listing": {"indexed": now_iso, "whisper": f"@{account} hi",
                            "account": {"name": account, "online": {"status": "online"}},
                            "price": {"type": "~price", "amount": pay_amount, "currency": pay_currency},
                            "stack": {"amount": stack_amount}}}

    fixture = {
        "responses": {
            "GET data/leagues": {"result": [{"id": "Test League", "realm": "poe2", "text": "Test League"},
                                            {"id": "Standard", "realm": "poe2", "text": "Standard"}]},
            "GET data/static": {"result": [
                {"id": "Currency", "label": "Currency", "entries": [
                    {"id": "divine", "name": "Divine Orb"},
                    {"id": "chaos", "name": "Chaos Orb"},
                    {"id": "exalted", "name": "Exalted Orb"}]}]},
            # ask: eu pago chaos e recebo divine -> 1800 chaos por 10 div = 180/div
            "POST exchange/Test%20League": {"id": "s1", "total": 2, "result": ["A1", "A2"]},
            "GET fetch/": {"result": [
                listing("A1", "SellerOne", 1800, "chaos", 10),
                listing("A2", "SellerTwo", 3630, "chaos", 20)]},
        }
    }
    with tempfile.TemporaryDirectory() as tmp:
        fx = Path(tmp) / "replay.json"
        fx.write_text(json.dumps(fixture), encoding="utf-8")
        api = ApiConfig(league="Test League", offline_replay=str(fx), cache_dir=str(Path(tmp) / "cache"))
        cfg = Config(api=api, trading=trading(capital_quote=10_000.0, max_units_per_leg=100.0))
        pairs = [PairConfig(base="divine", quote="chaos", min_spread_pct=0.1, min_net_quote=0.0),
                 PairConfig(base="exalted", quote="chaos", min_spread_pct=0.1, min_net_quote=0.0)]
        client = TradeClient(cfg.api)
        snap = build_snapshot(client, cfg, pairs, progress=lambda _m: None)
        if snap.league != "Test League":
            return f"liga resolvida: {snap.league}"
        book = snap.books.get(("divine", "chaos"))
        if book is None:
            return f"book ausente; avisos={snap.warnings}"
        if not book.asks or not approx(book.asks[0].rate, 180.0):
            return f"ask parseado errado: {[a.rate for a in book.asks]}"
        if not approx(book.asks[1].rate, 181.5):
            return f"segundo nível: {book.asks[1].rate} != 181.5"
        if book.bids:
            return "fixture não forneceu bid; book deveria ter bids vazios"
        if evaluate_spread(book, pairs[0], cfg.trading) is not None:
            return "sem bid não pode haver spread"
        if not snap.report.shapes:
            return f"shape não registrado: {snap.report.summary()}"
        if client.calls < 3:
            return f"requests insuficientes: {client.calls}"
    return None




def t_cycle_direction() -> str | None:
    """O sentido inverso (prejuízo) não pode roubar a assinatura do sentido lucrativo."""
    books = _triangle(6.0)
    opps = find_cycles(books, trading(), start_currency="a", start_amount=100_000.0)
    if not opps:
        return "ciclo lucrativo a->b->c->a não reportado (dedup por direção?)"
    if opps[0].route != "a->b->c->a":
        return f"rota: {opps[0].route}"
    if opps[0].net <= 0:
        return f"net {opps[0].net}"
    return None


def t_cycle_start_rotation() -> str | None:
    """Ciclo descoberto a partir de outro nó deve ser rotacionado até start_currency."""
    books = {
        ("b", "a"): OrderBook("b", "a", asks=[bq("ask", "b", "a", 0.5, 100)]),
        ("c", "b"): OrderBook("c", "b", asks=[bq("ask", "c", "b", 0.5, 100)]),
        ("d", "c"): OrderBook("d", "c", asks=[bq("ask", "d", "c", 0.5, 100)]),
        ("a", "d"): OrderBook("a", "d", asks=[bq("ask", "a", "d", 0.5, 100)]),
    }
    opps = find_cycles(books, trading(), "c", start_amount=1000.0)
    if not opps:
        return "ciclo passando por 'c' não reportado quando descoberto a partir de outro nó"
    if opps[0].route != "c->d->a->b->c":
        return f"rota: {opps[0].route}"
    if opps[0].net <= 0:
        return f"net: {opps[0].net}"
    return None


def _multi_pair_fixture() -> dict:
    """Fixture com dois pares. A chave de cada busca inclui have/want: um par não vê o outro."""
    now_iso = NOW.isoformat(timespec="seconds").replace("+00:00", "Z")

    def listing(lid: str, account: str, pay_amount: float, pay_currency: str,
                get_amount: float) -> dict:
        return {"id": lid,
                "item": {"name": "Orb", "typeLine": "Orb"},
                "listing": {"indexed": now_iso, "whisper": f"@{account} hi",
                            "account": {"name": account, "online": {"status": "online"}},
                            "price": {"type": "~price", "amount": pay_amount,
                                      "currency": pay_currency},
                            "stack": {"amount": get_amount}}}

    return {"responses": {
        "GET data/leagues": {"result": [
            {"id": "Test League", "realm": "poe2", "text": "Test League"},
            {"id": "Standard", "realm": "poe2", "text": "Standard"}]},
        "GET data/static": {"result": [
            {"id": "Currency", "label": "Currency", "entries": [
                {"id": "chaos", "name": "Chaos Orb"},
                {"id": "divine", "name": "Divine Orb"},
                {"id": "exalted", "name": "Exalted Orb"}]}]},
        "POST exchange/Test%20League have=chaos want=divine": {"id": "s1", "total": 2,
                                                               "result": ["A1", "A2"]},
        "POST exchange/Test%20League have=divine want=chaos": {"id": "s2", "total": 1,
                                                               "result": ["B1"]},
        "GET fetch/A1,A2": {"result": [
            listing("A1", "SellerOne", 1800, "chaos", 10),
            listing("A2", "SellerTwo", 3630, "chaos", 20)]},
        "GET fetch/B1": {"result": [listing("B1", "BuyerOne", 12, "divine", 2196)]},
        "POST exchange/Test%20League have=chaos want=exalted": {"id": "s3", "total": 1,
                                                                "result": ["C1"]},
        "POST exchange/Test%20League have=exalted want=chaos": {"id": "s4", "total": 1,
                                                                "result": ["D1"]},
        "GET fetch/C1": {"result": [listing("C1", "SellerThree", 600, "chaos", 50)]},
        "GET fetch/D1": {"result": [listing("D1", "BuyerThree", 50, "exalted", 590)]},
    }}


def _write_fixture(fixture: dict, tmp: str) -> Path:
    fx = Path(tmp) / "pairs.json"
    fx.write_text(json.dumps(fixture), encoding="utf-8")
    return fx


def t_replay_per_pair_keys() -> str | None:
    """Replay com chave have/want: cada book recebe apenas os anúncios do próprio par."""
    with tempfile.TemporaryDirectory() as tmp:
        fx = _write_fixture(_multi_pair_fixture(), tmp)
        api = ApiConfig(league="Test League", offline_replay=str(fx),
                        cache_dir=str(Path(tmp) / "cache"))
        cfg = Config(api=api, trading=trading(capital_quote=2000.0, max_units_per_leg=100.0))
        pairs = [PairConfig(base="divine", quote="chaos", min_spread_pct=0.1, min_net_quote=0.0),
                 PairConfig(base="exalted", quote="chaos", min_spread_pct=0.1, min_net_quote=0.0)]
        client = TradeClient(cfg.api)
        snap = build_snapshot(client, cfg, pairs, progress=lambda _m: None)
        divine = snap.books.get(("divine", "chaos"))
        exalted = snap.books.get(("exalted", "chaos"))
        if divine is None or exalted is None:
            return f"books ausentes: {snap.warnings}"
        rates = [round(x.rate, 4) for x in divine.asks]
        if rates != [180.0, 181.5]:
            return f"ask de divine/chaos contaminado: {rates}"
        if not divine.bids or not approx(divine.bids[0].rate, 183.0):
            return f"bid de divine/chaos: {[x.rate for x in divine.bids]}"
        if len(exalted.asks) != 1 or not approx(exalted.asks[0].rate, 12.0):
            return f"ask de exalted/chaos contaminado: {[x.rate for x in exalted.asks]}"
        if len(exalted.bids) != 1 or not approx(exalted.bids[0].rate, 590 / 50):
            return f"bid de exalted/chaos: {[x.rate for x in exalted.bids]}"
    return None


def t_scan_matrix_pairs_override() -> str | None:
    """scan_matrix precisa aceitar a lista de pares truncada pelo CLI (--max-pairs)."""
    with tempfile.TemporaryDirectory() as tmp:
        fx = _write_fixture(_multi_pair_fixture(), tmp)
        api = ApiConfig(league="Test League", offline_replay=str(fx),
                        cache_dir=str(Path(tmp) / "cache"))
        cfg = Config(api=api, trading=trading(capital_quote=2000.0, max_units_per_leg=100.0))
        only = [PairConfig(base="divine", quote="chaos")]
        snap = scan_matrix(TradeClient(cfg.api), cfg, ["chaos", "divine", "exalted"], pairs=only)
        if len(snap.books) != 1 or ("divine", "chaos") not in snap.books:
            return f"lista de pares ignorada: {sorted(snap.books)}"
        # sem override, a matriz regenera todos os pares (o par ausente vira aviso, não book)
        snap2 = scan_matrix(TradeClient(cfg.api), cfg, ["chaos", "divine", "exalted"])
        if len(snap2.books) != 2 or not any("exalted/divine" in w for w in snap2.warnings):
            return f"matriz padrão: books={sorted(snap2.books)} avisos={snap2.warnings[:2]}"
    return None


def t_alerts_channels_and_cooldown() -> str | None:
    """Canais da classe base, cooldown por rota e piso de net — sem tocar a rede."""
    sent_http: list[str] = []

    def fake_post(url: str, payload: dict, timeout: float = 15.0,
                  headers: dict[str, str] | None = None) -> tuple[bool, str]:
        sent_http.append(url)
        return True, "HTTP 200"

    original = alerts_mod._post_json
    alerts_mod._post_json = fake_post
    try:
        cfg = AlertConfig(telegram_token="tok", telegram_chat_id="42",
                          webhook_url="https://example.invalid/hook", cooldown_s=300,
                          min_net_quote=5.0)
        opp = Opportunity(kind="spread", route="divine/chaos", units=1.0, cost=100.0,
                          revenue=150.0, net=50.0, roi_pct=50.0, spread_pct=2.0,
                          minutes=2.0, net_per_hour=1500.0)
        alerter = make_alerter(cfg, None)
        first = alerter.fire(opp)
        if first.suppressed or sorted(first.channels) != ["telegram", "webhook"]:
            return f"primeiro alerta: {first}"
        if len(sent_http) != 2:
            return f"canais não disparados: {sent_http}"
        second = alerter.fire(opp)
        if not second.suppressed or "cooldown" not in second.reason:
            return f"cooldown não aplicado: {second}"
        cheap = Opportunity(kind="spread", route="divine/chaos", net=1.0)
        low = make_alerter(cfg, None).fire(cheap)
        if not low.suppressed or "mínimo" not in low.reason:
            return f"piso de net não aplicado: {low}"
        # sem canal configurado nada é marcado: o próximo disparo não nasce em cooldown fantasma
        silent = make_alerter(AlertConfig(beep=False, min_net_quote=0.0), None)
        if silent.fire(opp).suppressed:
            return "primeiro disparo sem canal não deveria estar suprimido"
        if silent.fire(opp).suppressed:
            return "disparo sem canal marcou cooldown fantasma"
    finally:
        alerts_mod._post_json = original
    return None

TESTS: list[tuple[str, Callable[[], str | None]]] = [
    ("book: best/spread/depth/vwap", t_book_basics),
    ("book: filtros online/idade/tamanho", t_book_filters),
    ("spread: matemática exata com capital limitado", t_spread_math),
    ("spread: fee + slippage", t_spread_fees_and_slippage),
    ("spread: rejeições (sem bid, spread curto, net curto)", t_spread_rejections),
    ("spread: flags de risco", t_spread_risks),
    ("parser: shapes A/B + orientação invertida", t_listing_shapes),
    ("parser: shape desconhecido é rejeitado", t_listing_unknown_shape),
    ("parser: listing em terceira moeda é descartado", t_listing_third_currency),
    ("ciclos: arestas e enumeração", t_cycle_edges),
    ("ciclos: lucro realizado com profundidade", t_cycle_profit),
    ("ciclos: ciclo sem ganho não é reportado", t_cycle_no_profit),
    ("ciclos: profundidade limita a perna", t_cycle_depth_limits),
    ("ciclos: sentido inverso não rouba o lucrativo", t_cycle_direction),
    ("ciclos: rotação até a moeda de partida", t_cycle_start_rotation),
    ("maker: limites, edge e ausência de edge", t_maker_advice),
    ("http: token bucket respeita rps", t_token_bucket),
    ("histórico: gravação, stats, decay, csv", t_history_roundtrip),
    ("config: TOML, validação e overrides", t_config_loader),
    ("pipeline: replay offline ponta a ponta", t_replay_pipeline),
    ("replay: chaves por par isolam os books", t_replay_per_pair_keys),
    ("replay: matriz respeita a lista de pares", t_scan_matrix_pairs_override),
    ("alerts: canais, cooldown e piso de net", t_alerts_channels_and_cooldown),
]


def run_selftest(verbose: bool = False) -> tuple[bool, list[str], int]:
    failures: list[str] = []
    for name, fn in TESTS:
        try:
            err = fn()
        except Exception as exc:  # noqa: BLE001 - selftest precisa reportar qualquer exceção
            err = f"exceção {type(exc).__name__}: {exc}"
        if err:
            failures.append(f"{name} — {err}")
        elif verbose:
            print(f"  ok: {name}")
    return (not failures), failures, len(TESTS)
