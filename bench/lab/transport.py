"""Private UART-independent sockets and capture for the P3853/J285 bench."""
import asyncio
from contextlib import asynccontextmanager, suppress
import os
import signal
import sys
import time

from bench import LOCAL, LIVE, PORTS, RUNS, save
import mmi_j285_board as board
from mmi_j285_lab import LivePlane


async def forward(reader, writer, port):
    async def pump(src, target):
        while chunk := await src.read(65536):
            target.write(chunk)
            await target.drain()
        if target.can_write_eof():
            target.write_eof()

    peer = None
    try:
        upstream, peer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 3)
        async with asyncio.TaskGroup() as group:
            group.create_task(pump(reader, peer))
            group.create_task(pump(upstream, writer))
    except* OSError:
        pass
    finally:
        writer.close()
        if peer is not None:
            peer.close()


@asynccontextmanager
async def uart(root, arm, delay_ms=0):
    """Record only bytes actually forwarded in this pairing, never the old ARM TX log."""
    if arm is None:
        yield
        return
    status = dict(boot=arm.name, to_mmi=0, to_cluster=0, connected_us=None, delay_ms=delay_ms)
    tasks = set()
    path = root / "fpk.sock"
    if os.path.lexists(path):
        raise FileExistsError(path)

    async def pump(reader, target, key, log=None):
        while chunk := await reader.read(65536):
            target.write(chunk)
            await target.drain()
            if log is not None:
                log.write(chunk)
            stamp = time.monotonic_ns() // 1000
            status.setdefault(key + "_first_us", stamp)
            status[key] += len(chunk)
            timing.write(f"{stamp} {key} {len(chunk)} {status[key]}\n")

    async def join(reader, client):
        peer = None
        streams = []
        try:
            status["accepted_us"] = time.monotonic_ns() // 1000
            if delay_ms:
                # The local stream holds early J285 writes. Do not synthesise
                # or discard any byte, and only record ARM TX after connection.
                await asyncio.sleep(delay_ms / 1000)
            src, peer = await asyncio.wait_for(asyncio.open_unix_connection(str(arm / "fpk.sock")), 3)
            status["connected_us"] = time.monotonic_ns() // 1000
            streams = [asyncio.create_task(pump(reader, peer, "to_mmi")),
                       asyncio.create_task(pump(src, client, "to_cluster", output))]
            done, _ = await asyncio.wait(streams, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except OSError as exc:
            status["error"] = type(exc).__name__
        finally:
            status["closed_us"] = time.monotonic_ns() // 1000
            for task in streams:
                task.cancel()
            client.close()
            if peer:
                peer.close()
            await asyncio.gather(*streams, return_exceptions=True)

    def accept(reader, writer):
        if tasks:
            writer.close()
            return
        tasks.add(asyncio.create_task(join(reader, writer)))

    with (root / "from-ivi").open("xb", buffering=0) as output, (
            root.parent / "uart-timing.log").open("x", buffering=1) as timing:
        server = await asyncio.start_unix_server(accept, str(path))
        try:
            yield
        finally:
            server.close()
            await server.wait_closed()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            path.unlink(missing_ok=True)
            save(root.parent / "uart-bridge.json", status)


@asynccontextmanager
async def endpoints(root, arm=None, uart_delay_ms=0):
    board.private_directory(root)
    servers = {}
    clients = set()

    def connect(reader, writer, port):
        task = asyncio.create_task(forward(reader, writer, port))
        clients.add(task)
        task.add_done_callback(clients.discard)

    try:
        for name, (host, _) in PORTS.items():
            path = root / name
            if os.path.lexists(path):
                raise FileExistsError(path)
            servers[path] = await asyncio.start_unix_server(
                lambda r, w, p=host: connect(r, w, p), str(path))
        async with uart(root, arm, uart_delay_ms):
            with board.publish_sockets(root, LIVE, media=True):
                yield
    finally:
        for path, server in servers.items():
            server.close()
            path.unlink(missing_ok=True)
        for task in clients:
            task.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        for server in servers.values():
            await server.wait_closed()


async def publish(work, plane):
    while True:
        try:
            await asyncio.to_thread(plane.sample, work, board.display_sample(work))
        except TimeoutError:
            plane.clear()
        await asyncio.sleep(.04)


async def attach():
    """Observe the original transferred baseline until the first controlled restart."""
    os.umask(0o077)
    path = RUNS / "L001"
    bus = path / "bus"
    bus.mkdir(mode=0o700, exist_ok=True)
    async with endpoints(bus):
        plane = LivePlane(LIVE, path, False)
        try:
            await publish(LOCAL / "j285/live-linux", plane)
        finally:
            plane.close()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if sys.argv[1:] != ["--observe-l001"]:
        sys.exit("Specify --observe-l001 to attach to the transferred session")
    with suppress(KeyboardInterrupt):
        asyncio.run(attach())
