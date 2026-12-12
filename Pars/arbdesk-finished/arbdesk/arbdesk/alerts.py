# arbdesk/alerts.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
# Notificação de oportunidade: console, beep, Telegram e webhook genérico, com cooldown por rota.
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import AlertConfig
from .history import History
from .profit import Opportunity

log = logging.getLogger("arbdesk.alerts")


@dataclass
class AlertResult:
    route: str
    channels: list[str]
    suppressed: bool
    reason: str = ""


class Alerter:
    def __init__(self, cfg: AlertConfig, history: History | None = None):
        self.cfg = cfg
        self.history = history
        self._last: dict[str, float] = {}

    def _in_cooldown(self, route: str) -> bool:
        now = time.time()
        if self.cfg.cooldown_s <= 0:
            return False
        if route in self._last and now - self._last[route] < self.cfg.cooldown_s:
            return True
        if self.history:
            last = self.history.last_alert_ts(route)
            if last:
                age = (datetime.now(timezone.utc) - last).total_seconds()
                if age < self.cfg.cooldown_s:
                    self._last[route] = now - (self.cfg.cooldown_s - age)
                    return True
        return False

    def _mark(self, route: str, net: float = 0.0) -> None:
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

    def fire(self, opp: Opportunity, text: str | None = None) -> AlertResult:
        if opp.net < self.cfg.min_net_quote:
            return AlertResult(opp.route, [], True, f"net {opp.net:.2f} < mínimo {self.cfg.min_net_quote:.2f}")
        if self._in_cooldown(opp.route):
            return AlertResult(opp.route, [], True, f"cooldown de {self.cfg.cooldown_s}s ativo")
        body = text or default_message(opp)
        sent: list[str] = []
        if self.cfg.beep:
            if _beep():
                sent.append("beep")
        if self.cfg.telegram_token and self.cfg.telegram_chat_id:
            if self._telegram(body):
                sent.append("telegram")
        if self.cfg.webhook_url:
            if self._webhook(body, opp):
                sent.append("webhook")
        if sent:
            # só marca cooldown/histórico quando algo saiu de fato; sem canal nada foi alertado,
            # e um "alerta fantasma" suprimiria o próximo disparo real
            self._mark(opp.route, opp.net)
        return AlertResult(opp.route, sent, False)


def default_message(opp: Opportunity) -> str:
    head = f"[arbdesk] {opp.kind.upper()} {opp.route} — net {opp.net:+.2f} ({opp.roi_pct:.2f}%)"
    lines = [head,
             f"unidades {opp.units:.2f} | custo {opp.cost:.2f} | receita {opp.revenue:.2f} | "
             f"spread {opp.spread_pct:.3f}% | {opp.net_per_hour:.0f}/h"]
    if opp.risks:
        lines.append("riscos: " + "; ".join(opp.risks[:4]))
    return "\n".join(lines)


def _beep() -> bool:
    try:
        import winsound  # type: ignore
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
        return True
    except Exception:
        try:
            print("\a", end="", flush=True)
            return True
        except Exception:
            return False


def _post_json(url: str, payload: dict, timeout: float = 15.0,
               headers: dict[str, str] | None = None) -> tuple[bool, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                headers={"Content-Type": "application/json",
                                         "User-Agent": "arbdesk/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)[:120]


class AlerterWithTelegram(Alerter):
    """Nome preservado por compatibilidade: Telegram e webhook vivem na classe base."""


def make_alerter(cfg: AlertConfig, history: History | None = None) -> Alerter:
    return AlerterWithTelegram(cfg, history)
