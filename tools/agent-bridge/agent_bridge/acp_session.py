"""The agent session over ACP (Agent Client Protocol): Google's Antigravity CLI, `agy acp`.

A second backend behind the AgentSession protocol, beside SdkSession (Claude Code). Baughn
asked for it (msg 1583537055286427762): Neon, a Gemini agent on his subscription, which only
Google's own CLI may use. See "ACP backend" in docs/agent-channel-design.md.

- agy speaks newline-delimited JSON-RPC 2.0 on stdio. The client side here is hand-rolled:
  agy extends the schema (`_meta`, snake_case duplicates, its own session updates), and a
  strict parser would refuse what we don't even read.
- The bridge's tools are the same in-process MCP server SdkSession uses. agy takes stdio MCP
  servers only, so the bridge serves that server on a unix socket in its state directory, and
  `socat STDIO UNIX-CONNECT:<socket>` is the MCP server agy is told to start.
- agy runs with --dangerously-skip-permissions (Baughn: "a second-line agent that only touches
  our own repositories"); the OS user is the boundary. A permission request that comes anyway
  still goes to an approver.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from .session import BRIDGE_TOOLS, MAX_BUFFER_SIZE, Handlers, Permission, ToolError, TurnResult, bridge_server

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
MCP_SOCKET = "mcp.sock"
AUTH_METHOD = "oauth-personal"  # Log in with Google: Baughn's subscription
REQUEST_TIMEOUT = 120.0
MCP_TIMEOUT = 65 * 60  # as session.MCP_TOOL_TIMEOUT_MS for Claude Code  # everything but session/prompt, which runs as long as the turn
QUOTA_WORDS = ("resource_exhausted", "quota", "rate limit", "rate-limit", "too many requests")
QUOTA_STATUS = re.compile(r"\b(?:http|status|code)\W{0,3}429\b|\b429 too many", re.IGNORECASE)
# agy names MCP tools mcp_bridge_<name> in its titles ("Run mcp_bridge_post"); allow the other spellings.
BRIDGE_TITLE = re.compile(r"(?:mcp_{1,2}bridge_{1,2}|bridge[/:])([a-z_]+)")

# ACP tool kinds -> the names the status card knows (render.summarize_tool, DIFF_TOOLS).
KIND_NAMES = {"execute": "Bash", "edit": "Edit", "delete": "Edit", "move": "Edit", "read": "Read",
              "search": "Grep", "fetch": "WebFetch"}
SHELL_KEYS = ("command", "CommandLine", "commandLine", "cmd")
PATH_KEYS = ("file_path", "Path", "path", "AbsolutePath", "TargetFile")


class AcpError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data

    def __str__(self) -> str:
        text = super().__str__()
        if self.data:
            text += f": {json.dumps(self.data, ensure_ascii=False)[:500]}"
        return text


def is_quota(error: Exception) -> bool:
    """A usage limit or rate limit refused the request."""
    if isinstance(error, AcpError) and error.code == 429:
        return True
    text = str(error.args[0]) if isinstance(error, AcpError) and error.args else str(error)
    return any(w in text.lower() for w in QUOTA_WORDS) or bool(QUOTA_STATUS.search(text))


def tool_display(update: dict[str, Any], bridge_tools: frozenset[str]) -> tuple[str, dict[str, Any]]:
    """The name and input the bridge shows for an ACP tool call."""
    raw = update.get("rawInput")
    tool_input: dict[str, Any] = raw if isinstance(raw, dict) else {}
    title = str(update.get("title") or "")
    # A bridge tool, by an explicit MCP prefix only: plain words (post, history) are common in titles.
    for match in BRIDGE_TITLE.finditer(title):
        if match.group(1) in bridge_tools:
            return f"mcp__bridge__{match.group(1)}", tool_input
    kind = str(update.get("kind") or "")
    if kind == "execute":
        command = next((tool_input[k] for k in SHELL_KEYS if isinstance(tool_input.get(k), str)), title)
        return "Bash", {**tool_input, "command": command}
    if kind in KIND_NAMES:
        if not tool_input.get("file_path"):
            paths = [loc.get("path") for loc in update.get("locations") or [] if isinstance(loc, dict)]
            paths += [tool_input[k] for k in PATH_KEYS if isinstance(tool_input.get(k), str)]
            if paths and paths[0]:
                tool_input = {**tool_input, "file_path": paths[0]}
        return KIND_NAMES[kind], tool_input
    return title or kind or "tool", tool_input


def usage_line(usage: Any) -> str | None:
    if not isinstance(usage, dict):
        return None
    keys = (("input", "inputTokens"), ("cached", "cachedReadTokens"), ("thought", "thoughtTokens"),
            ("output", "outputTokens"))
    return ", ".join(f"{label} {usage.get(key, '?')}" for label, key in keys)


def model_choice(response: dict[str, Any], model: str) -> tuple[str, dict[str, Any]] | None:
    """How to select `model` in a session/new or session/load response: (method, params without
    sessionId), or None when it is already selected. Raises ToolError when it isn't offered."""
    # agy lists model ids with their thinking level here (gemini-4-neon-high), while its "model"
    # config option holds the bare names (gemini-4-neon) beside a separate thought_level option.
    models = response.get("models")
    if isinstance(models, dict):
        if models.get("currentModelId") == model:
            return None
        offered = [m.get("modelId") for m in models.get("availableModels") or [] if isinstance(m, dict)]
        if model in offered:
            return "session/set_model", {"modelId": model}
        if offered and not response.get("configOptions"):
            raise ToolError(f"agy doesn't offer {model}; it offers {', '.join(map(str, offered))}")
    for option in response.get("configOptions") or []:
        if not isinstance(option, dict) or (option.get("category") != "model" and option.get("id") != "model"):
            continue
        values = []
        for entry in option.get("options") or []:
            group = entry.get("options") if isinstance(entry, dict) and "options" in entry else [entry]
            values += [o.get("value") for o in group or [] if isinstance(o, dict)]
        if option.get("currentValue") == model:
            return None
        if values and model not in values:
            raise ToolError(f"agy doesn't offer {model}; it offers {', '.join(map(str, values))}")
        return "session/set_config_option", {"configId": option.get("id"), "value": model}
    raise ToolError("agy's session has no model setting")


class AcpSession:
    """One long-lived `agy acp` process and one ACP session in it."""

    def __init__(self, handlers: Handlers, *, command: tuple[str, ...], workdir: Path, state: Path,
                 model: str | None, system_prompt: str, mcp_proxy: str, rcon: bool = False,
                 ask_agents: tuple[str, ...] = (), ship: bool = False, board: bool = False,
                 sources: bool = False, read_channels: bool = False, irc: str | None = None,
                 extra_dirs: tuple[Path, ...] = (), mcp_config: Path | None = None) -> None:
        self.handlers = handlers
        self.command = command
        self.workdir = workdir
        self.state = state
        self.model = model
        self.system_prompt = system_prompt
        self.mcp_proxy = mcp_proxy
        self.extra_dirs = extra_dirs
        self.mcp_config = mcp_config or Path.home() / ".gemini" / "config" / "mcp_config.json"
        self.server_args: dict[str, Any] = dict(rcon=rcon, ask_agents=ask_agents, ship=ship, board=board,
                                                sources=sources, read_channels=read_channels, irc=irc)
        self.proc: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.stderr: asyncio.Task[None] | None = None
        self.mcp: asyncio.Server | None = None
        self.tasks: set[asyncio.Task[Any]] = set()  # MCP connections and permission answers
        self.in_turn = False
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.next_id = 0
        self.write_lock = asyncio.Lock()
        self.session_id: str | None = None
        self.tools: dict[str, str] = {}  # toolCallId -> the name shown at its start
        self.bridge_tools: frozenset[str] = frozenset()

    # -- the MCP socket ---------------------------------------------------------------

    async def start_mcp(self) -> Path:
        from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

        server = bridge_server(self.handlers, **self.server_args)["instance"]
        self.bridge_tools = frozenset(name.removeprefix("mcp__bridge__") for name in BRIDGE_TOOLS)
        path = self.state / MCP_SOCKET
        path.unlink(missing_ok=True)

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            mcp = SdkMcpBridge("bridge", server)
            lock = asyncio.Lock()
            tasks: set[asyncio.Task[None]] = set()

            async def answer(message: dict[str, Any]) -> None:
                try:
                    response = await mcp.handle(message)
                except Exception as error:
                    response = {"jsonrpc": "2.0", "id": message.get("id"),
                                "error": {"code": -32603, "message": str(error) or type(error).__name__}}
                if response is not None and "id" in message:
                    with contextlib.suppress(ConnectionError):  # socat went away mid-call
                        async with lock:
                            writer.write(json.dumps(response).encode() + b"\n")
                            await writer.drain()

            try:
                while line := await reader.readline():
                    try:
                        message = json.loads(line)
                    except json.JSONDecodeError:
                        log.warning("mcp: not JSON: %r", line[:200])
                        continue
                    if not isinstance(message, dict):
                        continue
                    if message.get("method") == "tools/call":
                        # Tool calls each on their own: ask_agent holds its call open for up to an hour.
                        task = asyncio.create_task(answer(message))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                    else:
                        # The handshake, notifications and listings in order (initialized before tools/list).
                        await answer(message)
            except (ConnectionError, ValueError, asyncio.IncompleteReadError) as error:
                log.warning("mcp: connection ended: %s", error)
            finally:
                running = list(tasks)
                for task in running:
                    task.cancel()
                await asyncio.gather(*running, return_exceptions=True)
                with contextlib.suppress(Exception):
                    await mcp.aclose()
                writer.close()

        async def tracked(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            if task is not None:
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            await serve(reader, writer)

        self.mcp = await asyncio.start_unix_server(tracked, path=str(path), limit=MAX_BUFFER_SIZE)
        path.chmod(0o600)  # the state directory is 0700 already
        return path

    # -- JSON-RPC ---------------------------------------------------------------------

    def alive(self) -> bool:
        return (self.proc is not None and self.proc.returncode is None and self.proc.stdin is not None
                and self.reader is not None and not self.reader.done())

    async def send(self, message: dict[str, Any]) -> None:
        if not self.alive():
            raise ConnectionError("agy is not running")
        assert self.proc is not None and self.proc.stdin is not None
        async with self.write_lock:
            self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            await self.proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any], timeout: float | None = REQUEST_TIMEOUT) -> Any:
        self.next_id += 1
        ident = self.next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            await self.send({"id": ident, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(ident, None)

    async def read(self, stdout: asyncio.StreamReader) -> None:
        try:
            while line := await stdout.readline():
                try:
                    await self.dispatch(line)
                except Exception:
                    log.exception("handling agy's message failed: %r", line[:300])
        except Exception:
            log.exception("reading agy's output failed")
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("agy exited"))

    async def dispatch(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            log.info("agy (not JSON): %s", line[:500].decode(errors="replace").rstrip())
            return
        if not isinstance(message, dict):
            return
        if "method" not in message:
            future = self.pending.get(message.get("id"))  # type: ignore[arg-type]
            if future is not None and not future.done():
                if "error" in message:
                    error = message["error"] or {}
                    future.set_exception(AcpError(int(error.get("code", 0)), str(error.get("message", "")),
                                                  error.get("data")))
                else:
                    future.set_result(message.get("result"))
        elif "id" in message:
            task = asyncio.create_task(self.answer(message))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        else:
            await self.notification(message["method"], message.get("params") or {})

    async def log_stderr(self, stderr: asyncio.StreamReader) -> None:
        while line := await stderr.readline():
            log.info("agy: %s", line.decode(errors="replace").rstrip())

    async def answer(self, message: dict[str, Any]) -> None:
        """A request from agy. Only permission requests are ours to answer; the client
        advertises no file system or terminal."""
        method, params = message["method"], message.get("params") or {}
        try:
            if method == "session/request_permission":
                result: Any = await self.permission(params)
            else:
                raise AcpError(-32601, f"method not found: {method}")
            reply: dict[str, Any] = {"id": message["id"], "result": result}
        except AcpError as error:
            reply = {"id": message["id"], "error": {"code": error.code, "message": str(error)}}
        except Exception as error:
            log.exception("answering agy's %s failed", method)
            reply = {"id": message["id"], "error": {"code": -32603, "message": str(error)}}
        with contextlib.suppress(ConnectionError):
            await self.send(reply)

    async def permission(self, params: dict[str, Any]) -> dict[str, Any]:
        call = params.get("toolCall") or {}
        name, tool_input = tool_display(call, self.bridge_tools)
        result: Permission = await self.handlers.permission(name, tool_input, call.get("title"))
        options = params.get("options") or []
        wanted = ("allow_once", "allow_always") if result.allow else ("reject_once", "reject_always")
        for kind in wanted:
            option = next((o for o in options if isinstance(o, dict) and o.get("kind") == kind
                           and o.get("optionId")), None)
            if option is not None:
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    async def notification(self, method: str, params: dict[str, Any]) -> None:
        # Only a turn's own updates: session/load replays the history as updates first.
        if method != "session/update" or not self.in_turn:
            return
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        ident = str(update.get("toolCallId", ""))
        if kind == "tool_call":
            name, tool_input = tool_display(update, self.bridge_tools)
            self.tools[ident] = name
            await self.handlers.tool_started(name, tool_input)
            await self.maybe_finished(ident, update.get("status"))
        elif kind == "tool_call_update":
            await self.maybe_finished(ident, update.get("status"))

    async def maybe_finished(self, ident: str, status: Any) -> None:
        if status in ("completed", "failed") and ident in self.tools:
            await self.handlers.tool_finished(self.tools.pop(ident), status == "failed")

    # -- AgentSession -----------------------------------------------------------------

    async def connect(self, resume: str | None) -> None:
        """A new agy and session, or the given session loaded. Raises if that can't be loaded,
        so the bridge starts a fresh one with the handoff notes."""
        try:
            await self.start(resume)
        except BaseException:
            await self.disconnect()
            raise

    def write_mcp_config(self, socket: Path) -> None:
        """The bridge's MCP server in agy's global config, keeping any others there.

        agy cancels MCP calls after 3 minutes, and ask_agent waits up to an hour. Only
        mcp_config.json takes timeoutSeconds: on a server passed in session/new it is ignored
        (live test, Neon msg 1583556509764161698)."""
        path = self.mcp_config
        try:
            config = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            config = {}
        if not isinstance(config, dict) or not isinstance(config.get("mcpServers"), dict):
            config = {**(config if isinstance(config, dict) else {}), "mcpServers": {}}
        config["mcpServers"]["bridge"] = {"command": self.mcp_proxy, "args": ["STDIO", f"UNIX-CONNECT:{socket}"],
                                          "timeoutSeconds": MCP_TIMEOUT}
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(config, indent=2) + "\n")
        temporary.replace(path)

    async def start(self, resume: str | None) -> None:
        socket = await self.start_mcp()
        self.write_mcp_config(socket)
        self.proc = await asyncio.create_subprocess_exec(
            *self.command, cwd=str(self.workdir), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=MAX_BUFFER_SIZE)
        assert self.proc.stdout is not None and self.proc.stderr is not None
        self.reader = asyncio.create_task(self.read(self.proc.stdout))
        self.stderr = asyncio.create_task(self.log_stderr(self.proc.stderr))
        init = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "agent-bridge", "version": "1"},
        })
        log.info("agy: %s", json.dumps((init or {}).get("agentInfo")))
        params: dict[str, Any] = {
            "cwd": str(self.workdir),
            # The bridge server is in agy's mcp_config.json (write_mcp_config), not here.
            "mcpServers": [],
            # agy advertises _meta.antigravity.systemPrompt.append in its capabilities.
            "_meta": {"antigravity": {"systemPrompt": {"append": self.system_prompt}}},
        }
        if self.extra_dirs:
            params["additionalDirectories"] = [str(d) for d in self.extra_dirs]
        if resume:
            response = await self.authenticated("session/load", {**params, "sessionId": resume}, timeout=600)
            self.session_id = resume
        else:
            response = await self.authenticated("session/new", params)
            self.session_id = str((response or {})["sessionId"])
        response = response or {}
        log.info("agy session %s: config %s, models %s", self.session_id,
                 json.dumps(response.get("configOptions"))[:2000], json.dumps(response.get("models"))[:2000])
        if self.model:
            if resume and not response.get("models") and not response.get("configOptions"):
                choice: tuple[str, dict[str, Any]] | None = ("session/set_model", {"modelId": self.model})
            else:
                choice = model_choice(response, self.model)
            if choice is not None:
                method, args = choice
                await self.request(method, {"sessionId": self.session_id, **args})
                log.info("agy session %s: model %s", self.session_id, self.model)

    async def authenticated(self, method: str, params: dict[str, Any], timeout: float = REQUEST_TIMEOUT) -> Any:
        """The request; if agy wants authentication first, the sign-in on disk (`neon-login`) and again."""
        try:
            return await self.request(method, params, timeout)
        except AcpError as error:
            if "auth" not in str(error).lower():
                raise
        await self.request("authenticate", {"methodId": AUTH_METHOD})
        return await self.request(method, params, timeout)

    async def turn(self, prompt: str) -> TurnResult:
        """A dead agy raises ConnectionError, so the bridge reconnects."""
        if self.session_id is None:
            raise ConnectionError("no session")
        self.tools.clear()
        self.in_turn = True
        try:
            result = await self.request("session/prompt", {
                "sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt}]}, timeout=None)
        except AcpError as failure:
            log.warning("turn failed: %s", failure)
            return TurnResult(self.session_id, " ".join(str(failure).split())[:300], limited=is_quota(failure))
        finally:
            self.in_turn = False
            for ident in list(self.tools):  # calls agy never closed
                await self.maybe_finished(ident, "failed")
        result = result or {}
        stop = result.get("stopReason")
        interrupted = stop == "cancelled"
        error = None if stop in ("end_turn", None) or interrupted else f"the turn ended: {stop}"
        return TurnResult(self.session_id, error, interrupted, None, usage_line(result.get("usage")))

    async def interrupt(self) -> None:
        if self.session_id is not None:
            with contextlib.suppress(ConnectionError):
                await self.send({"method": "session/cancel", "params": {"sessionId": self.session_id}})

    async def set_effort(self, level: str) -> None:
        raise ToolError("effort is fixed on this backend (it's part of the model)")

    async def set_model(self, model: str | None) -> None:
        raise ToolError("the model is fixed on this backend")

    async def set_advisor(self, model: str | None) -> None:
        raise ToolError("there is no advisor on this backend")

    async def topic(self, request: str) -> str | None:
        return None

    async def disconnect(self) -> None:
        # Tool calls and permission waits first: agy may be blocked in one, so it'd never exit.
        running = [t for t in self.tasks if t is not asyncio.current_task()]
        for pending in running:
            pending.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        if self.mcp is not None:
            self.mcp.close()
            self.mcp = None
        proc, self.proc = self.proc, None
        if proc is not None:
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        for task in (self.reader, self.stderr):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self.reader = self.stderr = None
        (self.state / MCP_SOCKET).unlink(missing_ok=True)
        self.session_id = None
