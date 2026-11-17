"""Forward local HTTP traffic to the team service on its isolated Docker network."""

import asyncio
from contextlib import suppress


async def copy_until_eof(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()
        await writer.drain()


async def forward(client_reader, client_writer):
    upstream_writer = None
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_connection("team", 8790), timeout=5
        )
        async with asyncio.TaskGroup() as transfer:
            transfer.create_task(copy_until_eof(client_reader, upstream_writer))
            transfer.create_task(copy_until_eof(upstream_reader, client_writer))
    except* (OSError, TimeoutError):
        pass
    finally:
        writers = [client_writer] if upstream_writer is None else [upstream_writer, client_writer]
        for writer in writers:
            writer.close()
        for writer in writers:
            with suppress(OSError):
                await writer.wait_closed()


async def main():
    server = await asyncio.start_server(forward, "0.0.0.0", 8080)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
