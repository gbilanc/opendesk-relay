"""
REST API endpoints for the relay server dashboard.

Authentication
--------------
- Dashboard web UI uses HTTP Basic Auth (admin credentials from config)
- Programmatic API uses Bearer token (api_token from config)
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer

from relay_server.monitoring.metrics import MetricsCollector, render_metrics
from relay_server.server import RelayServer

# ---------------------------------------------------------------------------
# Auth schemes
# ---------------------------------------------------------------------------

_basic = HTTPBasic(auto_error=False)
_bearer = HTTPBearer(auto_error=False)

router = APIRouter()


def _check_auth(
    request: Request,
    basic: HTTPBasicCredentials | None = Depends(_basic),
    bearer: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    """Check authentication for API requests.

    Accepts either:
    - Basic auth with admin credentials (for web dashboard)
    - Bearer token with configured API token (for programmatic access)
    """
    server: RelayServer = request.app.state.server
    config = server.config

    # If auth is disabled, allow all
    if not config.auth.enabled:
        return

    # Try bearer token first
    if bearer is not None:
        token = bearer.credentials
        if server.auth.verify_api_token(token):
            return
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API token")

    # Try basic auth
    if basic is not None:
        username = basic.username
        password = basic.password
        if username == config.admin.username and config.admin.password_hash:
            from relay_server.auth import verify_password
            if verify_password(password, config.admin.password_hash):
                return
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    # No auth provided
    # No WWW-Authenticate header on purpose: sending it makes the browser
    # pop up its native basic-auth dialog. The dashboard handles login
    # itself via the login overlay in the static UI.
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
    )


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _get_server(request: Request) -> RelayServer:
    return request.app.state.server


def _is_live(peer: Any) -> bool:
    """Whether ``peer`` still has a usable socket (``None`` in tests)."""
    writer = getattr(peer, "writer", None)
    return writer is None or not writer.is_closing()


def _session_is_live(server: RelayServer, state: Any) -> bool:
    """A session is live only while its host peer is connected."""
    host = server._peers.get(state.host_peer_id)
    return host is not None and _is_live(host)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/status", summary="Server status")
async def get_status(
    request: Request,
    _auth: None = Depends(_check_auth),
) -> dict[str, Any]:
    """Get server status information."""
    server = _get_server(request)
    collector: MetricsCollector = server.metrics

    return {
        "version": __import__("relay_server", fromlist=["__version__"]).__version__,
        "uptime_seconds": collector.uptime_seconds,
        "connections_active": sum(1 for p in server._peers.values() if _is_live(p)),
        "sessions_active": sum(
            1 for st in server._sessions.values() if _session_is_live(server, st)
        ),
        "devices_online": sum(1 for p in server._devices.values() if _is_live(p)),
        "config": {
            "relay_host": server.config.server.host,
            "relay_port": server.config.server.port,
            "admin_enabled": server.config.admin.enabled,
            "auth_enabled": server.config.auth.enabled,
        },
        "timestamp": time.time(),
    }


@router.get("/peers", summary="List connected peers")
async def get_peers(
    request: Request,
    _auth: None = Depends(_check_auth),
) -> list[dict[str, Any]]:
    """Get list of currently connected peers."""
    server = _get_server(request)
    now = time.time()
    peers = []
    for pid, peer in server._peers.items():
        if not _is_live(peer):
            continue
        # A host may serve several guests at once: expose them all, keeping
        # ``paired_with`` as a comma-separated list for backward compatibility.
        partners: list[str] = []
        for sid in peer.session_ids:
            sess = server.pairing.sessions.get(sid)
            if sess is None:
                continue
            if sess.host_peer_id == pid:
                partners.extend(sorted(sess.guests))
            elif pid in sess.guests and sess.host_peer_id not in partners:
                partners.append(sess.host_peer_id)
        if not partners and peer.paired_peer_id:
            partners = [peer.paired_peer_id]
        peers.append({
            "peer_id": pid,
            "device_id": peer.device_id or "",
            "device_name": peer.device_name or "",
            "session_id": peer.session_id,
            "session_ids": sorted(peer.session_ids),
            "paired_with": partners[0] if partners else "",
            "paired_with_list": partners,
            "authenticated": peer.authenticated,
            "connected_seconds": round(now - peer.last_activity),
            "address": str(peer.writer.get_extra_info("peername", ("?", 0)))
            if peer.writer is not None else "?",
        })
    return peers


@router.get("/sessions", summary="List active sessions")
async def get_sessions(
    request: Request,
    _auth: None = Depends(_check_auth),
) -> list[dict[str, Any]]:
    """Get list of active sessions."""
    server = _get_server(request)
    sessions = []
    for sid, state in server._sessions.items():
        host_peer = server._peers.get(state.host_peer_id)
        if host_peer is None or not _is_live(host_peer):
            # Host disconnected: the session is stale (the server reaps it on
            # the next cleanup tick) — don't report it as active.
            continue
        guests = []
        for gid in sorted(state.guests):
            guest = server._peers.get(gid)
            guests.append({
                "peer_id": gid,
                "device_id": guest.device_id if guest else "",
                "device_name": guest.device_name if guest else "",
                "online": guest is not None,
            })
        sessions.append({
            "session_id": sid,
            "host_peer_id": state.host_peer_id,
            "host_device_id": host_peer.device_id if host_peer else "",
            "host_device_name": host_peer.device_name if host_peer else "?",
            "host_online": host_peer is not None,
            "guests": guests,
            "guests_count": len(guests),
            "created_at": state.created_at,
        })
    return sessions


@router.get("/devices", summary="List registered devices")
async def get_devices(
    request: Request,
    _auth: None = Depends(_check_auth),
) -> list[dict[str, Any]]:
    """Get list of known devices (online + offline)."""
    server = _get_server(request)
    now = time.time()
    devices = []
    for did, peer in server._devices.items():
        online = peer.writer is not None and not peer.writer.is_closing()
        devices.append({
            "device_id": did,
            "device_name": peer.device_name or did[:8],
            "session_id": peer.session_id,
            "session_ids": sorted(peer.session_ids),
            "online": online,
            "last_seen_seconds": round(now - peer.last_activity) if online else -1,
        })
    return devices


@router.get("/metrics", summary="Detailed metrics")
async def get_metrics(
    request: Request,
    _auth: None = Depends(_check_auth),
) -> dict[str, Any]:
    """Get detailed server metrics."""
    server = _get_server(request)
    collector: MetricsCollector = server.metrics
    health = collector.gather_health()

    # Add per-peer details
    peer_count = len(server._peers)
    session_count = len(server._sessions)

    return {
        **health,
        "total_peers": peer_count,
        "total_sessions": session_count,
        "prometheus_endpoint": "/metrics",
    }


@router.delete("/peers/{peer_id}", summary="Disconnect a peer")
async def disconnect_peer(
    peer_id: str,
    request: Request,
    _auth: None = Depends(_check_auth),
) -> dict[str, Any]:
    """Disconnect a specific peer by ID."""
    server = _get_server(request)

    peer = server._peers.get(peer_id)
    if peer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Peer {peer_id} not found")

    try:
        peer.writer.close()
    except Exception:
        pass
    server._remove_peer(peer_id)

    return {"status": "ok", "message": f"Peer {peer_id} disconnected"}


@router.post("/config/reload", summary="Reload configuration")
async def reload_config(
    request: Request,
    _auth: None = Depends(_check_auth),
) -> dict[str, Any]:
    """Hot-reload runtime-safe settings from the config file.

    Applies: logging level, IP whitelist/blacklist and relay message-size
    limits. Socket settings (host/port/TLS) and dashboard settings require
    a restart — any change to those is reported in ``ignored``.
    """
    server = _get_server(request)
    old = server.config
    source = old.source_path
    if not source:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Server was started without a config file; nothing to reload",
        )

    from relay_server.config import load_config

    try:
        new_config = load_config(source)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to load config file: {e}",
        ) from e

    ignored: list[str] = []

    # Runtime-safe: logging level
    if new_config.logging.level != old.logging.level:
        import logging
        level = getattr(logging, new_config.logging.level.upper(), None)
        if isinstance(level, int):
            logging.getLogger().setLevel(level)
            ignored.append("logging: level applied without file/format changes")
        else:
            ignored.append(f"logging.level: invalid value {new_config.logging.level!r}")

    # Runtime-safe: IP access rules
    if (new_config.auth.whitelist_ips != old.auth.whitelist_ips
            or new_config.auth.blacklist_ips != old.auth.blacklist_ips):
        server.auth.configure_ip_rules(
            whitelist=new_config.auth.whitelist_ips,
            blacklist=new_config.auth.blacklist_ips,
        )

    # Runtime-safe: relay limits
    if new_config.relay.max_message_size != old.relay.max_message_size:
        server._max_message_size = new_config.relay.max_message_size
    if (new_config.relay.pre_auth_max_message_size
            != old.relay.pre_auth_max_message_size):
        server._pre_auth_max_message_size = min(
            new_config.relay.pre_auth_max_message_size,
            server._max_message_size,
        )

    # Structural settings require restart
    for section, sub in (("server", ["host", "port", "tls_cert", "tls_key",
                                     "tls_min_version", "tls_ciphers",
                                     "tls_auto_detect"]),
                         ("admin", ["enabled", "web_host", "web_port",
                                     "username", "password_hash", "api_token"]),
                         ("relay", ["ping_interval", "peer_timeout"])):
        old_dict = getattr(old, section).__dict__
        new_dict = getattr(new_config, section).__dict__
        for key in sub:
            if old_dict.get(key) != new_dict.get(key):
                ignored.append(f"{section}.{key} (restart required)")

    new_config.source_path = source
    server.config = new_config
    server._apply_ip_rules()

    return {
        "status": "ok",
        "reloaded_from": source,
        "ignored": ignored,
    }
