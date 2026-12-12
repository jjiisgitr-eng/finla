# arbdesk/listings.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# Normalização de listings do endpoint /exchange. O shape do JSON já variou entre builds do site
# (price.amount/price.currency + stack.amount, e price.exchange.amount/price.item.amount), então
# cada caminho é declarado e detectado em runtime. Shape não reconhecido = erro com dump, nunca chute.
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("arbdesk.listings")

UNKNOWN_SHAPE_HINT = (
    "shape de listing não reconhecido. Rode `arbdesk doctor --dump-raw out/raw` e me mande o JSON: "
    "o parser precisa de um caminho novo em PAY_PATHS/GET_PATHS."
)


class UnknownListingShape(RuntimeError):
    def __init__(self, raw: Any, reason: str):
        self.raw = raw
        self.reason = reason
        super().__init__(f"{reason} | {UNKNOWN_SHAPE_HINT}")


# Caminhos candidatos, em ordem de preferência. (rótulo, função extratora)
PAY_PATHS: list[tuple[str, Any]] = [
    ("price.exchange", lambda p: (p.get("exchange") or {}).get("amount"),
     lambda p: (p.get("exchange") or {}).get("currency")),
    ("price", lambda p: p.get("amount"), lambda p: p.get("currency")),
]

GET_PATHS: list[tuple[str, Any]] = [
    ("price.item.amount", lambda listing, item: ((listing.get("price") or {}).get("item") or {}).get("amount")),
    ("listing.stack.amount", lambda listing, item: (listing.get("stack") or {}).get("amount")),
    ("item.stack.amount", lambda listing, item: (item.get("stack") or {}).get("amount")),
    ("item.amount", lambda listing, item: item.get("amount")),
    ("item.stackSize", lambda listing, item: item.get("stackSize")),
]

# shape detectado mais recentemente, para o doctor relatar
last_shapes: dict[str, int] = {}


@dataclass(frozen=True)
class NormalizedListing:
    """Um anúncio do câmbio, independente do shape do JSON."""
    listing_id: str
    pay_id: str          # moeda entregue por quem executa a ordem (searcher)
    pay_amount: float    # quanto paga
    get_id: str          # moeda recebida por quem executa a ordem
    get_amount: float    # quanto recebe
    account: str
    online: bool
    indexed: datetime | None
    whisper: str | None
    shape: str
    orientation: str     # "as_requested" | "inverted"
    raw_keys: str = ""


@dataclass(frozen=True)
class Quote:
    """Nível de book normalizado: rate sempre em `quote` por 1 unidade de `base`."""
    side: str            # "ask" (compro base pagando quote) | "bid" (vendo base recebendo quote)
    base: str
    quote: str
    rate: float          # quote por base
    amount: float        # unidades de base disponíveis neste nível
    total: float         # rate * amount
    account: str
    online: bool
    age_seconds: float | None
    listing_id: str
    whisper: str | None
    shape: str


@dataclass
class ShapeReport:
    shapes: dict[str, int] = field(default_factory=dict)
    orientations: dict[str, int] = field(default_factory=dict)
    rejected: int = 0
    reasons: dict[str, int] = field(default_factory=dict)

    def note(self, shape: str, orientation: str) -> None:
        self.shapes[shape] = self.shapes.get(shape, 0) + 1
        self.orientations[orientation] = self.orientations.get(orientation, 0) + 1
        last_shapes[shape] = last_shapes.get(shape, 0) + 1

    def reject(self, reason: str) -> None:
        self.rejected += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def summary(self) -> str:
        parts = [f"shapes={self.shapes or '{}'}", f"orientações={self.orientations or '{}'}"]
        if self.rejected:
            parts.append(f"rejeitados={self.rejected} motivos={self.reasons}")
        return " ".join(parts)


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f <= 0:
        return None
    return f


def _parse_indexed(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    txt = value.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})", value)
        if not m:
            return None
        try:
            dt = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _account_info(listing: dict[str, Any]) -> tuple[str, bool]:
    account = listing.get("account")
    name = "?"
    online = False
    if isinstance(account, dict):
        name = str(account.get("name") or account.get("accountName") or "?")
        on = account.get("online")
        if isinstance(on, dict):
            online = str(on.get("status", "")).lower() in ("online", "afk", "true")
        elif isinstance(on, bool):
            online = on
        elif on is None:
            online = bool(account.get("lastCharacterName"))
    elif isinstance(account, str):
        name = account
    return name, online


def parse_listing(raw: dict[str, Any], expected_pay: str, expected_get: str,
                  report: ShapeReport | None = None) -> NormalizedListing | None:
    """Normaliza um elemento de `/fetch`. Retorna None se o listing for inutilizável."""
    if not isinstance(raw, dict):
        if report:
            report.reject("entrada não é dict")
        return None
    listing = raw.get("listing") if isinstance(raw.get("listing"), dict) else {}
    item = raw.get("item") if isinstance(raw.get("item"), dict) else {}
    price = listing.get("price") if isinstance(listing.get("price"), dict) else {}

    pay_amount: float | None = None
    pay_currency: str | None = None
    pay_shape = ""
    for label, get_amount_fn, get_currency_fn in PAY_PATHS:
        candidate = _to_float(get_amount_fn(price))
        if candidate is None:
            continue
        cur = get_currency_fn(price)
        pay_amount, pay_currency, pay_shape = candidate, (str(cur) if cur else None), label
        break

    get_amount: float | None = None
    get_shape = ""
    for label, fn in GET_PATHS:
        candidate = _to_float(fn(listing, item))
        if candidate is None:
            continue
        get_amount, get_shape = candidate, label
        break

    if pay_amount is None or get_amount is None:
        reason = ("price.amount ausente" if pay_amount is None else "") + \
                 (" / " if pay_amount is None and get_amount is None else "") + \
                 ("quantidade do item ausente" if get_amount is None else "")
        if report:
            report.reject(reason or "campos ausentes")
        dump_unknown(raw, reason)
        return None

    # Orientação: o id da moeda de pagamento deve ser o `have` que pedimos. Se vier o outro id,
    # a API está reportando do ponto de vista do anunciante — invertemos em vez de assumir.
    pay_id, get_id, orientation = expected_pay, expected_get, "as_requested"
    if pay_currency:
        pc = pay_currency.lower()
        if pc == expected_pay.lower():
            pass
        elif pc == expected_get.lower():
            pay_id, get_id, orientation = expected_get, expected_pay, "inverted"
        else:
            # moeda de preço é uma terceira (ex.: listing em exalted numa busca chaos) — descartável
            if report:
                report.reject(f"moeda de preço inesperada '{pay_currency}'")
            return None

    account, online = _account_info(listing)
    indexed = _parse_indexed(listing.get("indexed"))
    shape = f"{pay_shape}+{get_shape}"
    norm = NormalizedListing(
        listing_id=str(raw.get("id") or listing.get("id") or ""),
        pay_id=pay_id, pay_amount=pay_amount, get_id=get_id, get_amount=get_amount,
        account=account, online=online, indexed=indexed,
        whisper=listing.get("whisper") if isinstance(listing.get("whisper"), str) else None,
        shape=shape, orientation=orientation,
        raw_keys=",".join(sorted(listing.keys())[:8]),
    )
    if report:
        report.note(shape, orientation)
    return norm


def dump_unknown(raw: Any, reason: str) -> None:
    """Grava o listing não reconhecido para inspeção — nunca silencioso."""
    d = Path("out") / "unknown_shapes"
    try:
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"unknown_{abs(hash(reason)) % 10_000_000}_{int(datetime.now().timestamp())}.json"
        p.write_text(json.dumps({"reason": reason, "raw": raw}, indent=2, ensure_ascii=False), encoding="utf-8")
        log.warning("listing não reconhecido (%s) gravado em %s", reason, p)
    except OSError as exc:
        log.warning("listing não reconhecido (%s); falha ao gravar dump: %s", reason, exc)


def to_quote(norm: NormalizedListing, base: str, quote: str, now: datetime | None = None) -> Quote | None:
    """Converte para rate em `quote` por 1 `base`. side=ask quando pagamos quote para receber base."""
    now = now or datetime.now(timezone.utc)
    if norm.get_id.lower() == base.lower() and norm.pay_id.lower() == quote.lower():
        side = "ask"
        rate = norm.pay_amount / norm.get_amount
        amount = norm.get_amount
    elif norm.pay_id.lower() == base.lower() and norm.get_id.lower() == quote.lower():
        side = "bid"
        rate = norm.get_amount / norm.pay_amount
        amount = norm.pay_amount
    else:
        return None
    if not math.isfinite(rate) or rate <= 0:
        return None
    age = (now - norm.indexed).total_seconds() if norm.indexed else None
    if age is not None and age < 0:
        age = 0.0
    return Quote(side=side, base=base, quote=quote, rate=rate, amount=amount, total=rate * amount,
                 account=norm.account, online=norm.online, age_seconds=age,
                 listing_id=norm.listing_id, whisper=norm.whisper, shape=norm.shape)


def parse_fetch_payload(payload: Any, expected_pay: str, expected_get: str, base: str, quote: str,
                        report: ShapeReport | None = None,
                        now: datetime | None = None) -> list[Quote]:
    """Payload de /fetch -> Quotes prontos para o book."""
    result = payload.get("result") if isinstance(payload, dict) else payload
    if not isinstance(result, list):
        raise UnknownListingShape(payload, "payload de /fetch sem 'result' em lista")
    quotes: list[Quote] = []
    for raw in result:
        norm = parse_listing(raw, expected_pay, expected_get, report)
        if norm is None:
            continue
        q = to_quote(norm, base, quote, now)
        if q is None:
            if report:
                report.reject("par base/quote não bate com o listing")
            continue
        quotes.append(q)
    return quotes
