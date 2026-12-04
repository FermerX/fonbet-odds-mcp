"""Bounded DNS, TCP and verified TLS probes for two fixed public endpoints."""
from __future__ import annotations

import asyncio
import errno
import ipaddress
import math
import socket
import ssl
from collections.abc import Awaitable
from typing import Any, TypeVar

FONBET_HOST = "line-lb51.bk6bba-resources.com"
CONTROL_HOST = "www.cloudflare.com"
PORT = 443
DEADLINE = 12.0
PHASE_TIMEOUT = 3.0
COOLDOWN = 60.0
MAX_RECORDED_ADDRESSES = 32
FAMILIES = {socket.AF_INET: "IPv4", socket.AF_INET6: "IPv6"}

# Older Python releases classify some special-purpose IPv6 ranges as global.
GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
SPECIAL_IPV6 = tuple(map(ipaddress.ip_network, ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20")))
SPECIAL_IPV4 = tuple(map(ipaddress.ip_network, ("192.0.0.0/24", "192.88.99.0/24")))
Result = dict[str, Any]
T = TypeVar("T")


def is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (not address.is_global or address.is_private or address.is_loopback or address.is_link_local
            or address.is_reserved or address.is_multicast or address.is_unspecified):
        return False
    if isinstance(address, ipaddress.IPv6Address):
        return (address.scope_id is None and address.ipv4_mapped is None and address in GLOBAL_UNICAST
                and all(address not in subnet for subnet in SPECIAL_IPV6))
    return all(address not in subnet for subnet in SPECIAL_IPV4)


def elapsed(started: float) -> float:
    return round((asyncio.get_running_loop().time() - started) * 1000, 3)


def safe_error(error: OSError) -> Result:
    code = error.errno if type(error.errno) is int else None
    if isinstance(error, socket.gaierror):
        kind = "gaierror"
        reason = "dns_error"
    elif isinstance(error, ssl.SSLCertVerificationError):
        kind = "SSLCertVerificationError"
        reason = "certificate_verification_failed"
    elif isinstance(error, ssl.SSLError):
        kind = "SSLError"
        reason = "tls_error"
    elif isinstance(error, ConnectionRefusedError):
        kind = "ConnectionRefusedError"
        reason = "connection_refused"
    else:
        kind = "OSError"
        reason = {
            errno.EAFNOSUPPORT: "address_family_unavailable",
            errno.EPROTONOSUPPORT: "protocol_unavailable",
            errno.ENETUNREACH: "network_unreachable",
            errno.EHOSTUNREACH: "host_unreachable",
            errno.ECONNRESET: "connection_reset",
            errno.ETIMEDOUT: "timeout",
        }.get(code, "socket_error")
    return {"error_type": kind, "error_code": reason, "errno": code}


async def phase(result: Result, call: Awaitable[T]) -> T | None:
    started = asyncio.get_running_loop().time()
    try:
        async with asyncio.timeout(PHASE_TIMEOUT):
            value = await call
    except TimeoutError as error:
        result.update(status="timeout", error_type="TimeoutError", error_code="timeout", errno=error.errno)
    except OSError as error:
        result.update(status="error", **safe_error(error))
    except asyncio.CancelledError:
        result["status"] = "cancelled"
        raise
    else:
        result["status"] = "ok"
        return value
    finally:
        result["duration_ms"] = elapsed(started)
    return None


class NetworkProbe:
    def __init__(self) -> None:
        self.active = False
        self.next_allowed = 0.0
        self.pending_dns: set[asyncio.Task] = set()

    async def run(self) -> Result:
        started = asyncio.get_running_loop().time()
        if self.active:
            return {"status": "busy", "targets": []}
        if self.pending_dns:
            return {"status": "resolver_busy", "targets": []}
        if started < self.next_allowed:
            return {"status": "rate_limited", "retry_after_seconds": math.ceil(self.next_allowed - started),
                    "targets": []}
        self.active = True
        self.next_allowed = started + COOLDOWN
        targets = [self.target("fonbet", FONBET_HOST), self.target("control", CONTROL_HOST)]
        result = {"status": "complete", "deadline_ms": int(DEADLINE * 1000), "targets": targets}
        try:
            async with asyncio.timeout_at(started + DEADLINE):
                # The control result remains useful even if the primary DNS or TCP fails.
                async with asyncio.TaskGroup() as group:
                    for target in targets:
                        group.create_task(self._probe_target(target))
        except TimeoutError:
            result["status"] = "deadline"
        finally:
            self.active = False
        result["duration_ms"] = elapsed(started)
        return result

    @staticmethod
    def target(role: str, host: str) -> Result:
        return {
            "role": role, "host": host, "port": PORT,
            "dns": {"status": "not_run", "addresses": [], "families": {"IPv4": "unknown", "IPv6": "unknown"}},
            "connections": [],
        }

    async def _resolve(self, host: str):
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(loop.getaddrinfo(host, PORT, family=socket.AF_UNSPEC,
                                                    type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        self.pending_dns.add(task)

        def finished(done: asyncio.Task) -> None:
            self.pending_dns.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        # Cancellation cannot interrupt the native resolver. Track the outstanding
        # work so callers cannot build a queue of unresolved system calls.
        return await asyncio.shield(task)

    async def _probe_target(self, target: Result) -> None:
        host = target["host"]
        dns = target["dns"]
        if host not in (FONBET_HOST, CONTROL_HOST):
            raise ValueError("Unexpected network probe target")
        answers = await phase(dns, self._resolve(host))
        if answers is None:
            return

        seen = set()
        for order, (family, _, _, _, sockaddr) in enumerate(answers[:MAX_RECORDED_ADDRESSES], 1):
            if family not in FAMILIES:
                continue
            try:
                address = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                continue
            if (family == socket.AF_INET) != isinstance(address, ipaddress.IPv4Address):
                continue
            if address in seen:
                continue
            seen.add(address)
            scoped = family == socket.AF_INET6 and bool(sockaddr[3])
            eligible = not scoped and is_public(address)
            dns["addresses"].append({
                "order": order, "family": FAMILIES[family], "ip": str(address),
                "eligible": eligible, "reason": "scoped_address" if scoped else None if eligible else "non_public_address",
            })

        truncated = len(answers) > MAX_RECORDED_ADDRESSES
        dns["result_count"] = len(answers)
        dns["truncated"] = truncated
        for family in FAMILIES.values():
            present = any(row["family"] == family for row in dns["addresses"])
            dns["families"][family] = "present" if present else "unknown" if truncated else "absent"

        choices = [row for row in dns["addresses"] if row["eligible"]]
        if target["role"] == "control":
            # Use IPv4 if available, so an unavailable IPv6 route alone cannot mask this comparison.
            choices = (next((row for row in choices if row["family"] == "IPv4"), choices[0]),) if choices else ()
        else:
            counts = {family: 0 for family in FAMILIES.values()}
            selected = []
            for row in choices:
                family = row["family"]
                if counts[family] < 2:
                    selected.append(row)
                    counts[family] += 1
            choices = selected

        async with asyncio.TaskGroup() as group:
            for row in choices:
                entry = {**{field: row[field] for field in ("order", "family", "ip")},
                         "tcp": {"status": "not_run"}, "tls": {"status": "not_run"}}
                target["connections"].append(entry)
                group.create_task(self._probe_address(host, entry))

    async def _probe_address(self, host: str, entry: Result) -> None:
        if host not in (FONBET_HOST, CONTROL_HOST):
            raise ValueError("Unexpected network probe target")
        address = ipaddress.ip_address(entry["ip"])
        if not is_public(address):
            entry["tcp"].update(status="blocked", error_code="non_public_address")
            return

        family = socket.AF_INET if address.version == 4 else socket.AF_INET6
        sockaddr = (str(address), PORT) if address.version == 4 else (str(address), PORT, 0, 0)
        sock = None
        writer = None

        async def connect() -> bool:
            nonlocal sock
            sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
            sock.setblocking(False)
            await asyncio.get_running_loop().sock_connect(sock, sockaddr)
            return True

        async def handshake():
            # A connected numeric socket prevents a second DNS lookup.
            # Certificate validation and SNI still use the original hostname.
            return await asyncio.open_connection(sock=sock, ssl=ssl.create_default_context(),
                                                 server_hostname=host)

        try:
            if await phase(entry["tcp"], connect()):
                streams = await phase(entry["tls"], handshake())
                if streams is not None:
                    _, writer = streams
        finally:
            if writer is not None:
                try:
                    writer.close()
                    async with asyncio.timeout(0.1):
                        await writer.wait_closed()
                except OSError:
                    pass
                finally:
                    writer.transport.abort()
            elif sock is not None:
                sock.close()
