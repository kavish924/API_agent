"""Allow-listing HTTPS proxy for the sandbox install phase (spec 06 F6.1, F6.11).

Runs in its own container, on the internal sandbox network and the default bridge.
It only tunnels `CONNECT` to PyPI on port 443; every other request, including the
cloud metadata server, gets 403. Standard library only.
"""

from __future__ import annotations

import asyncio
import os
import sys

ALLOWED = frozenset(os.environ.get("ALLOWED_HOSTS", "pypi.org,files.pythonhosted.org").split(","))
PORT = int(os.environ.get("PROXY_PORT", "3128"))


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


async def _handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
    try:
        head = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), timeout=10)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
        client_w.close()
        return
    line = head.split(b"\r\n", 1)[0].decode("latin-1")
    parts = line.split()
    host, _, port = parts[1].rpartition(":") if len(parts) == 3 else ("", "", "")
    if parts[:1] != ["CONNECT"] or host not in ALLOWED or port != "443":
        print(f"denied: {line}", file=sys.stderr, flush=True)
        client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        await client_w.drain()
        client_w.close()
        return
    try:
        up_r, up_w = await asyncio.wait_for(asyncio.open_connection(host, 443), timeout=15)
    except (OSError, TimeoutError):
        client_w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        await client_w.drain()
        client_w.close()
        return
    client_w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await client_w.drain()
    await asyncio.gather(_pipe(client_r, up_w), _pipe(up_r, client_w))


async def main() -> None:
    server = await asyncio.start_server(_handle, "0.0.0.0", PORT)  # noqa: S104 - container
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
