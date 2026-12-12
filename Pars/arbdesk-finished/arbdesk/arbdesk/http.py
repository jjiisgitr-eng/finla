# arbdesk/http.py
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib (urllib)
# Cliente HTTP do Trade API: rate limiting adaptativo, retry com backoff, tratamento de 429,
# dump de resposta crua e modo replay offline.
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ApiConfig

log = logging.getLogger("arbdesk.http")

# GGG exige User-Agent identificável; sem ele o endpoint responde 403 em muitos casos.
RATE_LIMIT_RULES_RE = re.compile(r"^X-Rate-Limit-(\w+)-Limit$", re.IGNORECASE)


class ApiError(RuntimeError):
    def __init__(self, status: int, url: str, body: str, hint: str = ""):
        self.status = status
        self.url = url
        self.body = body
        self.hint = hint
        msg = f"HTTP {status} em {url}"
        if body:
            msg += f" — {body[:300]}"
        if hint:
            msg += f" | {hint}"
        super().__init__(msg)


class TokenBucket:
    """Token bucket thread-safe. rps <= 0 desativa o limite."""

    def __init__(self, rps: float, burst: int = 1):
        self.rps = rps
        self.capacity = max(1, burst)
        self.tokens = float(self.capacity)
        self.updated = time.monotonic()
        self._lock = threading.Lock()

    def set_rate(self, rps: float) -> None:
        with self._lock:
            if rps > 0 and abs(rps - self.rps) > 1e-9:
                log.debug("rate limit ajustado: %.3f -> %.3f rps", self.rps, rps)
                self.rps = rps

    def acquire(self, tokens: int = 1) -> float:
        """Bloqueia até ter crédito. Retorna os segundos dormidos."""
        if self.rps <= 0:
            return 0.0
        slept = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rps)
                self.updated = now
                if self.tokens >= tokens:
                    self.tokens -= tokens
                    return slept
                wait = (tokens - self.tokens) / self.rps
            time.sleep(min(wait, 5.0))
            slept += min(wait, 5.0)

    def penalize(self, seconds: float) -> None:
        """Esvazia o bucket por `seconds` (usado após 429)."""
        with self._lock:
            self.tokens = 0.0
            self.updated = time.monotonic() + seconds


@dataclass
class HttpResult:
    status: int
    payload: Any
    rate_limits: dict[str, dict[str, float]]
    elapsed_ms: float


class TradeClient:
    """Cliente do Trade API (PoE2 usa /api/trade2)."""

    def __init__(self, api: ApiConfig, replay_path: str | None = None):
        self.api = api
        self.base_url = api.base_url.rstrip("/")
        self._search_bucket = TokenBucket(api.requests_per_second, api.burst)
        self._fetch_bucket = TokenBucket(api.fetch_requests_per_second, max(1, api.burst))
        self._data_bucket = TokenBucket(min(api.requests_per_second, 1.0), api.burst)
        self.replay: dict[str, Any] | None = None
        self.replay_hits: list[str] = []
        if replay_path or api.offline_replay:
            p = Path(replay_path or api.offline_replay)
            if not p.exists():
                raise ApiError(0, str(p), "", "arquivo de replay não encontrado")
            self.replay = json.loads(p.read_text(encoding="utf-8"))
            log.info("modo replay ativo: %s", p)
        self.calls = 0
        self.errors = 0

    # ------------------------------------------------------------------ core
    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.api.user_agent,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.pathofexile.com/trade2/",
        }

    def _opener(self) -> urllib.request.OpenerDirector:
        return urllib.request.build_opener(urllib.request.HTTPSHandler(), urllib.request.HTTPHandler())

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                params: dict[str, str] | None = None, bucket: str = "search") -> HttpResult:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        key = f"{method} {path.split('?')[0]}"

        if self.replay is not None:
            return self._replay_response(method, path, params, key, payload)

        buckets = {"search": self._search_bucket, "fetch": self._fetch_bucket, "data": self._data_bucket}
        limiter = buckets.get(bucket, self._search_bucket)

        data = None
        headers = self._headers()
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        last_err: Exception | None = None
        for attempt in range(self.api.retries + 1):
            limiter.acquire()
            started = time.monotonic()
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener().open(req, timeout=self.api.timeout_s) as resp:
                    body = resp.read().decode("utf-8", "replace")
                    elapsed = (time.monotonic() - started) * 1000
                    self.calls += 1
                    limits = self._learn_rate_limits(resp.headers, bucket)
                    parsed = self._parse_json(body, url)
                    self._maybe_dump(key, body)
                    return HttpResult(resp.status, parsed, limits, elapsed)
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", "replace")
                except Exception:  # corpo de erro pode ser inacessível
                    pass
                self.errors += 1
                if exc.code == 429:
                    wait = self._retry_after(exc, body)
                    log.warning("429 rate-limited; aguardando %.1fs (%s)", wait, key)
                    limiter.penalize(wait)
                    time.sleep(wait)
                    last_err = exc
                    continue
                if exc.code in (500, 502, 503, 504) and attempt < self.api.retries:
                    wait = 2.0 * (attempt + 1)
                    log.warning("HTTP %s; retry em %.1fs (%s)", exc.code, wait, key)
                    time.sleep(wait)
                    last_err = exc
                    continue
                raise ApiError(exc.code, url, body, self._hint_for(exc.code, body)) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self.errors += 1
                last_err = exc
                if attempt < self.api.retries:
                    wait = 1.5 * (attempt + 1)
                    log.warning("falha de rede (%s); retry em %.1fs", exc, wait)
                    time.sleep(wait)
                    continue
                raise ApiError(0, url, str(exc),
                               "sem conectividade ou DNS/bloqueio local; confira --base-url e o proxy") from exc
        raise ApiError(0, url, str(last_err), "tentativas esgotadas")

    def _retry_after(self, exc: urllib.error.HTTPError, body: str) -> float:
        raw = exc.headers.get("Retry-After") if exc.headers else None
        if raw:
            try:
                return max(0.5, float(raw))
            except ValueError:
                pass
        # headers de rate limit do trade API: X-Rate-Limit-<rule>-Reset (segundos)
        if exc.headers:
            resets = [float(v) for k, v in exc.headers.items()
                      if k.lower().startswith("x-rate-limit-") and k.lower().endswith("-reset")
                      and _is_float(v)]
            if resets:
                return max(0.5, min(resets) + 0.25)
        if "429" in body or "rate" in body.lower():
            return 5.0
        return 2.0

    def _learn_rate_limits(self, headers: Any, bucket: str) -> dict[str, dict[str, float]]:
        """Aprende o limite real anunciado pelos headers e ajusta o bucket correspondente."""
        found: dict[str, dict[str, float]] = {}
        if headers is None:
            return found
        items = list(headers.items())
        for name, value in items:
            m = RATE_LIMIT_RULES_RE.match(name)
            if not m:
                continue
            rule = m.group(1)
            entry: dict[str, float] = {}
            for suffix in ("Limit", "Remaining", "Reset"):
                v = headers.get(f"X-Rate-Limit-{rule}-{suffix}")
                if v is not None and _is_float(v):
                    entry[suffix.lower()] = float(v)
            # X-Rate-Limit-<rule>-Limit costuma vir como "N:M" (N chamadas em M segundos)
            if entry.get("limit", 0) == 0:
                raw_limit = headers.get(f"X-Rate-Limit-{rule}-Limit") or ""
                nm = re.match(r"^\s*(\d+)\s*:\s*(\d+)\s*$", str(raw_limit))
                if nm:
                    n, msecs = float(nm.group(1)), float(nm.group(2))
                    if msecs > 0:
                        entry["limit"] = n
                        entry["window"] = msecs
                        entry["rps"] = n / msecs
            if entry:
                found[rule] = entry
        rps_values = [e["rps"] for e in found.values() if e.get("rps")]
        if rps_values:
            announced = min(rps_values)
            # 10% de folga sobre o anunciado; nunca acelera acima do configurado
            target = announced * 0.9
            bucket_obj = {"search": self._search_bucket, "fetch": self._fetch_bucket,
                          "data": self._data_bucket}.get(bucket)
            if bucket_obj is not None:
                bucket_obj.set_rate(min(target, bucket_obj.rps if bucket_obj.rps > 0 else target))
            log.debug("rate limit anunciado %s rps (regra %s)", announced, list(found))
        return found

    def _hint_for(self, status: int, body: str) -> str:
        if status == 403:
            return ("403: Cloudflare/WAF bloqueou a origem ou o User-Agent. Defina api.user_agent no "
                    "formato 'nome-app/versao (contact: seu@email)' e rode de IP residencial.")
        if status == 404:
            return ("404: endpoint ou liga inválidos. Rode `arbdesk leagues` e confira api.base_url "
                    "(PoE2 = /api/trade2, PoE1 = /api/trade).")
        if status == 400:
            return f"400: payload recusado pelo servidor. Corpo: {body[:200]}"
        return ""

    def _parse_json(self, body: str, url: str) -> Any:
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            snippet = body[:200].replace("\n", " ")
            if "Just a moment" in body or "cf-browser-verification" in body:
                raise ApiError(0, url, snippet,
                               "resposta é um desafio Cloudflare (HTML), não JSON. Rode de outra rede/IP "
                               "ou use --replay com um dump capturado no navegador.") from exc
            raise ApiError(0, url, snippet, "resposta não é JSON válido") from exc

    def _maybe_dump(self, key: str, body: str) -> None:
        if not self.api.raw_dump_dir:
            return
        d = Path(self.api.raw_dump_dir)
        d.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)[:80]
        out = d / f"{int(time.time() * 1000)}_{safe}.json"
        out.write_text(body, encoding="utf-8")

    # --------------------------------------------------------------- replay
    def _replay_response(self, method: str, path: str, params: dict[str, str] | None, key: str,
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
            candidates.insert(0, body_key)
        for cand in candidates:
            if cand in responses:
                self.replay_hits.append(cand)
                status, body = _unwrap_envelope(responses[cand])
                self.calls += 1
                return HttpResult(status, body, {}, 0.0)
        # correspondência por prefixo: a chave do fixture funciona como padrão
        # (útil para /fetch/<ids> e /exchange/<liga>, que variam a cada chamada)
        request_keys = [f"{method} {path}"]
        if params:
            request_keys.append(f"{method} {path}?{urllib.parse.urlencode(params)}")
        best: str | None = None
        for k in responses:
            for rk in request_keys:
                if rk.startswith(k) and (best is None or len(k) > len(best)):
                    best = k
        if best is not None:
            self.replay_hits.append(best)
            status, body = _unwrap_envelope(responses[best])
            self.calls += 1
            return HttpResult(status, body, {}, 0.0)
        raise ApiError(404, f"replay:{key}", "",
                       f"fixture sem resposta para '{key}'. Adicione a chave no JSON de replay. "
                       f"Chaves disponíveis: {', '.join(sorted(responses))}")


    # ------------------------------------------------------------- endpoints
    def get_data(self, path: str) -> Any:
        return self.request("GET", f"data/{path}", bucket="data").payload

    def exchange_search(self, league: str, have: list[str], want: list[str],
                        online_only: bool = True, sort: str = "asc") -> Any:
        payload = {
            "exchange": {
                "status": {"option": "online" if online_only else "any"},
                "have": list(have),
                "want": list(want),
            },
            "sort": {"price": sort},
        }
        return self.request("POST", f"exchange/{urllib.parse.quote(league)}", payload=payload,
                            bucket="search").payload

    def fetch_listings(self, ids: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        size = max(1, self.api.max_ids_per_fetch)
        for i in range(0, len(ids), size):
            batch = ids[i:i + size]
            res = self.request("GET", f"fetch/{','.join(batch)}", bucket="fetch").payload
            result = res.get("result") if isinstance(res, dict) else None
            if not isinstance(result, list):
                raise ApiError(200, f"fetch/{','.join(batch)}", json.dumps(res)[:200],
                               "resposta de /fetch sem 'result' em lista — shape inesperado")
            out.extend(r for r in result if isinstance(r, dict))
        return out


def _exchange_key(method: str, path: str, payload: dict[str, Any] | None) -> str | None:
    """`POST exchange/<liga> have=<ids> want=<ids>` — chave estável e específica por par/lado."""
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


def _is_float(v: Any) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _unwrap_envelope(entry: Any) -> tuple[int, Any]:
    """Fixture aceita duas formas: o JSON cru da resposta, ou {"status":N,"body":<json|str>}."""
    status = 200
    body = entry
    if isinstance(entry, dict) and "body" in entry:
        status = int(entry.get("status", 200))
        body = entry["body"]
    if isinstance(body, str):
        body = json.loads(body)
    return status, body
