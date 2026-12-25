"""The runner's only way out: a forward proxy that opens tunnels to the configured model API hosts.

The runner's networks are internal, so without this proxy it reaches nothing outside the stack. The
proxy accepts `CONNECT host:port` for an exact match in the allowlist and refuses everything else:
other hosts, other ports, plain HTTP. It resolves the name itself, connects to the address it
checked, and refuses private, loopback and link-local addresses, so an allowed name can't lead back
into the stack or to a metadata service. TLS stays end to end: the proxy sees host names, not keys
or prompts. An empty allowlist refuses everything. Standard library only.
"""

import asyncio
import ipaddress
import socket
import sys
from collections.abc import Callable

HEAD_TIMEOUT = 10.0
CONNECT_TIMEOUT = 15.0


def parse_allow(text: str) -> frozenset[tuple[str, int]]:
    """`host[:port],...`; the port defaults to 443. No wildcards."""
    allow = set()
    for entry in filter(None, (e.strip() for e in text.split(","))):
        host, _, port = entry.partition(":")
        if not host or "*" in host or "/" in entry or (port and not port.isdigit()):
            raise ValueError(f"not a host or host:port: {entry!r}")
        allow.add((host.lower(), int(port or 443)))
    return frozenset(allow)


def is_public(address: str) -> bool:
    return ipaddress.ip_address(address).is_global


class Proxy:
    def __init__(
        self, allow: frozenset[tuple[str, int]], permitted: Callable[[str], bool] = is_public
    ) -> None:
        self.allow, self.permitted = allow, permitted

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._handle(reader, writer)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    async def _handle(self, reader, writer) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        words = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        host, _, port = (words[1] if len(words) == 3 else "").rpartition(":")
        target = (host.lower(), int(port) if port.isdigit() else 0)
        if words[0] != "CONNECT" or target not in self.allow:
            sys.stderr.write(f"egress: refused {words[0][:10]} {host[:200]!r}\n")
            return await self._answer(writer, "403 Forbidden")
        upstream = await self._connect(*target)
        if upstream is None:
            return await self._answer(writer, "502 Bad Gateway")
        up_reader, up_writer = upstream
        try:
            await self._answer(writer, "200 Connection Established")
            await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
        finally:
            up_writer.close()

    async def _connect(self, host: str, port: int):
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for address in dict.fromkeys(info[4][0] for info in found):
            if not self.permitted(address):
                sys.stderr.write(f"egress: refused {host!r}: it resolves to {address}\n")
                continue
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, port), CONNECT_TIMEOUT
                )
            except (OSError, TimeoutError):
                continue
        return None

    @staticmethod
    async def _answer(writer, status: str) -> None:
        writer.write(f"HTTP/1.1 {status}\r\n\r\n".encode())
        await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """One direction. A closed sending side is passed on; an error ends both directions."""
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def serve(allow: frozenset[tuple[str, int]], host: str, port: int) -> None:
    server = await asyncio.start_server(Proxy(allow).handle, host, port)
    async with server:
        await server.serve_forever()
