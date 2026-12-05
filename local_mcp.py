from __future__ import annotations

import asyncio
import logging
import os
import threading
import tomllib
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any


class MCPError(Exception):
    pass


with (Path(__file__).parent / "mcp_presets.toml").open("rb") as preset_file:
    PRESETS: dict[str, dict[str, Any]] = tomllib.load(preset_file)["presets"]


def describe_error(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(describe_error(child) for child in exc.exceptions)
    return str(exc) or type(exc).__name__


@dataclass
class ServerConfig:
    name: str
    command: str
    args: list[str]
    timeout: int = 600
    preset: str = "custom"
    status: str = "disconnected"
    error: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)


def server_config(
    name: str, command: str, args: object, timeout: int,
    preset: str, repo: Path,
) -> ServerConfig:
    if not isinstance(name, str) or not name or not all(character.isalnum() or character in "_-" for character in name):
        raise MCPError("Server name must contain only letters, numbers, underscores, or hyphens.")
    if not isinstance(command, str):
        raise MCPError("Enter a trusted local server executable.")
    command = command.strip()
    if not command or "\x00" in command:
        raise MCPError("Enter a trusted local server executable.")
    if not isinstance(args, list) or not all(isinstance(arg, str) and "\x00" not in arg for arg in args):
        raise MCPError("Server arguments must be an array of strings.")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 86400:
        raise MCPError("Tool timeout must be between 1 and 86400 seconds.")
    definition = PRESETS.get(preset)
    if definition is None:
        raise MCPError("Unknown server preset.")
    arguments = list(args)
    controlled = [arg.split("=")[0] for arg in definition["arguments"]]
    if any(arg == flag or arg.startswith(flag + "=") for arg in arguments for flag in controlled):
        raise MCPError("Extra arguments cannot override the preset's controlled arguments.")
    arguments.extend(arg.replace("{repository}", str(repo)) for arg in definition["arguments"])
    return ServerConfig(name=name, command=command, args=arguments, timeout=timeout, preset=preset)


class LocalMCP:
    """Keep transport and session contexts on one async task for their entire lifetime."""

    def __init__(self, config: ServerConfig, repo: Path):
        self.config = config
        self.repo = repo
        self.ready: Future[list[dict[str, Any]]] = Future()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.queue: asyncio.Queue[tuple[str, dict[str, Any], Future[dict[str, Any]]] | None] | None = None
        self.task: asyncio.Task[None] | None = None
        self.failure = ""
        self.thread = threading.Thread(target=self._run, name=f"MCP-{config.name}", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.run(self._serve())

    async def _serve(self) -> None:
        active: Future[dict[str, Any]] | None = None
        try:
            try:
                from mcp import ClientSession, StdioServerParameters, types
                from mcp.client.stdio import stdio_client
                from mcp.shared.context import RequestContext
            except ImportError as exc:
                raise MCPError("MCP support is not installed. Run: python -m pip install -r requirements-mcp.txt") from exc

            async def roots(context: RequestContext[ClientSession, None]) -> types.ListRootsResult:
                return types.ListRootsResult(roots=[types.Root(uri=self.repo.as_uri(), name=self.repo.name)])

            self.loop = asyncio.get_running_loop()
            self.queue = asyncio.Queue()
            self.task = asyncio.current_task()
            params = StdioServerParameters(
                command=self.config.command, args=self.config.args,
                cwd=str(self.repo), env=dict(os.environ),
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(
                    read, write, read_timeout_seconds=timedelta(seconds=self.config.timeout),
                    list_roots_callback=roots,
                ) as session:
                    await asyncio.wait_for(session.initialize(), timeout=30)
                    tools: list[dict[str, Any]] = []
                    cursor = None
                    seen_cursors: set[str] = set()
                    while True:
                        page = await asyncio.wait_for(session.list_tools(cursor=cursor), timeout=30)
                        for tool in page.tools:
                            reject_external_schema_references(tool.inputSchema)
                            if tool.outputSchema is not None:
                                reject_external_schema_references(tool.outputSchema)
                            tools.append(tool.model_dump(mode="json", by_alias=True, exclude_none=True))
                        cursor = page.nextCursor
                        if not cursor:
                            break
                        if cursor in seen_cursors:
                            raise MCPError("Server repeated a tool-list cursor.")
                        seen_cursors.add(cursor)
                    self.ready.set_result(tools)
                    while True:
                        request = await self.queue.get()
                        if request is None:
                            break
                        tool, arguments, active = request
                        try:
                            result = await session.call_tool(tool, arguments=arguments)
                            active.set_result(result.model_dump(mode="json", by_alias=True, exclude_none=True))
                        except Exception as exc:
                            # Transport/protocol errors must be surfaced, never retried as tool calls.
                            logging.exception("MCP tool call failed")
                            self.failure = f"MCP call failed: {exc}"
                            active.set_exception(MCPError(f"MCP call failed: {exc}"))
                            break
                        finally:
                            active = None
        except asyncio.CancelledError:
            if not self.failure:
                self.failure = "MCP connection was closed. An in-flight tool's outcome may be unknown."
        except Exception as exc:
            logging.exception("Local MCP connection failed")
            if not self.failure:
                self.failure = describe_error(exc)
        finally:
            error = MCPError(self.failure or "MCP connection is closed.")
            if not self.ready.done():
                self.ready.set_exception(error)
            if active is not None and not active.done():
                active.set_exception(error)
            if self.queue is not None:
                while not self.queue.empty():
                    pending = self.queue.get_nowait()
                    if pending is not None and not pending[2].done():
                        pending[2].set_exception(error)

    def tools(self) -> list[dict[str, Any]]:
        try:
            return self.ready.result(timeout=65)
        except FutureTimeout as exc:
            self.close()
            raise MCPError("MCP server initialization timed out.") from exc
        except MCPError:
            self.close()
            raise

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.loop is None or self.queue is None or not self.thread.is_alive():
            raise MCPError(self.failure or "MCP server is not connected.")
        future: Future[dict[str, Any]] = Future()
        try:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, (tool, arguments, future))
        except RuntimeError as exc:
            raise MCPError(self.failure or "MCP connection closed before the call was submitted.") from exc
        try:
            return future.result(timeout=self.config.timeout + 10)
        except FutureTimeout as exc:
            self.close()
            raise MCPError("MCP tool call timed out. Its effects are unknown; it was not retried.") from exc

    def close(self) -> None:
        if self.loop is not None and self.queue is not None and self.thread.is_alive():
            try:
                self.loop.call_soon_threadsafe(self.queue.put_nowait, None)
            except RuntimeError:
                if not self.loop.is_closed():
                    raise
        self.thread.join(timeout=5)
        if self.thread.is_alive() and self.loop is not None and self.task is not None:
            try:
                self.loop.call_soon_threadsafe(self.task.cancel)
            except RuntimeError:
                if not self.loop.is_closed():
                    raise
            self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise MCPError("MCP connection did not stop. Check its server process manually.")


def validate_arguments(tool: dict[str, Any], arguments: dict[str, Any]) -> None:
    try:
        from jsonschema import SchemaError, ValidationError, validate
        from referencing import Registry
        from referencing.exceptions import Unresolvable
    except ImportError as exc:
        raise MCPError("MCP support is not installed. Run: python -m pip install -r requirements-mcp.txt") from exc
    try:
        reject_external_schema_references(tool["inputSchema"])
        registry: Registry[Any] = Registry()
        validate(instance=arguments, schema=tool["inputSchema"], registry=registry)
    except ValidationError as exc:
        raise MCPError(f"Invalid arguments for {tool['name']}: {exc.message}") from exc
    except SchemaError as exc:
        raise MCPError(f"Invalid input schema for {tool['name']}: {exc.message}") from exc
    except Unresolvable as exc:
        raise MCPError(f"Unresolvable input schema for {tool['name']}: {exc}") from exc


def reject_external_schema_references(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("$ref", "$dynamicRef", "$recursiveRef") and isinstance(item, str) and not item.startswith("#"):
                raise MCPError("External JSON schema references are not supported by local-only MCP validation.")
            reject_external_schema_references(item)
    elif isinstance(value, list):
        for item in value:
            reject_external_schema_references(item)
