"""
Visualization payload store.

Short-lived, in-memory store that maps opaque keys to visualization payloads.
The MCP server POSTs a payload and gets back a key; the frontend GETs
``/api/viz/{key}`` to retrieve and display it.

No persistence — payloads are ephemeral session artifacts.

Writes are internal-only: the MCP server reaches this over the Docker network
(``VIZ_API_URL=http://web-server:8000/api/viz``), never through Caddy. A
request that carries the proxy's ``X-Forwarded-For`` / ``X-Real-IP`` came in
from the internet and is refused (Caddy also refuses it at the edge). Public
writes were abused on 2026-12-08: 11.6k payloads, and ``/v/<key>`` links render
payload fields in the page. Keys are random, so a link can't be predicted or
overwritten by a payload hashing to the same short key.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

logger = logging.getLogger(__name__)

router = APIRouter()

# ---------------------------------------------------------------------------
# In-memory store with TTL
# ---------------------------------------------------------------------------

_MAX_ENTRIES = 10_000
_TTL_SECONDS = 24 * 60 * 60  # 24 hours
_MAX_PAYLOAD_BYTES = 32 * 1024  # compact payloads are ~1-5 KB
_KEY_BYTES = 8  # 16 hex chars, the most /v/{key} and GET accept
_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip")

# {key: (payload_dict, created_at_epoch)}
_store: Dict[str, tuple[Dict[str, Any], float]] = {}


def _evict_expired() -> None:
    """Remove entries older than TTL."""
    now = time.time()
    expired = [k for k, (_, ts) in _store.items() if now - ts > _TTL_SECONDS]
    for k in expired:
        del _store[k]


def _evict_lru() -> None:
    """If over capacity, drop oldest 50%."""
    if len(_store) <= _MAX_ENTRIES:
        return
    sorted_keys = sorted(_store, key=lambda k: _store[k][1])
    for k in sorted_keys[: len(sorted_keys) // 2]:
        del _store[k]


def store_payload(payload: Dict[str, Any]) -> str:
    """Store a payload and return a new random key (16 hex chars)."""
    _evict_expired()
    _evict_lru()

    key = secrets.token_hex(_KEY_BYTES)
    while key in _store:  # never overwrite an existing link
        key = secrets.token_hex(_KEY_BYTES)
    _store[key] = (payload, time.time())
    return key


def get_payload(key: str) -> Optional[Dict[str, Any]]:
    """Retrieve a payload by key, or None if expired/missing."""
    entry = _store.get(key)
    if entry is None:
        return None
    payload, ts = entry
    if time.time() - ts > _TTL_SECONDS:
        del _store[key]
        return None
    return payload


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

class VizStoreRequest(BaseModel):
    payload: Dict[str, Any]


class VizStoreResponse(BaseModel):
    key: str


@router.post("", response_model=VizStoreResponse)
def create_viz(req: VizStoreRequest, request: Request) -> VizStoreResponse:
    """Store a visualization payload and return its key (internal callers only)."""
    if any(h in request.headers for h in _PROXY_HEADERS):
        raise HTTPException(status_code=403, detail="Forbidden")
    size = len(json.dumps(req.payload, separators=(",", ":")))
    if size > _MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    key = store_payload(req.payload)
    logger.debug("Stored viz payload: key=%s", key)
    return VizStoreResponse(key=key)


@router.get("/{key}")
def get_viz(key: str) -> Dict[str, Any]:
    """Retrieve a stored visualization payload."""
    if len(key) > 16:
        raise HTTPException(status_code=400, detail="Invalid key")
    payload = get_payload(key)
    if payload is None:
        raise HTTPException(status_code=404, detail="Visualization not found or expired")
    return payload
