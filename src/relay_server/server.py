"""
Core relay server for OpenDesk.

Provides TCP fallback connectivity when direct P2P (WebRTC) fails.
Peers connect to the relay, authenticate, and the relay forwards
messages between them.

Usage::

    relay-server --port 8474
    relay-server --config /path/to/config.yaml
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import time
from dataclasses import dataclass, field
from typing import Any

from relay_server.auth import RelayAuth, hash_password
from relay_server.config import Config
from relay_server.monitoring.metrics import MetricsCollector
from relay_server.pairing import PairingManager
from relay_server.protocol import Message, MessageType

logger = logging.getLogger(__name__)

#: Message types forwarded verbatim to the paired peer (AUTH handshake is
#: end-to-end between host and client; the relay only acts as a pipe).
AUTH_FORWARD_TYPES = frozenset({
    MessageType.AUTH_REQUEST,
    MessageType.AUTH_RESPONSE,
    MessageType.AUTH_OK,
    MessageType.AUTH_FAIL,
})

#: Maximum frames buffered in a peer's outgoing queue. When full, the peer is
#: considered unresponsive and disconnected instead of growing memory.
_SEND_QUEUE_MAXSIZE = 256


def _is_writable(peer: RelayPeer) -> bool:
    """Whether ``peer`` still has a usable socket (``None`` in tests)."""
    writer = peer.writer
    return writer is not None and not writer.is_closing()

# ---------------------------------------------------------------------------
# Peer state
# ---------------------------------------------------------------------------


@dataclass
class RelayPeer:
    """A peer connected to the relay server."""

    peer_id: str
    writer: asyncio.StreamWriter
    reader: asyncio.StreamReader
    session_id: str = ""
    #: Sessions this peer is part of. A host may own several sessions; a
    #: guest is normally in exactly one.
    session_ids: set[str] = field(default_factory=set)
    #: Set on the guest side: the host it is paired with.
    host_peer_id: str | None = None
    device_id: str = ""
    device_name: str = ""
    last_activity: float = field(default_factory=time.time)
    authenticated: bool = False
    #: Compat mirror of the pairing partner: on the guest side it is the
    #: host, on the host side the most recently paired guest. Multi-guest
    #: routing uses :attr:`session_ids` + :attr:`PairingManager.sessions`.
    paired_peer_id: str | None = None
    address: str = ""
    #: True once the peer has sent RELAY_REGISTER. Until then a stricter
    #: message-size limit applies.
    registered: bool = False
    #: Number of complete frames received; used to tell "idle client" apart
    #: from "client that never got its bytes through" (e.g. TLS mismatch).
    messages_received: int = 0
    #: Outgoing frames awaiting delivery, drained by a dedicated task.
    #: Decouples the receiving path from slow writers (head-of-line blocking).
    send_queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=_SEND_QUEUE_MAXSIZE))
    #: Drainer task for ``send_queue``; cancelled on peer removal.
    send_task: asyncio.Task | None = None


# ---------------------------------------------------------------------------
# Relay server
# ---------------------------------------------------------------------------


class RelayServer:
    """TCP relay server that forwards messages between peers.

    Peers connect, optionally authenticate via session ID, and are
    paired together to exchange messages.

    Parameters
    ----------
    config
        Server configuration.
    auth
        Optional authentication manager. If not provided, one is created.
    """

    def __init__(
        self,
        config: Config | None = None,
        auth: RelayAuth | None = None,
    ) -> None:
        self.config = config or Config()
        self._auth = auth or RelayAuth()

        # Apply IP access rules from config
        self._apply_ip_rules()

        self._peers: dict[str, RelayPeer] = {}
        self._peer_counter = 0  # monotonically increasing, stable peer IDs
        self.pairing = PairingManager(self)
        self._server: asyncio.AbstractServer | None = None

        # Metrics
        self.metrics = MetricsCollector()

        # Reference to optional web app
        self.web_app: Any = None

        # TLS support
        self._tls_context: Any = None
        # Peers upgraded to TLS in auto-detect mode (for metrics only)
        self._tls_peers: set = set()

        # Web dashboard (uvicorn) — tenuto per lo shutdown ordinato
        self._web_server: Any = None

        # Message-size limits (relay.max_message_size was previously ignored:
        # protocol.from_reader compared against a hardcoded module constant).
        self._max_message_size: int = self.config.relay.max_message_size
        self._pre_auth_max_message_size: int = min(
            self.config.relay.pre_auth_max_message_size,
            self.config.relay.max_message_size,
        )

    @property
    def auth(self) -> RelayAuth:
        """Return the authentication manager."""
        return self._auth

    # Compatibility views over PairingManager state. Kept as properties so
    # tests and external code can still use ``server._sessions`` etc.

    @property
    def _sessions(self) -> dict[str, Any]:
        """Session registry (session_id → SessionState)."""
        return self.pairing.sessions

    @property
    def _devices(self) -> dict[str, RelayPeer]:
        """Device registry (device_id → peer)."""
        return self.pairing.devices

    def _drop_stale_paired(self, host_peer: RelayPeer) -> bool:
        """Back-compat delegate: see :meth:`PairingManager.drop_stale_paired`."""
        return self.pairing.drop_stale_paired(host_peer)

    async def _handle_register(self, peer: RelayPeer, payload: dict) -> None:
        """Back-compat delegate: see :meth:`PairingManager.handle_register`."""
        await self.pairing.handle_register(peer, payload)

    def _apply_ip_rules(self) -> None:
        """Push the current config's IP whitelist/blacklist into auth."""
        if self.config.auth.whitelist_ips or self.config.auth.blacklist_ips:
            self._auth.configure_ip_rules(
                whitelist=self.config.auth.whitelist_ips,
                blacklist=self.config.auth.blacklist_ips,
            )
        else:
            self._auth.configure_ip_rules(whitelist=[], blacklist=[])

    # ── startup / shutdown ──────────────────────────────────────────

    async def start(self) -> None:
        """Start the relay server.

        If the web dashboard is enabled (via ``web_app``), it is started
        alongside the relay server.
        """
        # TLS support
        ssl_ctx = self._build_tls_context()
        auto_tls = bool(getattr(self.config.server, "tls_auto_detect", False))
        if ssl_ctx is not None:
            self._tls_context = ssl_ctx
            logger.info(
                "TLS enabled (cert=%s, min_version=%s, mode=%s)",
                self.config.server.tls_cert,
                self._tls_min_version_name(),
                "auto-detect" if auto_tls else "tls-only",
            )

        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.config.server.host,
            port=self.config.server.port,
            # In auto-detect mode the TLS upgrade happens per-connection inside
            # _handle_client, so the listener itself must stay plaintext.
            ssl=None if auto_tls else ssl_ctx,
        )
        addr = self._server.sockets[0].getsockname()
        proto = "TLS" if ssl_ctx else "TCP"
        logger.info(
            "Relay server listening on %s:%d (%s)",
            addr[0], addr[1], proto,
        )

        # Start periodic cleanup
        asyncio.create_task(self._cleanup_loop())

        # Start web dashboard if configured
        if self.config.admin.enabled and self.web_app:
            from relay_server.web.app import run_web_server
            self._web_server = await run_web_server(self, self.config)

        # Keep the server running
        async with self._server:
            await self._server.serve_forever()

    # ── TLS helpers ────────────────────────────────

    _TLS_VERSIONS = ("TLSv1_2", "TLSv1_3")

    def _tls_min_version_name(self) -> str:
        return self.config.server.tls_min_version

    def _build_tls_context(self) -> Any:
        """Build the server SSLContext, or ``None`` when TLS is disabled.

        The minimum accepted version is taken from ``server.tls_min_version``
        instead of relying on the OpenSSL build default.
        """
        tls_cert = self.config.server.tls_cert
        tls_key = self.config.server.tls_key
        if not (tls_cert and tls_key):
            return None

        import ssl

        min_name = (self.config.server.tls_min_version or "TLSv1_2").strip()
        if min_name not in self._TLS_VERSIONS:
            raise ValueError(
                f"server.tls_min_version must be one of {self._TLS_VERSIONS}, "
                f"got {min_name!r}"
            )

        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.minimum_version = (
            ssl.TLSVersion.TLSv1_2 if min_name == "TLSv1_2" else ssl.TLSVersion.TLSv1_3
        )
        if self.config.server.tls_ciphers:
            ctx.set_ciphers(self.config.server.tls_ciphers)
        ctx.load_cert_chain(tls_cert, tls_key)
        return ctx

    async def reload_tls(self) -> bool:
        """Reload the certificate without dropping the listener.

        ``SSLContext.load_cert_chain()`` swaps the certificate on the live
        context, so new handshakes use the renewed certificate while existing
        connections keep running. No process restart required.

        Returns
        -------
        bool
            ``True`` if the certificate was reloaded.
        """
        if self._tls_context is None:
            logger.info("reload_tls: TLS non attivo, nulla da ricaricare")
            return False

        tls_cert = self.config.server.tls_cert
        tls_key = self.config.server.tls_key
        if not (tls_cert and tls_key):
            logger.warning("reload_tls: tls_cert/tls_key non configurati")
            return False

        try:
            self._tls_context.load_cert_chain(tls_cert, tls_key)
        except Exception as exc:  # noqa: BLE001
            # Keep serving with the old certificate rather than crashing.
            logger.error("reload_tls: impossibile ricaricare %s: %s", tls_cert, exc)
            return False

        logger.info("TLS certificate reloaded from %s", tls_cert)
        return True

    async def stop(self) -> None:
        """Stop the relay server and disconnect all peers."""
        logger.info("Shutting down relay server...")

        for peer in list(self._peers.values()):
            # Stop the writer task first: a pending drain() would otherwise
            # outlive the loop and surface as an unhandled task at shutdown.
            if peer.send_task is not None and not peer.send_task.done():
                with contextlib.suppress(asyncio.QueueFull):
                    peer.send_queue.put_nowait(None)
                peer.send_task.cancel()
            try:
                peer.writer.close()
            except Exception:
                pass

        self._peers.clear()
        self._sessions.clear()
        self._devices.clear()

        # Ferma prima la dashboard: uvicorn deve chiudere il lifespan in modo
        # pulito, altrimenti alla cancellazione del task stampa un traceback.
        if self._web_server is not None:
            with contextlib.suppress(Exception):
                self._web_server.should_exit = True
            serve_task = getattr(self._web_server, "serve_task", None)
            if serve_task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(serve_task, timeout=5)
            self._web_server = None

        if self._server:
            self._server.close()
            await self._server.wait_closed()
            logger.info("Relay server stopped")

    # ── client handling ─────────────────────────────────────────────

    async def _maybe_upgrade_tls(
        self, writer: asyncio.StreamWriter, addr_str: str
    ) -> bool:
        """Peek the first bytes and upgrade to TLS if the peer is a TLS client.

        The transport is paused first so the event loop cannot consume the
        ClientHello into the StreamReader (start_tls() would lose it). The peek
        is done with MSG_PEEK on a *duplicated* fd, which shares the kernel
        receive queue without touching the transport's socket: plaintext bytes
        stay in place for legacy clients.
        """
        transport = writer.transport
        sock = writer.get_extra_info("socket")
        if sock is None or transport is None:
            return False
        transport.pause_reading()
        loop = asyncio.get_running_loop()

        def _peek() -> bytes:
            dup = sock.dup()
            dup.setblocking(True)
            try:
                deadline = time.monotonic() + 15
                while True:
                    try:
                        return dup.recv(3, socket.MSG_PEEK)
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            return b""
                        time.sleep(0.05)
                    except OSError:
                        return b""
            finally:
                dup.close()

        try:
            first = await asyncio.wait_for(
                loop.run_in_executor(None, _peek), timeout=20
            )
        except Exception:
            transport.resume_reading()
            return False
        if not first.startswith(b"\x16\x03"):
            transport.resume_reading()
            logger.debug("[%s] plaintext client (auto-detect TLS)", addr_str)
            return False
        try:
            await asyncio.wait_for(
                # server_side è dedotto automaticamente da StreamWriter
                # (la connessione è stata accettata dal server)
                writer.start_tls(self._tls_context), timeout=15
            )
        except Exception as e:
            logger.warning("[%s] TLS handshake failed: %s", addr_str, e)
            writer.close()
            return False
        logger.info("[%s] TLS upgraded (auto-detect)", addr_str)
        return True

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle an incoming peer connection."""
        addr = writer.get_extra_info("peername")
        addr_str = f"{addr[0]}:{addr[1]}" if addr else "?"

        # IP access control
        if addr:
            allowed, reason = self._auth.is_ip_allowed(addr[0])
            if not allowed:
                logger.warning("Connection rejected: %s (%s)", addr_str, reason)
                writer.close()
                return

        # Opportunistic TLS: if TLS is configured in auto-detect mode, peek
        # the first bytes; a TLS ClientHello (0x16 0x03 …) triggers a server-side
        # TLS handshake, anything else continues as plaintext (legacy clients).
        if self._tls_context is not None and getattr(
            self.config.server, "tls_auto_detect", False
        ):
            upgraded = await self._maybe_upgrade_tls(writer, addr_str)
            if upgraded:
                self._tls_peers.add(writer)

        self._peer_counter += 1
        peer_id = f"peer-{self._peer_counter}"
        peer = RelayPeer(
            peer_id=peer_id,
            writer=writer,
            reader=reader,
            address=addr_str,
        )
        self._peers[peer_id] = peer
        conn_kind = "tcp"
        if self._tls_context is not None:
            if not getattr(self.config.server, "tls_auto_detect", False):
                conn_kind = "tls"  # tls-only: listener wrapped every connection
            elif writer in self._tls_peers:
                conn_kind = "tls"
        self.metrics.on_connection(conn_kind)

        logger.info("Peer connected: %s from %s (total_peers=%d)", peer_id, addr_str, len(self._peers))

        # Dedicated writer task: keeps receive handling decoupled from a slow
        # peer's drain() (avoids head-of-line blocking on the shared loop).
        peer.send_task = asyncio.create_task(self._send_loop(peer))

        try:
            logger.debug("[%s] Entering _peer_loop", peer_id)
            await self._peer_loop(peer)
            logger.debug("[%s] _peer_loop exited normally", peer_id)
        except asyncio.IncompleteReadError:
            # A peer that closes before sending a single complete frame is the
            # typical signature of a plaintext client hitting a TLS listener:
            # the handshake fails, the socket is torn down, no frame is read.
            if peer.messages_received == 0 and self._tls_context is not None:
                logger.warning(
                    "[%s] %s closed before RELAY_REGISTER while TLS is enabled "
                    "on this port — the client probably speaks plain TCP "
                    "(disable server.tls_cert/tls_key or upgrade the client)",
                    peer_id,
                    addr_str,
                )
            else:
                logger.debug("[%s] Peer disconnected (IncompleteReadError)", peer_id)
        except ConnectionError as e:
            logger.debug("[%s] Peer disconnected (ConnectionError): %s", peer_id, e)
        except asyncio.CancelledError:
            logger.debug("[%s] Peer loop cancelled", peer_id)
        except Exception as e:
            logger.exception("[%s] ❌ Exception in _peer_loop: %s", peer_id, e)
            self.metrics.on_error(500)
        finally:
            # ``peer.peer_id`` may differ from the transient ``peer_id`` local
            # after the stable device-id rekey: always use the canonical id, a
            # mismatch here silently leaks peers, sessions and devices.
            logger.debug(
                "[%s] Entering _remove_peer from _handle_client finally block",
                peer.peer_id,
            )
            self._remove_peer(peer.peer_id, peer=peer)
            self.metrics.on_disconnection()
            logger.debug(
                "[%s] Peer fully cleaned up (total_peers=%d)",
                peer.peer_id, len(self._peers),
            )

    async def _peer_loop(self, peer: RelayPeer) -> None:
        """Main loop for an individual peer."""
        while True:
            # Until the peer registers, enforce the stricter limit. This does
            # not prevent memory growth on its own (registration carries no
            # credentials) but it does stop unregistered sockets from parking
            # megabyte-sized frames, and combined with the incremental read in
            # Message.from_reader it removes the "declare 100 MB, allocate
            # 100 MB" amplification entirely.
            max_size = (
                self._max_message_size
                if peer.registered
                else self._pre_auth_max_message_size
            )
            msg = await Message.from_reader(peer.reader, max_size=max_size)
            peer.messages_received += 1
            peer.last_activity = time.time()
            self.metrics.on_bytes_received(msg.wire_size)
            if logger.isEnabledFor(logging.DEBUG):
                # Handle both MessageType enum and raw int types
                type_name = getattr(msg.type, 'name', str(msg.type))
                type_value = msg.type.value if isinstance(msg.type, MessageType) else msg.type
                payload_preview = {
                    k: (str(v)[:80] if isinstance(v, (bytes, str)) and len(str(v)) > 80 else v)
                    for k, v in msg.payload.items()
                }
                logger.debug("[%s] ← RECV type=0x%02x (%s) payload=%s",
                             peer.peer_id, type_value, type_name, payload_preview)
            self.metrics.on_message_received(getattr(msg.type, 'name', str(msg.type)))
            await self._handle_message(peer, msg)

    async def _handle_message(self, peer: RelayPeer, msg: Message) -> None:
        """Route an incoming message appropriately."""
        msg_type = msg.type
        payload = msg.payload
        type_name = getattr(msg_type, 'name', str(msg_type))
        type_value = msg_type.value if isinstance(msg_type, MessageType) else msg_type

        logger.debug("[%s] HANDLE type=0x%02x (%s) paired_to=%s",
                     peer.peer_id, type_value, type_name, peer.paired_peer_id)

        if msg_type == MessageType.RELAY_REGISTER:
            logger.debug("[%s] → _handle_register (device_id=%s, session_id=%s, lookup=%s)",
                         peer.peer_id,
                         payload.get("device_id", ""),
                         payload.get("session_id", ""),
                         payload.get("lookup_device", ""))
            await self.pairing.handle_register(peer, payload)
        elif msg_type == MessageType.RELAY_ROUTE:
            inner = payload.get("inner_type", 0)
            try:
                inner_name = MessageType(inner).name
            except ValueError:
                inner_name = f"0x{inner:02x}"
            logger.debug("[%s] → _handle_route (inner_type=0x%02x / %s)",
                         peer.peer_id, inner, inner_name)
            await self._handle_route(peer, payload)
        elif msg_type == MessageType.PING:
            seq = payload.get("seq", 0)
            logger.debug("[%s] → PONG (seq=%d)", peer.peer_id, seq)
            await self._send(peer, Message.pong(seq))
        elif msg_type == MessageType.DISCONNECT:
            reason = payload.get("reason", "")
            logger.debug("[%s] → DISCONNECT requested: %s", peer.peer_id, reason)
            raise ConnectionError(f"Peer requested disconnect: {reason}")
        elif msg_type in AUTH_FORWARD_TYPES:
            # Forward auth handshake messages verbatim to the peer that the
            # handshake belongs to (guest → host, host → targeted guest).
            targets, error = self._resolve_targets(peer, payload)
            logger.debug("[%s] → %s forwarding to %s (error=%s)",
                         peer.peer_id, type_name,
                         [t.peer_id for t in targets], error)
            if error is not None:
                await self._send(peer, Message.error(400, error))
                self.metrics.on_error(400)
            elif not targets:
                logger.warning("[%s] %s: not paired, cannot forward", peer.peer_id, type_name)
            for target in targets:
                await self._send(target, msg)
                self.metrics.on_message_forwarded(type_name)
        else:
            targets, error = self._resolve_targets(peer, payload)
            if error is not None:
                logger.warning("[%s] Cannot forward 0x%02x (%s): %s",
                               peer.peer_id, type_value, type_name, error)
                await self._send(peer, Message.error(400, error))
                self.metrics.on_error(400)
            elif not targets:
                logger.warning(
                    "[%s] Unhandled message 0x%02x (%s): not paired with anyone",
                    peer.peer_id, type_value, type_name,
                )
            for target in targets:
                logger.debug("[%s] → forwarding 0x%02x (%s) to %s",
                             peer.peer_id, type_value, type_name, target.peer_id)
                await self._send(target, msg)
                self.metrics.on_message_forwarded(type_name)

    # ── target resolution ───────────────────────────────────────────

    def _resolve_targets(
        self, peer: RelayPeer, payload: dict
    ) -> tuple[list[RelayPeer], str | None]:
        """Resolve the delivery target(s) for a forwarded frame.

        - guest → host: unambiguous (single ``host_peer_id``);
        - host → guest: ``to``/``target_peer_id`` selects the viewer. Without
          it a single guest is used; with several guests the frame is refused
          (``ERROR 400``) unless ``relay.broadcast_when_ambiguous`` is set.

        Returns ``(targets, error)``; ``error`` is a client-facing message.
        """
        to = payload.get("to") or payload.get("target_peer_id") or ""

        # A peer is a host when it owns at least one session; only then the
        # compat ``paired_peer_id`` field (which mirrors the last guest) must
        # not be mistaken for a guest→host direction.
        is_host = any(
            sess is not None and sess.host_peer_id == peer.peer_id
            for sess in (self.pairing.sessions.get(sid) for sid in peer.session_ids)
        )
        host_id = None if is_host else (
            peer.host_peer_id or (peer.paired_peer_id if peer.session_id else None)
        )
        if host_id:
            host = self._peers.get(host_id)
            if host is None:
                return [], "Host disconnected"
            if to and to != host.peer_id:
                return [], f"Unknown target peer {to!r}"
            return [host], None

        # Host side: gather the live guests of all owned sessions.
        guests: dict[str, RelayPeer] = {}
        for sid in peer.session_ids:
            sess = self.pairing.sessions.get(sid)
            if sess is None or sess.host_peer_id != peer.peer_id:
                continue
            for gid in sess.guests:
                guest = self._peers.get(gid)
                if guest is not None and _is_writable(guest):
                    guests[gid] = guest

        if to:
            target = guests.get(to)
            if target is None:
                # Legacy manual state: paired peer not tracked in a session.
                legacy = self._peers.get(to)
                if legacy is not None and legacy.paired_peer_id == peer.peer_id:
                    target = legacy
            if target is None:
                logger.warning("[%s] Unknown target peer %r (known=%s)",
                               peer.peer_id, to, list(guests))
                return [], f"Unknown target peer {to!r}"
            return [target], None

        if len(guests) == 1:
            return [next(iter(guests.values()))], None
        if len(guests) > 1:
            if self.config.relay.broadcast_when_ambiguous:
                logger.debug("[%s] Ambiguous target: broadcasting to %d guests",
                             peer.peer_id, len(guests))
                return list(guests.values()), None
            return [], "Ambiguous target: 'to' required with multiple guests"

        # Legacy single-connection state built by hand or before takeover.
        if peer.paired_peer_id:
            legacy = self._peers.get(peer.paired_peer_id)
            if legacy is not None:
                return [legacy], None
        return [], None

    # ── message routing ─────────────────────────────────────────────

    async def _broadcast_device_list(self) -> None:
        """Send the current list of connected devices to all peers."""
        devices = [
            {
                "device_id": p.device_id,
                "device_name": p.device_name or p.device_id[:8],
                "session_id": p.session_id,
                "session_ids": sorted(p.session_ids),
            }
            for p in self._devices.values()
            if p.device_id and p.writer and not p.writer.is_closing()
        ]
        msg = Message.relay_device_list(devices)
        tasks = [
            self._send(p, msg)
            for p in self._peers.values()
            if p.writer and not p.writer.is_closing()
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _handle_route(self, peer: RelayPeer, payload: dict) -> None:
        """Forward a (possibly encapsulated) message to its target peer(s)."""
        targets, error = self._resolve_targets(peer, payload)
        if error is not None:
            logger.warning("[%s] RELAY_ROUTE refused: %s", peer.peer_id, error)
            await self._send(peer, Message.error(400, error))
            self.metrics.on_error(400)
            return
        if not targets:
            logger.debug("[%s] RELAY_ROUTE: no target, dropping", peer.peer_id)
            return

        inner_type = payload.get("inner_type", 0)
        inner_payload = dict(payload.get("inner_payload") or {})
        # Routing metadata is relay-only: never leak it to the peer.
        inner_payload.pop("to", None)
        inner_payload.pop("target_peer_id", None)

        # Use raw int for inner type — the receiving peer has the full
        # MessageType enum and will decode it correctly.
        inner_msg = Message(type=inner_type, payload=inner_payload)

        try:
            inner_name = MessageType(inner_type).name
        except ValueError:
            inner_name = f"0x{inner_type:02x}"

        for target in targets:
            logger.debug("[%s] RELAY_ROUTE: wrapping inner_type=0x%02x (%s) → %s",
                         peer.peer_id, inner_type, inner_name, target.peer_id)
            await self._send(target, inner_msg)
            self.metrics.on_message_forwarded(inner_name)

    # ── utilities ───────────────────────────────────────────────────

    async def _send(self, peer: RelayPeer, msg: Message) -> None:
        """Enqueue a message for delivery to ``peer``.

        Actual socket I/O happens in :meth:`_send_loop`; a full queue means
        the peer is not consuming fast enough and is disconnected.
        """
        if peer.writer is None:  # hand-built peer (tests) — nothing to write
            logger.debug("[%s] _send without socket, dropping type=%s",
                         peer.peer_id, getattr(msg.type, 'name', msg.type))
            return
        if peer.peer_id not in self._peers:
            logger.debug("[%s] _send to removed peer, dropping type=%s",
                         peer.peer_id, getattr(msg.type, 'name', msg.type))
            return
        if peer.send_task is None or peer.send_task.done():
            peer.send_task = asyncio.create_task(self._send_loop(peer))
        try:
            peer.send_queue.put_nowait(msg)
            type_name = getattr(msg.type, 'name', str(msg.type))
            logger.debug("[%s] queued type=%s (depth=%d)",
                         peer.peer_id, type_name, peer.send_queue.qsize())
        except asyncio.QueueFull:
            logger.warning(
                "[%s] ❌ Send queue full (%d frames) — peer too slow, disconnecting",
                peer.peer_id, peer.send_queue.maxsize,
            )
            self._remove_peer(peer.peer_id, peer=peer)

    async def _send_loop(self, peer: RelayPeer) -> None:
        """Drain ``peer.send_queue`` to the socket, one frame at a time."""
        queue = peer.send_queue
        while True:
            msg = await queue.get()
            if msg is None:
                break
            type_name = getattr(msg.type, 'name', str(msg.type))
            type_value = msg.type.value if isinstance(msg.type, MessageType) else msg.type
            try:
                data = msg.encode()
                peer.writer.write(data)
                await peer.writer.drain()
                self.metrics.on_bytes_sent(len(data))
                logger.debug("[→→→→ %s] SEND type=0x%02x (%s) peer_closing=%s len=%d",
                             peer.peer_id, type_value, type_name,
                             peer.writer.is_closing(), len(data))
            except ConnectionError as e:
                logger.warning("[%s] ❌ Send failed (connection closed): type=0x%02x (%s) err=%s",
                               peer.peer_id, type_value, type_name, e)
                # _remove_peer detaches this peer from its sessions and
                # notifies every partner still alive.
                self._remove_peer(peer.peer_id, peer=peer)
                break
            except Exception as e:
                logger.exception("[%s] ❌ Send failed: type=0x%02x (%s) err=%s",
                                 peer.peer_id, type_value, type_name, e)
                self._remove_peer(peer.peer_id, peer=peer)
                break

    def _force_unpair(self, peer: RelayPeer) -> None:
        """Detach ``peer`` from its sessions without harming other partners.

        A host with several guests is unpaired from all of them only when the
        host itself is going away; a single guest failure leaves the other
        viewers untouched. The legacy ``paired_peer_id`` mirror is kept in sync
        with the first remaining guest (if any).
        """
        for sid in list(peer.session_ids):
            sess = self.pairing.sessions.get(sid)
            if sess is None:
                continue
            if sess.host_peer_id == peer.peer_id:
                for gid in list(sess.guests):
                    guest = self._peers.get(gid)
                    if guest is not None:
                        if guest.paired_peer_id == peer.peer_id:
                            guest.paired_peer_id = None
                        if guest.host_peer_id == peer.peer_id:
                            guest.host_peer_id = None
                    sess.guests.discard(gid)
                continue
            if peer.peer_id in sess.guests:
                sess.guests.discard(peer.peer_id)
                host = self._peers.get(sess.host_peer_id)
                if host is not None and host.paired_peer_id == peer.peer_id:
                    remaining = [g for g in sess.guests if g in self._peers]
                    host.paired_peer_id = remaining[0] if remaining else None

        # Legacy reciprocal single pairing.
        if peer.paired_peer_id:
            other = self._peers.get(peer.paired_peer_id)
            if other is not None and other.paired_peer_id == peer.peer_id:
                other.paired_peer_id = None
            peer.paired_peer_id = None
        peer.host_peer_id = None

    def _remove_peer(self, peer_id: str, peer: RelayPeer | None = None) -> None:
        """Remove a peer and clean up associated state.

        Identity guard: if ``peer`` is provided and the registry entry for
        ``peer_id`` now points at a *different* object (stable device-id
        takeover replaced the connection), only the old socket is closed
        and the replacement peer's state is left untouched.
        """
        current = self._peers.get(peer_id)
        # The caller may still hold the transient ``peer-N`` id while the
        # registry key is the stable ``device_id`` (see _rekey_to_device).
        if current is None and peer is not None:
            peer_id = peer.peer_id
            current = self._peers.get(peer_id)
        if peer is not None and current is not None and current is not peer:
            logger.debug(
                "[remove] Registry entry for '%s' was replaced (takeover); "
                "only closing the old socket", peer_id,
            )
            try:
                if peer.writer and not peer.writer.is_closing():
                    peer.writer.close()
            except Exception as e:
                logger.debug("[%s] Error closing replaced writer: %s", peer_id, e)
            return
        registered = self._peers.pop(peer_id, None)
        if registered is not None:
            peer = registered
        elif peer is None or peer.peer_id in self._peers:
            logger.debug("[remove] Peer '%s' not found in _peers (already removed? keys=%s)",
                         peer_id, list(self._peers.keys()))
            return
        # else: object no longer registered anywhere, but cleanup is
        # idempotent and still needed to detach any session/guest left over.

        logger.info(
            "[%s] REMOVE peer: device=%s session=%s paired=%s was_auth=%s",
            peer_id, peer.device_id, peer.session_id, peer.paired_peer_id, peer.authenticated,
        )

        # Stop the send-loop task (signals it, then cancels as a fallback).
        if peer.send_task is not None and not peer.send_task.done():
            with contextlib.suppress(asyncio.QueueFull):
                peer.send_queue.put_nowait(None)
            peer.send_task.cancel()

        # Close writer if still open
        try:
            if peer.writer and not peer.writer.is_closing():
                logger.debug("[%s] Closing writer", peer_id)
                peer.writer.close()
            else:
                logger.debug("[%s] Writer already closed or None", peer_id)
        except Exception as e:
            logger.debug("[%s] Error closing writer: %s", peer_id, e)

        # Remove from device registry
        was_device = False
        if peer.device_id and self._devices.get(peer.device_id) is peer:
            logger.debug("[%s] Removing from devices registry (device_id=%s)", peer_id, peer.device_id)
            del self._devices[peer.device_id]
            was_device = True
            self.metrics.on_device_offline()
            logger.info("[%s] Device went offline: %s (%s)", peer_id, peer.device_id, peer.device_name)
        elif peer.device_id:
            logger.debug("[%s] Device '%s' not in _devices or points to different peer",
                         peer_id, peer.device_id)

        # ── Host role: close every session owned by this peer ──
        candidate_sessions = set(peer.session_ids)
        if peer.session_id:
            candidate_sessions.add(peer.session_id)
        notified: set[str] = set()
        for sid in candidate_sessions:
            sess = self.pairing.sessions.get(sid)
            if sess is None or sess.host_peer_id != peer_id:
                continue
            logger.debug("[%s] Closing session %s (was host)", peer_id, sid)
            for gid in list(sess.guests):
                guest = self._peers.get(gid)
                sess.guests.discard(gid)
                if guest is None:
                    continue
                guest.host_peer_id = None
                guest.session_ids.discard(sid)
                if guest.session_id == sid:
                    guest.session_id = ""
                if guest.paired_peer_id == peer_id:
                    guest.paired_peer_id = None
                notified.add(gid)
                asyncio.ensure_future(
                    self._send(guest, Message.error(410, "Host disconnected")),
                )
            self.pairing.sessions.pop(sid, None)
            self.metrics.on_session_closed()
            logger.info("[%s] Session %s closed", peer_id, sid)

        # ── Guest role: leave every session, notify its host ──
        for sid in candidate_sessions:
            sess = self.pairing.sessions.get(sid)
            if sess is None or peer_id not in sess.guests:
                continue
            sess.guests.discard(peer_id)
            host = self._peers.get(sess.host_peer_id)
            if host is None:
                continue
            if host.paired_peer_id == peer_id:
                remaining = [g for g in sess.guests if g in self._peers]
                host.paired_peer_id = remaining[0] if remaining else None
            if sid in host.session_ids and host.peer_id not in notified:
                notified.add(host.peer_id)
                asyncio.ensure_future(
                    self._send(host, Message.error(410, "Peer disconnected")),
                )
        peer.session_ids.clear()
        peer.host_peer_id = None

        # ── Legacy single pairing not tracked in a session ──
        if peer.paired_peer_id and peer.paired_peer_id not in notified:
            paired = self._peers.get(peer.paired_peer_id)
            if paired is not None:
                if paired.paired_peer_id == peer_id:
                    paired.paired_peer_id = None
                if paired.peer_id not in notified:
                    asyncio.ensure_future(
                        self._send(paired, Message.error(410, "Peer disconnected")),
                    )
        peer.paired_peer_id = None

        # Drop any session whose host vanished without going through the
        # notification path above (races, legacy state, takeovers).
        self._reap_orphan_sessions()

        # Broadcast updated device list
        if was_device:
            logger.debug("[%s] Broadcasting updated device list after removal", peer_id)
            asyncio.ensure_future(self._broadcast_device_list())

        logger.info("[%s] ✅ Peer fully removed (total_peers=%d, total_sessions=%d, total_devices=%d)",
                    peer_id, len(self._peers), len(self._sessions), len(self._devices))

    def _reap_orphan_sessions(self) -> int:
        """Drop sessions whose host is no longer connected/writable.

        Sessions are normally closed by :meth:`_remove_peer` when their host
        goes away, but legacy state, takeovers and races can leave a session
        whose ``host_peer_id`` is not in ``_peers`` anymore. Such sessions are
        invisible in the peer list yet still shown as active: reap them and
        detach/notify their guests.
        """
        removed = 0
        for sid, sess in list(self.pairing.sessions.items()):
            host = self._peers.get(sess.host_peer_id)
            # ``writer is None`` means a hand-built peer (tests): treat it as
            # live, only ``is_closing()`` proves the socket is gone.
            if host is not None and (
                host.writer is None or not host.writer.is_closing()
            ):
                continue
            for gid in list(sess.guests):
                guest = self._peers.get(gid)
                sess.guests.discard(gid)
                if guest is None:
                    continue
                guest.host_peer_id = None
                guest.session_ids.discard(sid)
                if guest.session_id == sid:
                    guest.session_id = ""
                if guest.paired_peer_id == sess.host_peer_id:
                    guest.paired_peer_id = None
                asyncio.ensure_future(
                    self._send(guest, Message.error(410, "Host disconnected")),
                )
            self.pairing.sessions.pop(sid, None)
            self.metrics.on_session_closed()
            logger.info(
                "[reaper] Orphan session %s removed (host %s offline)",
                sid, sess.host_peer_id,
            )
            removed += 1
        return removed

    # ── diagnostics ─────────────────────────────────────────────────

    def _debug_state(self, context: str = "") -> None:
        """Log the full server state for debugging."""
        peers_info = []
        for pid, p in self._peers.items():
            peers_info.append({
                "id": pid,
                "device": f"{p.device_id[:16] if p.device_id else ''} ({p.device_name})",
                "session": p.session_id[:12] if p.session_id else "",
                "paired": p.paired_peer_id,
                "auth": p.authenticated,
                "addr": p.address,
                "idle": f"{time.time() - p.last_activity:.1f}s" if p.last_activity else "?",
            })
        logger.debug(
            "[STATE] %s — total_peers=%d, total_sessions=%d, total_devices=%d, peers=%s",
            context,
            len(self._peers), len(self._sessions), len(self._devices),
            peers_info,
        )

    async def _cleanup_loop(self) -> None:
        """Periodically disconnect stale peers and clean up expired sessions."""
        ping_interval = self.config.relay.ping_interval
        peer_timeout = self.config.relay.peer_timeout

        while True:
            await asyncio.sleep(ping_interval)
            now = time.time()
            self._debug_state(f"cleanup tick (next in {ping_interval}s)")

            # Clean stale peers: inactive *or* with a dead/absent socket
            stale = [
                pid for pid, p in self._peers.items()
                if p.writer is None
                or p.writer.is_closing()
                or now - p.last_activity > peer_timeout
            ]
            if stale:
                logger.warning(
                    "Cleanup: found %d stale peers: %s (timeout=%ds)",
                    len(stale), stale, peer_timeout,
                )
            for pid in stale:
                peer = self._peers.get(pid)
                if peer:
                    logger.info(
                        "[%s] Removing stale peer: inactive for %.1fs (timeout=%ds)",
                        pid, now - peer.last_activity, peer_timeout,
                    )
                    self.metrics.on_peer_timeout()
                    try:
                        peer.writer.close()
                    except Exception:
                        pass
                    self._remove_peer(pid, peer=peer)

            # Reap sessions left without a live host
            if self._reap_orphan_sessions():
                self._debug_state("after orphan-session reap")

            # Clean expired sessions
            expired_count = self._auth.cleanup_expired()
            if expired_count:
                logger.debug("Cleaned %d expired sessions", expired_count)
