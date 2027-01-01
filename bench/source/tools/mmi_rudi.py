# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets==17.4"]
# ///
"""Forward the display's RUDI WebSocket to a private socket in the Java VM."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import argparse
import base64
import binascii
import selectors
import socket

VM_SOCKET = Path(__file__).resolve().parents[1] / ".local-mmi/backend/rudi.sock"
HOSTS = {"localhost:14713", "127.0.0.1:14713"}
ORIGINS = {"http://localhost:3853", "http://127.0.0.1:3853"}


class Bridge(BaseHTTPRequestHandler):
    rbufsize = 0
    timeout = 8

    def do_GET(self):
        if (self.path != "/" or self.headers.get("Host") not in HOSTS
                or self.headers.get("Origin") not in ORIGINS
                or self.headers.get("Upgrade", "").lower() != "websocket"
                or self.headers.get("Sec-WebSocket-Version") != "13"):
            self.send_error(403)
            return
        key = self.headers.get("Sec-WebSocket-Key", "")
        try:
            if len(base64.b64decode(key, validate=True)) != 16:
                raise ValueError
        except (ValueError, binascii.Error):
            self.send_error(400)
            return

        with socket.socket(socket.AF_UNIX) as vm:
            vm.settimeout(8)
            try:
                vm.connect(str(VM_SOCKET))
                vm.sendall(("GET / HTTP/1.1\r\nHost: localhost:14713\r\n"
                            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                            f"Origin: {self.headers['Origin']}\r\n"
                            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
                self.relay(vm)
            except OSError as exc:
                self.log_message("RUDI disconnected: %s", exc)

    def relay(self, vm):
        totals = [0, 0]
        with selectors.DefaultSelector() as selector:
            selector.register(vm, selectors.EVENT_READ, (self.connection, 1))
            selector.register(self.connection, selectors.EVENT_READ, (vm, 0))
            while ready := selector.select(timeout=180):
                for event, _ in ready:
                    target, direction = event.data
                    data = event.fileobj.recv(65536)
                    if not data:
                        self.log_message("RUDI closed: sent=%d received=%d", *totals)
                        return
                    target.sendall(data)
                    totals[direction] += len(data)
                    if totals[direction] == len(data):
                        self.log_message("RUDI first %s: %d bytes", ("request", "reply")[direction], len(data))


async def clock_server():
    from websockets.asyncio.server import serve
    from mmi_radio_menu import bridge

    async def forward(client):
        await bridge(client, VM_SOCKET, 14713, client.request.headers.get("Origin"))

    async with serve(forward, "127.0.0.1", 14713, origins=sorted(ORIGINS), compression=None) as server:
        await server.serve_forever()


if __name__ == "__main__":
    import asyncio

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clock", action="store_true", help="Supply empty MMI clock resources in Europe/Rome")
    if parser.parse_args().clock:
        asyncio.run(clock_server())
    else:
        with ThreadingHTTPServer(("127.0.0.1", 14713), Bridge) as server:
            server.serve_forever()
