#!/usr/bin/env python3
"""Correções de CLI do arbdesk 1.1.0."""
from pathlib import Path

P = Path("repo/12312/arbdesk/arbdesk/cli.py")


def patch(old: str, new: str) -> None:
    s = P.read_text(encoding="utf-8")
    count = s.count(old)
    assert count == 1, f"esperado 1 trecho, encontrado {count}: {old[:90]!r}"
    P.write_text(s.replace(old, new), encoding="utf-8")
    print(f"ok cli.py: {old.strip().splitlines()[0][:70]}")


# 1) par com base == quote é erro de digitação, não oportunidade
patch("""        if not base or not quote:
            raise ConfigError(f"par '{chunk}' inválido — base e quote vazios")
        out.append(PairConfig(base=base, quote=quote))""",
      """        if not base or not quote:
            raise ConfigError(f"par '{chunk}' inválido — base e quote vazios")
        if base.lower() == quote.lower():
            raise ConfigError(f"par '{chunk}' inválido — base == quote")
        out.append(PairConfig(base=base, quote=quote))""")

# 2) watch: requests por rodada, não o acumulado do cliente
patch("""            cycles_run += 1
            started = time.monotonic()
            try:
                snap = build_snapshot(client, cfg, pairs, progress=progress_printer(args.progress))""",
      """            cycles_run += 1
            started = time.monotonic()
            calls_before = client.calls
            try:
                snap = build_snapshot(client, cfg, pairs, progress=progress_printer(args.progress))""")

patch("""            print(f"\\n=== {stamp} | liga {snap.league} | rodada {cycles_run} | "
                  f"{snap.calls} requests | {snap.duration_ms / 1000:.1f}s ===")""",
      """            print(f"\\n=== {stamp} | liga {snap.league} | rodada {cycles_run} | "
                  f"{snap.calls - calls_before} requests | {snap.duration_ms / 1000:.1f}s ===")""")

# 3) matrix: respeitar o corte de pares, passar a lista truncada ao scan e corrigir a
#    orientação da célula (a célula deve ser "unidades da coluna por 1 da linha")
patch("""def cmd_matrix(args: argparse.Namespace, cfg: Config) -> int:
    currencies = args.currencies.split(",") if args.currencies else list(cfg.universe.currencies)
    currencies = [c.strip() for c in currencies if c.strip()][: cfg.universe.max_pairs]
    pairs = pair_matrix(currencies)
    if len(pairs) > args.max_pairs:
        pairs = pairs[: args.max_pairs]
    plan = plan_requests(pairs, True, cfg.api.max_listings_per_side, cfg.api.max_ids_per_fetch)
    print(f"matriz: {len(currencies)} moedas -> {len(pairs)} pares -> {plan['total']} requests "
          f"(~{plan['total'] / max(cfg.api.requests_per_second, 0.01):.0f}s no limite atual)",
          file=sys.stderr)
    client = build_client(cfg, args.replay)
    try:
        snap = scan_matrix(client, cfg, [c for p in pairs for c in (p.base, p.quote)],
                           progress=progress_printer(args.progress))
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
            book = snap.books.get((b, a))
            row.append(book.mid if book else None)
        rows.append(row)
    print(matrix_table(rows, currencies))
    report_status(snap, cfg)
    return exit_code_for(snap)""",
      """def cmd_matrix(args: argparse.Namespace, cfg: Config) -> int:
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
    return exit_code_for(snap)""")

# 4) cycles: mesma lista truncada de pares precisa chegar ao scan
patch("""    client = build_client(cfg, args.replay)
    try:
        snap = scan_matrix(client, cfg, [c for p in pairs for c in (p.base, p.quote)],
                           progress=progress_printer(args.progress))
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    opps = cycles_from_snapshot(snap, cfg, args.start, max_len=args.max_len, limit=args.limit)""",
      """    client = build_client(cfg, args.replay)
    try:
        snap = scan_matrix(client, cfg, currencies,
                           progress=progress_printer(args.progress), pairs=pairs)
    except ApiError as exc:
        print(f"FALHA: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    opps = cycles_from_snapshot(snap, cfg, args.start, max_len=args.max_len, limit=args.limit)""")

# 5) flags aceitas depois do subcomando (SUPPRESS preserva o valor global)
patch("""def _add_scan_flags(sp: argparse.ArgumentParser) -> None:""",
      """def _add_replay_flag(sp: argparse.ArgumentParser) -> None:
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


def _add_scan_flags(sp: argparse.ArgumentParser) -> None:""")

# wiring por subcomando
for func, names in (
        ("cmd_leagues", ["_add_replay_flag"]),
        ("cmd_currencies", ["_add_replay_flag"]),
        ("cmd_doctor", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_scan", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_watch", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_matrix", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_cycles", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_maker", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_book", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_execute", ["_add_replay_flag", "_add_tuning_flags"]),
        ("cmd_replay", ["_add_tuning_flags"]),
):
    anchor = f"    sp.set_defaults(func={func})"
    body = "".join(f"\n    {name}(sp)" for name in names)
    patch(anchor, body + "\n" + anchor)

print("PATCH2 OK")