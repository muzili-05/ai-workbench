"""Concurrent pooled alert aggregation for Prometheus v1 and Alertmanager v2 sources."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

import httpx

from workbench.config import AlertSourceSettings

MAX_ALERT_RESPONSE_BYTES = 2 * 1024 * 1024

_SEVERITY_RANK: dict[str, int] = {
    "critical": 0,
    "p0": 0,
    "high": 1,
    "p1": 1,
    "warning": 2,
    "medium": 2,
    "p2": 2,
    "info": 3,
    "low": 3,
}


def _empty_str_map() -> dict[str, str]:
    return {}


@dataclass(frozen=True, slots=True)
class ActiveAlert:
    fingerprint: str
    source_id: str
    source_type: str
    name: str
    severity: str
    status: str
    service: str | None
    summary: str
    labels: dict[str, str] = field(default_factory=_empty_str_map)
    annotations: dict[str, str] = field(default_factory=_empty_str_map)
    starts_at: str | None = None
    generator_url: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "sourceId": self.source_id,
            "sourceType": self.source_type,
            "name": self.name,
            "severity": self.severity,
            "status": self.status,
            "service": self.service,
            "summary": self.summary,
            "labels": dict(self.labels),
            "annotations": dict(self.annotations),
            "startsAt": self.starts_at,
            "generatorUrl": self.generator_url,
        }


@dataclass(frozen=True, slots=True)
class AlertFetchResult:
    alerts: tuple[ActiveAlert, ...]
    warnings: tuple[str, ...]


class AlertProvider(Protocol):
    async def fetch_active_alerts(self) -> AlertFetchResult: ...

    async def close(self) -> None: ...


class HttpAlertProvider:
    """Pooled async HTTP client polling Prometheus v1 & Alertmanager v2 sources concurrently."""

    def __init__(
        self,
        sources: Sequence[AlertSourceSettings],
        *,
        timeout_seconds: float = 5.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._sources = tuple(sources)
        self._timeout_seconds = timeout_seconds
        self._owns_client = http_client is None
        self._client: httpx.AsyncClient | None = http_client

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            connect_timeout = min(self._timeout_seconds, 5.0)
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_seconds, connect=connect_timeout),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def fetch_active_alerts(self) -> AlertFetchResult:
        configured = [src for src in self._sources if src.alerts_api.strip()]
        if not configured:
            return AlertFetchResult(alerts=(), warnings=())

        client = await self._get_client()
        results = await asyncio.gather(
            *(self._fetch_single_source(client, source) for source in configured),
            return_exceptions=True,
        )

        collected: list[ActiveAlert] = []
        warnings: list[str] = []
        seen: set[tuple[str, str]] = set()
        for source, outcome in zip(configured, results, strict=True):
            if isinstance(outcome, BaseException):
                warnings.append(_safe_source_warning(source, outcome))
                continue
            for alert in outcome:
                key = (alert.source_id, alert.fingerprint)
                if key not in seen:
                    seen.add(key)
                    collected.append(alert)

        collected.sort(
            key=lambda item: (
                _SEVERITY_RANK.get(item.severity.lower(), 99),
                item.name.lower(),
                item.fingerprint,
            )
        )
        return AlertFetchResult(alerts=tuple(collected), warnings=tuple(warnings))

    async def _fetch_single_source(
        self,
        client: httpx.AsyncClient,
        source: AlertSourceSettings,
    ) -> list[ActiveAlert]:
        parsed_url = urlsplit(source.alerts_api.strip())
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
            raise ValueError("invalid_alert_source_url")

        auth: httpx.BasicAuth | None = None
        if source.username or source.password:
            auth = httpx.BasicAuth(username=source.username, password=source.password)

        async def _do_request() -> bytes:
            async with client.stream("GET", source.alerts_api, auth=auth) as response:
                response.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for piece in response.aiter_bytes():
                    total += len(piece)
                    if total > MAX_ALERT_RESPONSE_BYTES:
                        raise ValueError("response_too_large")
                    chunks.append(piece)
                return b"".join(chunks)

        raw_bytes = await asyncio.wait_for(_do_request(), timeout=self._timeout_seconds)
        payload: Any = json.loads(raw_bytes.decode("utf-8"))
        if source.type == "prometheus-v1":
            return _parse_prometheus_v1(source, payload)
        if source.type == "alertmanager-v2":
            return _parse_alertmanager_v2(source, payload)
        raise ValueError("unsupported_source_type")


def _safe_source_warning(source: AlertSourceSettings, exc: BaseException) -> str:
    """Return a credential-safe warning that never echoes raw URLs, queries, or upstream bodies."""
    if isinstance(exc, httpx.HTTPStatusError):
        reason = f"HTTP {exc.response.status_code}"
    elif isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)):
        reason = "request_timeout"
    elif isinstance(exc, httpx.HTTPError):
        reason = "network_error"
    elif isinstance(exc, ValueError) and str(exc) in {
        "invalid_alert_source_url",
        "response_too_large",
        "unsupported_source_type",
    }:
        reason = str(exc)
    elif isinstance(exc, json.JSONDecodeError):
        reason = "invalid_json"
    else:
        reason = exc.__class__.__name__
    return f"Alert source '{source.id}' ({source.type}) failed: {reason}"


def _parse_prometheus_v1(source: AlertSourceSettings, payload: Any) -> list[ActiveAlert]:
    if not isinstance(payload, Mapping):
        raise ValueError("Invalid Prometheus v1 alerts response: root must be JSON object.")
    root = cast(Mapping[str, Any], payload)
    status = str(root.get("status", ""))
    if status != "success":
        raise ValueError(f"Prometheus v1 alerts returned non-success status '{status}'.")
    data = root.get("data")
    if not isinstance(data, Mapping):
        return []
    raw_alerts = cast(Mapping[str, Any], data).get("alerts", [])
    if not isinstance(raw_alerts, list):
        return []

    parsed: list[ActiveAlert] = []
    for item in cast(list[Any], raw_alerts):
        if not isinstance(item, Mapping):
            continue
        entry = cast(Mapping[str, Any], item)
        state = str(entry.get("state") or "firing").lower()
        if state not in {"firing", "pending", "active"}:
            continue
        labels = _coerce_str_map(entry.get("labels"))
        annotations = _coerce_str_map(entry.get("annotations"))
        parsed.append(
            ActiveAlert(
                fingerprint=_compute_fingerprint(None, labels),
                source_id=source.id,
                source_type=source.type,
                name=labels.get("alertname") or "UnnamedAlert",
                severity=(labels.get("severity") or "warning").lower(),
                status=state,
                service=_extract_service(labels),
                summary=_extract_summary(labels, annotations),
                labels=labels,
                annotations=annotations,
                starts_at=_optional_str(entry.get("activeAt")),
                generator_url=_optional_str(entry.get("generatorURL")),
            )
        )
    return parsed


def _parse_alertmanager_v2(source: AlertSourceSettings, payload: Any) -> list[ActiveAlert]:
    if not isinstance(payload, list):
        raise ValueError("Invalid Alertmanager v2 alerts response: root must be JSON array.")

    parsed: list[ActiveAlert] = []
    for item in cast(list[Any], payload):
        if not isinstance(item, Mapping):
            continue
        entry = cast(Mapping[str, Any], item)
        status_obj = entry.get("status")
        state = "active"
        if isinstance(status_obj, Mapping):
            state = str(cast(Mapping[str, Any], status_obj).get("state") or "active").lower()
        if state in {"suppressed", "inhibited", "resolved"}:
            continue
        labels = _coerce_str_map(entry.get("labels"))
        annotations = _coerce_str_map(entry.get("annotations"))
        parsed.append(
            ActiveAlert(
                fingerprint=_compute_fingerprint(_optional_str(entry.get("fingerprint")), labels),
                source_id=source.id,
                source_type=source.type,
                name=labels.get("alertname") or "UnnamedAlert",
                severity=(labels.get("severity") or "warning").lower(),
                status=state,
                service=_extract_service(labels),
                summary=_extract_summary(labels, annotations),
                labels=labels,
                annotations=annotations,
                starts_at=_optional_str(entry.get("startsAt")),
                generator_url=_optional_str(entry.get("generatorURL")),
            )
        )
    return parsed


def _coerce_str_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in cast(Mapping[Any, Any], raw).items()}


def _optional_str(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _extract_service(labels: Mapping[str, str]) -> str | None:
    for key in ("service", "app", "application", "job", "deployment", "namespace"):
        val = labels.get(key)
        if val:
            return val
    return None


def _extract_summary(labels: Mapping[str, str], annotations: Mapping[str, str]) -> str:
    for key in ("summary", "description", "message"):
        val = annotations.get(key)
        if val:
            return val[:500]
    name = labels.get("alertname", "Alert")
    svc = _extract_service(labels)
    return f"{name} ({svc})" if svc else name


def _compute_fingerprint(explicit: str | None, labels: Mapping[str, str]) -> str:
    if explicit:
        return explicit[:128]
    canonical = json.dumps(sorted(labels.items()), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
