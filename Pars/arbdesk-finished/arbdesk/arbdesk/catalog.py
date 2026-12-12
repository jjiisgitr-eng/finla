# arbdesk/catalog.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# Catálogo dinâmico: ligas ativas e ids de moeda vindos da própria API (nada de id inventado).
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ApiConfig
from .http import ApiError, TradeClient

log = logging.getLogger("arbdesk.catalog")

CURRENCY_GROUP_RE = re.compile(r"currenc|exchange|bulk|divin|orb", re.IGNORECASE)


@dataclass(frozen=True)
class League:
    id: str
    realm: str
    text: str


@dataclass(frozen=True)
class CurrencyId:
    id: str
    name: str
    group: str
    image: str = ""


class Cache:
    """Cache em disco com TTL — evita gastar rate limit com /data/* a cada rodada."""

    def __init__(self, directory: str, ttl_s: int):
        self.dir = Path(directory) if directory else None
        self.ttl = ttl_s
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path | None:
        if self.dir is None:
            return None
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)
        return self.dir / f"{safe}.json"

    def get(self, key: str) -> Any | None:
        p = self._path(key)
        if p is None or not p.exists():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(raw, dict):
            return None
        if time.time() - float(raw.get("ts", 0)) > self.ttl:
            return None
        return raw.get("value")

    def put(self, key: str, value: Any) -> None:
        p = self._path(key)
        if p is None:
            return
        try:
            p.write_text(json.dumps({"ts": time.time(), "value": value}, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            log.warning("cache gravável falhou (%s): %s", p, exc)


def list_leagues(client: TradeClient, cache: Cache | None = None) -> list[League]:
    if cache:
        hit = cache.get("leagues")
        if hit is not None:
            return [League(**x) for x in hit]
    payload = client.get_data("leagues")
    result = payload.get("result") if isinstance(payload, dict) else payload
    if not isinstance(result, list):
        raise ApiError(200, "data/leagues", json.dumps(payload)[:200],
                       "resposta de /data/leagues sem 'result' em lista")
    leagues: list[League] = []
    for entry in result:
        if not isinstance(entry, dict) or "id" not in entry:
            continue
        leagues.append(League(id=str(entry["id"]), realm=str(entry.get("realm", "")),
                              text=str(entry.get("text", entry["id"]))))
    if cache:
        cache.put("leagues", [l.__dict__ for l in leagues])
    return leagues


def pick_active_league(leagues: list[League], prefer: str = "") -> League:
    """Liga ativa: preferência explícita > liga de desafio (não Standard/HC) > Standard."""
    if prefer:
        for l in leagues:
            if l.id.lower() == prefer.lower():
                return l
        raise ApiError(0, "league", "",
                       f"liga '{prefer}' não existe na API. Disponíveis: {', '.join(l.id for l in leagues)}")
    def is_challenge(l: League) -> bool:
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
        return challenge[0]
    for l in leagues:
        if l.id == "Standard":
            return l
    if not leagues:
        raise ApiError(0, "data/leagues", "", "API não retornou nenhuma liga")
    return leagues[0]


def list_currencies(client: TradeClient, cache: Cache | None = None) -> list[CurrencyId]:
    """Ids de moeda a partir de /data/static (fonte primária usada pelo próprio site de trade)."""
    if cache:
        hit = cache.get("static")
        if hit is not None:
            return [CurrencyId(**x) for x in hit]
    payload = client.get_data("static")
    groups = payload.get("result") if isinstance(payload, dict) else payload
    if not isinstance(groups, list):
        raise ApiError(200, "data/static", json.dumps(payload)[:200],
                       "resposta de /data/static sem 'result' em lista")
    out: list[CurrencyId] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        gid = str(group.get("id", ""))
        glabel = str(group.get("label", gid))
        entries = group.get("entries")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cid = entry.get("id")
            if not cid:
                continue
            out.append(CurrencyId(id=str(cid), name=str(entry.get("name") or cid),
                                  group=glabel or gid, image=str(entry.get("image") or "")))
    if cache:
        cache.put("static", [c.__dict__ for c in out])
    return out


def currency_groups(currencies: list[CurrencyId]) -> dict[str, list[CurrencyId]]:
    groups: dict[str, list[CurrencyId]] = {}
    for c in currencies:
        groups.setdefault(c.group or "?", []).append(c)
    return groups


def filter_currencies(currencies: list[CurrencyId], needle: str = "",
                      only_currency_groups: bool = True) -> list[CurrencyId]:
    n = needle.strip().lower()
    out = []
    for c in currencies:
        if only_currency_groups and not CURRENCY_GROUP_RE.search(c.group):
            continue
        if n and n not in c.id.lower() and n not in c.name.lower():
            continue
        out.append(c)
    return out


def resolve_universe(requested: list[str], catalog: list[CurrencyId]) -> tuple[list[str], list[str]]:
    """Retorna (ids válidos, ids pedidos que não existem no catálogo)."""
    known = {c.id.lower(): c.id for c in catalog}
    names = {c.name.lower(): c.id for c in catalog}
    ok: list[str] = []
    missing: list[str] = []
    for want in requested:
        key = want.strip().lower()
        if key in known:
            ok.append(known[key])
        elif key in names:
            ok.append(names[key])
        else:
            missing.append(want)
    # preserva ordem, remove duplicatas
    seen: set[str] = set()
    uniq = [x for x in ok if not (x in seen or seen.add(x))]
    return uniq, missing


def make_cache(api: ApiConfig) -> Cache:
    return Cache(api.cache_dir, api.cache_ttl_s)
