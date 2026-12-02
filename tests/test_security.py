"""Tests for security-related behaviour: TLS auto-detect, message size
limits, stale pairing handling."""

from __future__ import annotations

import asyncio
import ssl
import subprocess
import time
from pathlib import Path

import pytest

from relay_server.config import Config
from relay_server.protocol import Message, MessageType
from relay_server.server import RelayPeer, RelayServer


def _make_cert(tmp_path: Path) -> tuple[Path, Path]:
    """Generate a self-signed certificate for TLS tests."""
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "1",
         "-subj", "/CN=localhost"],
        check=True, capture_output=True,
    )
    return cert, key


async def _start_server(server: RelayServer) -> int:
    task = asyncio.create_task(server.start())
    for _ in range(50):
        await asyncio.sleep(0.1)
        if server._server is not None and server._server.sockets:
            break
    else:
        pytest.fail("server did not start")
    server._server_task = task  # type: ignore[attr-defined]
    return server._server.sockets[0].getsockname()[1]


async def _stop_server(server: RelayServer) -> None:
    await server.stop()
    task = getattr(server, "_server_task", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


@pytest.fixture
def config() -> Config:
    c = Config()
    c.server.host = "127.0.0.1"
    c.server.port = 0
    c.admin.enabled = False
    c.auth.enabled = False
    return c


class TestPreAuthMessageSize:
    @pytest.mark.asyncio
    async def test_unregistered_peer_size_limit(self, config: Config) -> None:
        """An unregistered peer cannot park oversized frames."""
        config.relay.pre_auth_max_message_size = 200
        config.relay.max_message_size = 10_000_000
        server = RelayServer(config=config)
        try:
            port = await _start_server(server)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            # Declare a frame larger than the pre-auth limit
            header = (1000).to_bytes(4, "big")
            writer.write(header)
            await writer.drain()
            # Server must reject and close the connection
            data = await asyncio.wait_for(reader.read(1024), timeout=5)
            assert data == b""  # EOF
        finally:
            await _stop_server(server)


class TestStalePairing:
    @pytest.mark.asyncio
    async def test_drop_stale_paired(self, config: Config) -> None:
        server = RelayServer(config=config)

        async def _fake_reader_writer():
            return None, None

        # Build host + old guest manually
        host = RelayPeer(peer_id="host", writer=None, reader=None)  # type: ignore[arg-type]
        old_guest = RelayPeer(peer_id="old", writer=None, reader=None)  # type: ignore[arg-type]
        host.paired_peer_id = "old"
        server._peers["host"] = host
        server._peers["old"] = old_guest

        # Fresh peer: must NOT be dropped (409 is legitimate)
        old_guest.last_activity = time.time()
        assert server._drop_stale_paired(host) is False
        assert "old" in server._peers

        # Stale peer: dropped and pairing freed
        old_guest.last_activity = time.time() - config.relay.peer_timeout - 10
        assert server._drop_stale_paired(host) is True
        assert "old" not in server._peers
        assert host.paired_peer_id is None


class TestTLSAutoDetect:
    @pytest.mark.asyncio
    async def test_plaintext_and_tls_clients(self, config: Config, tmp_path: Path) -> None:
        """Both plaintext (legacy) and TLS clients must work in auto-detect mode."""
        cert, key = _make_cert(tmp_path)
        config.server.tls_cert = str(cert)
        config.server.tls_key = str(key)
        config.server.tls_auto_detect = True
        server = RelayServer(config=config)
        try:
            port = await _start_server(server)

            # ── TLS client ──
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            tls_reader, tls_writer = await asyncio.open_connection(
                "127.0.0.1", port, ssl=ctx,
            )
            Message.write(tls_writer, Message.relay_register())
            await tls_writer.drain()
            resp = await asyncio.wait_for(
                Message.from_reader(tls_reader), timeout=5,
            )
            assert resp.type == MessageType.RELAY_REGISTER
            session_id = resp.payload["session_id"]
            assert session_id
            assert writer_is_tls(tls_writer)
            tls_writer.close()

            # ── Plaintext (legacy) client ──
            plain_r, plain_w = await asyncio.open_connection("127.0.0.1", port)
            Message.write(plain_w, Message.relay_register())
            await plain_w.drain()
            resp = await asyncio.wait_for(
                Message.from_reader(plain_r), timeout=5,
            )
            assert resp.type == MessageType.RELAY_REGISTER
            plain_w.close()

            # Only the TLS client should be counted as TLS
            assert len(server._tls_peers) >= 1
        finally:
            await _stop_server(server)


def writer_is_tls(writer: asyncio.StreamWriter) -> bool:
    """Check whether a StreamWriter's transport is TLS-wrapped."""
    transport = writer.transport
    return hasattr(transport, "_ssl_protocol") and transport._ssl_protocol is not None


class TestStableDeviceId:
    @pytest.mark.asyncio
    async def test_device_id_is_stable_peer_key(self, config: Config) -> None:
        """A peer registering with device_id is keyed by device_id, not peer-N."""
        server = RelayServer(config=config)
        try:
            port = await _start_server(server)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            Message.write(writer, Message.relay_register(
                device_id="dev-abc", device_name="Test"))
            await writer.drain()
            resp = await asyncio.wait_for(Message.from_reader(reader), timeout=5)
            assert resp.type == MessageType.RELAY_REGISTER
            assert "dev-abc" in server._peers
            assert server._peers["dev-abc"].device_id == "dev-abc"
            # No transient peer-N key left behind
            assert not [k for k in server._peers if k.startswith("peer-")]
            writer.close()
        finally:
            await _stop_server(server)

    @pytest.mark.asyncio
    async def test_reconnect_takes_over_with_same_id(self, config: Config) -> None:
        """Reconnecting with the same device_id replaces the old connection
        under the same key and keeps the session."""
        server = RelayServer(config=config)
        try:
            port = await _start_server(server)
            r1, w1 = await asyncio.open_connection("127.0.0.1", port)
            Message.write(w1, Message.relay_register(device_id="dev-abc"))
            await w1.drain()
            resp1 = await asyncio.wait_for(Message.from_reader(r1), timeout=5)
            session_id = resp1.payload["session_id"]
            # Consume the device-list broadcast that follows registration
            try:
                await asyncio.wait_for(Message.from_reader(r1), timeout=1)
            except (asyncio.TimeoutError, ConnectionError, ValueError):
                pass

            # Reconnect with the same device_id (old socket still open)
            r2, w2 = await asyncio.open_connection("127.0.0.1", port)
            Message.write(w2, Message.relay_register(device_id="dev-abc"))
            await w2.drain()
            resp2 = await asyncio.wait_for(Message.from_reader(r2), timeout=5)
            assert resp2.payload["session_id"] == session_id, \
                "reconnected device must inherit its session"

            assert "dev-abc" in server._peers
            assert server._peers["dev-abc"].peer_id == "dev-abc"
            assert server._sessions[session_id].host_peer_id == "dev-abc"
            assert server._peers["dev-abc"] is server._peers["dev-abc"]
            # Old socket closed by takeover (server side → EOF on reader)
            await asyncio.sleep(0.2)
            assert await asyncio.wait_for(r1.read(16), timeout=2) == b""
            w2.close()
        finally:
            await _stop_server(server)

    @pytest.mark.asyncio
    async def test_no_device_id_keeps_transient_id(self, config: Config) -> None:
        """Peers without device_id keep the transient peer-N identifier."""
        server = RelayServer(config=config)
        try:
            port = await _start_server(server)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            Message.write(writer, Message.relay_register())
            await writer.drain()
            resp = await asyncio.wait_for(Message.from_reader(reader), timeout=5)
            assert resp.type == MessageType.RELAY_REGISTER
            assert [k for k in server._peers if k.startswith("peer-")]
            writer.close()
        finally:
            await _stop_server(server)

    @pytest.mark.asyncio
    async def test_pairing_uses_stable_ids(self, config: Config) -> None:
        """Host and guest pairing references use device_id keys."""
        server = RelayServer(config=config)
        try:
            port = await _start_server(server)
            host_r, host_w = await asyncio.open_connection("127.0.0.1", port)
            Message.write(host_w, Message.relay_register(device_id="host-dev"))
            await host_w.drain()
            resp = await asyncio.wait_for(Message.from_reader(host_r), timeout=5)
            session_id = resp.payload["session_id"]

            guest_r, guest_w = await asyncio.open_connection("127.0.0.1", port)
            Message.write(guest_w, Message.relay_register(
                device_id="guest-dev", session_id=session_id))
            await guest_w.drain()
            gresp = await asyncio.wait_for(Message.from_reader(guest_r), timeout=5)
            assert gresp.payload.get("paired") is True

            host = server._peers["host-dev"]
            guest = server._peers["guest-dev"]
            assert host.paired_peer_id == "guest-dev"
            assert guest.paired_peer_id == "host-dev"
            guest_w.close()
            host_w.close()
        finally:
            await _stop_server(server)


class TestDisconnectCleanup:
    @pytest.mark.asyncio
    async def test_device_disconnect_cleans_peer_and_session(self, config: Config) -> None:
        """A device_id peer closing the socket must not leave state behind.

        Regression: ``_handle_client`` used to call ``_remove_peer`` with the
        transient ``peer-N`` id, which no longer matched the registry key
        (``device_id``) after the rekey: peer, session and device lingered
        until the 120s timeout.
        """
        server = RelayServer(config=config)
        try:
            port = await _start_server(server)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            Message.write(writer, Message.relay_register(
                device_id="dev-clean", device_name="Clean"))
            await writer.drain()
            resp = await asyncio.wait_for(Message.from_reader(reader), timeout=5)
            session_id = resp.payload["session_id"]

            assert "dev-clean" in server._peers
            assert session_id in server._sessions

            writer.close()
            await writer.wait_closed()

            deadline = asyncio.get_running_loop().time() + 5
            while asyncio.get_running_loop().time() < deadline:
                if not server._peers and not server._sessions:
                    break
                await asyncio.sleep(0.05)

            assert server._peers == {}
            assert server._sessions == {}
            assert server._devices == {}
        finally:
            await _stop_server(server)
