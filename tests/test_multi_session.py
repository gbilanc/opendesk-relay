"""Multi-guest session tests (relay.max_guests_per_session > 1).

Covers the multi-viewer model: one host serving several guests in the same
session, explicit ``to`` routing, ambiguous-traffic refusal, per-guest cleanup
and device takeover migration.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from relay_server.config import Config
from relay_server.pairing import SessionState
from relay_server.protocol import Message, MessageType
from relay_server.server import RelayPeer, RelayServer


class FakeWriter:
    """Minimal stand-in for asyncio.StreamWriter (never does real I/O)."""

    def __init__(self) -> None:
        self.closed = False
        self.data = bytearray()

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def get_extra_info(self, _key: str, default: Any = None) -> Any:
        return default


def _config(max_guests: int = 2, broadcast: bool = False) -> Config:
    c = Config()
    c.server.host = "127.0.0.1"
    c.server.port = 0
    c.admin.enabled = False
    c.auth.enabled = False
    c.relay.max_guests_per_session = max_guests
    c.relay.broadcast_when_ambiguous = broadcast
    return c


@pytest.fixture
def sent() -> list[tuple[str, Message]]:
    return []


@pytest.fixture
def server(sent: list[tuple[str, Message]]) -> RelayServer:
    srv = RelayServer(config=_config())

    async def fake_send(peer: RelayPeer, msg: Message) -> None:
        sent.append((peer.peer_id, msg))

    srv._send = fake_send  # type: ignore[method-assign]
    return srv


def _peer(server: RelayServer, peer_id: str) -> RelayPeer:
    peer = RelayPeer(peer_id=peer_id, writer=FakeWriter(), reader=None)  # type: ignore[arg-type]
    server._peers[peer_id] = peer
    return peer


async def _register_multi(
    server: RelayServer, n_guests: int = 2
) -> tuple[RelayPeer, list[RelayPeer], str]:
    host = _peer(server, "host")
    await server._handle_register(host, {"session_id": "S1"})
    guests = [_peer(server, f"g{i}") for i in range(1, n_guests + 1)]
    for guest in guests:
        await server._handle_register(guest, {"session_id": "S1"})
    return host, guests, "S1"


class TestDefaultCap:
    def test_default_is_single_guest(self) -> None:
        assert Config().relay.max_guests_per_session == 1
        assert Config().relay.broadcast_when_ambiguous is False

    @pytest.mark.asyncio
    async def test_second_guest_refused_by_default(self) -> None:
        srv = RelayServer(config=_config(max_guests=1))
        sent: list[tuple[str, Message]] = []

        async def fake_send(peer: RelayPeer, msg: Message) -> None:
            sent.append((peer.peer_id, msg))

        srv._send = fake_send  # type: ignore[method-assign]
        await _register_multi(srv, n_guests=2)

        assert len(srv._sessions["S1"].guests) == 1
        errors = [m for pid, m in sent if pid == "g2" and m.type == MessageType.ERROR]
        assert errors and errors[0].payload["code"] == 409


class TestMultiGuestPairing:
    @pytest.mark.asyncio
    async def test_host_serves_two_guests(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, guests, sid = await _register_multi(server, 2)

        session = server._sessions[sid]
        assert isinstance(session, SessionState)
        assert session.host_peer_id == "host"
        assert session.guests == {"g1", "g2"}

        for guest in guests:
            assert guest.host_peer_id == "host"
            assert guest.session_id == sid
            paired = [
                m for pid, m in sent
                if pid == guest.peer_id
                and m.type == MessageType.RELAY_REGISTER
                and m.payload.get("paired") is True
            ]
            assert paired, f"{guest.peer_id} was not paired"

        # Host receives a roster containing both guests.
        rosters = [
            m for pid, m in sent
            if pid == "host" and m.type == MessageType.RELAY_PEER_LIST
        ]
        assert rosters, "host never received RELAY_PEER_LIST"
        assert sorted(rosters[-1].payload["peers"]) == ["g1", "g2"]
        assert {g["peer_id"] for g in rosters[-1].payload["guests"]} == {"g1", "g2"}

    @pytest.mark.asyncio
    async def test_guest_to_host_is_unambiguous(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, guests, _ = await _register_multi(server, 2)
        sent.clear()

        await server._handle_message(
            guests[0], Message.relay_route(0x70, {"seq": 1}),
        )

        to_host = [m for pid, m in sent if pid == "host"]
        assert len(to_host) == 1
        assert to_host[0].type == MessageType.PING
        assert to_host[0].payload["seq"] == 1
        assert not [m for pid, m in sent if pid == "g2"]


class TestHostToGuestRouting:
    @pytest.mark.asyncio
    async def test_explicit_to_delivers_to_one_guest(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, _, _ = await _register_multi(server, 2)
        sent.clear()

        await server._handle_message(
            host, Message.relay_route(0x70, {"seq": 7}, to="g1"),
        )

        g1 = [m for pid, m in sent if pid == "g1"]
        g2 = [m for pid, m in sent if pid == "g2"]
        assert len(g1) == 1 and g1[0].type == MessageType.PING
        assert g1[0].payload["seq"] == 7
        assert g2 == []

    @pytest.mark.asyncio
    async def test_routing_metadata_not_leaked(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, _, _ = await _register_multi(server, 2)
        sent.clear()

        await server._handle_message(
            host,
            Message.relay_route(0x70, {"seq": 8, "to": "g1"}, to="g1"),
        )

        delivered = [m for pid, m in sent if pid == "g1"]
        assert delivered
        assert "to" not in delivered[0].payload

    @pytest.mark.asyncio
    async def test_ambiguous_without_to_is_refused(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, _, _ = await _register_multi(server, 2)
        sent.clear()

        await server._handle_message(
            host, Message.relay_route(0x70, {"seq": 9}),
        )

        to_guests = [m for pid, m in sent if pid in ("g1", "g2")]
        assert to_guests == []
        errors = [m for pid, m in sent if pid == "host" and m.type == MessageType.ERROR]
        assert errors and errors[0].payload["code"] == 400

    @pytest.mark.asyncio
    async def test_unknown_target_is_refused(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, _, _ = await _register_multi(server, 2)
        sent.clear()

        await server._handle_message(
            host, Message.relay_route(0x70, {"seq": 10}, to="ghost"),
        )

        assert not [m for pid, m in sent if pid in ("g1", "g2")]
        errors = [m for pid, m in sent if pid == "host" and m.type == MessageType.ERROR]
        assert errors and errors[0].payload["code"] == 400

    @pytest.mark.asyncio
    async def test_broadcast_opt_in(self) -> None:
        srv = RelayServer(config=_config(max_guests=2, broadcast=True))
        sent: list[tuple[str, Message]] = []

        async def fake_send(peer: RelayPeer, msg: Message) -> None:
            sent.append((peer.peer_id, msg))

        srv._send = fake_send  # type: ignore[method-assign]
        host, _, _ = await _register_multi(srv, 2)
        sent.clear()

        await srv._handle_message(host, Message.relay_route(0x70, {"seq": 11}))

        assert len([m for pid, m in sent if pid == "g1"]) == 1
        assert len([m for pid, m in sent if pid == "g2"]) == 1
        assert not [m for pid, m in sent if pid == "host" and m.type == MessageType.ERROR]

    @pytest.mark.asyncio
    async def test_auth_handshake_is_demultiplexed(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, _, _ = await _register_multi(server, 2)
        sent.clear()

        auth = Message(MessageType.AUTH_REQUEST, {"password": "x"})
        auth.payload["to"] = "g2"
        await server._handle_message(host, auth)

        assert [m for pid, m in sent if pid == "g2"] == [auth]
        assert not [m for pid, m in sent if pid == "g1"]


class TestMultiGuestCleanup:
    @pytest.mark.asyncio
    async def test_one_guest_leaving_keeps_the_other(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, guests, sid = await _register_multi(server, 2)
        sent.clear()

        server._remove_peer("g1", peer=guests[0])
        await asyncio.sleep(0)

        assert server._sessions[sid].guests == {"g2"}
        assert host.paired_peer_id == "g2"
        assert "g2" in server._peers
        assert guests[1].host_peer_id == "host"

    @pytest.mark.asyncio
    async def test_host_leaving_notifies_all_guests(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, guests, sid = await _register_multi(server, 2)
        sent.clear()

        server._remove_peer("host", peer=host)
        await asyncio.sleep(0)

        assert sid not in server._sessions
        for guest in guests:
            assert guest.host_peer_id is None
            assert guest.session_id == ""
            errors = [
                m for pid, m in sent
                if pid == guest.peer_id and m.type == MessageType.ERROR
            ]
            assert errors and errors[0].payload["code"] == 410

    @pytest.mark.asyncio
    async def test_force_unpair_keeps_other_guests(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, guests, sid = await _register_multi(server, 2)

        server._force_unpair(guests[0])

        assert server._sessions[sid].guests == {"g2"}
        assert guests[0].host_peer_id is None
        assert guests[1].host_peer_id == "host"
        assert host.paired_peer_id == "g2"


class TestTakeoverMultiGuest:
    @pytest.mark.asyncio
    async def test_takeover_migrates_sessions_and_guests(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host = _peer(server, "peer-1")
        await server._handle_register(
            host, {"session_id": "S1", "device_id": "dev-1", "device_name": "Dev"},
        )
        g1 = _peer(server, "g1")
        g2 = _peer(server, "g2")
        await server._handle_register(g1, {"session_id": "S1"})
        await server._handle_register(g2, {"session_id": "S1"})
        sent.clear()

        # Same device reconnects with a new socket.
        new_host = _peer(server, "peer-2")
        await server._handle_register(new_host, {"device_id": "dev-1"})

        assert "dev-1" in server._peers
        assert server._peers["dev-1"] is new_host
        assert "peer-1" not in server._peers
        assert new_host.session_ids == {"S1"}
        assert server._sessions["S1"].host_peer_id == "dev-1"
        assert server._sessions["S1"].guests == {"g1", "g2"}
        for guest in (g1, g2):
            assert guest.host_peer_id == "dev-1"

        # Guests are told the host socket changed.
        reconnect_errors = [
            m for pid, m in sent
            if pid in ("g1", "g2") and m.type == MessageType.ERROR
            and m.payload.get("code") == 410
        ]
        assert len(reconnect_errors) == 2


class TestMultiGuestIntegration:
    @pytest.mark.asyncio
    async def test_end_to_end_targeted_routing(self) -> None:
        """Real sockets: the host addresses one viewer without leaking to the other."""
        server = RelayServer(config=_config(max_guests=2))
        task = asyncio.create_task(server.start())
        for _ in range(50):
            await asyncio.sleep(0.1)
            if server._server is not None and server._server.sockets:
                break
        else:  # pragma: no cover
            pytest.fail("server did not start")
        port = server._server.sockets[0].getsockname()[1]

        async def read(reader: asyncio.StreamReader) -> Message:
            return await asyncio.wait_for(Message.from_reader(reader), timeout=3)

        try:
            host_r, host_w = await asyncio.open_connection("127.0.0.1", port)
            Message.write(host_w, Message.relay_register(session_id="MULTI-1"))
            await host_w.drain()
            assert (await read(host_r)).payload["session_id"] == "MULTI-1"

            guests = []
            for _ in range(2):
                gr, gw = await asyncio.open_connection("127.0.0.1", port)
                Message.write(gw, Message.relay_register(session_id="MULTI-1"))
                await gw.drain()
                resp = await read(gr)
                assert resp.payload.get("paired") is True
                guests.append((gr, gw))
            # Drain the queued device-list / peer-list broadcasts on the host.
            await asyncio.sleep(0.2)
            while True:
                try:
                    await asyncio.wait_for(Message.from_reader(host_r), timeout=0.2)
                except (TimeoutError, asyncio.IncompleteReadError):
                    break

            session = server._sessions["MULTI-1"]
            assert len(session.guests) == 2
            # Server peer ids are assigned in connection order: peer-2, peer-3.
            ids = sorted(session.guests, key=lambda pid: int(pid.split("-")[1]))
            g1_id, g2_id = ids
            conn_for = dict(zip(ids, guests))
            target_conn = conn_for[g1_id]
            other_conn = conn_for[g2_id]

            Message.write(host_w, Message.relay_route(0x70, {"seq": 42}, to=g1_id))
            await host_w.drain()
            forwarded = await read(target_conn[0])
            assert forwarded.type == MessageType.PING
            assert forwarded.payload["seq"] == 42
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(Message.from_reader(other_conn[0]), timeout=0.4)

            # Without ``to`` the frame is refused as ambiguous.
            Message.write(host_w, Message.relay_route(0x70, {"seq": 43}))
            await host_w.drain()
            error = await read(host_r)
            assert error.type == MessageType.ERROR
            assert error.payload["code"] == 400

            for _r, w in guests:
                w.close()
            host_w.close()
        finally:
            await server.stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    @pytest.mark.asyncio
    async def test_guest_takeover_keeps_guest_role(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host = _peer(server, "peer-1")
        await server._handle_register(host, {"session_id": "S1"})
        guest = _peer(server, "peer-2")
        await server._handle_register(
            guest, {"session_id": "S1", "device_id": "dev-guest"},
        )
        assert server._sessions["S1"].host_peer_id == "peer-1"

        # The same guest device reconnects with a new socket.
        new_guest = _peer(server, "peer-3")
        await server._handle_register(new_guest, {"device_id": "dev-guest"})

        assert server._sessions["S1"].host_peer_id == "peer-1", \
            "a reconnecting guest must not take over the host role"
        assert server._sessions["S1"].guests == {"dev-guest"}
        assert new_guest.host_peer_id == "peer-1"
        paired = [
            m for pid, m in sent
            if pid == "dev-guest" and m.type == MessageType.RELAY_REGISTER
            and m.payload.get("paired") is True
        ]
        assert paired

    @pytest.mark.asyncio
    async def test_host_may_own_two_sessions(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host = _peer(server, "peer-1")
        await server._handle_register(host, {"session_id": "S1", "device_id": "dev-h"})
        await server._handle_register(host, {"session_id": "S2"})

        assert host.session_ids == {"S1", "S2"}
        assert server._sessions["S1"].host_peer_id == "dev-h"
        assert server._sessions["S2"].host_peer_id == "dev-h"

        # Each session gets its own guest, routed independently.
        g1 = _peer(server, "g1")
        g2 = _peer(server, "g2")
        await server._handle_register(g1, {"session_id": "S1"})
        await server._handle_register(g2, {"session_id": "S2"})
        assert server._sessions["S1"].guests == {"g1"}
        assert server._sessions["S2"].guests == {"g2"}

        await server._handle_message(
            g1, Message.relay_route(0x70, {"seq": 1}),
        )
        assert [m for pid, m in sent if pid == "dev-h"]


class TestOrphanSessionReaping:
    @pytest.mark.asyncio
    async def test_reap_detaches_guests(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host, guests, sid = await _register_multi(server, 2)
        # Simulate a crashed host: gone from the registry, session left behind.
        server._peers.pop(host.peer_id)
        sent.clear()

        removed = server._reap_orphan_sessions()
        await asyncio.sleep(0)  # let the scheduled 410 sends run

        assert removed == 1
        assert sid not in server._sessions
        for guest in guests:
            assert guest.host_peer_id is None
            assert sid not in guest.session_ids
            assert guest.session_id == ""
        errors = [m for _pid, m in sent if m.type == MessageType.ERROR]
        assert len(errors) == 2
        assert all(m.payload.get("code") == 410 for m in errors)

    @pytest.mark.asyncio
    async def test_remove_peer_with_stale_transient_id(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        """_remove_peer must resolve the canonical device_id key."""
        host = _peer(server, "peer-1")
        await server._handle_register(host, {"device_id": "dev-1"})
        sid = host.session_id
        assert "dev-1" in server._peers and "peer-1" not in server._peers

        # _handle_client used to pass the transient local id here.
        server._remove_peer("peer-1", peer=host)

        assert server._peers == {}
        assert sid not in server._sessions
        assert "dev-1" not in server._devices

    @pytest.mark.asyncio
    async def test_takeover_then_disconnect_leaves_no_session(
        self, server: RelayServer, sent: list[tuple[str, Message]]
    ) -> None:
        host = _peer(server, "peer-1")
        await server._handle_register(host, {"device_id": "dev-1"})
        sid = host.session_id

        new_host = _peer(server, "peer-2")
        await server._handle_register(new_host, {"device_id": "dev-1"})
        assert sid in server._sessions

        # Same stale-id scenario: the finally block still holds "peer-2".
        server._remove_peer("peer-2", peer=new_host)

        assert server._peers == {}
        assert server._sessions == {}
        assert server._devices == {}
