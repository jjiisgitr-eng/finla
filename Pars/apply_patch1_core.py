#!/usr/bin/env python3
"""Aplica as correções de núcleo do arbdesk 1.1.0. Determinístico: falha se o texto-fonte mudou."""
from pathlib import Path

ROOT = Path("repo/12312/arbdesk/arbdesk")


def patch(fname: str, old: str, new: str) -> None:
    p = ROOT / fname
    s = p.read_text(encoding="utf-8")
    count = s.count(old)
    assert count == 1, f"{fname}: esperado 1 trecho, encontrado {count}: {old[:80]!r}"
    p.write_text(s.replace(old, new), encoding="utf-8")
    print(f"ok {fname}: {old.strip().splitlines()[0][:70]}")


# ------------------------------------------------------------------ http.py
patch("http.py",
      """        if self.replay is not None:
            return self._replay_response(method, path, params, key)""",
      """        if self.replay is not None:
            return self._replay_response(method, path, params, key, payload)""")

patch("http.py",
      """    def _replay_response(self, method: str, path: str, params: dict[str, str] | None, key: str) -> HttpResult:
        assert self.replay is not None
        responses = self.replay.get("responses", self.replay)
        candidates = [f"{method} {path}", path, f"{method} {path.split('/')[1] if '/' in path else path}"]
        if params:
            candidates.append(f"{method} {path}?{urllib.parse.urlencode(params)}")""",
      """    def _replay_response(self, method: str, path: str, params: dict[str, str] | None, key: str,
                         payload: dict[str, Any] | None = None) -> HttpResult:
        assert self.replay is not None
        responses = self.replay.get("responses", self.replay)
        candidates = [f"{method} {path}", path, f"{method} {path.split('/')[1] if '/' in path else path}"]
        if params:
            candidates.append(f"{method} {path}?{urllib.parse.urlencode(params)}")
        # chave por corpo da busca: sem ela, todos os pares de /exchange compartilham a mesma
        # entrada do fixture e cada book recebe os anúncios do par errado
        body_key = _exchange_key(method, path, payload)
        if body_key:
            candidates.insert(0, body_key)""")

patch("http.py",
      """            # nunca acima do anunciado, nunca abaixo de 10% dele
            target = max(announced * 0.9, announced * 0.1)""",
      """            # 10% de folga sobre o anunciado; nunca acelera acima do configurado
            target = announced * 0.9""")

patch("http.py",
      """def _is_float(v: Any) -> bool:""",
      """def _exchange_key(method: str, path: str, payload: dict[str, Any] | None) -> str | None:
    \"\"\"`POST exchange/<liga> have=<ids> want=<ids>` — chave estável e específica por par/lado.\"\"\"
    if not payload:
        return None
    exchange = payload.get("exchange")
    if not isinstance(exchange, dict):
        return None
    have = exchange.get("have")
    want = exchange.get("want")
    if not isinstance(have, list) or not isinstance(want, list) or not have or not want:
        return None
    return f"{method} {path} have={','.join(map(str, have))} want={','.join(map(str, want))}"


def _is_float(v: Any) -> bool:""")

# --------------------------------------------------------------- catalog.py
patch("catalog.py",
      """    softcore = [l for l in leagues if l.realm != "poe1" or True]
    challenge = [l for l in softcore
                 if not l.id.startswith("HC ") and l.id not in ("Standard", "Hardcore")]
    if challenge:
        return challenge[0]""",
      """    def is_challenge(l: League) -> bool:
        # liga de desafio = não-Standard/não-HC, sem variantes SSF/Ruthless (o id pode vir
        # como "Hardcore Dawn of the Hunt", "SSF ...", "Ruthless ...")
        if l.id in ("Standard", "Hardcore"):
            return False
        lid = l.id.lower()
        if lid.startswith(("hc ", "hardcore", "ssf ", "solo self-find", "ruthless")):
            return False
        return not any(tag in lid for tag in ("ssf", "ruthless"))

    challenge = [l for l in leagues if is_challenge(l)]
    if challenge:
        return challenge[0]""")

patch("catalog.py",
      """        if time.time() - float(raw.get("ts", 0)) > self.ttl:
            return None""",
      """        if not isinstance(raw, dict):
            return None
        if time.time() - float(raw.get("ts", 0)) > self.ttl:
            return None""")

# ------------------------------------------------------------------ scan.py
patch("scan.py",
      """    for a, b in __import__("itertools").combinations(sorted(set(currencies)), 2):""",
      """    for a, b in itertools.combinations(sorted(set(currencies)), 2):""")

patch("scan.py",
      """def scan_matrix(client: TradeClient, cfg: Config, currencies: Sequence[str],
                progress: Progress = _noop) -> MarketSnapshot:
    pairs = pair_matrix(currencies)
    snap = build_snapshot(client, cfg, pairs, progress=progress, with_universe=False)
    snap.universe = list(currencies)
    return snap""",
      """def scan_matrix(client: TradeClient, cfg: Config, currencies: Sequence[str],
                progress: Progress = _noop,
                pairs: Sequence[PairConfig] | None = None) -> MarketSnapshot:
    \"\"\"Uma passada pela matriz. `pairs` permite ao CLI truncar --max-pairs sem que a lista
    seja regenerada a partir do universo completo (antes a truncagem era ignorada).\"\"\"
    if pairs is None:
        pairs = pair_matrix(currencies)
    snap = build_snapshot(client, cfg, list(pairs), progress=progress, with_universe=False)
    snap.universe = list(currencies)
    return snap""")

# ---------------------------------------------------------------- config.py
patch("config.py",
      """        if not 1 <= self.api.max_ids_per_fetch <= 100:
            raise ConfigError("api.max_ids_per_fetch fora do intervalo 1..100")""",
      """        if not 1 <= self.api.max_ids_per_fetch <= 100:
            raise ConfigError("api.max_ids_per_fetch fora do intervalo 1..100")
        if self.trading.max_units_per_leg <= 0:
            raise ConfigError("trading.max_units_per_leg precisa ser > 0")
        if not 0 <= self.trading.fee_pct <= 100:
            raise ConfigError("trading.fee_pct fora do intervalo 0..100")
        if not 0 <= self.trading.slippage_bps <= 10_000:
            raise ConfigError("trading.slippage_bps fora do intervalo 0..10000")
        if self.trading.min_amount_per_listing < 0:
            raise ConfigError("trading.min_amount_per_listing não pode ser negativo")
        if self.trading.max_listing_age_minutes <= 0:
            raise ConfigError("trading.max_listing_age_minutes precisa ser > 0")
        if self.trading.maker_tick_bps < 0:
            raise ConfigError("trading.maker_tick_bps não pode ser negativo")
        if self.trading.maker_levels < 1:
            raise ConfigError("trading.maker_levels precisa ser >= 1")
        if self.api.timeout_s <= 0:
            raise ConfigError("api.timeout_s precisa ser > 0")
        if self.api.retries < 0:
            raise ConfigError("api.retries não pode ser negativo")
        if self.api.burst < 1:
            raise ConfigError("api.burst precisa ser >= 1")
        if not 1 <= self.api.max_listings_per_side <= 1000:
            raise ConfigError("api.max_listings_per_side fora do intervalo 1..1000")
        if self.api.cache_ttl_s < 0:
            raise ConfigError("api.cache_ttl_s não pode ser negativo")
        if self.alerts.cooldown_s < 0:
            raise ConfigError("alerts.cooldown_s não pode ser negativo")
        if self.storage.keep_days < 1:
            raise ConfigError("storage.keep_days precisa ser >= 1")
        if self.universe.max_pairs < 1:
            raise ConfigError("universe.max_pairs precisa ser >= 1")
        if not self.universe.quote_default.strip():
            raise ConfigError("universe.quote_default não pode ser vazio")
        if self.default_min_spread_pct < 0:
            raise ConfigError("default_min_spread_pct não pode ser negativo")
        if self.default_min_net_quote < 0:
            raise ConfigError("default_min_net_quote não pode ser negativo")""")

patch("config.py",
      """            if p.base == p.quote:
                raise ConfigError(f"par inválido: base == quote ({p.base})")
            if key in seen:""",
      """            if p.base == p.quote:
                raise ConfigError(f"par inválido: base == quote ({p.base})")
            if p.min_spread_pct < 0:
                raise ConfigError(f"par {p.base}/{p.quote}: min_spread_pct não pode ser negativo")
            if p.min_net_quote < 0:
                raise ConfigError(f"par {p.base}/{p.quote}: min_net_quote não pode ser negativo")
            if key in seen:""")

# ---------------------------------------------------------------- alerts.py
patch("alerts.py",
      """    def _mark(self, route: str) -> None:
        self._last[route] = time.time()
        if self.history:
            self.history.record_alert(route, 0.0, "fired")

    def fire(self, opp: Opportunity, text: str | None = None) -> AlertResult:""",
      """    def _mark(self, route: str, net: float = 0.0) -> None:
        self._last[route] = time.time()
        if self.history:
            self.history.record_alert(route, net, "fired")

    def _telegram(self, body: str) -> bool:
        url = f"https://api.telegram.org/bot{self.cfg.telegram_token}/sendMessage"
        payload = {"chat_id": self.cfg.telegram_chat_id, "text": body, "disable_web_page_preview": True}
        ok, info = _post_json(url, payload)
        if not ok:
            log.warning("telegram falhou: %s", info)
        return ok

    def _webhook(self, body: str, opp: Opportunity) -> bool:
        payload = {"text": body, "route": opp.route, "kind": opp.kind, "net": opp.net,
                   "roi_pct": opp.roi_pct, "ts": opp.ts.isoformat(timespec="seconds")}
        ok, info = _post_json(self.cfg.webhook_url, payload)
        if not ok:
            log.warning("webhook falhou: %s", info)
        return ok

    def fire(self, opp: Opportunity, text: str | None = None) -> AlertResult:""")

patch("alerts.py",
      """        if self.cfg.webhook_url:
            if self._webhook(body, opp):
                sent.append("webhook")
        self._mark(opp.route)
        return AlertResult(opp.route, sent, False)""",
      """        if self.cfg.webhook_url:
            if self._webhook(body, opp):
                sent.append("webhook")
        if sent:
            # só marca cooldown/histórico quando algo saiu de fato; sem canal nada foi alertado,
            # e um "alerta fantasma" suprimiria o próximo disparo real
            self._mark(opp.route, opp.net)
        return AlertResult(opp.route, sent, False)""")

patch("alerts.py",
      """class AlerterWithTelegram(Alerter):
    def _telegram(self, body: str) -> bool:
        url = f"https://api.telegram.org/bot{self.cfg.telegram_token}/sendMessage"
        payload = {"chat_id": self.cfg.telegram_chat_id, "text": body, "disable_web_page_preview": True}
        ok, info = _post_json(url, payload)
        if not ok:
            log.warning("telegram falhou: %s", info)
        return ok

    def _webhook(self, body: str, opp: Opportunity) -> bool:
        payload = {"text": body, "route": opp.route, "kind": opp.kind, "net": opp.net,
                   "roi_pct": opp.roi_pct, "ts": opp.ts.isoformat(timespec="seconds")}
        ok, info = _post_json(self.cfg.webhook_url, payload)
        if not ok:
            log.warning("webhook falhou: %s", info)
        return ok


def make_alerter""",
      """class AlerterWithTelegram(Alerter):
    \"\"\"Nome preservado por compatibilidade: Telegram e webhook vivem na classe base.\"\"\"


def make_alerter""")

# ---------------------------------------------------------------- profit.py
patch("profit.py",
      """            if nxt == start:
                if len(path) < 2:
                    continue  # ciclo de 2 nós = spread direto
                signature = tuple(sorted(visited))
                if signature in seen:
                    continue
                seen.add(signature)
                found.append(path + [(nxt, factor, pair, side)])
                continue""",
      """            if nxt == start:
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
                continue""")

patch("profit.py",
      """    for cycle in enumerate_cycles(nodes, edges, max_len=max_len):
        ideal = math.prod(f for (_, f, _, _) in cycle)
        if ideal <= 1.0:
            continue  # sem ganho teórico, não gasta request nem tempo simulando
        opp = simulate_cycle(cycle, books, start_currency, amount, t)
        if opp is None or opp.net < min_net:
            continue
        out.append(opp)""",
      """    for cycle in enumerate_cycles(nodes, edges, max_len=max_len):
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
        out.append(opp)""")

# --------------------------------------------------------------- history.py
patch("history.py",
      """            rows = con.execute(
                "SELECT base, quote, side, ts, rate FROM levels WHERE lvl=0 ORDER BY base, quote, ts"
            ).fetchall()
            opp_rows = con.execute(
                "SELECT route, ts, net FROM opportunities").fetchall()
        # agrupa best_ask/best_bid por (par, ts)
        grouped: dict[tuple[str, str], dict[str, list[tuple[str, float]]]] = {}
        for base, quote, side, ts, rate in rows:
            try:
                t = datetime.fromisoformat(ts).timestamp()
            except ValueError:
                continue
            if t < since:
                continue
            grouped.setdefault((base, quote), {}).setdefault(side, []).append((ts, rate))""",
      """            rows = con.execute(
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
            run_ts[int(run_id)] = ts""")

patch("history.py",
      """        for (base, quote), sides in sorted(grouped.items()):
            asks = dict(sides.get("ask", []))
            bids = dict(sides.get("bid", []))
            spreads = []
            last_seen = None
            for ts in sorted(set(asks) | set(bids)):
                last_seen = ts
                if ts in asks and ts in bids and asks[ts] > 0:
                    spreads.append((bids[ts] - asks[ts]) / asks[ts] * 100)""",
      """        for (base, quote), sides in sorted(grouped.items()):
            asks = sides.get("ask", {})
            bids = sides.get("bid", {})
            spreads = []
            last_seen = None
            for run_id in sorted(set(asks) | set(bids)):
                last_seen = run_ts.get(run_id, last_seen)
                if run_id in asks and run_id in bids and asks[run_id] > 0:
                    spreads.append((bids[run_id] - asks[run_id]) / asks[run_id] * 100)""")

# ------------------------------------------------------------------- versão
patch("__init__.py", '__version__ = "1.0.0"', '__version__ = "1.1.0"')

print("PATCH1 OK")