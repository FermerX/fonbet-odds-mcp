from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import ssl
import unittest
from dataclasses import replace
from unittest.mock import patch

import httpx
from mcp.server.fastmcp.exceptions import ToolError

from fonbet_mcp.client import FonbetClient, FonbetCooldownError, RequestMetrics, RequestPolicy, request_metrics
from fonbet_mcp.config import load_settings
from fonbet_mcp.network_diagnostics import tool_id

LOGGER = "fonbet_mcp.network_diagnostics"
MARKER = "sensitive-diagnostics-test-marker"


def records(logs, event):
    return [entry for line in logs.records if (entry := json.loads(line.getMessage()))["event"] == event]


class BrokenBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"{"
        raise httpx.ReadTimeout(MARKER)


class NetworkDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def make_client(self, handler=None, *, enabled=True, base_url="https://fonbet.test",
                    transport=None, **policy):
        client = FonbetClient(
            base_url, network_diagnostics=enabled,
            policy=RequestPolicy(**{
                "requests_per_second": 10000, "retries": 2, "max_retry_delay": 0.006, **policy,
            }),
            transport=httpx.MockTransport(handler) if handler is not None else transport,
        )
        self.addAsyncCleanup(client.aclose)
        return client

    def test_flag_is_false_by_default_and_opt_in(self):
        with patch.dict(os.environ, {}, clear=True), patch("fonbet_mcp.config.load_dotenv"):
            self.assertFalse(load_settings().network_diagnostics)
            with patch.dict(os.environ, {"FONBET_NETWORK_DIAGNOSTICS": "true"}):
                self.assertTrue(load_settings().network_diagnostics)

    async def test_success_and_cached_result_do_not_create_duplicate_attempts(self):
        calls = 0

        def handler(request):
            nonlocal calls
            calls += 1
            self.assertTrue(callable(request.extensions.get("trace")))
            return httpx.Response(200, json={"events": []})

        client = self.make_client(handler)
        with self.assertLogs(LOGGER, "INFO") as logs:
            await client.current_line()
            await client.current_line()
        self.assertEqual(calls, 1)
        [attempt] = records(logs, "fonbet_http_attempt")
        [operation] = records(logs, "fonbet_http_operation")
        self.assertEqual(attempt["operation_id"], operation["operation_id"])
        self.assertEqual((attempt["kind"], attempt["attempt"], attempt["http_status"]), ("line", 1, 200))
        self.assertLessEqual(attempt["started_at"], attempt["ended_at"])
        self.assertIsNone(attempt["retry_reason"])
        self.assertFalse(attempt["trace_observed"])
        self.assertEqual(attempt["phase_ms"], {})
        self.assertEqual(operation["outcome"], "success")
        self.assertEqual(operation["attempts"], 1)
        self.assertGreaterEqual(operation["elapsed_ms"], operation["http_ms"] + operation["parse_ms"] - 0.001)

    async def test_retries_for_connect_read_write_and_pool_timeouts(self):
        for exception, code in ((httpx.ConnectTimeout, "connect_timeout"), (httpx.ReadTimeout, "read_timeout"),
                                (httpx.WriteTimeout, "write_timeout"), (httpx.PoolTimeout, "pool_timeout")):
            with self.subTest(exception=exception.__name__):
                calls = []

                def handler(request):
                    calls.append(request)
                    if len(calls) == 1:
                        raise exception("", request=request)
                    return httpx.Response(200, json={})

                client = self.make_client(handler)
                with self.assertLogs(LOGGER, "INFO") as logs:
                    await client.event_view(1)
                self.assertEqual(len(calls), 2)
                first, second = records(logs, "fonbet_http_attempt")
                self.assertEqual(first["kind"], "event")
                self.assertEqual(first["exception_type"], exception.__name__)
                self.assertEqual(first["retry_reason"], code)
                self.assertTrue(first["description"])
                self.assertIsNone(first["http_status"])
                self.assertEqual(first["backoff_ms"], 6)
                self.assertGreater(first["backoff_elapsed_ms"], 0)
                self.assertEqual(second["http_status"], 200)

    async def test_two_timeouts_then_success_and_exhaustion(self):
        for final_ok in (True, False):
            with self.subTest(final_ok=final_ok):
                count = 0

                def handler(request):
                    nonlocal count
                    count += 1
                    if count == 3 and final_ok:
                        return httpx.Response(200, json={})
                    raise (httpx.ConnectTimeout if count == 1 else httpx.ReadTimeout)(MARKER, request=request)

                client = self.make_client(handler)
                with self.assertLogs(LOGGER, "INFO") as logs:
                    if final_ok:
                        await client.current_line()
                    else:
                        with self.assertRaises(httpx.ReadTimeout):
                            await client.current_line()
                attempts = records(logs, "fonbet_http_attempt")
                self.assertEqual([row["attempt"] for row in attempts], [1, 2, 3])
                self.assertEqual([row["retry_reason"] for row in attempts], ["connect_timeout", "read_timeout", None])
                self.assertEqual(count, 3)
                [operation] = records(logs, "fonbet_http_operation")
                self.assertEqual(operation["outcome"], "success" if final_ok else "read_timeout")
                self.assertEqual(operation["attempts"], count)

    async def test_status_429_with_retry_after_and_shared_cooldown(self):
        for retry_after in ("0.005", "30"):
            with self.subTest(retry_after=retry_after):
                count = 0

                def handler(_):
                    nonlocal count
                    count += 1
                    if count == 1:
                        return httpx.Response(429, headers={"Retry-After": retry_after})
                    return httpx.Response(200, json={})

                client = self.make_client(handler)
                with self.assertLogs(LOGGER, "INFO") as logs:
                    if retry_after == "30":
                        with self.assertRaises(httpx.HTTPStatusError):
                            await client.current_line()
                        with self.assertRaises(FonbetCooldownError):
                            await client.event_view(2)
                    else:
                        await client.current_line()
                first = records(logs, "fonbet_http_attempt")[0]
                self.assertEqual(first["http_status"], 429)
                self.assertEqual(first["retry_after_ms"], float(retry_after) * 1000)
                if retry_after == "30":
                    self.assertIsNone(first["retry_reason"])
                    paused = records(logs, "fonbet_http_operation")[-1]
                    self.assertEqual(paused["attempts"], 0)
                    self.assertEqual(paused["outcome"], "retry_after_cooldown")
                    self.assertEqual(count, 1)
                else:
                    self.assertEqual(first["retry_reason"], "http_429")
                    self.assertEqual(count, 2)

    async def test_403_is_terminal_and_503_is_retryable(self):
        for status, expected_count in ((403, 1), (503, 2)):
            with self.subTest(status=status):
                count = 0

                def handler(_):
                    nonlocal count
                    count += 1
                    return httpx.Response(status if count == 1 else 200, json={})

                client = self.make_client(handler)
                with self.assertLogs(LOGGER, "INFO") as logs:
                    if status == 403:
                        with self.assertRaises(httpx.HTTPStatusError):
                            await client.current_line()
                    else:
                        await client.current_line()
                first = records(logs, "fonbet_http_attempt")[0]
                self.assertEqual(first["http_status"], status)
                self.assertEqual(first["error_code"], "http_403" if status == 403 else "http_5xx")
                self.assertEqual(first["retry_reason"], "http_5xx" if status == 503 else None)
                self.assertEqual(count, expected_count)

    async def test_dns_tls_and_generic_connect_errors_are_distinguished(self):
        for cause, code in ((socket.gaierror(-2, MARKER), "dns_error"),
                            (ssl.SSLCertVerificationError(1, MARKER), "tls_error"),
                            (OSError(MARKER), "connect_error")):
            with self.subTest(code=code):
                def handler(request):
                    raise httpx.ConnectError(MARKER, request=request) from cause

                client = self.make_client(handler, retries=0)
                with self.assertLogs(LOGGER, "INFO") as logs:
                    with self.assertRaises(httpx.ConnectError):
                        await client.current_line()
                [attempt] = records(logs, "fonbet_http_attempt")
                self.assertEqual((attempt["exception_type"], attempt["error_code"]), ("ConnectError", code))
                self.assertNotIn(MARKER, str(logs.output))

    async def test_trace_records_tls_and_body_failure_after_receiving_status(self):
        async def handler(request):
            trace = request.extensions["trace"]
            await trace("connection.start_tls.started", {"server_hostname": MARKER})
            await trace("connection.start_tls.complete", {"return_value": MARKER})
            return httpx.Response(200, stream=BrokenBody(), headers={"Set-Cookie": MARKER})

        client = self.make_client(handler, retries=0)
        with self.assertLogs(LOGGER, "INFO") as logs:
            with self.assertRaises(httpx.ReadTimeout):
                await client.current_line()
        [attempt] = records(logs, "fonbet_http_attempt")
        self.assertEqual(attempt["http_status"], 200)
        self.assertEqual(attempt["exception_type"], "ReadTimeout")
        self.assertIn("tls_handshake", attempt["phase_ms"])
        self.assertNotIn(MARKER, str(logs.output))

    async def test_coalescing_logs_individual_wait_without_double_counting(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(_):
            started.set()
            await release.wait()
            return httpx.Response(200, json={})

        client = self.make_client(handler)
        owner, joiner, cancelled_joiner = RequestMetrics(), RequestMetrics(), RequestMetrics()

        async def lookup(identifier, metrics):
            name = tool_id.set(identifier)
            token = request_metrics.set(metrics)
            try:
                return await client.current_line_snapshot()
            finally:
                request_metrics.reset(token)
                tool_id.reset(name)

        with self.assertLogs(LOGGER, "INFO") as logs:
            first = asyncio.create_task(lookup("owner", owner))
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(lookup("joiner", joiner))
            cancelled = asyncio.create_task(lookup("cancelled-joiner", cancelled_joiner))
            await asyncio.sleep(0)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            release.set()
            left, right = await asyncio.gather(first, second)
        self.assertIs(left, right)
        [attempt] = records(logs, "fonbet_http_attempt")
        joins = records(logs, "fonbet_http_join")
        self.assertEqual((owner.http_requests, joiner.http_requests, cancelled_joiner.http_requests), (1, 0, 0))
        self.assertEqual((joiner.coalesced_requests, cancelled_joiner.coalesced_requests), (1, 1))
        self.assertEqual(attempt["tool_id"], "owner")
        self.assertEqual({row["operation_id"] for row in joins}, {attempt["operation_id"]})
        self.assertEqual({(row["tool_id"], row["outcome"]) for row in joins},
                         {("joiner", "completed"), ("cancelled-joiner", "cancelled")})

    async def test_application_semaphore_wait_and_rate_wait_are_measured_separately(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            if "eventId" not in request.url.params:
                started.set()
                await release.wait()
            return httpx.Response(200, json={})

        client = self.make_client(handler, max_concurrency=1, requests_per_second=10)
        with self.assertLogs(LOGGER, "INFO") as logs:
            first = asyncio.create_task(client.current_line())
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(client.event_view(2))
            await asyncio.sleep(0.01)
            release.set()
            await asyncio.gather(first, second)
        event_attempt = next(row for row in records(logs, "fonbet_http_attempt") if row["kind"] == "event")
        self.assertGreater(event_attempt["slot_wait_ms"], 0)
        self.assertGreater(event_attempt["rate_wait_ms"], 0)

    async def test_disabled_has_no_trace_logs_and_enabled_makes_same_calls(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                calls = []

                def handler(request):
                    calls.append(request.url.path)
                    self.assertEqual("trace" in request.extensions, enabled)
                    if len(calls) == 1:
                        raise httpx.ReadTimeout("")
                    return httpx.Response(200, json={"events": []})

                client = self.make_client(handler, enabled=enabled)
                capture = self.assertLogs if enabled else self.assertNoLogs
                with capture(LOGGER, "INFO"):
                    await client.current_line()
                    await client.current_line()
                self.assertEqual(calls, ["/events/listBase"] * 2)

    async def test_no_sensitive_values_in_custom_or_native_trace_logs(self):
        async def handler(request):
            trace = request.extensions["trace"]
            await trace("connection.connect_tcp.started", {"headers": {"Authorization": MARKER}})
            logging.getLogger("httpcore.connection").debug("Unfiltered trace payload: %s", MARKER)
            await trace("connection.connect_tcp.complete", {"return_value": MARKER})
            return httpx.Response(503, json={"value": MARKER}, headers={"Cookie": MARKER, "Retry-After": MARKER})

        client = self.make_client(handler, retries=0)
        with self.assertLogs(level="DEBUG") as logs:
            with self.assertRaises(httpx.HTTPStatusError):
                await client.current_line(lang=MARKER)
        self.assertTrue(any("fonbet_http_attempt" in line for line in logs.output))
        self.assertNotIn(MARKER, str(logs.output))

    async def test_httpcore_hooks_measure_real_loopback_headers_body_and_keepalive(self):
        connections = 0
        writers = set()

        async def serve(reader, writer):
            nonlocal connections
            connections += 1
            writers.add(writer)
            try:
                while True:
                    await reader.readuntil(b"\r\n\r\n")
                    await asyncio.sleep(0.005)
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n")
                    await writer.drain()
                    await asyncio.sleep(0.005)
                    writer.write(b"{}")
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()
                await writer.wait_closed()
                writers.discard(writer)

        stub = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addCleanup(stub.close)
        port = stub.sockets[0].getsockname()[1]
        client = self.make_client(base_url=f"http://127.0.0.1:{port}", transport=httpx.AsyncHTTPTransport(), line_ttl=0)
        async with stub:
            with self.assertLogs(LOGGER, "INFO") as logs:
                async with asyncio.timeout(2):
                    await client.current_line()
                    await client.current_line()
            await client.aclose()
            for writer in tuple(writers):
                writer.close()
        first, second = records(logs, "fonbet_http_attempt")
        self.assertEqual(connections, 1)
        self.assertIn("connect_tcp", first["phase_ms"])
        self.assertNotIn("connect_tcp", second["phase_ms"])
        for attempt in (first, second):
            self.assertTrue(attempt["trace_observed"])
            self.assertGreater(attempt["phase_ms"]["response_headers"], 0)
            self.assertGreater(attempt["phase_ms"]["response_body"], 0)

    async def test_search_events_has_safe_nonempty_error_with_diagnostics_off(self):
        from fonbet_mcp import server

        def handler(request):
            raise httpx.ConnectTimeout("", request=request)

        client = self.make_client(handler, enabled=False, retries=0)
        with patch.object(server, "client", client), patch.object(server, "settings",
                                                                  replace(server.settings, network_diagnostics=False)):
            with self.assertRaisesRegex(ToolError, "ConnectTimeout.*Connection establishment timed out") as rejected:
                await server.mcp.call_tool("fonbet_search_events", {"query": MARKER, "lang": MARKER})
        self.assertNotIn(MARKER, str(rejected.exception))
