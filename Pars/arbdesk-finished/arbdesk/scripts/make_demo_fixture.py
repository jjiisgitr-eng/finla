#!/usr/bin/env python3
"""Gera fixtures/demo_replay.json — dump sintético do Trade API para rodar o arbdesk offline.

Formato das chaves (o cliente tenta esta chave antes das genéricas):

    POST exchange/<liga> have=<moeda-paga> want=<moeda-recebida>

Assim cada busca devolve só os anúncios do par/lado pedido — sem essa chave, todos os pares
compartilham a mesma entrada e os books saem contaminados.

Os timestamps ficam 30 dias no futuro por padrão para o demo não expirar (o parser clampa idade
negativa em 0); use --now para gerar com datas reais. O anúncio "DCB_OLD" é sempre datado no
passado real, para demonstrar o filtro de idade.

Uso: python3 scripts/make_demo_fixture.py [--out fixtures/demo_replay.json] [--now]
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

LEAGUE = "Demo League"
FETCH = "GET fetch/"
EXCHANGE = "POST exchange/Demo%20League"

NAMES = {
    "alch": "Orb of Alchemy",
    "annul": "Orb of Annulment",
    "chaos": "Chaos Orb",
    "divine": "Divine Orb",
    "exalted": "Exalted Orb",
    "vaal": "Vaal Orb",
    "mirror": "Mirror of Kalandra",
    "regret": "Orb of Regret",
}

# Grupo direcional (pay, get): quem executa paga `pay` e recebe `get`.
# (id, quanto paga, quanto recebe, conta, idade_min, online)
GROUPS: dict[tuple[str, str], list[tuple[str, float, float, str, float, bool]]] = {
    ("alch", "annul"): [("ALB1", 1000, 40, "AlchemistOne", 3, True)],
    ("annul", "alch"): [("ANA1", 30, 720, "AnnullerOne", 2, True)],
    ("alch", "chaos"): [("ALC1", 300, 300, "AlchemistTwo", 4, True)],
    ("chaos", "alch"): [("CHA1", 200, 190, "ChaosTrader", 2, True)],
    ("alch", "divine"): [("ALD1", 1800, 10, "AlchemistThree", 5, True)],
    ("divine", "alch"): [("DIV1", 5, 890, "DivineTrader", 1, True)],
    ("alch", "exalted"): [("ALE1", 600, 50, "AlchemistFour", 3, True)],
    ("exalted", "alch"): [("EXA1", 50, 590, "ExaltTrader", 2, True)],
    ("alch", "vaal"): [("ALV1", 600, 200, "AlchemistFive", 6, True)],
    ("vaal", "alch"): [("VAA1", 100, 290, "VaalTrader", 4, True)],
    ("annul", "chaos"): [("ANC1", 40, 1000, "AnnullerTwo", 2, True)],
    ("chaos", "annul"): [("CHA2", 500, 19, "ChaosTrader2", 3, True)],
    ("annul", "divine"): [("AND1", 72, 10, "AnnullerThree", 5, True)],
    ("divine", "annul"): [("DIV2", 5, 35, "DivineTrader2", 1, True)],
    ("annul", "exalted"): [("ANE1", 24, 50, "AnnullerFour", 4, True)],
    ("exalted", "annul"): [("EXA2", 50, 23, "ExaltTrader2", 2, True)],
    ("annul", "vaal"): [("ANV1", 24, 200, "AnnullerFive", 6, True)],
    ("vaal", "annul"): [("VAA2", 100, 11, "VaalTrader2", 3, True)],
    ("chaos", "divine"): [("DCA1", 1800, 10, "SellerOne", 2, True),
                          ("DCA2", 3630, 20, "SellerTwo", 5, True),
                          ("DCA_OFF", 1700, 10, "SellerOffline", 4, False)],
    ("divine", "chaos"): [("DCB1", 12, 2196, "BuyerOne", 1, True),
                          ("DCB2", 8, 1456, "BuyerTwo", 3, True),
                          ("DCB_OLD", 5, 950, "BuyerAway", 40, True)],
    ("chaos", "exalted"): [("ECA1", 600, 50, "SellerThree", 3, True),
                           ("ECA2", 1200, 100, "SellerFour", 6, True)],
    ("exalted", "chaos"): [("ECB1", 80, 956, "BuyerThree", 2, True),
                           ("ECB2", 120, 1428, "BuyerFour", 5, True)],
    ("chaos", "vaal"): [("VAC1", 600, 200, "SellerFive", 4, True)],
    ("vaal", "chaos"): [("VAB1", 150, 435, "BuyerFive", 2, True)],
    ("divine", "exalted"): [("EDA1", 1, 15, "SellerSix", 4, True),
                            ("EDA2", 2, 30, "SellerSeven", 7, True)],
    ("exalted", "divine"): [("EDB1", 90, 6.15, "BuyerSix", 1, True),
                            ("EDB2", 60, 4.05, "BuyerSeven", 6, True)],
    ("divine", "vaal"): [("DVA1", 1, 60, "SellerEight", 5, True)],
    ("vaal", "divine"): [("VAD1", 120, 1.9, "BuyerEight", 3, True)],
    ("exalted", "vaal"): [("EVA1", 12, 48, "SellerNine", 2, True)],
    ("vaal", "exalted"): [("VAE1", 100, 24, "BuyerNine", 4, True)],
}

# ids que usam data real no passado (para o filtro de idade do demo funcionar de verdade)
REAL_PAST = {"DCB_OLD"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _listing(lid: str, pay: str, pay_amount: float, get: str, get_amount: float,
             account: str, online: bool, indexed: datetime) -> dict:
    return {
        "id": lid,
        "item": {"name": NAMES.get(get, get), "typeLine": NAMES.get(get, get)},
        "listing": {
            "indexed": _iso(indexed),
            "whisper": (f"@{account} Hi, I'd like to buy your {get_amount:g} "
                        f"{NAMES.get(get, get)} for {pay_amount:g} "
                        f"{NAMES.get(pay, pay)} in {LEAGUE}."),
            "account": {"name": account,
                        "online": {"status": "online" if online else "offline"}},
            "price": {"type": "~price", "amount": pay_amount, "currency": pay},
            "stack": {"amount": get_amount},
        },
    }


def build_fixture(use_now: bool = False) -> dict:
    real_now = datetime.now(timezone.utc)
    base_time = real_now if use_now else real_now + timedelta(days=30)
    responses: dict[str, object] = {
        "GET data/leagues": {"result": [
            {"id": LEAGUE, "realm": "poe2", "text": LEAGUE},
            {"id": "Hardcore Dawn of the Hunt", "realm": "poe2", "text": "HC Dawn of the Hunt"},
            {"id": "Standard", "realm": "poe2", "text": "Standard"},
        ]},
        "GET data/static": {"result": [
            {"id": "Currency", "label": "Currency", "entries": [
                {"id": cid, "name": NAMES[cid]} for cid in
                ("alch", "annul", "chaos", "divine", "exalted", "vaal", "mirror", "regret")
            ]},
        ]},
    }
    listings = 0
    for (pay, get), entries in GROUPS.items():
        ids: list[str] = []
        raw_listings: list[dict] = []
        for lid, pay_amount, get_amount, account, age_min, online in entries:
            when = (real_now - timedelta(minutes=age_min)) if lid in REAL_PAST \
                else (base_time - timedelta(minutes=age_min))
            ids.append(lid)
            raw_listings.append(_listing(lid, pay, pay_amount, get, get_amount,
                                         account, online, when))
        responses[f"{EXCHANGE} have={pay} want={get}"] = {
            "id": f"search-{pay}-{get}", "total": len(ids), "result": ids}
        responses[f"{FETCH}{','.join(ids)}"] = {"result": raw_listings}
        listings += len(ids)
    assert len(GROUPS) == 30, f"esperados 30 grupos direcionais (15 pares), veio {len(GROUPS)}"
    return {"_meta": {"league": LEAGUE, "generated_by": "scripts/make_demo_fixture.py",
                      "listings": listings,
                      "note": "fixture sintético; nenhum dado real de mercado"},
            "responses": responses}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1]
    parser.add_argument("--out", default=str(root / "fixtures" / "demo_replay.json"))
    parser.add_argument("--now", action="store_true",
                        help="datas reais (o demo expira em max_listing_age_minutes)")
    args = parser.parse_args()
    fixture = build_fixture(use_now=args.now)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(fixture, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    responses = fixture["responses"]
    print(f"fixture gravado em {out}")
    print(f"  {len(responses)} respostas | {fixture['_meta']['listings']} listings | "
          f"{len([k for k in responses if k.startswith(EXCHANGE)])} buscas por par")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())