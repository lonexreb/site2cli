"""Unix socket daemon server — keeps browser alive across CLI invocations."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from site2cli.browser.session import current_session, get_session_manager

logger = logging.getLogger("site2cli.daemon")


class DaemonServer:
    """JSON-RPC server over Unix socket for persistent browser sessions."""

    def __init__(self, socket_path: Path) -> None:
        self._socket_path = socket_path
        # The same owner the browser context factory uses, so list/close
        # address the sessions that actions actually run in.
        self._session_mgr = get_session_manager()
        self._running = True

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    async def run(self) -> None:
        """Start the daemon server."""
        # Clean up stale socket
        if self._socket_path.exists():
            self._socket_path.unlink()

        server = await asyncio.start_unix_server(
            self._handle_client, path=str(self._socket_path)
        )
        # Anyone who can connect can drive the user's logged-in browsers.
        self._socket_path.chmod(0o600)
        logger.info("Daemon listening on %s", self._socket_path)

        try:
            async with server:
                while self._running:
                    await asyncio.sleep(0.5)
        finally:
            # Also on cancellation or interrupt: browsers must not outlive us.
            await self._session_mgr.close_all()
            if self._socket_path.exists():
                self._socket_path.unlink()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle a single client connection."""
        try:
            data = await reader.read(65536)
            if not data:
                return

            request = json.loads(data.decode())
            method = request.get("method", "")
            params = request.get("params", {})
            req_id = request.get("id", 0)

            result = await self._dispatch(method, params)

            response = {"jsonrpc": "2.0", "result": result, "id": req_id}
            writer.write(json.dumps(response).encode())
            await writer.drain()
        except Exception as e:
            error_resp = {
                "jsonrpc": "2.0",
                "error": {"code": -1, "message": str(e)},
                "id": req_id if "req_id" in locals() else 0,
            }
            writer.write(json.dumps(error_resp).encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def _select_session(self, params: dict) -> None:
        """Run the rest of this request in the named session, if one was given.

        Each connection is handled in its own task, so the selection cannot
        leak into another request. Browser options only matter when the
        session does not exist yet; an existing session keeps its browser.
        """
        from site2cli.config import extra_headers

        extra_headers.set(params.get("headers") or {})
        name = params.get("session")
        if not name:
            return  # no session requested: an ordinary one-off browser
        current_session.set(name)
        options = params.get("browser") or {}
        if options and name not in self._session_mgr.list():
            from site2cli.browser.context import create_browser_context

            async with create_browser_context(
                session_manager=self._session_mgr,
                session_name=name,
                profile=options.get("profile"),
                headless=options.get("headless"),
                proxy={"server": options["proxy"]} if options.get("proxy") else None,
            ):
                pass

    async def _dispatch(self, method: str, params: dict) -> dict:
        """Dispatch a JSON-RPC method."""
        if method == "list_sessions":
            return {"sessions": self._session_mgr.list()}

        elif method == "create_session":
            name = params.get("name", "default")
            from site2cli.browser.context import create_browser_context

            async with create_browser_context(
                profile=params.get("profile"),
                session_manager=self._session_mgr,
                session_name=name,
                inject_cookies_for=params.get("domain"),
            ):
                pass  # the session manager keeps it alive after this block
            return {"session": name, "status": "created"}

        elif method == "close_all_sessions":
            await self._session_mgr.close_all()
            return {"status": "closed"}

        elif method == "close_session":
            name = params.get("name", "default")
            await self._session_mgr.close(name)
            return {"session": name, "status": "closed"}

        elif method == "execute":
            await self._select_session(params)
            domain = params.get("domain", "")
            action = params.get("action", "")
            action_params = params.get("params", {})

            from site2cli.config import get_config
            from site2cli.registry import SiteRegistry
            from site2cli.router import Router

            config = get_config()
            registry = SiteRegistry(config.db_path)
            recorder = None
            if params.get("har_path"):
                # The client cannot see this process's requests, so record here.
                # ponytail: two concurrent runs appending to one file lose the
                # first writer's entries; lock per path if that is ever needed.
                from site2cli.har import HarRecorder

                recorder = HarRecorder(
                    Path(params["har_path"]), redact=not params.get("har_keep_secrets")
                )
            router = Router(registry, har=recorder)
            try:
                result = await router.execute(
                    domain, action, action_params, cache_steps=bool(params.get("cache_steps"))
                )
            finally:
                if recorder is not None:
                    recorder.save()  # also when a tier raised: requests were sent
            if recorder is not None and isinstance(result, dict):
                result = {
                    **result,
                    "har_path": str(recorder.path),
                    "har_entries": recorder.recorded,
                }
            return result

        elif method == "discover":
            url = params.get("url", "")
            if not url:
                return {"error": "url required"}
            # Forward to the capture pipeline
            from urllib.parse import urlparse

            from site2cli.discovery.capture import TrafficCapture

            await self._select_session(params)
            parsed = urlparse(url)
            domain = parsed.hostname or url
            capture = TrafficCapture(target_domain=domain)
            if params.get("action"):
                from site2cli.tiers.browser_explorer import BrowserExplorer

                explored = await BrowserExplorer().explore(url, params["action"])
                exchanges = explored.get("exchanges", [])
                stats = explored.get("stats")
            else:
                exchanges = await capture.capture_page_traffic(
                    url,
                    duration_seconds=params.get("duration", 15),
                    more_urls=params.get("more_urls") or [],
                    fixed_wait=params.get("wait"),
                )
                stats = capture.stats
            result = {"domain": domain, "exchanges": len(exchanges)}
            if params.get("trace_path"):
                # Hand the capture back as a trace file; it does not fit a reply.
                from site2cli.discovery.trace import save_trace

                save_trace(
                    exchanges,
                    Path(params["trace_path"]),
                    site_url=url,
                    target_domain=domain,
                    stats=stats,
                )
                result["trace_path"] = params["trace_path"]
            return result

        elif method == "shutdown":
            self._running = False
            return {"status": "shutting_down"}

        else:
            return {"error": f"Unknown method: {method}"}
