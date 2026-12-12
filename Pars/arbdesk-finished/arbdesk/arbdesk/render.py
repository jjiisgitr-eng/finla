# arbdesk/render.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib (rich opcional)
# Saída em texto alinhado. rich é usado se estiver instalado; senão, tabela ASCII pura.
from __future__ import annotations

import json
import shutil
from typing import Any, Iterable, Sequence

try:  # opcional
    from rich.console import Console
    from rich.table import Table as RichTable
    _RICH = True
except ImportError:  # pragma: no cover
    Console = None      # type: ignore
    RichTable = None    # type: ignore
    _RICH = False

try:
    _WIDTH = max(80, min(shutil.get_terminal_size((120, 30)).columns, 200))
except Exception:  # pragma: no cover
    _WIDTH = 120


def fmt(value: Any, spec: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return format(value, spec or ".4f")
    if isinstance(value, int):
        return format(value, spec or "d")
    return str(value)


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]], formats: Sequence[str] | None = None,
          title: str = "") -> str:
    if _RICH:
        t = RichTable(title=title or None, header_style="bold cyan", box=None, pad_edge=False)
        for h in headers:
            t.add_column(h, overflow="fold")
        for row in rows:
            t.add_row(*[fmt(c, formats[i] if formats and i < len(formats) else "")
                        for i, c in enumerate(row)])
        con = Console(width=_WIDTH, no_color=False)
        with con.capture() as cap:
            con.print(t)
        return cap.get().rstrip()
    # fallback ASCII
    cells = [[fmt(c, formats[i] if formats and i < len(formats) else "") for i, c in enumerate(row)]
             for row in rows]
    widths = [len(h) for h in headers]
    for row in cells:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(cell))
    sep = "  "
    lines = []
    if title:
        lines.append(title)
    lines.append(sep.join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    lines.append(sep.join("-" * w for w in widths))
    for row in cells:
        lines.append(sep.join(row[i].ljust(widths[i]) if i < len(widths) else row[i]
                              for i in range(len(row))))
    return "\n".join(lines)


def ladder_table(book: Any, levels: int = 8) -> str:
    rows = []
    asks = book.ask_levels(limit=levels)
    bids = book.bid_levels(limit=levels)
    for i in range(max(len(asks), len(bids))):
        a = asks[i] if i < len(asks) else None
        b = bids[i] if i < len(bids) else None
        rows.append([
            i + 1,
            a.rate if a else None, a.amount if a else None, a.accounts if a else None,
            b.rate if b else None, b.amount if b else None, b.accounts if b else None,
        ])
    head = (f"BOOK {book.base}/{book.quote} — best ask "
            f"{fmt(book.best_ask.rate if book.best_ask else None)} | best bid "
            f"{fmt(book.best_bid.rate if book.best_bid else None)} | spread "
            f"{fmt(book.spread_pct, '+.3f')}%")
    return table(["#", "ask rate", "ask qty", "ask ord", "bid rate", "bid qty", "bid ord"],
                 rows, formats=["d", ".4f", ".1f", "d", ".4f", ".1f", "d"], title=head)


def opportunity_table(opps: Iterable[Any], quote: str = "") -> str:
    rows = []
    for o in opps:
        rows.append([o.kind, o.route, fmt(o.spread_pct, "+.3f") + "%", fmt(o.units, ".2f"),
                     fmt(o.cost, ".2f"), fmt(o.revenue, ".2f"), fmt(o.net, "+.2f"),
                     fmt(o.roi_pct, ".2f") + "%", fmt(o.net_per_hour, ".0f"),
                     (o.risks[0] if o.risks else "")])
    if not rows:
        return "nenhuma oportunidade acima dos limites do config nesta passada"
    return table(["tipo", "rota", "spread", "unidades", "custo", "receita", "net", "roi", "net/h", "risco"],
                 rows, title=f"OPORTUNIDADES ({quote})" if quote else "OPORTUNIDADES")


def maker_table(advices: Iterable[Any]) -> str:
    rows = []
    for a in advices:
        rows.append([f"{a.base}/{a.quote}", fmt(a.best_bid, ".4f"), fmt(a.best_ask, ".4f"),
                     fmt(a.buy_limit, ".4f"), fmt(a.sell_limit, ".4f"), fmt(a.edge_per_unit, ".4f"),
                     fmt(a.edge_pct, ".3f") + "%", fmt(a.units, ".0f"), fmt(a.net_per_round, "+.2f"),
                     f"{a.queue_ahead_buy}/{a.queue_ahead_sell}"])
    if not rows:
        return "sem par com dois lados para aconselhar market making"
    return table(["par", "bid", "ask", "comprar em", "vender em", "edge/un", "edge%", "unidades",
                  "net/round", "fila c/v"], rows, title="MARKET MAKING (ordens no câmbio do jogo)")


def matrix_table(rows: Sequence[Sequence[Any]], currencies: Sequence[str]) -> str:
    return table(["de \\ para"] + list(currencies), rows, title="MATRIZ DE CÂMBIO (unidades da coluna por 1 da linha)")


def stats_table(stats: Iterable[Any]) -> str:
    rows = []
    for s in stats:
        rows.append([f"{s.base}/{s.quote}", s.samples, fmt(s.spread_min, "+.3f"),
                     fmt(s.spread_median, "+.3f"), fmt(s.spread_p90, "+.3f"), fmt(s.spread_max, "+.3f"),
                     s.opportunities, fmt(s.net_max, "+.2f"), fmt(s.hit_rate_pct, ".1f"),
                     s.last_seen or "—"])
    if not rows:
        return "histórico vazio — rode `arbdesk watch` para acumular snapshots"
    return table(["par", "amostras", "spread min", "mediana", "p90", "máx", "oportunidades",
                  "net máx", "hit%", "último"], rows, title="DRIFT DE MERCADO (histórico local)")


def json_out(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
