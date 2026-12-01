"""
Session pairing logic for the relay server.

Extracted from :mod:`relay_server.server` so the RelayServer class focuses
on connection lifecycle and message routing, while pairing state
(sessions, devices) and the registration flow live here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from relay_server.auth import generate_session_id
from relay_server.protocol import Message, MessageType

if TYPE_CHECKING:
    from relay_server.server import RelayPeer, RelayServer

logger = logging.getLogger(__name__)


class PairingManager:
    """Owns session/device registries and the RELAY_REGISTER flow.

    Parameters
    ----------
    server
        The owning :class:`RelayServer` (used for peer lookup, message
        sending, metrics and broadcasts).
    """

    def __init__(self, server: RelayServer) -> None:
        self.server = server
        self.sessions: dict[str, str] = {}  # session_id → host_peer_id
        self.devices: dict[str, RelayPeer] = {}  # device_id → peer

    # ── stable device identity ──────────────────────────────────────

    def _rekey_to_device(self, peer: RelayPeer, device_id: str) -> None:
        """Re-key ``peer`` from its transient ``peer-N`` id to ``device_id``.

        Makes the peer identity stable across reconnects: a device always
        shows up under the same id in ``_peers``, sessions and the dashboard.

        If a previous connection for the same device is still registered,
        the new connection silently *takes over*: it inherits the session
        and any active pairing, and the old socket is closed. The peer id
        ``peer-N`` remains reserved for connections without a ``device_id``.
        """
        s = self.server
        old = s._peers.get(device_id)
        if old is not None and old is not peer:
            logger.warning(
                "Device %s reconnected: replacing old connection (%s) — takeover",
                device_id, old.peer_id,
            )
            # Inherit session
            if old.session_id:
                peer.session_id = old.session_id
                self.sessions[old.session_id] = device_id
            # Inherit pairing
            partner_id = old.paired_peer_id
            old.paired_peer_id = None
            if partner_id:
                partner = s._peers.get(partner_id)
                if partner is not None and partner.paired_peer_id in (
                    old.peer_id, device_id,
                ):
                    partner.paired_peer_id = device_id
                peer.paired_peer_id = partner_id
                # Notify the partner that the socket changed
                if partner is not None:
                    asyncio.ensure_future(
                        s._send(partner, Message.error(410, "Peer reconnected")),
                    )
            # Discard the old connection quietly (state already moved)
            s._peers.pop(device_id, None)
            s.metrics.on_disconnection()
            # Stop its send-loop without the normal failure handling (the
            # old peer's id now belongs to the new connection).
            if old.send_task is not None and not old.send_task.done():
                old.send_task.cancel()
            try:
                if old.writer and not old.writer.is_closing():
                    old.writer.close()
            except Exception:  # noqa: BLE001
                pass

        # Swap keys: transient peer-N → stable device_id
        old_peer_id = peer.peer_id
        s._peers.pop(old_peer_id, None)
        peer.peer_id = device_id
        s._peers[device_id] = peer
        # Fix any session registry entries pointing at the transient id
        for sid, host_id in list(self.sessions.items()):
            if host_id == old_peer_id:
                self.sessions[sid] = device_id

    # ── registration ────────────────────────────────────────────────

    def drop_stale_paired(self, host_peer: RelayPeer) -> bool:
        """Se il peer accoppiato a ``host_peer`` è stale, rimuoviamolo.

        Restituisce True se il pairing è stato liberato (il join può
        procedere), False se il vecchio peer è ancora vivo (409 legittimo).
        """
        s = self.server
        old_id = host_peer.paired_peer_id
        if old_id is None:
            return True
        old = s._peers.get(old_id)
        timeout = s.config.relay.peer_timeout
        if old is not None and time.time() - old.last_activity <= timeout:
            return False
        logger.warning(
            "[%s] Dropping stale paired peer %s (session %s): non attivo da "
            "oltre %ds — rimozione forzata per liberare l'host",
            host_peer.peer_id, old_id, host_peer.session_id, timeout,
        )
        # Togli il pairing reciproco PRIMA del pop, poi rimuovi il peer.
        host_peer.paired_peer_id = None
        s._remove_peer(old_id, peer=old)
        return True

    async def handle_register(self, peer: RelayPeer, payload: dict) -> None:
        """Handle peer registration.

        Flow:
        1. Device ID present, no session ID → device lookup
        2. Session ID present → join or create session
        3. Neither → auto-generate new session (legacy)
        """
        # Registration received: lift the stricter pre-registration frame cap.
        peer.registered = True

        device_id = payload.get("device_id", "")
        device_name = payload.get("device_name", "")
        if device_id:
            self._rekey_to_device(peer, device_id)
            peer.device_id = device_id
            peer.device_name = device_name
            self.devices[device_id] = peer
            self.server.metrics.on_device_registered()
            logger.info("[%s] Device registered: %s (%s)", peer.peer_id, device_id, device_name)
            logger.debug("[%s] Devices now: %s", peer.peer_id, list(self.devices.keys()))

        session_id = payload.get("session_id", "")

        # ── Device lookup ──
        lookup_device = payload.get("lookup_device", "")
        if lookup_device and not session_id:
            await self._handle_lookup(peer, lookup_device)
            return

        # ── No session_id → auto-generate (legacy) ──
        if not session_id:
            # Reconnected device: reuse the session inherited from the
            # takeover instead of creating a fresh one.
            if peer.session_id:
                session_id = peer.session_id
                await self.server._send(
                    peer,
                    Message(MessageType.RELAY_REGISTER, {"session_id": session_id}),
                )
                logger.info("[%s] Session kept after takeover: %s", peer.peer_id, session_id)
                await self.server._broadcast_device_list()
                return
            session_id = generate_session_id()
            self.sessions[session_id] = peer.peer_id
            peer.session_id = session_id
            self.server.metrics.on_session_created()
            await self.server._send(
                peer,
                Message(MessageType.RELAY_REGISTER, {"session_id": session_id}),
            )
            logger.info("[%s] Session created (legacy): %s", peer.peer_id, session_id)
            await self.server._broadcast_device_list()
            return

        # ── Session exists → join as client ──
        host_id = self.sessions.get(session_id)
        if host_id is not None:
            logger.debug("[%s] Join: session '%s' exists, host=%s", peer.peer_id, session_id, host_id)
            host_peer = self.server._peers.get(host_id)
            if host_peer is None:
                logger.debug("[%s] Join: host peer gone, taking over session", peer.peer_id)
                del self.sessions[session_id]
                self.server.metrics.on_session_closed()
                peer.session_id = session_id
                self.sessions[session_id] = peer.peer_id
                self.server.metrics.on_session_created()
                await self.server._send(
                    peer,
                    Message(MessageType.RELAY_REGISTER,
                            {"session_id": session_id, "mode": "host"}),
                )
                logger.info("[%s] Session taken over: %s", peer.peer_id, session_id)
                return

            # Prevent overwriting an existing active pairing.
            # Self-healing: drop del pairing stale (vedi drop_stale_paired).
            if host_peer.paired_peer_id is not None:
                if self.drop_stale_paired(host_peer):
                    logger.info(
                        "[%s] Join: stale pairing with %s dropped, proceeding",
                        peer.peer_id, host_peer.paired_peer_id,
                    )
                else:
                    logger.warning(
                        "[%s] Join: host %s already paired with %s, refusing",
                        peer.peer_id, host_id, host_peer.paired_peer_id,
                    )
                    await self.server._send(
                        peer,
                        Message.error(409, "Device already paired with another peer"),
                    )
                    return

            peer.session_id = session_id
            peer.paired_peer_id = host_id
            host_peer.paired_peer_id = peer.peer_id
            logger.debug("[%s] Join: paired with %s", peer.peer_id, host_id)

            await self.server._send(
                peer,
                Message(MessageType.RELAY_REGISTER,
                        {"session_id": session_id, "paired": True, "mode": "client"}),
            )
            await self.server._send(
                host_peer,
                Message(MessageType.RELAY_PEER_LIST, {"peers": [peer.peer_id]}),
            )
            logger.info("[%s] Peers paired in session %s: %s ↔ %s",
                        peer.peer_id, session_id, host_id, peer.peer_id)
            return

        # ── New session → register as host ──
        logger.debug("[%s] Create new session: %s", peer.peer_id, session_id)
        self.sessions[session_id] = peer.peer_id
        peer.session_id = session_id
        self.server.metrics.on_session_created()
        await self.server._send(
            peer,
            Message(MessageType.RELAY_REGISTER, {"session_id": session_id, "mode": "host"}),
        )
        logger.info("[%s] Session registered: %s", peer.peer_id, session_id)
        await self.server._broadcast_device_list()
        self.server._debug_state(f"after new session {peer.peer_id} as host")

    # ── internals ───────────────────────────────────────────────────

    async def _handle_lookup(self, peer: RelayPeer, lookup_device: str) -> None:
        """Handle a client looking up a device/session to connect to."""
        s = self.server
        logger.debug("[%s] Lookup: searching for device/session '%s' (devices=%s, sessions=%s)",
                     peer.peer_id, lookup_device, list(self.devices.keys()), list(self.sessions.keys()))
        target = self.devices.get(lookup_device)
        if target is None:
            host_id = self.sessions.get(lookup_device)
            logger.debug("[%s] Lookup: not a device, checking sessions → host_id=%s",
                         peer.peer_id, host_id)
            if host_id is not None:
                target = s._peers.get(host_id)
                logger.debug("[%s] Lookup: target peer from session=%s",
                             peer.peer_id, target.peer_id if target else None)

        if target is not None and target.session_id \
           and target.writer and not target.writer.is_closing():
            session_id = target.session_id
            host_id = self.sessions.get(session_id)
            logger.debug("[%s] Lookup: target found, session_id=%s, host_id=%s",
                         peer.peer_id, session_id, host_id)
            if host_id and host_id != peer.peer_id:
                host_peer = s._peers.get(host_id)
                if host_peer:
                    # Prevent overwriting an existing active pairing.
                    # Self-healing: se il peer accoppiato è stale
                    # (chiusura brutta, half-open) rimuoviamolo e
                    # procediamo, invece di rifiutare il nuovo join.
                    if host_peer.paired_peer_id is not None:
                        if self.drop_stale_paired(host_peer):
                            logger.info(
                                "[%s] Lookup: stale pairing with %s dropped, proceeding",
                                peer.peer_id, host_peer.paired_peer_id,
                            )
                        else:
                            logger.warning(
                                "[%s] Lookup: host %s already paired with %s, refusing",
                                peer.peer_id, host_id, host_peer.paired_peer_id,
                            )
                            await s._send(
                                peer,
                                Message.error(409, "Device already paired with another peer"),
                            )
                            return
                    logger.debug("[%s] Lookup: pairing %s ↔ %s",
                                 peer.peer_id, host_id, peer.peer_id)
                    peer.session_id = session_id
                    peer.paired_peer_id = host_id
                    host_peer.paired_peer_id = peer.peer_id
                    await s._send(
                        peer,
                        Message(MessageType.RELAY_REGISTER,
                                {"session_id": session_id, "paired": True,
                                 "mode": "client", "device_name": target.device_name}),
                    )
                    await s._send(
                        host_peer,
                        Message(MessageType.RELAY_PEER_LIST, {"peers": [peer.peer_id]}),
                    )
                    logger.info(
                        "[%s] Peers paired via lookup %s: %s ↔ %s",
                        peer.peer_id, lookup_device, host_id, peer.peer_id,
                    )
                    return
                else:
                    logger.warning("[%s] Lookup: host_peer from session is None (bug?)", peer.peer_id)
            else:
                logger.warning("[%s] Lookup: host_id=%s is self or not found", peer.peer_id, host_id)
        else:
            reason = "target is None" if target is None else "target writer is closing"
            logger.debug("[%s] Lookup: target not usable: %s", peer.peer_id, reason)

        await s._send(
            peer,
            Message(MessageType.ERROR, {
                "code": 404,
                "message": f"Device/session {lookup_device} offline or not found",
            }),
        )
        logger.info("[%s] Lookup failed: %s", peer.peer_id, lookup_device)
        s.metrics.on_error(404)
