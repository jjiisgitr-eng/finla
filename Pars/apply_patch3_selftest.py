#!/usr/bin/env python3
"""Adiciona ao selftest as regressões das correções do arbdesk 1.1.0."""
from pathlib import Path

P = Path("repo/12312/arbdesk/arbdesk/selftest.py")


def patch(old: str, new: str) -> None:
    s = P.read_text(encoding="utf-8")
    count = s.count(old)
    assert count == 1, f"esperado 1 trecho, encontrado {count}: {old[:90]!r}"
    P.write_text(s.replace(old, new), encoding="utf-8")
    print(f"ok selftest.py: {old.strip().splitlines()[0][:70]}")


patch("""from .book import OrderBook
from .config import ApiConfig, Config, ConfigError, PairConfig, TradingConfig, load_config
from .history import History
from .http import TokenBucket, TradeClient
from .listings import ShapeReport, parse_listing, to_quote
from .profit import build_edges, enumerate_cycles, evaluate_spread, find_cycles, maker_advice
from .scan import build_snapshot""",
      """from . import alerts as alerts_mod
from .alerts import make_alerter
from .book import OrderBook
from .config import (AlertConfig, ApiConfig, Config, ConfigError, PairConfig, TradingConfig,
                     load_config)
from .history import History
from .http import TokenBucket, TradeClient
from .listings import ShapeReport, parse_listing, to_quote
from .profit import (Opportunity, build_edges, enumerate_cycles, evaluate_spread, find_cycles,
                     maker_advice)
from .scan import build_snapshot, scan_matrix""")

# dedup por direção: o triângulo tem exatamente 2 ciclos dirigidos
patch("""    if not any(approx(g, 6.0 / (1.9 * 2.9), 1e-9) for g in gains):
        return f"ciclo a->b->c->a não enumerado; ganhos={gains}"
    return None""",
      """    if not any(approx(g, 6.0 / (1.9 * 2.9), 1e-9) for g in gains):
        return f"ciclo a->b->c->a não enumerado; ganhos={gains}"
    if len(cycles) != 2:
        return f"triângulo deveria enumerar os 2 sentidos, veio {len(cycles)}"
    return None""")

NEW_TESTS = '''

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

'''

patch("""TESTS: list[tuple[str, Callable[[], str | None]]] = [""",
      NEW_TESTS + """TESTS: list[tuple[str, Callable[[], str | None]]] = [""")

patch("""    ("ciclos: profundidade limita a perna", t_cycle_depth_limits),
    ("maker: limites, edge e ausência de edge", t_maker_advice),""",
      """    ("ciclos: profundidade limita a perna", t_cycle_depth_limits),
    ("ciclos: sentido inverso não rouba o lucrativo", t_cycle_direction),
    ("ciclos: rotação até a moeda de partida", t_cycle_start_rotation),
    ("maker: limites, edge e ausência de edge", t_maker_advice),""")

patch("""    ("pipeline: replay offline ponta a ponta", t_replay_pipeline),
]""",
      """    ("pipeline: replay offline ponta a ponta", t_replay_pipeline),
    ("replay: chaves por par isolam os books", t_replay_per_pair_keys),
    ("replay: matriz respeita a lista de pares", t_scan_matrix_pairs_override),
    ("alerts: canais, cooldown e piso de net", t_alerts_channels_and_cooldown),
]""")

print("PATCH3 OK")