"""Shared 429 skip window for pipeline providers.

Command owns the circuit. A job asks before calling a provider. If Command is
unreachable, this process keeps a local skip so one worker still backs off.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from typing import Any

log = logging.getLogger(__name__)

SKIP_SECONDS = 15 * 60
PROBE_SECONDS = 120.0

_LOCK = threading.Lock()
_time = time.time
_BOUND: dict[str, str] = {}
_LOCAL: dict[str, dict[str, Any]] = {}


def bind_command(
    *,
    allow_url: str = "",
    trip_url: str = "",
    recover_url: str = "",
    token: str = "",
    worker_id: str = "",
) -> None:
    _BOUND["allow_url"] = (allow_url or "").strip()
    _BOUND["trip_url"] = (trip_url or "").strip()
    _BOUND["recover_url"] = (recover_url or "").strip()
    _BOUND["token"] = (token or "").strip()
    _BOUND["worker_id"] = (worker_id or "").strip()


def reset_local() -> None:
    with _LOCK:
        _LOCAL.clear()


def _cid(provider: str, model: str, api_key: str) -> str:
    digest = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:24]
    slug = (provider or "").strip().lower() or "unknown"
    name = (model or "").strip().lower() or "unknown"
    return f"{slug}:{digest}:{name}"


def _command_post(url: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    token = _BOUND.get("token") or ""
    worker_id = _BOUND.get("worker_id") or ""
    if not url or not token or not worker_id:
        return None
    try:
        import httpx

        with httpx.Client(timeout=10.0) as client:
            response = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Worker-Id": worker_id,
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        if response.status_code >= 400:
            log.warning("Command LLM circuit returned %s; using the local skip", response.status_code)
            return None
        body = response.json()
        return body if isinstance(body, dict) else None
    except Exception as exc:
        log.warning("Command LLM circuit unreachable (%s); using the local skip", exc)
        return None


def _local_allow(provider: str, model: str, api_key: str) -> dict[str, Any]:
    cid = _cid(provider, model, api_key)
    now = float(_time())
    worker = _BOUND.get("worker_id") or "local"
    with _LOCK:
        row = _LOCAL.get(cid)
        if not row or row.get("state") == "closed":
            return {"allowed": True, "probe": False, "state": "closed", "reason": ""}
        if row.get("state") == "open" and now < float(row.get("skip_until") or 0):
            return {
                "allowed": False,
                "probe": False,
                "state": "open",
                "skip_until": row.get("skip_until"),
                "reason": "Provider skipped for 15 minutes after HTTP 429.",
            }
        if (
            row.get("state") == "probing"
            and now < float(row.get("probe_until") or 0)
            and row.get("probe_worker") not in {"", worker}
        ):
            return {
                "allowed": False,
                "probe": False,
                "state": "probing",
                "reason": "Provider is being probed after a 429 cooldown.",
            }
        row["state"] = "probing"
        row["probe_worker"] = worker
        row["probe_until"] = now + PROBE_SECONDS
        _LOCAL[cid] = row
        return {
            "allowed": True,
            "probe": True,
            "state": "probing",
            "reason": "Probing the provider after the 15-minute 429 skip.",
        }


def allow(*, provider: str, model: str, api_key: str) -> dict[str, Any]:
    remote = _command_post(
        _BOUND.get("allow_url") or "",
        {"provider": provider, "model": model, "api_key": api_key},
    )
    if remote is not None and "allowed" in remote:
        return remote
    return _local_allow(provider, model, api_key)


def trip(*, provider: str, model: str, api_key: str) -> None:
    remote = _command_post(
        _BOUND.get("trip_url") or "",
        {"provider": provider, "model": model, "api_key": api_key},
    )
    if remote is not None:
        return
    cid = _cid(provider, model, api_key)
    now = float(_time())
    with _LOCK:
        prior = _LOCAL.get(cid) or {}
        _LOCAL[cid] = {
            "state": "open",
            "skip_until": now + SKIP_SECONDS,
            "probe_worker": "",
            "probe_until": 0.0,
            "trips": int(prior.get("trips") or 0) + 1,
        }


def recover(*, provider: str, model: str, api_key: str) -> None:
    remote = _command_post(
        _BOUND.get("recover_url") or "",
        {"provider": provider, "model": model, "api_key": api_key},
    )
    if remote is not None:
        return
    cid = _cid(provider, model, api_key)
    with _LOCK:
        _LOCAL[cid] = {
            "state": "closed",
            "skip_until": 0.0,
            "probe_worker": "",
            "probe_until": 0.0,
            "trips": 0,
        }
