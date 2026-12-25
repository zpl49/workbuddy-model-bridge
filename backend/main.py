"""Startup: parse arguments, bind with port drift, write registry, serve."""
import argparse
import asyncio
import os
import signal
import sys

from .config import UPSTREAM_URL
from .registry import write_registry
from .server import Bridge
from .util import log, set_log_file


def parse_args():
    parser = argparse.ArgumentParser(prog="workbuddy-model-bridge")
    parser.add_argument("--port", type=int, default=15723)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--models-file", default=None)
    parser.add_argument("--registry-interval", type=int, default=10)
    parser.add_argument("--no-browser", action="store_true", help="do not open the GUI")
    parser.add_argument("--log-file", default=None, help="also append log lines to this UTF-8 file")
    return parser.parse_args()


async def _open_browser(url: str) -> None:
    await asyncio.sleep(0.6)
    try:
        if sys.platform == "darwin":
            await asyncio.create_subprocess_exec("open", url)
        elif sys.platform == "win32":
            await asyncio.create_subprocess_exec("cmd", "/c", "start", url)
        else:
            await asyncio.create_subprocess_exec("xdg-open", url)
        log("GUI opened in browser")
    except Exception as exc:
        log(f"cannot open browser (visit {url}): {exc}", "WARN")


async def main() -> None:
    args = parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    set_log_file(args.log_file)
    bridge = Bridge(args)
    bridge.quota.start()
    bridge.free_quota.start()

    server = None
    port = args.port
    for candidate in range(args.port, args.port + 20):
        try:
            server = await asyncio.start_server(bridge.handle, args.host, candidate)
            port = candidate
            break
        except OSError as exc:
            log(f"port {candidate} busy ({exc.strerror}), trying next", "WARN")
    if server is None:
        log(f"cannot bind any port in {args.port}..{args.port + 19}", "ERROR")
        sys.exit(1)

    bridge.port = port
    bridge.base_url = f"http://127.0.0.1:{port}/v1"
    write_registry(port, os.getpid(), [m["id"] for m in bridge.models])
    log(f"listening on {args.host}:{port} (mode=upstream url={UPSTREAM_URL})")

    gui_url = f"http://127.0.0.1:{port}/"
    log(f"GUI: {gui_url}")
    if not args.no_browser:
        asyncio.create_task(_open_browser(gui_url))

    async def keep_registry() -> None:
        while True:
            await asyncio.sleep(args.registry_interval)
            write_registry(port, os.getpid(), [m["id"] for m in bridge.models])

    registry_task = asyncio.create_task(keep_registry())

    def stop() -> None:
        registry_task.cancel()
        bridge.quota.stop()
        bridge.free_quota.stop()
        bridge.stop_catalogue_loop()
        server.close()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop)
        except NotImplementedError:
            pass

    async with server:
        try:
            await server.serve_forever()
        finally:
            registry_task.cancel()
            bridge.quota.stop()
            bridge.free_quota.stop()
            bridge.stop_catalogue_loop()
