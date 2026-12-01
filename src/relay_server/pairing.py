"""
Session pairing logic for the relay server.

Extracted from :mod:`relay_server.server` so the RelayServer class focuses
on connection lifecycle and message routing, while pairing state
(sessions, devices) and the registration flow live here.

Model
-----
A *session* has exactly one **host** peer and ``0..N`` **guest** peers
(``relay.max_guests_per_session``, default ``1``). The same device may host
several sessions only if it registers with several ``session_id`` values; the
historical one-host/one-guest behaviour is preserved by the default cap.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from relay_server.auth import generate_session_id
from relay_server.protocol import Message, MessageType

if TYPE_CHECKING:
    from relay_server.server import RelayPeer, RelayServer

logger = logging.getLogger(__name__)


def _is_writable(peer: RelayPeer) -> bool:
    """Whether ``peer`` still has a usable socket (``None`` in tests)."""
    writer = getattr(peer, "writer", None)
    return writer is not None and not writer.is_closing()


@dataclass
class SessionState:
    """One relay session: a single host plus its guests."""

    session_id: str
    host_peer_id: str
    guests: set[str] = field(default_factory=set)
    created_at: float = field(default_factory=time.time)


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
        self.sessions: dict[str, SessionState] = {}  # session_id → SessionState
        self.devices: dict[str, RelayPeer] = {}  # device_id → peer

    # ── helpers ─────────────────────────────────────────────────────

    @property
    def _max_guests(self) -> int:
        """Per-session guest cap from the live configuration."""
        return max(1, int(self.server.config.relay.max_guests_per_session))

    def session(self, session_id: str) -> SessionState | None:
        """Return the session state, if any."""
        return self.sessions.get(session_id)

    def host_of(self, session_id: str) -> RelayPeer | None:
        """Return the live host peer of ``session_id``, if connected."""
        sess = self.sessions.get(session_id)
        if sess is None:
            return None
        return self.server._peers.get(sess.host_peer_id)

    def live_guests(self, session_id: str) -> list[RelayPeer]:
        """Return the currently connected guests of ``session_id``."""
        sess = self.sessions.get(session_id)
        if sess is None:
            return []
        peers = self.server._peers
        return [
            peers[gid]
            for gid in sess.guests
            if gid in peers and _is_writable(peers[gid])
        ]

    def is_guest_of(self, session_id: str, peer_id: str) -> bool:
        """Whether ``peer_id`` is a guest of ``session_id``."""
        sess = self.sessions.get(session_id)
        return sess is not None and peer_id in sess.guests

    # ── stable device identity ──────────────────────────────────────

    def _rekey_to_device(self, peer: RelayPeer, device_id: str) -> None:
        """Re-key ``peer`` from its transient ``peer-N`` id to ``device_id``.

        Makes the peer identity stable across reconnects: a device always
        shows up under the same id in ``_peers``, sessions and the dashboard.

        If a previous connection for the same device is still registered,
        the new connection silently *takes over*: it inherits **all** hosted
        sessions, their guests, and its own guest membership, and the old
        socket is closed. The peer id ``peer-N`` remains reserved for
        connections without a ``device_id``.
        """
        s = self.server
        old = s._peers.get(device_id)
        if old is not None and old is not peer:
            logger.warning(
                "Device %s reconnected: replacing old connection (%s) — takeover",
                device_id, old.peer_id,
            )

            # ── Host role: migrate every hosted session and its guests ──
            for sid in list(old.session_ids):
                sess = self.sessions.get(sid)
                if sess is None or sess.host_peer_id != old.peer_id:
                    continue
                sess.host_peer_id = device_id
                for gid in list(sess.guests):
                    guest = s._peers.get(gid)
                    if guest is not None:
                        guest.host_peer_id = device_id
                        if guest.paired_peer_id == old.peer_id:
                            guest.paired_peer_id = device_id
                        asyncio.ensure_future(
                            s._send(guest, Message.error(410, "Host reconnected")),
                        )
                peer.session_ids.add(sid)
                peer.session_id = sid

            # ── Guest role: move our membership to the new connection ──
            if old.host_peer_id:
                partner = s._peers.get(old.host_peer_id)
                sess = self.sessions.get(old.session_id)
                if sess is not None:
                    if old.peer_id in sess.guests:
                        sess.guests.discard(old.peer_id)
                    sess.guests.add(device_id)
                peer.host_peer_id = old.host_peer_id
                if old.session_id:
                    peer.session_id = old.session_id
                if partner is not None:
                    if partner.paired_peer_id == old.peer_id:
                        partner.paired_peer_id = device_id
                    asyncio.ensure_future(
                        s._send(partner, Message.error(410, "Peer reconnected")),
                    )

            peer.paired_peer_id = old.paired_peer_id
            peer.authenticated = old.authenticated

            # Discard the old connection quietly (state already moved)
            s._peers.pop(device_id, None)
            s.metrics.on_disconnection()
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
        # Fix any registry entries still pointing at the transient id
        for sess in self.sessions.values():
            if sess.host_peer_id == old_peer_id:
                sess.host_peer_id = device_id
            if old_peer_id in sess.guests:
                sess.guests.discard(old_peer_id)
                sess.guests.add(device_id)

    # ── registration ────────────────────────────────────────────────

    def drop_stale_guests(self, host_peer: RelayPeer) -> int:
        """Remove guests of ``host_peer`` that are gone or timed out.

        Returns the number of guests removed. Also mirrors the legacy
        ``paired_peer_id`` field, so peers built by hand (tests, old state)
        keep working.
        """
        s = self.server
        timeout = s.config.relay.peer_timeout
        now = time.time()
        removed = 0

        for sid in list(host_peer.session_ids):
            sess = self.sessions.get(sid)
            if sess is None or sess.host_peer_id != host_peer.peer_id:
                continue
            for gid in list(sess.guests):
                guest = s._peers.get(gid)
                if guest is None or now - guest.last_activity > timeout:
                    logger.warning(
                        "[%s] Dropping stale guest %s (session %s): non attivo "
                        "da oltre %ds — rimozione forzata",
                        host_peer.peer_id, gid, sid, timeout,
                    )
                    sess.guests.discard(gid)
                    if host_peer.paired_peer_id == gid:
                        host_peer.paired_peer_id = None
                    s._remove_peer(gid, peer=guest)
                    removed += 1
                    continue
                if host_peer.paired_peer_id is None:
                    host_peer.paired_peer_id = gid

        # Legacy state: a single paired peer not tracked in any session
        legacy_id = host_peer.paired_peer_id
        tracked = any(
            legacy_id in sess.guests for sess in self.sessions.values()
        ) if legacy_id else False
        if legacy_id and not tracked:
            guest = s._peers.get(legacy_id)
            if guest is None or now - guest.last_activity > timeout:
                logger.warning(
                    "[%s] Dropping stale paired peer %s (session %s): non attivo "
                    "da oltre %ds — rimozione forzata per liberare l'host",
                    host_peer.peer_id, legacy_id, host_peer.session_id, timeout,
                )
                host_peer.paired_peer_id = None
                s._remove_peer(legacy_id, peer=guest)
                removed += 1

        return removed

    def drop_stale_paired(self, host_peer: RelayPeer) -> bool:
        """Free ``host_peer`` of stale guests.

        Returns ``True`` when the host has no live guest left (a new join may
        proceed), ``False`` when at least one guest is still active (a 409 is
        legitimate).
        """
        self.drop_stale_guests(host_peer)
        if host_peer.paired_peer_id:
            guest = self.server._peers.get(host_peer.paired_peer_id)
            if guest is not None:
                return False
        for sid in host_peer.session_ids:
            sess = self.sessions.get(sid)
            if sess is not None and sess.guests:
                return False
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
            if peer.session_id and peer.session_id in self.sessions:
                session_id = peer.session_id
                inherited = self.sessions[session_id]
                if peer.host_peer_id and peer.host_peer_id in self.server._peers:
                    # Takeover of a *guest* connection: keep the guest role.
                    inherited.guests.add(peer.peer_id)
                    peer.session_ids.add(session_id)
                    await self.server._send(
                        peer,
                        Message(MessageType.RELAY_REGISTER,
                                {"session_id": session_id, "paired": True,
                                 "mode": "client"}),
                    )
                    await self._send_peer_list(self.server._peers[peer.host_peer_id])
                    logger.info("[%s] Guest session kept after takeover: %s",
                                peer.peer_id, session_id)
                    await self.server._broadcast_device_list()
                    return
                inherited.host_peer_id = peer.peer_id
                peer.session_ids.add(session_id)
                await self.server._send(
                    peer,
                    Message(MessageType.RELAY_REGISTER,
                            {"session_id": session_id, "mode": "host"}),
                )
                logger.info("[%s] Session kept after takeover: %s", peer.peer_id, session_id)
                await self.server._broadcast_device_list()
                return
            session_id = generate_session_id()
            self._create_session(session_id, peer)
            await self.server._send(
                peer,
                Message(MessageType.RELAY_REGISTER, {"session_id": session_id}),
            )
            logger.info("[%s] Session created (legacy): %s", peer.peer_id, session_id)
            await self.server._broadcast_device_list()
            return

        # ── Session exists → join as client (or re-register as host) ──
        sess = self.sessions.get(session_id)
        if sess is not None:
            logger.debug("[%s] Join: session '%s' exists, host=%s",
                         peer.peer_id, session_id, sess.host_peer_id)
            if sess.host_peer_id == peer.peer_id:
                # Host re-registering its own session.
                peer.session_ids.add(session_id)
                peer.session_id = session_id
                await self.server._send(
                    peer,
                    Message(MessageType.RELAY_REGISTER,
                            {"session_id": session_id, "mode": "host"}),
                )
                return

            host_peer = self.server._peers.get(sess.host_peer_id)
            if host_peer is None:
                logger.debug("[%s] Join: host peer gone, taking over session", peer.peer_id)
                sess.host_peer_id = peer.peer_id
                peer.session_ids.add(session_id)
                peer.session_id = session_id
                # Existing guests now point at the new host
                for gid in list(sess.guests):
                    guest = self.server._peers.get(gid)
                    if guest is not None:
                        guest.host_peer_id = peer.peer_id
                self.server.metrics.on_session_created()
                await self.server._send(
                    peer,
                    Message(MessageType.RELAY_REGISTER,
                            {"session_id": session_id, "mode": "host"}),
                )
                logger.info("[%s] Session taken over: %s", peer.peer_id, session_id)
                return

            if peer.peer_id in sess.guests:
                # Already a guest of this session (idempotent re-join).
                peer.session_ids.add(session_id)
                peer.session_id = session_id
                peer.host_peer_id = sess.host_peer_id
                peer.paired_peer_id = sess.host_peer_id
                await self.server._send(
                    peer,
                    Message(MessageType.RELAY_REGISTER,
                            {"session_id": session_id, "paired": True, "mode": "client"}),
                )
                return

            # Self-healing: drop guests that are gone or timed out before
            # deciding whether the session is full.
            removed = self.drop_stale_guests(host_peer)
            if removed:
                logger.info(
                    "[%s] Join: %d stale guest(s) dropped from session %s",
                    peer.peer_id, removed, session_id,
                )
            current = self.sessions.get(session_id)
            if current is None or current.host_peer_id != host_peer.peer_id:
                # Host disappeared while dropping stale guests.
                logger.warning("[%s] Join: host vanished during cleanup", peer.peer_id)
                await self.server._send(
                    peer,
                    Message.error(410, "Host disconnected"),
                )
                return
            if len(current.guests) >= self._max_guests:
                logger.warning(
                    "[%s] Join: session %s already has %d/%d guest(s), refusing",
                    peer.peer_id, session_id, len(current.guests), self._max_guests,
                )
                await self.server._send(
                    peer,
                    Message.error(409, "Device already paired with another peer"),
                )
                return

            await self._pair_guest(current, host_peer, peer)
            return

        # ── New session → register as host ──
        logger.debug("[%s] Create new session: %s", peer.peer_id, session_id)
        self._create_session(session_id, peer)
        await self.server._send(
            peer,
            Message(MessageType.RELAY_REGISTER, {"session_id": session_id, "mode": "host"}),
        )
        logger.info("[%s] Session registered: %s", peer.peer_id, session_id)
        await self.server._broadcast_device_list()
        self.server._debug_state(f"after new session {peer.peer_id} as host")

    def _create_session(self, session_id: str, host_peer: RelayPeer) -> None:
        """Register ``host_peer`` as host of a brand new session."""
        self.sessions[session_id] = SessionState(
            session_id=session_id,
            host_peer_id=host_peer.peer_id,
        )
        host_peer.session_ids.add(session_id)
        host_peer.session_id = session_id
        self.server.metrics.on_session_created()

    async def _pair_guest(
        self,
        sess: SessionState,
        host_peer: RelayPeer,
        guest: RelayPeer,
    ) -> None:
        """Pair ``guest`` with ``host_peer`` inside ``sess``."""
        s = self.server
        session_id = sess.session_id
        sess.guests.add(guest.peer_id)

        guest.session_ids.add(session_id)
        guest.session_id = session_id
        guest.host_peer_id = host_peer.peer_id
        guest.paired_peer_id = host_peer.peer_id
        # Compat: ``paired_peer_id`` on the host points at the last guest.
        host_peer.paired_peer_id = guest.peer_id

        await s._send(
            guest,
            Message(MessageType.RELAY_REGISTER,
                    {"session_id": session_id, "paired": True, "mode": "client"}),
        )
        await self._send_peer_list(host_peer)
        logger.info(
            "[%s] Peers paired in session %s: %s ↔ %s (guests=%d/%d)",
            guest.peer_id, session_id, host_peer.peer_id, guest.peer_id,
            len(sess.guests), self._max_guests,
        )

    async def _send_peer_list(self, host_peer: RelayPeer) -> None:
        """Send the full guest roster of ``host_peer``'s sessions."""
        guests = []
        for sid in host_peer.session_ids:
            sess = self.sessions.get(sid)
            if sess is None:
                continue
            for gid in sorted(sess.guests):
                guest = self.server._peers.get(gid)
                if guest is None:
                    continue
                guests.append({
                    "peer_id": gid,
                    "device_id": guest.device_id,
                    "device_name": guest.device_name,
                    "session_id": sid,
                })
        await self.server._send(
            host_peer,
            Message(
                MessageType.RELAY_PEER_LIST,
                {"peers": [g["peer_id"] for g in guests], "guests": guests},
            ),
        )

    # ── internals ───────────────────────────────────────────────────

    async def _handle_lookup(self, peer: RelayPeer, lookup_device: str) -> None:
        """Handle a client looking up a device/session to connect to."""
        s = self.server
        logger.debug(
            "[%s] Lookup: searching for device/session '%s' (devices=%s, sessions=%s)",
            peer.peer_id, lookup_device,
            list(self.devices.keys()), list(self.sessions.keys()),
        )
        target = self.devices.get(lookup_device)
        session_id = ""
        if target is not None and target.session_id:
            session_id = target.session_id
        elif target is None:
            logger.debug("[%s] Lookup: not a device, checking sessions", peer.peer_id)
            if lookup_device in self.sessions:
                session_id = lookup_device
        else:
            logger.debug("[%s] Lookup: device found but no session yet", peer.peer_id)

        if not session_id or session_id not in self.sessions:
            await s._send(
                peer,
                Message(MessageType.ERROR, {
                    "code": 404,
                    "message": f"Device/session {lookup_device} offline or not found",
                }),
            )
            logger.info("[%s] Lookup failed: %s", peer.peer_id, lookup_device)
            s.metrics.on_error(404)
            return

        sess = self.sessions[session_id]
        host_peer = s._peers.get(sess.host_peer_id)
        if host_peer is None or not _is_writable(host_peer):
            await s._send(
                peer,
                Message(MessageType.ERROR, {
                    "code": 404,
                    "message": f"Device/session {lookup_device} offline or not found",
                }),
            )
            logger.info("[%s] Lookup failed (host offline): %s", peer.peer_id, lookup_device)
            s.metrics.on_error(404)
            return

        if peer.peer_id in sess.guests:
            peer.session_ids.add(session_id)
            peer.session_id = session_id
            peer.host_peer_id = sess.host_peer_id
            await s._send(
                peer,
                Message(MessageType.RELAY_REGISTER,
                        {"session_id": session_id, "paired": True,
                         "mode": "client", "device_name": host_peer.device_name}),
            )
            return

        removed = self.drop_stale_guests(host_peer)
        if removed:
            logger.info(
                "[%s] Lookup: %d stale guest(s) dropped from session %s",
                peer.peer_id, removed, session_id,
            )
        current = self.sessions.get(session_id)
        if current is None or current.host_peer_id != host_peer.peer_id:
            await s._send(peer, Message.error(410, "Host disconnected"))
            return
        if len(current.guests) >= self._max_guests:
            logger.warning(
                "[%s] Lookup: session %s already has %d/%d guest(s), refusing",
                peer.peer_id, session_id, len(current.guests), self._max_guests,
            )
            await s._send(
                peer,
                Message.error(409, "Device already paired with another peer"),
            )
            return

        await self._pair_guest(current, host_peer, peer)
        logger.info(
            "[%s] Peers paired via lookup %s: %s ↔ %s",
            peer.peer_id, lookup_device, host_peer.peer_id, peer.peer_id,
        )
