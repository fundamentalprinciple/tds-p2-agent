from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
import time
from typing import Optional

from .config import Settings
from .storage import StateStore
from .telegram_runner import TelegramAgentRunner

logger = logging.getLogger("tds_p2_agent")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _start_healthcheck_server(port: int, status_fn) -> Optional[asyncio.AbstractServer]:
    if port <= 0:
        return None

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            payload = json.dumps(status_fn()).encode("utf-8")
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + payload
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(_handle, host="0.0.0.0", port=port)
    logger.info("Healthcheck HTTP server listening on 0.0.0.0:%d/health", port)
    return server


async def run_forever() -> None:
    settings = Settings.from_env(".env")
    _configure_logging(settings.log_level)

    store = StateStore(settings.data_dir / "state.db")
    stop_event = asyncio.Event()
    started_at = time.time()
    state = {"connected": False, "restarts": 0}

    health_server = await _start_healthcheck_server(
        settings.healthcheck_port,
        lambda: {
            "ok": state["connected"],
            "uptime_seconds": int(time.time() - started_at),
            "restarts": state["restarts"],
            "bot": settings.bot_username,
        },
    )

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    backoff = 5
    try:
        while not stop_event.is_set():
            runner = TelegramAgentRunner(settings=settings, store=store)
            try:
                await runner.start()
                state["connected"] = True
                backoff = 5
                disconnect_task = asyncio.create_task(runner.run_until_disconnected())
                stop_task = asyncio.create_task(stop_event.wait())
                done, pending = await asyncio.wait(
                    {disconnect_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if disconnect_task in done:
                    exc = disconnect_task.exception()
                    if exc:
                        raise exc
            except Exception as exc:
                state["connected"] = False
                state["restarts"] += 1
                logger.exception("Runner exited unexpectedly (%s); reconnecting in %ds...", exc, backoff)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60)
            finally:
                state["connected"] = False
                await runner.stop()
    finally:
        if health_server:
            health_server.close()
            await health_server.wait_closed()
        store.close()
        logger.info("TDS P2 Agent shut down cleanly.")


def main() -> None:
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
