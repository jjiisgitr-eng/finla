# arbdesk/config.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib (tomllib)
# Carrega config (TOML > defaults), aplica overrides de CLI e valida fronteiras reais.
from __future__ import annotations

import dataclasses
import os
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

CONFIG_FILENAMES = ("arbdesk.toml", "config.toml", "config.example.toml")


class ConfigError(ValueError):
    """Config inválida — mensagem aponta o campo exato."""


@dataclass
class ApiConfig:
    base_url: str = "https://www.pathofexile.com/api/trade2"
    league: str = ""                      # vazio => descobre a primeira liga não-HC/non-Standard
    user_agent: str = "arbdesk/1.0 (contact: troque-para-seu@email.com)"
    timeout_s: float = 25.0
    retries: int = 2
    # Limites conservadores; o cliente ajusta sozinho com os headers X-Rate-Limit-* quando presentes.
    requests_per_second: float = 1.0
    fetch_requests_per_second: float = 2.0
    burst: int = 1
    max_ids_per_fetch: int = 20
    max_listings_per_side: int = 60
    cache_dir: str = ".cache"
    cache_ttl_s: int = 3600
    raw_dump_dir: str = ""                # se != "", salva toda resposta crua (debug de shape)
    offline_replay: str = ""              # caminho de fixture JSON para rodar sem rede


@dataclass
class PairConfig:
    base: str                             # moeda que você compra/vende (ex.: "divine")
    quote: str                            # moeda de preço (ex.: "chaos")
    min_spread_pct: float = 1.5
    min_net_quote: float = 10.0


@dataclass
class TradingConfig:
    capital_quote: float = 2000.0         # caixa disponível na moeda quote
    fee_pct: float = 0.0                  # custo por perna em % (PoE não cobra taxa; use p/ margem de erro)
    slippage_bps: float = 0.0             # perda extra por perna, em basis points
    exec_minutes: float = 2.0             # tempo estimado para executar as duas pernas
    max_units_per_leg: float = 500.0      # teto de unidades base por oportunidade
    integer_units: bool = True            # moeda em jogo é inteira: unidades são truncadas
    min_amount_per_listing: float = 1.0   # ignora listing com estoque menor que isso
    max_listing_age_minutes: float = 20.0 # listing mais velho que isso = risco "stale"
    require_online: bool = True           # descarta vendedor offline
    maker_tick_bps: float = 25.0          # undercut/overcut do formador de mercado
    maker_levels: int = 5


@dataclass
class UniverseConfig:
    currencies: list[str] = field(default_factory=lambda: [
        "divine", "exalted", "chaos", "mirror", "annul", "ancient-orb",
        "vaal", "alch", "regret", "transmute", "augment", "chance", "jeweller",
    ])
    auto_discover: bool = True            # usa /data/static para validar/estender os ids
    quote_default: str = "chaos"
    max_pairs: int = 24


@dataclass
class AlertConfig:
    beep: bool = False
    telegram_token: str = ""
    telegram_chat_id: str = ""
    webhook_url: str = ""
    cooldown_s: int = 300
    min_net_quote: float = 25.0


@dataclass
class StorageConfig:
    db_path: str = "arbdesk.sqlite3"
    csv_dir: str = "out"
    keep_days: int = 30


@dataclass
class Config:
    api: ApiConfig = field(default_factory=ApiConfig)
    trading: TradingConfig = field(default_factory=TradingConfig)
    universe: UniverseConfig = field(default_factory=UniverseConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    pairs: list[PairConfig] = field(default_factory=list)
    verbose: bool = False
    # default aplicado aos pares gerados a partir do universo
    default_min_spread_pct: float = 1.5
    default_min_net_quote: float = 10.0

    # ---------------------------------------------------------------- helpers
    def pairs_or_universe(self) -> list[PairConfig]:
        """Pares explícitos do config; senão gera o universo contra quote_default."""
        if self.pairs:
            return self.pairs
        q = self.universe.quote_default
        out: list[PairConfig] = []
        for c in self.universe.currencies:
            if c == q:
                continue
            out.append(PairConfig(base=c, quote=q, min_spread_pct=self.default_min_spread_pct,
                                  min_net_quote=self.default_min_net_quote))
        return out[: self.universe.max_pairs]

    def validate(self) -> None:
        if self.trading.capital_quote <= 0:
            raise ConfigError("trading.capital_quote precisa ser > 0")
        if self.trading.exec_minutes <= 0:
            raise ConfigError("trading.exec_minutes precisa ser > 0")
        if self.api.requests_per_second <= 0 or self.api.fetch_requests_per_second <= 0:
            raise ConfigError("api.requests_per_second / fetch_requests_per_second precisam ser > 0")
        if not 1 <= self.api.max_ids_per_fetch <= 100:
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
            raise ConfigError("default_min_net_quote não pode ser negativo")
        seen = set()
        for p in self.pairs:
            key = (p.base, p.quote)
            if p.base == p.quote:
                raise ConfigError(f"par inválido: base == quote ({p.base})")
            if p.min_spread_pct < 0:
                raise ConfigError(f"par {p.base}/{p.quote}: min_spread_pct não pode ser negativo")
            if p.min_net_quote < 0:
                raise ConfigError(f"par {p.base}/{p.quote}: min_net_quote não pode ser negativo")
            if key in seen:
                raise ConfigError(f"par duplicado no config: {p.base}/{p.quote}")
            seen.add(key)
        if len(self.universe.currencies) != len(set(self.universe.currencies)):
            raise ConfigError("universe.currencies contém ids duplicados")


# --------------------------------------------------------------------- loader
def _apply_mapping(target: Any, data: dict[str, Any], path: str) -> None:
    """Copia campos de `data` para o dataclass `target`, recusando chave desconhecida."""
    if not is_dataclass(target):
        raise ConfigError(f"{path}: esperado objeto")
    known = {f.name for f in fields(target)}
    for key, value in data.items():
        if key not in known:
            raise ConfigError(f"{path}.{key}: campo desconhecido (conhecidos: {', '.join(sorted(known))})")
        cur = getattr(target, key)
        if isinstance(value, dict) and is_dataclass(cur):
            _apply_mapping(cur, value, f"{path}.{key}")
        else:
            setattr(target, key, value)


def find_config_file(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise ConfigError(f"arquivo de config não encontrado: {p}")
        return p
    env = os.environ.get("ARBDESK_CONFIG")
    if env:
        p = Path(env)
        if not p.exists():
            raise ConfigError(f"ARBDESK_CONFIG aponta para arquivo inexistente: {p}")
        return p
    for name in CONFIG_FILENAMES:
        p = Path(name)
        if p.exists():
            return p
    return None


def load_config(path: str | None = None, overrides: dict[str, Any] | None = None) -> Config:
    cfg = Config()
    file_path = find_config_file(path)
    if file_path is not None:
        with file_path.open("rb") as fh:
            raw = tomllib.load(fh)
        for section in ("api", "trading", "universe", "alerts", "storage"):
            if section in raw:
                if not isinstance(raw[section], dict):
                    raise ConfigError(f"{section}: precisa ser uma tabela")
                _apply_mapping(getattr(cfg, section), raw[section], section)
        if "pairs" in raw:
            pairs_raw = raw["pairs"]
            if not isinstance(pairs_raw, list):
                raise ConfigError("pairs: precisa ser uma lista de tabelas")
            pairs: list[PairConfig] = []
            for i, entry in enumerate(pairs_raw):
                if not isinstance(entry, dict):
                    raise ConfigError(f"pairs[{i}]: precisa ser uma tabela")
                if "base" not in entry or "quote" not in entry:
                    raise ConfigError(f"pairs[{i}]: campos obrigatórios 'base' e 'quote'")
                p = PairConfig(base=str(entry["base"]), quote=str(entry["quote"]))
                _apply_mapping(p, {k: v for k, v in entry.items() if k not in ("base", "quote")}, f"pairs[{i}]")
                pairs.append(p)
            cfg.pairs = pairs
        if "verbose" in raw:
            cfg.verbose = bool(raw["verbose"])

    # segredos por ambiente, nunca no arquivo versionado
    cfg.alerts.telegram_token = os.environ.get("ARBDESK_TELEGRAM_TOKEN", cfg.alerts.telegram_token)
    cfg.alerts.telegram_chat_id = os.environ.get("ARBDESK_TELEGRAM_CHAT_ID", cfg.alerts.telegram_chat_id)
    cfg.alerts.webhook_url = os.environ.get("ARBDESK_WEBHOOK_URL", cfg.alerts.webhook_url)

    if overrides:
        _apply_overrides(cfg, overrides)
    cfg.validate()
    return cfg


def _apply_overrides(cfg: Config, overrides: dict[str, Any]) -> None:
    """Overrides de CLI no formato 'secao.campo' ou 'campo' (secao inferida)."""
    sections = {s: getattr(cfg, s) for s in ("api", "trading", "universe", "alerts", "storage")}
    for dotted, value in overrides.items():
        if value is None:
            continue
        if "." in dotted:
            section, key = dotted.split(".", 1)
        else:
            section = next((s for s, obj in sections.items() if key_matches(obj, dotted)), None)
            key = dotted
            if section is None:
                raise ConfigError(f"override '{dotted}': campo não existe em nenhuma seção")
        obj = sections.get(section)
        if obj is None:
            raise ConfigError(f"override '{dotted}': seção '{section}' desconhecida")
        _apply_mapping(obj, {key: value}, section)


def key_matches(obj: Any, key: str) -> bool:
    return key in {f.name for f in fields(obj)}


def config_to_dict(cfg: Config) -> dict[str, Any]:
    out = dataclasses.asdict(cfg)
    return out
