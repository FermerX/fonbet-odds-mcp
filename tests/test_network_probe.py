from __future__ import annotations

import asyncio
import errno
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from fonbet_mcp import network_probe as net
from fonbet_mcp.client import FonbetClient


def dns_answers(*addresses):
    answers = []
    for address in addresses:
        version = ipaddress.ip_address(address).version
        family = socket.AF_INET if version == 4 else socket.AF_INET6
        sockaddr = (address, 443) if version == 4 else (address, 443, 0, 0)
        answers.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
    return answers


def connection(ip="93.184.215.14"):
    return {"ip": ip, "tcp": {"status": "not_run"}, "tls": {"status": "not_run"}}


class NetworkProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_system_dns_preserves_order_and_caps_both_families(self):
        loop = asyncio.get_running_loop()
        resolver = AsyncMock(side_effect=[
            dns_answers("2606:4700::1", "93.184.215.14", "2606:4700::2", "2606:4700::3",
                        "1.1.1.1", "1.0.0.1", "1.1.1.1"),
            dns_answers("2606:4700::4", "1.0.0.1"),
        ])
        probe = net.NetworkProbe()
        with patch.object(loop, "getaddrinfo", resolver), patch.object(probe, "_probe_address", AsyncMock()) as outbound:
            result = await probe.run()
        self.assertEqual(resolver.await_count, 2)
        self.assertEqual(outbound.await_count, 5)
        fonbet, control = result["targets"]
        self.assertEqual((fonbet["host"], control["host"]), (net.FONBET_HOST, net.CONTROL_HOST))
        self.assertEqual([row["order"] for row in fonbet["dns"]["addresses"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual([row["order"] for row in fonbet["connections"]], [1, 2, 3, 5])
        self.assertEqual(control["connections"][0]["ip"], "1.0.0.1")
        self.assertEqual(fonbet["dns"]["families"], {"IPv4": "present", "IPv6": "present"})
        self.assertGreaterEqual(fonbet["dns"]["duration_ms"], 0)

    async def test_reports_absent_family_and_dns_error_without_leaking_messages(self):
        async def resolve(host):
            if host == net.FONBET_HOST:
                return dns_answers("2606:4700::1")
            raise socket.gaierror(socket.EAI_AGAIN, "private resolver details")

        probe = net.NetworkProbe()
        with patch.object(probe, "_resolve", resolve), patch.object(probe, "_probe_address", AsyncMock()):
            result = await probe.run()
        fonbet, control = result["targets"]
        self.assertEqual(fonbet["dns"]["families"], {"IPv4": "absent", "IPv6": "present"})
        self.assertEqual(control["dns"]["families"], {"IPv4": "unknown", "IPv6": "unknown"})
        self.assertEqual(control["dns"]["status"], "error")
        self.assertEqual(control["dns"]["error_type"], "gaierror")
        self.assertEqual(control["dns"]["errno"], socket.EAI_AGAIN)
        self.assertNotIn("private resolver details", json.dumps(result))
        probe = net.NetworkProbe()
        with (patch.object(probe, "_resolve", AsyncMock(return_value=dns_answers("93.184.215.14"))),
              patch.object(probe, "_probe_address", AsyncMock())):
            result = await probe.run()
        self.assertEqual(result["targets"][0]["dns"]["families"], {"IPv4": "present", "IPv6": "absent"})

    async def test_dns_timeout_leaves_no_tcp_attempt_and_prevents_resolver_backlog(self):
        release = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def slow_resolve(*args, **kwargs):
            await release.wait()
            return dns_answers("93.184.215.14")

        probe = net.NetworkProbe()
        with (patch.object(loop, "getaddrinfo", AsyncMock(side_effect=slow_resolve)) as resolver,
              patch.object(net, "PHASE_TIMEOUT", 0.02),
              patch.object(probe, "_probe_address", AsyncMock()) as outbound):
            result = await probe.run()
            self.assertEqual([item["dns"]["status"] for item in result["targets"]], ["timeout", "timeout"])
            self.assertEqual(result["targets"][0]["dns"]["families"], {"IPv4": "unknown", "IPv6": "unknown"})
            self.assertEqual((await probe.run())["status"], "resolver_busy")
            outbound.assert_not_awaited()
            self.assertEqual(resolver.await_count, 2)
            waiting = tuple(probe.pending_dns)
            release.set()
            await asyncio.gather(*waiting)
        self.assertEqual((await probe.run())["status"], "rate_limited")

    async def test_non_public_addresses_never_reach_socket_creation(self):
        candidates = [
            "0.0.0.0", "10.1.2.3", "100.64.0.1", "127.0.0.1", "169.254.1.2", "192.0.0.9",
            "192.0.2.1", "192.88.99.1", "198.18.0.1", "224.1.1.1", "240.0.0.1",
            "::", "::1", "::ffff:8.8.8.8", "64:ff9b::a00:1", "2001:db8::1", "2002::1",
            "3fff::1", "fc00::1", "fe80::1", "ff02::1",
        ]
        probe = net.NetworkProbe()
        with patch.object(probe, "_resolve", AsyncMock(return_value=dns_answers(*candidates))):
            result = await probe.run()
        for target in result["targets"]:
            self.assertEqual(len(target["dns"]["addresses"]), len(candidates))
            self.assertTrue(all(not row["eligible"] for row in target["dns"]["addresses"]))
            self.assertEqual(target["connections"], [])
        entry = connection("127.0.0.1")
        with patch.object(net.socket, "socket") as socket_factory:
            await probe._probe_address(net.FONBET_HOST, entry)
        socket_factory.assert_not_called()
        self.assertEqual(entry["tcp"]["status"], "blocked")

    async def test_tcp_then_verified_tls_with_original_sni_and_cleanup(self):
        loop = asyncio.get_running_loop()
        sock = Mock()
        writer = Mock(wait_closed=AsyncMock())
        entry = connection()
        opener = AsyncMock(return_value=(object(), writer))
        with (patch.object(net.socket, "socket", return_value=sock) as factory,
              patch.object(loop, "sock_connect", AsyncMock()) as tcp,
              patch.object(asyncio, "open_connection", opener)):
            await net.NetworkProbe()._probe_address(net.FONBET_HOST, entry)
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        tcp.assert_awaited_once_with(sock, (entry["ip"], 443))
        self.assertEqual(opener.call_args.kwargs["server_hostname"], net.FONBET_HOST)
        self.assertEqual(opener.call_args.kwargs["ssl"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(opener.call_args.kwargs["ssl"].check_hostname)
        self.assertEqual((entry["tcp"]["status"], entry["tls"]["status"]), ("ok", "ok"))
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        writer.transport.abort.assert_called_once()
        sock.close.assert_not_called()

    async def test_tcp_timeout_and_refused_close_socket_and_skip_tls(self):
        loop = asyncio.get_running_loop()

        async def hang(*_):
            await asyncio.Event().wait()

        for connect, expected_status, expected_errno in (
            (AsyncMock(side_effect=hang), "timeout", None),
            (AsyncMock(side_effect=ConnectionRefusedError(errno.ECONNREFUSED, "sensitive")), "error",
             errno.ECONNREFUSED),
        ):
            with self.subTest(status=expected_status):
                sock = Mock()
                entry = connection()
                with (patch.object(net.socket, "socket", return_value=sock),
                      patch.object(loop, "sock_connect", connect), patch.object(net, "PHASE_TIMEOUT", 0.02),
                      patch.object(asyncio, "open_connection", AsyncMock()) as tls):
                    await net.NetworkProbe()._probe_address(net.FONBET_HOST, entry)
                self.assertEqual(entry["tcp"]["status"], expected_status)
                self.assertEqual(entry["tcp"]["errno"], expected_errno)
                self.assertEqual(entry["tls"]["status"], "not_run")
                sock.close.assert_called_once()
                tls.assert_not_awaited()

    async def test_tls_verification_error_and_cancellation_close_socket(self):
        loop = asyncio.get_running_loop()
        probe = net.NetworkProbe()
        sock = Mock()
        entry = connection("2606:4700::1")
        with (patch.object(net.socket, "socket", return_value=sock),
              patch.object(loop, "sock_connect", AsyncMock()) as tcp,
              patch.object(asyncio, "open_connection", AsyncMock(side_effect=ssl.SSLCertVerificationError(
                  1, "sensitive hostname from certificate",
              )))):
            await probe._probe_address(net.FONBET_HOST, entry)
        tcp.assert_awaited_once_with(sock, (entry["ip"], 443, 0, 0))
        self.assertEqual(entry["tls"]["error_code"], "certificate_verification_failed")
        self.assertNotIn("sensitive", json.dumps(entry))
        sock.close.assert_called_once()

        started = asyncio.Event()

        async def hang(**kwargs):
            started.set()
            await asyncio.Event().wait()

        sock.reset_mock()
        entry = connection()
        with (patch.object(net.socket, "socket", return_value=sock),
              patch.object(loop, "sock_connect", AsyncMock()),
              patch.object(asyncio, "open_connection", hang)):
            job = asyncio.create_task(probe._probe_address(net.FONBET_HOST, entry))
            await asyncio.wait_for(started.wait(), 1)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assertEqual(entry["tls"]["status"], "cancelled")
        sock.close.assert_called_once()

    async def test_real_loopback_tls_validates_sni_and_preserves_httpx_trace(self):
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, net.FONBET_HOST)])
        now = datetime.now(timezone.utc)
        certificate = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(minutes=5))
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName(net.FONBET_HOST), x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            ]), critical=False)
            .sign(key, hashes.SHA256())
        )
        with tempfile.TemporaryDirectory() as directory:
            cert_file, key_file = Path(directory) / "cert.pem", Path(directory) / "key.pem"
            cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
            key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(cert_file, key_file)
            client_context = ssl.create_default_context(cafile=str(cert_file))

        server_names = []
        server_context.sni_callback = lambda _sock, server_name, _ctx: server_names.append(server_name)
        disconnected = asyncio.Event()
        payloads = []

        async def handler(reader, writer):
            try:
                first = await reader.readline()
                payloads.append(first)
                if first.startswith(b"GET "):
                    await reader.readuntil(b"\r\n\r\n")
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                    await writer.drain()
            finally:
                writer.close()
                disconnected.set()

        listener = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=server_context)
        async with listener:
            port = listener.sockets[0].getsockname()[1]
            entry = connection("127.0.0.1")
            # Permit only the loopback test socket and use its explicitly trusted
            # certificate. Production tests separately assert loopback is blocked.
            with (patch.object(net, "is_public", lambda address: address.is_loopback),
                  patch.object(net, "PORT", port),
                  patch.object(net.ssl, "create_default_context", return_value=client_context)):
                await net.NetworkProbe()._probe_address(net.FONBET_HOST, entry)
            await asyncio.wait_for(disconnected.wait(), 1)
            self.assertEqual((entry["tcp"]["status"], entry["tls"]["status"]), ("ok", "ok"))
            self.assertEqual(server_names, [net.FONBET_HOST])
            self.assertEqual(payloads, [b""])

            client = FonbetClient(f"https://127.0.0.1:{port}", network_diagnostics=True,
                                  transport=httpx.AsyncHTTPTransport(verify=client_context))
            try:
                with self.assertLogs("fonbet_mcp.network_diagnostics", "INFO") as logs:
                    async with asyncio.timeout(2):
                        self.assertEqual(await client.current_line(), {})
            finally:
                await client.aclose()
            attempt = json.loads(logs.records[0].getMessage())
            self.assertEqual(attempt["event"], "fonbet_http_attempt")
            for stage in ("connect_tcp", "tls_handshake", "response_headers", "response_body"):
                self.assertGreater(attempt["phase_ms"][stage], 0)

    async def test_deadline_and_parallel_calls(self):
        probe = net.NetworkProbe()
        started = asyncio.Event()

        async def hang(*_):
            started.set()
            await asyncio.Event().wait()

        with patch.object(probe, "_resolve", hang), patch.object(net, "DEADLINE", 0.05):
            job = asyncio.create_task(probe.run())
            await asyncio.wait_for(started.wait(), 1)
            self.assertEqual((await probe.run())["status"], "busy")
            result = await asyncio.wait_for(job, 1)
        self.assertEqual(result["status"], "deadline")
        self.assertEqual(result["deadline_ms"], 50)
        self.assertLess(result["duration_ms"], 1000)
        self.assertEqual([r["dns"]["status"] for r in result["targets"]], ["cancelled", "cancelled"])
        self.assertFalse(probe.active)

    def test_flag_preserves_existing_schemas_and_only_explicit_call_uses_probe(self):
        script = """
import asyncio
import json
from unittest.mock import AsyncMock
from fonbet_mcp import server
async def run():
    schemas = [tool.model_dump(mode="json") for tool in await server.mcp.list_tools()]
    if server.settings.network_probe_enabled:
        probe = server.network_probe.run = AsyncMock(return_value={"status": "complete"})
        await server.mcp.call_tool("fonbet_value_check", {"decimal_odds": 2, "estimated_probability": 0.6})
        probe.assert_not_awaited()
        try:
            await server.mcp.call_tool("fonbet_network_probe", {"host": "127.0.0.1"})
        except ValueError:
            pass
        else:
            raise AssertionError("Unexpected arguments should be rejected")
        probe.assert_not_awaited()
        await server.mcp.call_tool("fonbet_network_probe", {})
        probe.assert_awaited_once_with()
    print(json.dumps(schemas))
asyncio.run(run())
"""
        baseline, visible = [
            json.loads(subprocess.check_output([sys.executable, "-c", script], text=True, timeout=10,
                                               env={**os.environ, "FONBET_NETWORK_PROBE_ENABLED": flag}))
            for flag in ("false", "true")
        ]
        self.assertEqual(len(baseline), 11)
        self.assertEqual(visible[:-1], baseline)
        self.assertEqual(len(visible), 12)
        self.assertEqual(visible[-1]["name"], "fonbet_network_probe")
        self.assertEqual(visible[-1]["inputSchema"]["properties"], {})
