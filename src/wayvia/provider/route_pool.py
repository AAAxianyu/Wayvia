"""Authenticated loopback SOCKS5 bridge. A busy slot never changes its selected exit."""

import asyncio
import contextlib
import hmac
import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from wayvia.provider.official import OfficialSlot

FAILURE = b"\x05\x01\x00\x01" + bytes(6)


async def address(reader, kind):
    if kind == 1:
        return await reader.readexactly(4)
    if kind == 4:
        return await reader.readexactly(16)
    if kind == 3:
        size = await reader.readexactly(1)
        if size[0]:
            return size + await reader.readexactly(size[0])
    raise ValueError("unsupported SOCKS address")


async def sized(reader):
    return await reader.readexactly((await reader.readexactly(1))[0])


async def close(writer):
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()


async def copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()
        await writer.drain()


@dataclass
class Lease:
    client: OfficialSlot
    route: str | None = None
    busy: int = 0
    verified_at: float = 0
    retry_at: float = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class RoutePool:
    def __init__(self, config, clients):
        self.routes = config["routes"]
        self.probe_url = config["probe_url"]
        self.alternate_probe_url = config.get("alternate_probe_url")
        if self.alternate_probe_url and not self.alternate_probe_url.startswith("https://"):
            raise ValueError("an HTTPS alternate exit probe is required")
        self.slots = [Lease(c) for c in clients]
        self.changed = asyncio.Condition()
        self.accepted = 0

    def available(self, route):
        ready = [s for s in self.slots if time.monotonic() >= s.retry_at]
        matching = next((s for s in ready if s.route == route), None)
        if matching:
            return matching
        return min((s for s in ready if not s.busy), key=lambda s: s.verified_at, default=None)

    def verify(self, client, entry):
        client.select(entry["label"])
        primary = entry.get("probe_url", self.probe_url)
        backup = self.alternate_probe_url
        if backup == primary:
            backup = self.probe_url
        try:
            seen = client.observe(primary)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            if not backup or backup == primary:
                raise
            # Transport and HTTP availability failures may use the other HTTPS observer.
            # Certificate errors, malformed data and unexpected IPs fail immediately.
            if isinstance(error, subprocess.CalledProcessError) and error.returncode not in (
                5,
                6,
                7,
                22,
                28,
                35,
                52,
                55,
                56,
                97,
            ):
                raise
            seen = client.observe(backup)
        if seen not in entry["exits"]:
            raise OSError("official exit changed")

    @contextlib.asynccontextmanager
    async def lease(self, route):
        async with self.changed:
            async with asyncio.timeout(12):
                while (slot := self.available(route)) is None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), 1)
            if slot.route != route:
                slot.route, slot.verified_at = route, 0
            slot.busy += 1
        try:
            async with slot.lock:
                if not slot.verified_at or time.monotonic() - slot.verified_at > 60:
                    entry = self.routes[route]
                    try:
                        await asyncio.to_thread(self.verify, slot.client, entry)
                    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                        slot.retry_at = time.monotonic() + 3
                        slot.verified_at = 0
                        raise
                    slot.verified_at = time.monotonic()
            yield slot.client
        finally:
            async with self.changed:
                slot.busy -= 1
                self.changed.notify_all()

    async def credentials(self, reader, writer):
        ver, count = await reader.readexactly(2)
        if ver != 5 or 2 not in await reader.readexactly(count):
            writer.write(b"\x05\xff")
            raise ValueError("authentication required")
        writer.write(b"\x05\x02")
        await writer.drain()
        if await reader.readexactly(1) != b"\x01":
            raise ValueError("invalid SOCKS authentication")
        route = (await sized(reader)).decode("ascii")
        password = await sized(reader)
        entry = self.routes.get(route)
        ok = entry is not None and hmac.compare_digest(entry["password"].encode(), password)
        writer.write(b"\x01\x00" if ok else b"\x01\x01")
        await writer.drain()
        return route if ok else None

    async def serve(self, reader, writer):
        self.accepted += 1
        try:
            if self.accepted > 1024:
                return
            async with asyncio.timeout(5):
                route = await self.credentials(reader, writer)
                if route is None:
                    return
                ver, cmd, reserved, kind = await reader.readexactly(4)
                if (ver, cmd, reserved) != (5, 1, 0) or kind == 4:
                    writer.write(FAILURE)
                    return
                target = await address(reader, kind) + await reader.readexactly(2)
            async with self.lease(route) as slot:
                remote, upstream = await asyncio.wait_for(
                    asyncio.open_unix_connection(slot.data), 3
                )
                try:
                    async with asyncio.timeout(12):
                        upstream.write(b"\x05\x01\x00")
                        await upstream.drain()
                        if await remote.readexactly(2) != b"\x05\x00":
                            raise OSError("official mixed proxy unavailable")
                        upstream.write(bytes((5, 1, 0, kind)) + target)
                        await upstream.drain()
                        header = await remote.readexactly(4)
                        if header[:3] != b"\x05\x00\x00":
                            writer.write(FAILURE)
                            return
                        writer.write(
                            header + await address(remote, header[3]) + await remote.readexactly(2)
                        )
                        await writer.drain()
                    async with asyncio.TaskGroup() as tg:
                        tg.create_task(copy(reader, upstream))
                        tg.create_task(copy(remote, writer))
                finally:
                    await close(upstream)
        except (
            OSError,
            ValueError,
            KeyError,
            asyncio.IncompleteReadError,
            subprocess.SubprocessError,
            ExceptionGroup,
        ):
            # Closing the local proxy connection is fail-closed. Never dial the target directly.
            pass
        finally:
            self.accepted -= 1
            await close(writer)


async def serve(config):
    if not config["probe_url"].startswith("https://") or not config["slots"]:
        raise ValueError("an HTTPS exit probe and official slots are required")
    pool = RoutePool(config, [OfficialSlot(config["socket_dir"], n) for n in config["slots"]])
    server = await asyncio.start_server(pool.serve, "127.0.0.1", config["port"], limit=65536)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve(json.loads(Path(sys.argv[1]).read_text())))
