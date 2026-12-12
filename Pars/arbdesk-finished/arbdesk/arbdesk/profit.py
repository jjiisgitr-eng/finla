# arbdesk/profit.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# Matemática de lucro: spread de duas pernas, ciclos multi-perna e advice de formador de mercado.
# Tudo em funções puras sobre OrderBook — testáveis sem rede e sem jogo.
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Sequence

from .book import Fill, OrderBook
from .config import PairConfig, TradingConfig
from .listings import Quote


@dataclass(frozen=True)
class Leg:
    action: str            # "buy" | "sell"
    base: str
    quote: str
    rate: float            # vwap efetivo em quote por base
    units: float           # unidades de BASE movimentadas
    gross: float           # quote movimentado no book
    net: float             # quote efetivo após fee + slippage
    accounts: int
    levels: int
    listing_ids: tuple[str, ...]


@dataclass
class Opportunity:
    kind: str                    # "spread" | "cycle"
    route: str                   # "divine/chaos" ou "a->b->c->a"
    legs: list[Leg] = field(default_factory=list)
    units: float = 0.0           # spread: unidades base; ciclo: quote recebido de volta
    cost: float = 0.0            # capital em quote realmente mobilizado
    revenue: float = 0.0         # quote recebido de volta
    gross: float = 0.0           # diferença antes de fricção
    fees: float = 0.0            # fricção total (fee + slippage)
    net: float = 0.0
    roi_pct: float = 0.0
    spread_pct: float = 0.0      # spread de mercado; em ciclo, ganho teórico do ciclo
    minutes: float = 0.0
    net_per_hour: float = 0.0
    risks: list[str] = field(default_factory=list)
    ticket: str = ""
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def pair(self) -> str:
        return self.route


@dataclass
class MakerAdvice:
    base: str
    quote: str
    best_bid: float | None
    best_ask: float | None
    mid: float | None
    buy_limit: float | None
    sell_limit: float | None
    edge_per_unit: float
    edge_pct: float
    units: float
    capital_needed: float
    gross_per_round: float
    net_per_round: float
    queue_ahead_buy: int
    queue_ahead_sell: int
    notes: list[str] = field(default_factory=list)


def _fee_multiplier(t: TradingConfig, side: str) -> float:
    slip = t.slippage_bps / 10_000.0
    fee = t.fee_pct / 100.0
    return (1.0 + fee + slip) if side == "buy" else (1.0 - fee - slip)


def _round_units(units: float, t: TradingConfig) -> float:
    if units <= 0:
        return 0.0
    if getattr(t, "integer_units", True):
        return float(math.floor(units + 1e-9))
    return round(units, 4)


def leg_from_fill(fill: Fill, action: str, t: TradingConfig) -> Leg:
    mult = _fee_multiplier(t, "buy" if action == "buy" else "sell")
    return Leg(action=action,
               base=fill.quotes[0].base if fill.quotes else "",
               quote=fill.quotes[0].quote if fill.quotes else "",
               rate=fill.vwap, units=fill.filled, gross=fill.cost, net=fill.cost * mult,
               accounts=fill.accounts_used, levels=fill.levels_used,
               listing_ids=tuple(q.listing_id for q in fill.quotes))


def evaluate_spread(book: OrderBook, pair: PairConfig, t: TradingConfig,
                    now: datetime | None = None) -> Opportunity | None:
    """Duas pernas: compra base no ask, vende base no bid. Só existe se best_bid > best_ask."""
    if book.best_ask is None or book.best_bid is None:
        return None
    spread_pct = book.spread_pct or 0.0
    if spread_pct <= 0:
        return None
    if spread_pct < pair.min_spread_pct:
        return None

    affordable = book.max_affordable(t.capital_quote, "ask")
    desired_uncapped = min(affordable, t.max_units_per_leg)
    # nunca compra mais do que o bid consegue absorver: inventário encalhado é prejuízo, não lucro
    desired = min(desired_uncapped, book.bid_depth)
    units = _round_units(desired, t)
    if units <= 0:
        return None

    buy_fill = book.fill("ask", units)
    if buy_fill.filled <= 0:
        return None
    sell_units = _round_units(min(buy_fill.filled, book.bid_depth), t)
    if sell_units <= 0:
        return None
    sell_fill = book.fill("bid", sell_units)

    buy_leg = leg_from_fill(buy_fill, "buy", t)
    sell_leg = leg_from_fill(sell_fill, "sell", t)

    cost = buy_leg.net                       # quote efetivamente desembolsado (com fricção)
    revenue = sell_leg.net                   # quote efetivamente recebido (com fricção)
    gross = sell_leg.gross - buy_leg.gross   # diferença antes de fricção
    # na compra a fricção aumenta o custo; na venda, reduz a receita — os dois somam como despesa
    fees = (buy_leg.net - buy_leg.gross) + (sell_leg.gross - sell_leg.net)
    net = revenue - cost
    if net < pair.min_net_quote:
        return None
    if cost <= 0:
        return None

    roi = net / cost * 100
    minutes = t.exec_minutes
    risks = _risk_flags(book, buy_fill, sell_fill, buy_leg.units - sell_leg.units, t,
                        desired_uncapped=desired_uncapped)
    ticket = _spread_ticket(book, buy_fill, sell_fill, net, roi)

    return Opportunity(
        kind="spread", route=f"{book.base}/{book.quote}",
        legs=[buy_leg, sell_leg], units=sell_leg.units, cost=cost, revenue=revenue,
        gross=gross, fees=fees, net=net, roi_pct=roi, spread_pct=spread_pct,
        minutes=minutes, net_per_hour=(net / minutes * 60) if minutes > 0 else 0.0,
        risks=risks, ticket=ticket,
    )


def _risk_flags(book: OrderBook, buy_fill: Fill, sell_fill: Fill, leftover: float,
                t: TradingConfig, desired_uncapped: float | None = None) -> list[str]:
    risks: list[str] = []
    max_age = t.max_listing_age_minutes * 60
    stale = [q for q in buy_fill.quotes + sell_fill.quotes
             if q.age_seconds is not None and q.age_seconds > max_age]
    if stale:
        risks.append(f"{len(stale)} listing(s) mais velho(s) que {t.max_listing_age_minutes:.0f}min")
    offline = [q for q in buy_fill.quotes + sell_fill.quotes if not q.online]
    if offline:
        risks.append(f"{len(offline)} contraparte(s) offline")
    if desired_uncapped is not None and book.bid_depth < desired_uncapped - 1e-9:
        risks.append(f"venda limitada pela profundidade do bid: {book.bid_depth:.1f} de "
                     f"{desired_uncapped:.1f} {book.base} (capital parado)")
    if leftover > 0.5:
        risks.append(f"inventário encalhado: {leftover:.2f} {book.base} sem saída no bid")
    if buy_fill.unfilled > 1e-9:
        risks.append(f"compra incompleta: faltou {buy_fill.unfilled:.2f} {book.base}")
    if sell_fill.unfilled > 1e-9:
        risks.append(f"venda incompleta: faltou {sell_fill.unfilled:.2f} {book.base}")
    for side, fill in (("ask", buy_fill), ("bid", sell_fill)):
        if fill.accounts_used == 1 and fill.filled > 0:
            risks.append(f"contraparte única no {side} ({fill.quotes[0].account})")
        if fill.levels_used > 3:
            risks.append(f"{side} atravessa {fill.levels_used} níveis (slippage real acima do best)")
    if book.ask_depth > 0 and book.ask_depth < t.max_units_per_leg and \
            book.ask_depth < buy_fill.requested * 1.5:
        risks.append(f"profundidade de ask rasa ({book.ask_depth:.1f} {book.base})")
    return risks


def _spread_ticket(book: OrderBook, buy_fill: Fill, sell_fill: Fill, net: float, roi: float) -> str:
    lines = [
        f"TICKET {book.base.upper()}/{book.quote.upper()} — net {net:+.2f} {book.quote} ({roi:.2f}%)",
        f"  1) COMPRAR {buy_fill.filled:.2f} {book.base} pagando {buy_fill.cost:.2f} {book.quote} "
        f"(vwap {buy_fill.vwap:.4f}, {buy_fill.accounts_used} contraparte(s))",
    ]
    for qq in buy_fill.quotes[:5]:
        age = f"{qq.age_seconds / 60:.0f}min" if qq.age_seconds is not None else "idade ?"
        lines.append(f"     - {qq.amount:.1f} @ {qq.rate:.4f} de {qq.account} ({age})")
        if qq.whisper:
            lines.append(f"       whisper: {qq.whisper}")
    lines.append(f"  2) VENDER {sell_fill.filled:.2f} {book.base} recebendo {sell_fill.cost:.2f} "
                 f"{book.quote} (vwap {sell_fill.vwap:.4f}, {sell_fill.accounts_used} contraparte(s))")
    for qq in sell_fill.quotes[:5]:
        age = f"{qq.age_seconds / 60:.0f}min" if qq.age_seconds is not None else "idade ?"
        lines.append(f"     - {qq.amount:.1f} @ {qq.rate:.4f} para {qq.account} ({age})")
        if qq.whisper:
            lines.append(f"       whisper: {qq.whisper}")
    return "\n".join(lines)


# -------------------------------------------------------------------- ciclos
def build_edges(books: dict[tuple[str, str], OrderBook]
                ) -> dict[str, list[tuple[str, float, tuple[str, str], str]]]:
    """Aresta X->Y = converter X em Y. fator = unidades de Y por 1 unidade de X.

    Para book(base=B, quote=Q):
      B -> Q usa o melhor bid (vendo B, recebo Q)   fator = best_bid.rate
      Q -> B usa o melhor ask (compro B pagando Q)   fator = 1 / best_ask.rate
    """
    edges: dict[str, list[tuple[str, float, tuple[str, str], str]]] = {}
    for (base, quote), book in books.items():
        if book.best_bid and book.best_bid.rate > 0:
            edges.setdefault(base, []).append((quote, book.best_bid.rate, (base, quote), "bid"))
        if book.best_ask and book.best_ask.rate > 0:
            edges.setdefault(quote, []).append((base, 1.0 / book.best_ask.rate, (base, quote), "ask"))
    return edges


def enumerate_cycles(nodes: Sequence[str],
                     edges: dict[str, list[tuple[str, float, tuple[str, str], str]]],
                     max_len: int = 4) -> list[list[tuple[str, float, tuple[str, str], str]]]:
    """Ciclos simples de tamanho >= 3 (par de 2 nós é o caso de spread, tratado à parte)."""
    found: list[list[tuple[str, float, tuple[str, str], str]]] = []
    seen: set[tuple[str, ...]] = set()
    node_set = set(nodes)

    def walk(start: str, current: str, path: list[tuple[str, float, tuple[str, str], str]],
             visited: set[str]) -> None:
        if len(path) >= max_len:
            return
        for (nxt, factor, pair, side) in edges.get(current, []):
            if factor <= 0 or not math.isfinite(factor):
                continue
            if nxt == start:
                if len(path) < 2:
                    continue  # ciclo de 2 nós = spread direto
                # Dedup por ciclo DIRIGIDO: rotações do mesmo sentido são o mesmo ciclo, mas o
                # sentido inverso é outra oportunidade (um sentido dá lucro, o outro prejuízo).
                seq = [start] + [n for (n, _, _, _) in path]
                signature = min(tuple(seq[i:] + seq[:i]) for i in range(len(seq)))
                if signature in seen:
                    continue
                seen.add(signature)
                found.append(path + [(nxt, factor, pair, side)])
                continue
            if nxt in visited or nxt not in node_set:
                continue
            walk(start, nxt, path + [(nxt, factor, pair, side)], visited | {nxt})

    for n in nodes:
        walk(n, n, [], {n})
    return found


def simulate_cycle(cycle: Sequence[tuple[str, float, tuple[str, str], str]],
                   books: dict[tuple[str, str], OrderBook], start_currency: str,
                   start_amount: float, t: TradingConfig) -> Opportunity | None:
    """Executa o ciclo contra o book real (profundidade + unidades inteiras), não contra o best price.

    Contabilidade: `cost` é só o capital em `start_currency` que o ciclo de fato consumiu; sobra
    não usada volta para o caixa e não conta como lucro. Sobra em moeda intermediária fica presa.
    """
    legs: list[Leg] = []
    have_currency = start_currency
    have_amount = float(start_amount)
    residuals: dict[str, float] = {}
    route_names = [start_currency]
    if have_amount <= 0:
        return None

    for (_, _, pair, side) in cycle:
        base, quote = pair
        book = books.get((base, quote))
        if book is None:
            return None
        if side == "bid":
            if have_currency.lower() != base.lower():
                return None
            units = _round_units(min(have_amount, book.bid_depth, t.max_units_per_leg), t)
            if units <= 0:
                return None
            fill = book.fill("bid", units)
            mult = _fee_multiplier(t, "sell")
            legs.append(Leg(action="sell", base=base, quote=quote, rate=fill.vwap, units=fill.filled,
                            gross=fill.cost, net=fill.cost * mult, accounts=fill.accounts_used,
                            levels=fill.levels_used,
                            listing_ids=tuple(x.listing_id for x in fill.quotes)))
            leftover = have_amount - fill.filled
            if leftover > 1e-9:
                residuals[have_currency] = residuals.get(have_currency, 0.0) + leftover
            have_currency, have_amount = quote, fill.cost * mult
        else:
            if have_currency.lower() != quote.lower():
                return None
            mult = _fee_multiplier(t, "buy")
            budget = have_amount / mult if mult > 0 else 0.0
            units = _round_units(min(book.max_affordable(budget, "ask"), book.ask_depth,
                                     t.max_units_per_leg), t)
            if units <= 0:
                return None
            fill = book.fill("ask", units)
            spent = fill.cost * mult
            legs.append(Leg(action="buy", base=base, quote=quote, rate=fill.vwap, units=fill.filled,
                            gross=fill.cost, net=spent, accounts=fill.accounts_used,
                            levels=fill.levels_used,
                            listing_ids=tuple(x.listing_id for x in fill.quotes)))
            leftover = have_amount - spent
            if leftover > 1e-9:
                residuals[have_currency] = residuals.get(have_currency, 0.0) + leftover
            have_currency, have_amount = base, fill.filled
        route_names.append(have_currency)

    if have_currency.lower() != start_currency.lower():
        return None

    back_home = residuals.pop(start_currency, 0.0)
    revenue = have_amount
    cost = start_amount - back_home
    if cost <= 0:
        return None
    net = revenue - cost
    if net <= 0:
        return None
    stranded = {c: v for c, v in residuals.items() if v > 1e-9}
    roi = net / cost * 100
    minutes = t.exec_minutes * max(1, len(legs))
    ideal = math.prod(f for (_, f, _, _) in cycle)
    risks = [f"ganho teórico {100 * (ideal - 1):.2f}% vs realizado {roi:.2f}% "
             f"(profundidade + unidades inteiras)"]
    if len(legs) > 2:
        risks.append(f"{len(legs)} pernas = {len(legs)} janelas de execução para dar errado")
    for cur, amount in sorted(stranded.items()):
        risks.append(f"inventário preso em {cur}: {amount:.2f} (não volta para {start_currency})")
    return Opportunity(
        kind="cycle", route="->".join(route_names), legs=legs, units=revenue,
        cost=cost, revenue=revenue, gross=revenue - cost, fees=0.0, net=net, roi_pct=roi,
        spread_pct=(ideal - 1) * 100, minutes=minutes,
        net_per_hour=(net / minutes * 60) if minutes > 0 else 0.0,
        risks=risks, ticket=_cycle_ticket(route_names, legs, cost, revenue, net, roi),
    )


def _cycle_ticket(route: list[str], legs: Sequence[Leg], cost: float, revenue: float,
                  net: float, roi: float) -> str:
    lines = [f"TICKET CICLO {' -> '.join(r.upper() for r in route)} — "
             f"mobiliza {cost:.2f}, volta {revenue:.2f}, net {net:+.2f} ({roi:.2f}%)"]
    for i, leg in enumerate(legs, 1):
        lines.append(f"  {i}) {leg.action.upper()} {leg.units:.2f} {leg.base} @ {leg.rate:.4f} "
                     f"{leg.quote} -> {leg.gross:.2f} {leg.quote} "
                     f"({leg.accounts} contraparte(s), {leg.levels} nível(is))")
    return "\n".join(lines)


def find_cycles(books: dict[tuple[str, str], OrderBook], t: TradingConfig,
                start_currency: str, start_amount: float | None = None,
                max_len: int = 4, min_net: float = 1.0, limit: int = 10) -> list[Opportunity]:
    nodes = sorted({c for pair in books for c in pair})
    if start_currency not in nodes:
        return []
    edges = build_edges(books)
    amount = start_amount if start_amount is not None else t.capital_quote
    out: list[Opportunity] = []
    for cycle in enumerate_cycles(nodes, edges, max_len=max_len):
        ideal = math.prod(f for (_, f, _, _) in cycle)
        if ideal <= 1.0:
            continue  # sem ganho teórico, não gasta request nem tempo simulando
        # o ciclo pode ter sido descoberto a partir de outro nó: rotaciona para começar em
        # start_currency (a aresta cujo destino é start_currency fecha o ciclo)
        idx = next((i for i, e in enumerate(cycle) if e[0].lower() == start_currency.lower()), None)
        if idx is None:
            continue
        rotated = cycle[idx + 1:] + cycle[:idx + 1]
        opp = simulate_cycle(rotated, books, start_currency, amount, t)
        if opp is None or opp.net < min_net:
            continue
        out.append(opp)
    out.sort(key=lambda o: o.net_per_hour, reverse=True)
    return out[:limit]


# ------------------------------------------------------------- market making
def maker_advice(book: OrderBook, t: TradingConfig) -> MakerAdvice | None:
    """No câmbio do PoE2 a execução é por ordem casada no servidor: o lucro repetível vem de postar
    compra abaixo do melhor ask e venda acima do melhor bid, não de atravessar o spread."""
    if book.best_ask is None or book.best_bid is None:
        return None
    tick = max(t.maker_tick_bps / 10_000.0, 1e-9)
    best_ask, best_bid = book.best_ask.rate, book.best_bid.rate
    mid = (best_ask + best_bid) / 2
    buy_limit = round(best_ask * (1 - tick), 4)
    sell_limit = round(best_bid * (1 + tick), 4)
    if sell_limit <= buy_limit:
        return MakerAdvice(base=book.base, quote=book.quote, best_bid=best_bid, best_ask=best_ask,
                           mid=mid, buy_limit=None, sell_limit=None, edge_per_unit=0.0, edge_pct=0.0,
                           units=0.0, capital_needed=0.0, gross_per_round=0.0, net_per_round=0.0,
                           queue_ahead_buy=0, queue_ahead_sell=0,
                           notes=[f"spread {100 * (best_bid - best_ask) / best_ask:+.3f}% não cobre "
                                  f"2 ticks de {t.maker_tick_bps:.0f}bps — sem edge para formar mercado"])
    edge = sell_limit - buy_limit
    units = _round_units(min(t.capital_quote / buy_limit if buy_limit > 0 else 0.0,
                             t.max_units_per_leg), t)
    gross = edge * units
    mult_buy, mult_sell = _fee_multiplier(t, "buy"), _fee_multiplier(t, "sell")
    net = units * sell_limit * mult_sell - units * buy_limit * mult_buy
    ask_levels = book.ask_levels(limit=t.maker_levels)
    bid_levels = book.bid_levels(limit=t.maker_levels)
    queue_buy = sum(lv.accounts for lv in ask_levels if lv.rate <= buy_limit + 1e-12)
    queue_sell = sum(lv.accounts for lv in bid_levels if lv.rate >= sell_limit - 1e-12)
    notes: list[str] = []
    if book.spread_pct is not None and book.spread_pct > 0:
        notes.append(f"best_bid > best_ask agora (spread {book.spread_pct:+.3f}%): há arbitragem "
                     "direta executável, prefira atravessar o book a formar mercado")
    if queue_buy:
        notes.append(f"{queue_buy} ordem(ns) na sua frente comprando até {buy_limit:.4f}")
    if queue_sell:
        notes.append(f"{queue_sell} ordem(ns) na sua frente vendendo a partir de {sell_limit:.4f}")
    notes.append("edge por unidade não é lucro garantido: depende de as duas pernas preencherem")
    return MakerAdvice(base=book.base, quote=book.quote, best_bid=best_bid, best_ask=best_ask, mid=mid,
                       buy_limit=buy_limit, sell_limit=sell_limit, edge_per_unit=edge,
                       edge_pct=(edge / mid * 100) if mid else 0.0, units=units,
                       capital_needed=units * buy_limit, gross_per_round=gross, net_per_round=net,
                       queue_ahead_buy=queue_buy, queue_ahead_sell=queue_sell, notes=notes)


def rank_opportunities(opps: Iterable[Opportunity], min_net: float = 0.0) -> list[Opportunity]:
    out = [o for o in opps if o.net >= min_net]
    out.sort(key=lambda o: (o.net_per_hour, o.net), reverse=True)
    return out
