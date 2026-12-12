# arbdesk/cli.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# CLI: subcomandos com defaults que tornam `arbdesk --help` suficiente para rodar.
# Exit codes: 0 ok | 2 parcial | 3 config inválida | 4 rede/API | 5 selftest falhou
from __future__ import annotations

import argparse
import csv
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .book import OrderBook
from .catalog import (currency_groups, filter_currencies, list_currencies, list_leagues, make_cache,
                      resolve_universe)
from .config import Config, ConfigError, PairConfig, load_config
from .execute import build_ticket, copy_to_clipboard, manual_send
from .history import History
from .http import ApiError, TradeClient
from .profit import Opportunity, evaluate_spread, maker_advice
from .render import (fmt, json_out, ladder_table, maker_table, matrix_table, opportunity_table,
                     stats_table, table)
from .scan import (MarketSnapshot, build_snapshot, cycles_from_snapshot, pair_matrix, plan_requests,
                   scan_matrix)

EXIT_OK, EXIT_PARTIAL, EXIT_CONFIG, EXIT_NETWORK, EXIT_SELFTEST = 0, 2, 3, 4, 5


# ------------------------------------------------------------------ utilidades
def setup_logging(verbose: bool, debug: bool) -> None:
    level = logging.DEBUG if debug else (logging.INFO if verbose else logging.WARNING)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stderr)
    logging.getLogger("arbdesk").setLevel(level)


def parse_pairs(text: str | None) -> list[PairConfig]:
    if not text:
        return []
    out: list[PairConfig] = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "/" not in chunk:
            raise ConfigError(f"par '{chunk}' inválido — use base/quote (ex.: divine/chaos)")
        base, quote = (p.strip() for p in chunk.split("/", 1))
        if not base or not quote:
            raise ConfigError(f"par '{chunk}' inválido — base e quote vazios")
        if base.lower() == quote.lower():
            raise ConfigError(f"par '{chunk}' inválido — base == quote")
        out.append(PairConfig(base=base, quote=quote))
    return out


def build_client(cfg: Config, replay: str | None = None) -> TradeClient:
    return TradeClient(cfg.api, replay_path=replay)


def snapshot_or_die(client: TradeClient, cfg: Config, pairs: Sequence[PairConfig],
                    progress) -> MarketSnapshot:
    return build_snapshot(client, cfg, list(pairs), progress=progress)


def progress_printer(enabled: bool):
    def emit(msg: str) -> None:
        if enabled:
            print(msg, file=sys.stderr, flush=True)
    return emit


def write_csv(path: Path, headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)
    return path


def opp_to_dict(o: Opportunity) -> dict[str, Any]:
    return {
        "kind": o.kind, "route": o.route, "units": o.units, "cost": o.cost, "revenue": o.revenue,
        "net": o.net, "roi_pct": o.roi_pct, "spread_pct": o.spread_pct, "minutes": o.minutes,
        "net_per_hour": o.net_per_hour, "risks": o.risks,
        "legs": [{"action": l.action, "base": l.base, "quote": l.quote, "rate": l.rate,
                  "units": l.units, "gross": l.gross, "net": l.net, "accounts": l.accounts,
                  "levels": l.levels, "listing_ids": list(l.listing_ids)} for l in o.legs],
        "ticket": o.ticket, "ts": o.ts.isoformat(timespec="seconds"),
    }


def report_status(snap: MarketSnapshot, cfg: Config, extra: dict[str, Any] | None = None) -> None:
    print("\n--- status ---", file=sys.stderr)
    print(f"liga: {snap.league} | pares: {len(snap.books)} | requests: {snap.calls} | "
          f"erros: {snap.errors} | {snap.duration_ms:.0f} ms", file=sys.stderr)
    print(f"parser: {snap.report.summary()}", file=sys.stderr)
    if snap.universe:
        print(f"universo validado: {', '.join(snap.universe)}", file=sys.stderr)
    for w in snap.warnings[:8]:
        print(f"aviso: {w}", file=sys.stderr)
    if extra:
        for k, v in extra.items():
            print(f"{k}: {v}", file=sys.stderr)


def exit_code_for(snap: MarketSnapshot, opps: Sequence[Opportunity] | None = None) -> int:
    if not snap.books:
        return EXIT_NETWORK if snap.errors else EXIT_PARTIAL
    if snap.warnings:
        return EXIT_PARTIAL
    return EXIT_OK


# ------------------------------------------------------------------ subcomandos
def cmd_leagues(args: argparse.Namespace, cfg: Config) -> int:
    client = build_client(cfg, args.replay)
    cache = make_cache(cfg.api)
    leagues = list_leagues(client, cache)
    rows = [[l.id, l.realm, l.text] for l in leagues]
    print(table(["id", "realm", "texto"], rows, title="LIGAS DISPONÍVEIS NA API"))
    return EXIT_OK if leagues else EXIT_NETWORK


def cmd_currencies(args: argparse.Namespace, cfg: Config) -> int:
    client = build_client(cfg, args.replay)
    cache = make_cache(cfg.api)
    catalog = list_currencies(client, cache)
    if args.group:
        groups = currency_groups(catalog)
        for name, items in sorted(groups.items()):
            print(f"{name}: {', '.join(i.id for i in items)}")
        return EXIT_OK
    wanted = args.universe.split(",") if args.universe else list(cfg.universe.currencies)
    ok, missing = resolve_universe(wanted, catalog)
    rows = []
    for c in filter_currencies(catalog, args.filter, only_currency_groups=not args.all):
        rows.append([c.id, c.name, c.group, "sim" if c.id in ok else ""])
    print(table(["id", "nome", "grupo", "no universo"], rows, title="CATÁLOGO DE MOEDAS (/data/static)"))
    if missing:
        print(f"\nids do config que NÃO existem no catálogo: {', '.join(missing)}", file=sys.stderr)
    return EXIT_OK if rows else EXIT_PARTIAL


def cmd_doctor(args: argparse.Namespace, cfg: Config) -> int:
    """Diagnóstico real: liga, catálogo, um par completo, shape detectado, rate limit aprendido."""
    if args.dump_raw:
        cfg.api.raw_dump_dir = args.dump_raw
        Path(args.dump_raw).mkdir(parents=True, exist_ok=True)
    client = build_client(cfg, args.replay)
    cache = make_cache(cfg.api)
    findings: list[str] = []
    try:
        leagues = list_leagues(client, cache)
        findings.append(f"ligas: {', '.join(l.id for l in leagues)}")
    except ApiError as exc:
        print(f"FALHA em /data/leagues: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    try:
        catalog = list_currencies(client, cache)
        findings.append(f"catálogo: {len(catalog)} itens estáticos, "
                        f"{len(filter_currencies(catalog))} em grupos de moeda")
    except ApiError as exc:
        findings.append(f"catálogo indisponível: {exc}")
    pairs = parse_pairs(args.pair) if args.pair else cfg.pairs_or_universe()[:1]
    if not pairs:
        findings.append("nenhum par para testar (defina pairs no config ou --pair divine/chaos)")
    try:
        snap = build_snapshot(client, cfg, pairs, progress=progress_printer(True), with_universe=False)
        for pair in pairs:
            book = snap.books.get((pair.base, pair.quote))
            if book is None:
                findings.append(f"{pair.base}/{pair.quote}: sem book (nenhum listing parseado)")
                continue
            findings.append(f"{pair.base}/{pair.quote}: asks={len(book.asks)} bids={len(book.bids)} "
                            f"best_ask={fmt(book.best_ask.rate if book.best_ask else None)} "
                            f"best_bid={fmt(book.best_bid.rate if book.best_bid else None)} "
                            f"spread={fmt(book.spread_pct, '+.3f')}%")
            findings.append(f"  shapes vistos: {snap.report.summary()}")
            if book.asks:
                findings.append(f"  amostra ask: account={book.asks[0].account} online={book.asks[0].online} "
                                f"age={fmt((book.asks[0].age_seconds or 0) / 60, '.1f')}min "
                                f"id={book.asks[0].listing_id}")
        for w in snap.warnings:
            findings.append(f"aviso: {w}")
    except ApiError as exc:
        print(f"FALHA na consulta de mercado: {exc}", file=sys.stderr)
        print("\n".join(findings))
        return EXIT_NETWORK
    print("DIAGNÓSTICO")
    for f in findings:
        print(f"  {f}")
    if args.dump_raw:
        print(f"  respostas cruas gravadas em {args.dump_raw}")
    return EXIT_OK


def cmd_scan(args: argparse.Namespace, cfg: Config) -> int:
    pairs = parse_pairs(args.pairs) or cfg.pairs_or_universe()
    if args.max_pairs:
        pairs = pairs[: args.max_pairs]
    if not pairs:
        print("nenhum par definido: use --pairs divine/chaos ou configure universe.currencies",
              file=sys.stderr)
        return EXIT_CONFIG
    plan = plan_requests(pairs, True, cfg.api.max_listings_per_side, cfg.api.max_ids_per_fetch)
    if args.plan:
        print(json_out({"plan": plan, "pairs": [f"{p.base}/{p.quote}" for p in pairs],
                        "estimativa_segundos": plan["total"] / max(cfg.api.requests_per_second, 0.01)}))
        return EXIT_OK
    client = build_client(cfg, args.replay)
    progress = progress_printer(args.progress or cfg.verbose)
    try:
        snap = build_snapshot(client, cfg, pairs, progress=progress)
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    opps = snap.opportunities(pairs, cfg.trading)
    history = None if args.no_history else History(cfg.storage.db_path)
    if history:
        history.record(snap.league, list(snap.books.values()), opps, snap.calls, snap.errors,
                       snap.duration_ms, snap.report.summary())
    if args.json:
        print(json_out({"league": snap.league, "ts": snap.ts.isoformat(timespec="seconds"),
                        "warnings": snap.warnings, "opportunities": [opp_to_dict(o) for o in opps],
                        "books": {f"{b}/{q}": _book_summary(book)
                                  for (b, q), book in snap.books.items()}}))
    elif args.csv_out:
        p = write_csv(Path(args.csv_out),
                      ["kind", "route", "spread_pct", "units", "cost", "revenue", "net", "roi_pct",
                       "net_per_hour", "risks"],
                      [[o.kind, o.route, o.spread_pct, o.units, o.cost, o.revenue, o.net, o.roi_pct,
                        o.net_per_hour, "; ".join(o.risks)] for o in opps])
        print(f"csv gravado em {p}")
    else:
        print(opportunity_table(opps, quote=snap.league))
        if args.ladder:
            for pair in pairs:
                book = snap.books.get((pair.base, pair.quote))
                if book and not book.empty():
                    print()
                    print(ladder_table(book, levels=args.ladder))
        if args.tickets and opps:
            print()
            for o in opps[: args.tickets]:
                print(o.ticket)
                print()
    _maybe_alert(cfg, opps, history, dry=args.no_alert)
    report_status(snap, cfg, {"oportunidades": len(opps)})
    return exit_code_for(snap, opps)


def _book_summary(book: OrderBook) -> dict[str, Any]:
    return {
        "best_ask": book.best_ask.rate if book.best_ask else None,
        "best_bid": book.best_bid.rate if book.best_bid else None,
        "mid": book.mid, "spread_pct": book.spread_pct,
        "ask_depth": book.ask_depth, "bid_depth": book.bid_depth,
        "ask_levels": [[lv.rate, lv.amount, lv.accounts] for lv in book.ask_levels(5)],
        "bid_levels": [[lv.rate, lv.amount, lv.accounts] for lv in book.bid_levels(5)],
        "asks": len(book.asks), "bids": len(book.bids),
    }


def _maybe_alert(cfg: Config, opps: Sequence[Opportunity], history: History | None, dry: bool) -> None:
    if dry or not opps:
        return
    from .alerts import make_alerter
    alerter = make_alerter(cfg.alerts, history)
    for o in opps[:5]:
        res = alerter.fire(o)
        if res.channels:
            print(f"alerta enviado ({', '.join(res.channels)}) para {res.route}", file=sys.stderr)


def cmd_watch(args: argparse.Namespace, cfg: Config) -> int:
    pairs = parse_pairs(args.pairs) or cfg.pairs_or_universe()
    if not pairs:
        print("nenhum par definido", file=sys.stderr)
        return EXIT_CONFIG
    interval = max(5.0, args.interval)
    client = build_client(cfg, args.replay)
    history = None if args.no_history else History(cfg.storage.db_path)
    cycles_run = 0
    print(f"watch: {len(pairs)} pares, intervalo {interval:.0f}s, Ctrl+C para parar "
          f"(máx. {args.rounds} rodadas)" if args.rounds else
          f"watch: {len(pairs)} pares, intervalo {interval:.0f}s, Ctrl+C para parar", file=sys.stderr)
    try:
        while True:
            cycles_run += 1
            started = time.monotonic()
            calls_before = client.calls
            try:
                snap = build_snapshot(client, cfg, pairs, progress=progress_printer(args.progress))
            except ApiError as exc:
                print(f"rodada {cycles_run}: FALHA {exc}", file=sys.stderr)
                time.sleep(interval)
                continue
            opps = snap.opportunities(pairs, cfg.trading)
            if history:
                history.record(snap.league, list(snap.books.values()), opps, snap.calls, snap.errors,
                               snap.duration_ms, snap.report.summary())
            stamp = datetime.now().strftime("%H:%M:%S")
            print(f"\n=== {stamp} | liga {snap.league} | rodada {cycles_run} | "
                  f"{snap.calls - calls_before} requests | {snap.duration_ms / 1000:.1f}s ===")
            print(opportunity_table(opps, quote=snap.league))
            if args.verbose_opps and opps:
                for o in opps[: args.verbose_opps]:
                    print()
                    print(o.ticket)
            _maybe_alert(cfg, opps, history, dry=args.no_alert)
            for w in snap.warnings[:4]:
                print(f"aviso: {w}", file=sys.stderr)
            if history and cycles_run % 20 == 0:
                history.prune(cfg.storage.keep_days)
            if args.rounds and cycles_run >= args.rounds:
                break
            elapsed = time.monotonic() - started
            time.sleep(max(0.5, interval - elapsed))
    except KeyboardInterrupt:
        print("\nwatch interrompido pelo operador", file=sys.stderr)
    return EXIT_OK


def cmd_matrix(args: argparse.Namespace, cfg: Config) -> int:
    currencies = args.currencies.split(",") if args.currencies else list(cfg.universe.currencies)
    currencies = [c.strip() for c in currencies if c.strip()]
    pairs = pair_matrix(currencies)
    if len(pairs) > args.max_pairs:
        print(f"cortando de {len(pairs)} para {args.max_pairs} pares (use --max-pairs para mudar)",
              file=sys.stderr)
        pairs = pairs[: args.max_pairs]
    plan = plan_requests(pairs, True, cfg.api.max_listings_per_side, cfg.api.max_ids_per_fetch)
    print(f"matriz: {len(currencies)} moedas -> {len(pairs)} pares -> {plan['total']} requests "
          f"(~{plan['total'] / max(cfg.api.requests_per_second, 0.01):.0f}s no limite atual)",
          file=sys.stderr)
    client = build_client(cfg, args.replay)
    try:
        snap = scan_matrix(client, cfg, currencies,
                           progress=progress_printer(args.progress), pairs=pairs)
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    rows = []
    for a in currencies:
        row: list[Any] = [a]
        for b in currencies:
            if a == b:
                row.append(1.0)
                continue
            # célula = quantas unidades de b compram 1 de a (unidades da coluna por 1 da linha)
            direct = snap.books.get((a, b))
            if direct and direct.mid:
                row.append(direct.mid)
                continue
            inverse = snap.books.get((b, a))
            row.append((1.0 / inverse.mid) if inverse and inverse.mid else None)
        rows.append(row)
    print(matrix_table(rows, currencies))
    report_status(snap, cfg)
    return exit_code_for(snap)


def cmd_cycles(args: argparse.Namespace, cfg: Config) -> int:
    currencies = args.currencies.split(",") if args.currencies else list(cfg.universe.currencies)
    currencies = [c.strip() for c in currencies if c.strip()]
    if args.start not in currencies:
        currencies.append(args.start)
    pairs = pair_matrix(currencies)
    if len(pairs) > args.max_pairs:
        print(f"cortando de {len(pairs)} para {args.max_pairs} pares (use --max-pairs para mudar)",
              file=sys.stderr)
        pairs = pairs[: args.max_pairs]
    plan = plan_requests(pairs, True, cfg.api.max_listings_per_side, cfg.api.max_ids_per_fetch)
    print(f"ciclos: {len(currencies)} moedas -> {len(pairs)} pares -> {plan['total']} requests",
          file=sys.stderr)
    client = build_client(cfg, args.replay)
    try:
        snap = scan_matrix(client, cfg, currencies,
                           progress=progress_printer(args.progress), pairs=pairs)
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    opps = cycles_from_snapshot(snap, cfg, args.start, max_len=args.max_len, limit=args.limit)
    if args.json:
        print(json_out([opp_to_dict(o) for o in opps]))
    else:
        print(opportunity_table(opps, quote=f"ciclos a partir de {args.start}"))
        if args.tickets:
            for o in opps[: args.tickets]:
                print()
                print(o.ticket)
    report_status(snap, cfg, {"ciclos lucrativos": len(opps)})
    return exit_code_for(snap, opps)


def cmd_maker(args: argparse.Namespace, cfg: Config) -> int:
    pairs = parse_pairs(args.pairs) or cfg.pairs_or_universe()
    client = build_client(cfg, args.replay)
    try:
        snap = build_snapshot(client, cfg, pairs, progress=progress_printer(args.progress))
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    advices = [a for a in (maker_advice(b, cfg.trading) for b in snap.books.values()) if a]
    advices.sort(key=lambda a: a.net_per_round, reverse=True)
    print(maker_table(advices[: args.limit]))
    if args.notes:
        for a in advices[: args.limit]:
            print(f"\n{a.base}/{a.quote}:")
            for n in a.notes:
                print(f"  - {n}")
    report_status(snap, cfg)
    return exit_code_for(snap)


def cmd_book(args: argparse.Namespace, cfg: Config) -> int:
    pair = parse_pairs(args.pair)
    if not pair:
        print("--pair base/quote é obrigatório", file=sys.stderr)
        return EXIT_CONFIG
    client = build_client(cfg, args.replay)
    try:
        snap = build_snapshot(client, cfg, pair, progress=progress_printer(args.progress),
                              with_universe=False)
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    book = snap.books.get((pair[0].base, pair[0].quote))
    if book is None:
        print("sem book para esse par", file=sys.stderr)
        return EXIT_PARTIAL
    print(ladder_table(book, levels=args.levels))
    opp = evaluate_spread(book, pair[0], cfg.trading)
    if opp:
        print()
        print(opp.ticket)
    adv = maker_advice(book, cfg.trading)
    if adv:
        print()
        print(maker_table([adv]))
        for n in adv.notes:
            print(f"  - {n}")
    report_status(snap, cfg)
    return exit_code_for(snap)


def cmd_history(args: argparse.Namespace, cfg: Config) -> int:
    history = History(cfg.storage.db_path)
    if args.export:
        paths = history.export_csv(args.export_dir or cfg.storage.csv_dir, hours=args.hours)
        for p in paths:
            print(f"exportado: {p}")
        if not paths:
            print("nada para exportar no período")
    if args.decay:
        rows = [[r, n, s, fmt(p, ".1f") + "%"] for r, n, s, p in history.decay_report(args.hours)]
        print(table(["rota", "aparições", "sobreviveu à próxima", "taxa"], rows,
                    title=f"PERSISTÊNCIA DE OPORTUNIDADE (últimas {args.hours:.0f}h)"))
        print()
    print(stats_table(history.stats(args.hours)))
    print(f"\nruns gravados: {history.run_count()} | db: {cfg.storage.db_path}", file=sys.stderr)
    return EXIT_OK


def cmd_execute(args: argparse.Namespace, cfg: Config) -> int:
    pairs = parse_pairs(args.pair)
    if not pairs:
        print("--pair base/quote é obrigatório", file=sys.stderr)
        return EXIT_CONFIG
    client = build_client(cfg, args.replay)
    try:
        snap = build_snapshot(client, cfg, pairs, progress=progress_printer(args.progress),
                              with_universe=False)
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    book = snap.books.get((pairs[0].base, pairs[0].quote))
    if book is None:
        print("sem book para esse par", file=sys.stderr)
        return EXIT_PARTIAL
    opp = evaluate_spread(book, pairs[0], cfg.trading)
    if opp is None:
        adv = maker_advice(book, cfg.trading)
        print("nenhuma oportunidade de spread executável agora.")
        if adv and adv.buy_limit:
            print(f"alternativa: postar compra {adv.buy_limit:.4f} e venda {adv.sell_limit:.4f} "
                  f"em {adv.base}/{adv.quote} (edge {adv.edge_pct:.3f}%)")
        return EXIT_PARTIAL
    ticket = build_ticket(opp)
    print(ticket.text)
    if args.clipboard:
        payload = ticket.whispers[0] if ticket.whispers else ticket.text
        used = copy_to_clipboard(payload)
        print(f"\nclipboard: {'copiado via ' + used if used else 'indisponível nesta plataforma'}",
              file=sys.stderr)
    if args.type:
        message = ticket.whispers[0] if ticket.whispers else ""
        if not message:
            print("sem whisper retornado pela API para digitar; no câmbio do PoE2 a execução é por "
                  "ordem dentro do jogo, não por whisper", file=sys.stderr)
        else:
            print(manual_send(message, countdown_s=args.countdown, send_enter=not args.no_enter))
    return EXIT_OK


def cmd_selftest(args: argparse.Namespace, cfg: Config) -> int:
    from .selftest import run_selftest
    ok, failures, count = run_selftest(verbose=args.verbose)
    print(f"selftest: {count - len(failures)}/{count} verificações passaram")
    for f in failures:
        print(f"  FALHOU: {f}")
    return EXIT_OK if ok else EXIT_SELFTEST


def cmd_replay(args: argparse.Namespace, cfg: Config) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"arquivo de replay não existe: {path}", file=sys.stderr)
        return EXIT_CONFIG
    cfg.api.offline_replay = str(path)
    return cmd_scan(args, cfg)


# ------------------------------------------------------------------- argparse
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="arbdesk",
        description="Analisador de mercado do câmbio de moedas (Path of Exile 2, Trade API oficial): "
                    "spread, ciclos multi-perna, market making e histórico de drift.",
        epilog="Ex.: arbdesk scan --pairs divine/chaos,exalted/chaos --ladder 5 --tickets 2")
    p.add_argument("--version", action="version", version=f"arbdesk {__version__}")
    p.add_argument("--config", help="arquivo TOML de configuração (default: arbdesk.toml)")
    p.add_argument("--league", help="liga (default: descobre a liga ativa pela API)")
    p.add_argument("--base-url", help="base do Trade API (PoE2: https://www.pathofexile.com/api/trade2)")
    p.add_argument("--capital", type=float, help="caixa em moeda quote para dimensionar as pernas")
    p.add_argument("--min-spread", type=float, help="spread mínimo %% para considerar oportunidade")
    p.add_argument("--min-net", type=float, help="lucro líquido mínimo em quote")
    p.add_argument("--user-agent", help="User-Agent identificável, exigido pela GGG")
    p.add_argument("--rps", type=float, help="requests/segundo no endpoint de busca")
    p.add_argument("--db", help="caminho do SQLite de histórico")
    p.add_argument("--replay", help="fixture JSON para rodar offline")
    p.add_argument("--verbose", "-v", action="store_true", help="logs INFO")
    p.add_argument("--debug", action="store_true", help="logs DEBUG")

    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("leagues", help="lista as ligas que a API conhece")

    _add_replay_flag(sp)
    sp.set_defaults(func=cmd_leagues)

    sp = sub.add_parser("currencies", help="lista ids de moeda do catálogo oficial")
    sp.add_argument("--filter", default="", help="filtra por substring em id/nome")
    sp.add_argument("--universe", help="lista separada por vírgula para marcar o que está no universo")
    sp.add_argument("--group", action="store_true", help="agrupa por categoria em vez de listar")
    sp.add_argument("--all", action="store_true", help="inclui grupos que não são de moeda")

    _add_replay_flag(sp)
    sp.set_defaults(func=cmd_currencies)

    sp = sub.add_parser("doctor", help="diagnostica conectividade, shape do JSON e orientação do par")
    sp.add_argument("--pair", help="par base/quote para o teste (default: primeiro do config)")
    sp.add_argument("--dump-raw", help="diretório onde gravar as respostas cruas")

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("scan", help="uma passada completa: book, spread e oportunidades")
    _add_scan_flags(sp)

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("watch", help="scan em loop com alerta")
    _add_scan_flags(sp)
    sp.add_argument("--interval", type=float, default=45.0, help="segundos entre rodadas (mín. 5)")
    sp.add_argument("--rounds", type=int, default=0, help="para após N rodadas (0 = infinito)")
    sp.add_argument("--verbose-opps", type=int, default=0, help="imprime ticket das N melhores")

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("matrix", help="matriz de câmbio entre todas as moedas do universo")
    sp.add_argument("--currencies", help="lista separada por vírgula (default: universe.currencies)")
    sp.add_argument("--max-pairs", type=int, default=40)
    sp.add_argument("--progress", action="store_true")

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_matrix)

    sp = sub.add_parser("cycles", help="arbitragem multi-perna (ciclos com ganho > 1)")
    sp.add_argument("--currencies", help="lista separada por vírgula")
    sp.add_argument("--start", default="chaos", help="moeda de partida e chegada do ciclo")
    sp.add_argument("--max-len", type=int, default=4, help="tamanho máximo do ciclo em pernas")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--max-pairs", type=int, default=30)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--tickets", type=int, default=0)
    sp.add_argument("--progress", action="store_true")

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_cycles)

    sp = sub.add_parser("maker", help="preços de compra/venda para formar mercado no câmbio")
    sp.add_argument("--pairs", help="lista base/quote separada por vírgula")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--notes", action="store_true", help="imprime as notas de risco por par")
    sp.add_argument("--progress", action="store_true")

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_maker)

    sp = sub.add_parser("book", help="book completo de um par + ticket + advice de maker")
    sp.add_argument("--pair", required=True, help="base/quote (ex.: divine/chaos)")
    sp.add_argument("--levels", type=int, default=10)
    sp.add_argument("--progress", action="store_true")

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_book)

    sp = sub.add_parser("history", help="drift de mercado a partir do SQLite local")
    sp.add_argument("--hours", type=float, default=24.0)
    sp.add_argument("--export", action="store_true", help="exporta CSV")
    sp.add_argument("--export-dir", help="diretório dos CSV (default: storage.csv_dir)")
    sp.add_argument("--decay", action="store_true", help="relatório de persistência de oportunidade")
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("execute", help="gera o ticket de execução de um par agora")
    sp.add_argument("--pair", required=True, help="base/quote")
    sp.add_argument("--clipboard", action="store_true", help="copia o whisper/ticket")
    sp.add_argument("--type", action="store_true", help="digita no jogo (Windows, tecla manual)")
    sp.add_argument("--countdown", type=int, default=3)
    sp.add_argument("--no-enter", action="store_true", help="digita sem enviar")
    sp.add_argument("--progress", action="store_true")

    _add_replay_flag(sp)
    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_execute)

    sp = sub.add_parser("selftest", help="valida a matemática offline com books sintéticos")
    sp.add_argument("--verbose", action="store_true")
    sp.set_defaults(func=cmd_selftest)

    sp = sub.add_parser("replay", help="analisa um dump de respostas capturado (offline)")
    sp.add_argument("--file", required=True, help="JSON de replay")
    _add_scan_flags(sp)

    _add_tuning_flags(sp)
    sp.set_defaults(func=cmd_replay)
    return p


def _add_replay_flag(sp: argparse.ArgumentParser) -> None:
    # SUPPRESS: mantém o --replay global (antes do subcomando) quando a flag não é repetida aqui
    sp.add_argument("--replay", default=argparse.SUPPRESS, help="fixture JSON para rodar offline")


def _add_tuning_flags(sp: argparse.ArgumentParser) -> None:
    # SUPPRESS: preserva o valor global quando a flag não vem depois do subcomando
    sp.add_argument("--league", default=argparse.SUPPRESS, help="liga (sobrepõe o config)")
    sp.add_argument("--capital", type=float, default=argparse.SUPPRESS,
                    help="caixa em moeda quote (sobrepõe o config)")
    sp.add_argument("--min-spread", type=float, default=argparse.SUPPRESS,
                    help="spread mínimo %% para considerar oportunidade")
    sp.add_argument("--min-net", type=float, default=argparse.SUPPRESS,
                    help="lucro líquido mínimo em quote")


def _add_scan_flags(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--pairs", help="lista base/quote separada por vírgula (sobrepõe o config)")
    sp.add_argument("--max-pairs", type=int, default=0, help="limita quantos pares do config usar")
    sp.add_argument("--json", action="store_true", help="saída JSON")
    sp.add_argument("--csv-out", help="grava as oportunidades em CSV")
    sp.add_argument("--ladder", type=int, default=0, help="imprime N níveis de book por par")
    sp.add_argument("--tickets", type=int, default=0, help="imprime ticket das N melhores")
    sp.add_argument("--plan", action="store_true", help="só mostra o custo em requests e sai")
    sp.add_argument("--no-history", action="store_true", help="não grava no SQLite")
    sp.add_argument("--no-alert", action="store_true", help="não dispara alerta")
    sp.add_argument("--progress", action="store_true", help="loga o andamento no stderr")


def overrides_from_args(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    mapping = {
        "league": "api.league", "base_url": "api.base_url", "user_agent": "api.user_agent",
        "rps": "api.requests_per_second", "capital": "trading.capital_quote",
        "min_spread": "trading.min_spread_pct_override", "min_net": "trading.min_net_quote",
        "db": "storage.db_path", "replay": "api.offline_replay",
    }
    for attr, key in mapping.items():
        value = getattr(args, attr, None)
        if value is None:
            continue
        if key == "trading.min_spread_pct_override":
            continue  # tratado abaixo: é por par, não por trading
        out[key] = value
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(getattr(args, "verbose", False), getattr(args, "debug", False))
    try:
        cfg = load_config(args.config, overrides_from_args(args))
    except ConfigError as exc:
        print(f"config inválida: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if getattr(args, "min_spread", None) is not None:
        cfg.default_min_spread_pct = args.min_spread
        for p in cfg.pairs:
            p.min_spread_pct = args.min_spread
    if getattr(args, "min_net", None) is not None:
        cfg.default_min_net_quote = args.min_net
        cfg.alerts.min_net_quote = args.min_net
        for p in cfg.pairs:
            p.min_net_quote = args.min_net
    if getattr(args, "verbose", False) or getattr(args, "debug", False):
        cfg.verbose = True
    try:
        return int(args.func(args, cfg))
    except ConfigError as exc:
        print(f"config inválida: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except ApiError as exc:
        print(f"erro de API: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    except KeyboardInterrupt:
        print("\ninterrompido", file=sys.stderr)
        return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
