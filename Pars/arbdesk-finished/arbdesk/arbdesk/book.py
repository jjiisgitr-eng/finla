# arbdesk/book.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# Book de ofertas construído a partir dos listings. Sem inventar bid/ask: cada lado vem de uma
# consulta /exchange separada (a API só devolve um lado por vez).
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Sequence

from .listings import Quote


@dataclass(frozen=True)
class Level:
    rate: float
    amount: float          # unidades de base agregadas neste preço
    total: float           # quote envolvido
    quotes: int            # nº de listings
    accounts: int          # nº de contas distintas (fila de execução)
    best_age_s: float | None
    worst_age_s: float | None


@dataclass(frozen=True)
class Fill:
    requested: float
    filled: float
    cost: float            # quote gasto (ask) ou quote recebido (bid)
    vwap: float            # rate médio efetivo
    levels_used: int
    accounts_used: int
    unfilled: float
    quotes: tuple[Quote, ...]


class OrderBook:
    """base cotada em quote. asks = eu compro base pagando quote; bids = eu vendo base recebendo quote."""

    def __init__(self, base: str, quote: str, asks: Sequence[Quote] = (), bids: Sequence[Quote] = (),
                 fetched_at: datetime | None = None):
        self.base = base
        self.quote = quote
        self.fetched_at = fetched_at or datetime.now(timezone.utc)
        self.asks: list[Quote] = sorted((q for q in asks if q.side == "ask"), key=lambda q: q.rate)
        self.bids: list[Quote] = sorted((q for q in bids if q.side == "bid"), key=lambda q: -q.rate)

    # ---------------------------------------------------------------- filtros
    def filtered(self, *, require_online: bool = True, max_age_minutes: float | None = None,
                 min_amount: float = 0.0) -> "OrderBook":
        def keep(q: Quote) -> bool:
            if require_online and not q.online:
                return False
            if max_age_minutes is not None and q.age_seconds is not None and q.age_seconds > max_age_minutes * 60:
                return False
            if q.amount < min_amount:
                return False
            return True
        return OrderBook(self.base, self.quote,
                         [q for q in self.asks if keep(q)], [q for q in self.bids if keep(q)],
                         self.fetched_at)

    # ------------------------------------------------------------- propriedades
    @property
    def best_ask(self) -> Quote | None:
        return self.asks[0] if self.asks else None

    @property
    def best_bid(self) -> Quote | None:
        return self.bids[0] if self.bids else None

    @property
    def mid(self) -> float | None:
        if self.best_ask and self.best_bid:
            return (self.best_ask.rate + self.best_bid.rate) / 2
        if self.best_ask:
            return self.best_ask.rate
        if self.best_bid:
            return self.best_bid.rate
        return None

    @property
    def spread_pct(self) -> float | None:
        """Spread de mercado: quanto o melhor comprador paga acima do melhor vendedor (%)."""
        if not self.best_ask or not self.best_bid:
            return None
        return (self.best_bid.rate - self.best_ask.rate) / self.best_ask.rate * 100

    @property
    def spread_abs(self) -> float | None:
        if not self.best_ask or not self.best_bid:
            return None
        return self.best_bid.rate - self.best_ask.rate

    @property
    def ask_depth(self) -> float:
        return sum(q.amount for q in self.asks)

    @property
    def bid_depth(self) -> float:
        return sum(q.amount for q in self.bids)

    @property
    def ask_quote_depth(self) -> float:
        return sum(q.total for q in self.asks)

    @property
    def bid_quote_depth(self) -> float:
        return sum(q.total for q in self.bids)

    def empty(self) -> bool:
        return not self.asks and not self.bids

    # ------------------------------------------------------------------ níveis
    @staticmethod
    def _levels(quotes: Iterable[Quote], eps: float = 1e-9) -> list[Level]:
        out: list[Level] = []
        bucket: list[Quote] = []
        current: float | None = None
        for q in quotes:
            if current is None or abs(q.rate - current) > eps:
                if bucket:
                    out.append(_make_level(bucket))
                bucket, current = [], q.rate
            bucket.append(q)
        if bucket:
            out.append(_make_level(bucket))
        return out

    def ask_levels(self, limit: int | None = None) -> list[Level]:
        lv = self._levels(self.asks)
        return lv[:limit] if limit else lv

    def bid_levels(self, limit: int | None = None) -> list[Level]:
        lv = self._levels(self.bids)
        return lv[:limit] if limit else lv

    # ---------------------------------------------------------------- execução
    def fill(self, side: str, units: float) -> Fill:
        """Caminha o book até `units` de base. side='ask' gasta quote; side='bid' recebe quote."""
        ladder = self.asks if side == "ask" else self.bids
        remaining = float(units)
        cost = 0.0
        used: list[Quote] = []
        accounts: set[str] = set()
        levels: set[float] = set()
        for q in ladder:
            if remaining <= 1e-12:
                break
            take = min(remaining, q.amount)
            cost += take * q.rate
            remaining -= take
            used.append(q)
            accounts.add(q.account)
            levels.add(round(q.rate, 12))
        filled = units - remaining
        vwap = (cost / filled) if filled > 0 else 0.0
        return Fill(requested=units, filled=filled, cost=cost, vwap=vwap,
                    levels_used=len(levels), accounts_used=len(accounts),
                    unfilled=remaining, quotes=tuple(used))

    def max_affordable(self, capital_quote: float, side: str = "ask") -> float:
        """Quantas unidades de base dá para comprar com `capital_quote` (ou vender até esgotar o bid)."""
        if side == "ask":
            units, spent = 0.0, 0.0
            for q in self.asks:
                room = capital_quote - spent
                if room <= 0:
                    break
                take = min(q.amount, room / q.rate)
                units += take
                spent += take * q.rate
            return units
        units = 0.0
        for q in self.bids:
            units += q.amount
        return units

    def depth_at(self, side: str, max_units: float) -> float:
        return sum(min(q.amount, max_units) for q in (self.asks if side == "ask" else self.bids))

    # --------------------------------------------------------------- diagnóstico
    def sanity_warnings(self) -> list[str]:
        warns: list[str] = []
        for q in self.asks + self.bids:
            if not math.isfinite(q.rate) or q.rate <= 0:
                warns.append(f"rate não finito/negativo no listing {q.listing_id}")
            if q.age_seconds is not None and q.age_seconds > 6 * 3600:
                warns.append(f"listing {q.listing_id} com {q.age_seconds / 3600:.1f}h (provável encalhado)")
        if self.best_ask and self.best_bid and self.best_bid.rate < self.best_ask.rate:
            pass  # bid < ask é o normal; bid > ask é oportunidade, não erro
        return warns


def _make_level(bucket: Sequence[Quote]) -> Level:
    rate = bucket[0].rate
    amount = sum(q.amount for q in bucket)
    ages = [q.age_seconds for q in bucket if q.age_seconds is not None]
    return Level(rate=rate, amount=amount, total=rate * amount, quotes=len(bucket),
                 accounts=len({q.account for q in bucket}),
                 best_age_s=min(ages) if ages else None,
                 worst_age_s=max(ages) if ages else None)


def merge_books(books: Sequence[OrderBook]) -> dict[tuple[str, str], OrderBook]:
    out: dict[tuple[str, str], OrderBook] = {}
    for b in books:
        out[(b.base, b.quote)] = b
    return out
