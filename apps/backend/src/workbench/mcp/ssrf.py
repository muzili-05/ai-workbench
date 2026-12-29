"""Async SSRF URL validation for user-configured MCP endpoints."""

from __future__ import annotations

import asyncio
import ipaddress
import posixpath
import socket
from collections.abc import Awaitable, Callable, Sequence
from urllib.parse import SplitResult, urlsplit

from workbench.errors import AppError

HostnameResolver = Callable[[str, int], Awaitable[Sequence[str]]]


async def default_hostname_resolver(hostname: str, port: int) -> list[str]:
    """Resolve hostname off the event loop via socket.getaddrinfo."""
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            hostname,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"MCP hostname '{hostname}' could not be resolved.",
        ) from exc

    addresses: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = str(sockaddr[0])
        if ip_str not in addresses:
            addresses.append(ip_str)
    return addresses


async def validate_mcp_url(
    url: str,
    *,
    allow_local_allowlist: Sequence[str] = (),
    resolver: HostnameResolver = default_hostname_resolver,
) -> str:
    """Validate an MCP URL against scheme, credential, and SSRF private-network rules."""
    normalized = url.strip()
    if not normalized or len(normalized) > 512:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "MCP URL is empty or too long.")

    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"}:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "MCP URL must use http or https.")
    if not parsed.hostname:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "MCP URL must include a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "MCP URL must not embed credentials; use connection headers instead.",
        )
    if _has_ambiguous_path(parsed.path):
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "MCP URL contains disallowed path traversal or encoded path delimiters.",
        )
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "MCP URL contains an invalid port.") from exc

    if _is_allowlisted(parsed, parsed.hostname.lower(), port, allow_local_allowlist):
        return normalized

    hostname = parsed.hostname.lower()
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".local"):
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Local or private MCP endpoints are blocked unless explicitly allowlisted.",
        )

    literal_ip = _parse_ip(hostname)
    if literal_ip is not None:
        _assert_global_ip(literal_ip)
        return normalized

    resolved_ips = await resolver(hostname, port)
    if not resolved_ips:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"MCP hostname '{hostname}' resolved to no IP addresses.",
        )
    for ip_str in resolved_ips:
        ip_obj = _parse_ip(ip_str)
        if ip_obj is None:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "MCP hostname resolved to an invalid IP address.",
            )
        _assert_global_ip(ip_obj)
    return normalized


def _has_ambiguous_path(raw_path: str) -> bool:
    """Reject backslashes, encoded slashes/dots, and dot segments before boundary checks."""
    lowered = raw_path.lower()
    if "\\" in raw_path or "%2f" in lowered or "%5c" in lowered or "%2e" in lowered:
        return True
    segments = raw_path.split("/")
    return any(seg in {".", ".."} for seg in segments)


def _normalize_url_path(raw_path: str) -> str:
    if not raw_path:
        return ""
    norm = posixpath.normpath(raw_path)
    return "" if norm == "/" else norm.rstrip("/")


def _is_allowlisted(
    parsed_url: SplitResult,
    hostname: str,
    port: int,
    allowlist: Sequence[str],
) -> bool:
    """Match allowlist strictly by normalized scheme, host, port, and canonical path boundary."""
    host_port = f"{hostname}:{port}"
    req_scheme = str(parsed_url.scheme).lower()
    req_path = _normalize_url_path(str(parsed_url.path or ""))

    for entry in allowlist:
        candidate = entry.strip()
        if not candidate:
            continue
        if not candidate.startswith(("http://", "https://")):
            if candidate.lower() == host_port:
                return True
            continue

        cand = urlsplit(candidate)
        if cand.scheme.lower() != req_scheme:
            continue
        cand_host = (cand.hostname or "").lower()
        if cand_host != hostname:
            continue
        try:
            cand_port = cand.port or (443 if cand.scheme.lower() == "https" else 80)
        except ValueError:
            continue
        if cand_port != port:
            continue

        cand_path = _normalize_url_path(cand.path)
        if not cand_path:
            return True
        if req_path == cand_path or req_path.startswith(f"{cand_path}/"):
            return True
    return False


def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = raw.strip("[]")
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _assert_global_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    ):
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "MCP URL resolves to a blocked private, loopback, or metadata IP address.",
        )
