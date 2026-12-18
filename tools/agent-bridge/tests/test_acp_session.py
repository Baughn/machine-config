from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

from agent_bridge.acp_session import AcpError, AcpSession, is_quota, model_choice, tool_display
from agent_bridge.prompt import system_prompt
from agent_bridge.session import Permission, ToolError

from conftest import make_config

BRIDGE = frozenset({"post", "inbox", "board_search"})


def test_tool_display_maps_kinds_and_bridge_tools() -> None:
    assert tool_display({"title": "mcp__bridge__post", "rawInput": {"headline": "x"}}, BRIDGE) == (
        "mcp__bridge__post", {"headline": "x"})
    assert tool_display({"title": "bridge/board_search"}, BRIDGE)[0] == "mcp__bridge__board_search"
    assert tool_display({"title": "Run ls", "kind": "execute", "rawInput": {"CommandLine": "ls"}}, BRIDGE) == (
        "Bash", {"CommandLine": "ls", "command": "ls"})
    assert tool_display({"title": "Edit", "kind": "edit", "locations": [{"path": "/a"}]}, BRIDGE) == (
        "Edit", {"file_path": "/a"})
    assert tool_display({"title": "think", "kind": "think"}, BRIDGE) == ("think", {})
    # As agy 1.5.21 titles them; and plain words in other tools' titles aren't bridge tools.
    assert tool_display({"title": "Run mcp_bridge_post", "kind": "other"}, BRIDGE)[0] == "mcp__bridge__post"
    assert tool_display({"title": "Check git history", "kind": "execute",
                         "rawInput": {"CommandLine": "git log"}}, BRIDGE)[0] == "Bash"
    assert tool_display({"title": "post.md", "kind": "read", "rawInput": {"Path": "/w/post.md"}}, BRIDGE) == (
        "Read", {"Path": "/w/post.md", "file_path": "/w/post.md"})


def test_model_choice() -> None:
    options = {"configOptions": [{"id": "m", "category": "model", "currentValue": "a",
                                  "options": [{"group": "g", "options": [{"value": "a"}, {"value": "b"}]}]}]}
    assert model_choice(options, "b") == ("session/set_config_option", {"configId": "m", "value": "b"})
    assert model_choice(options, "a") is None
    with pytest.raises(ToolError, match="doesn't offer c"):
        model_choice(options, "c")
    models = {"models": {"currentModelId": "a", "availableModels": [{"modelId": "a"}, {"modelId": "b"}]}}
    assert model_choice(models, "b") == ("session/set_model", {"modelId": "b"})
    with pytest.raises(ToolError):
        model_choice({}, "b")
    # agy 1.5.21: effort-suffixed ids in models, bare names in the model option.
    agy = {"models": {"currentModelId": "n-medium", "availableModels": [{"modelId": "n-high"}, {"modelId": "n-medium"}]},
           "configOptions": [{"id": "model", "category": "model", "currentValue": "n", "options": [{"value": "n"}]}]}
    assert model_choice(agy, "n-high") == ("session/set_model", {"modelId": "n-high"})
    assert model_choice({**agy, "models": {**agy["models"], "currentModelId": "n-high"}}, "n-high") is None
    assert model_choice(agy, "n") is None


def test_is_quota() -> None:
    assert is_quota(AcpError(-32603, "RESOURCE_EXHAUSTED"))
    assert is_quota(AcpError(429, "slow down"))
    assert is_quota(AcpError(-32603, "upstream returned HTTP 429"))
    assert not is_quota(AcpError(-32603, "internal"))
    assert not is_quota(AcpError(-32603, "bad request", {"trace": "c4290a1b-0429"}))


class Handlers:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Any:  # the bridge tools, which this test doesn't call
        async def tool(*args: Any) -> str:
            return name
        return tool

    async def permission(self, name: str, tool_input: dict[str, Any], reason: str | None) -> Permission:
        self.events.append(("permission", (name, tool_input["command"])))
        return Permission(False, "no")

    async def tool_started(self, name: str, tool_input: dict[str, Any], subagent: bool = False) -> None:
        self.events.append(("started", (name, tool_input.get("command"))))

    async def tool_finished(self, name: str, failed: bool, subagent: bool = False) -> str | None:
        self.events.append(("finished", (name, failed)))
        return None


async def test_a_turn_against_a_fake_agy(tmp_path: Path) -> None:
    seen = tmp_path / "seen.json"
    state = tmp_path / "state"
    state.mkdir()
    handlers = Handlers()
    mcp_config = tmp_path / "home" / "mcp_config.json"
    mcp_config.parent.mkdir()
    mcp_config.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    session = AcpSession(handlers, command=(sys.executable, str(Path(__file__).parent / "fake_agy.py"),  # type: ignore[arg-type]
                                            str(seen), str(mcp_config)),
                         workdir=tmp_path, state=state, model="gemini-4-neon-high", system_prompt="You are Neon.",
                         mcp_proxy="/bin/socat", board=True, mcp_config=mcp_config)
    await session.connect(None)
    try:
        result = await session.turn("hello")
        assert result.session_id == "s1" and result.error is None and not result.interrupted
        assert result.cache == "input 10, cached ?, thought ?, output 2"
        assert handlers.events == [("started", ("Bash", "ls -l")), ("finished", ("Bash", False)),
                                   ("permission", ("Bash", "rm -r x"))]
        limited = await session.turn("quota")
        assert limited.limited and "RESOURCE_EXHAUSTED" in (limited.error or "")
    finally:
        await session.disconnect()
    messages = json.loads(seen.read_text())
    methods = [m.get("method") for m in messages if isinstance(m, dict)]
    assert methods[:3] == ["initialize", "session/new", None]  # None: the MCP look
    new = messages[1]["params"]
    assert new["_meta"] == {"antigravity": {"systemPrompt": {"append": "You are Neon."}}}
    assert new["mcpServers"] == []
    written = json.loads(mcp_config.read_text())
    assert written["keep"] == 1 and written["mcpServers"]["other"] == {"command": "x"}
    assert written["mcpServers"]["bridge"]["command"] == "/bin/socat"
    assert written["mcpServers"]["bridge"]["timeoutSeconds"] == 3900
    assert "post" in messages[2]["mcp_tools"] and "board_search" in messages[2]["mcp_tools"]
    assert {"jsonrpc": "2.0", "id": 3, "method": "session/set_config_option",
            "params": {"sessionId": "s1", "configId": "model", "value": "gemini-4-neon-high"}} in messages
    answers = {m["id"]: m for m in messages if m.get("id") in (900, 901) and "method" not in m}
    assert answers[900]["result"] == {"outcome": {"outcome": "selected", "optionId": "no"}}
    assert answers[901]["error"]["code"] == -32601
    assert not (state / "mcp.sock").exists()


def fake_session(tmp_path: Path, handlers: Handlers) -> AcpSession:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return AcpSession(handlers, command=(sys.executable, str(Path(__file__).parent / "fake_agy.py"),  # type: ignore[arg-type]
                                         str(tmp_path / "seen.json"), str(tmp_path / "mcp_config.json")),
                      workdir=tmp_path, state=state, model="gemini-4-neon-high", system_prompt="p",
                      mcp_proxy="/bin/socat", mcp_config=tmp_path / "mcp_config.json")


async def test_resume_ignores_the_replay_and_sets_the_model(tmp_path: Path) -> None:
    handlers = Handlers()
    session = fake_session(tmp_path, handlers)
    await session.connect("s1")
    try:
        assert session.session_id == "s1" and handlers.events == []
    finally:
        await session.disconnect()
    messages = json.loads((tmp_path / "seen.json").read_text())
    assert [m.get("method") for m in messages] == ["initialize", "session/load", "session/set_model"]
    assert messages[2]["params"] == {"sessionId": "s1", "modelId": "gemini-4-neon-high"}


async def test_a_failed_resume_raises_and_cleans_up(tmp_path: Path) -> None:
    session = fake_session(tmp_path, Handlers())
    with pytest.raises(AcpError, match="no such session"):
        await session.connect("gone")
    assert session.proc is None and not (tmp_path / "state" / "mcp.sock").exists()


async def test_a_dead_agy_raises_so_the_bridge_reconnects(tmp_path: Path) -> None:
    session = fake_session(tmp_path, Handlers())
    await session.connect(None)
    try:
        with pytest.raises(ConnectionError):
            await session.turn("die")
        with pytest.raises(ConnectionError):
            await session.turn("hello")
    finally:
        await session.disconnect()


def test_agy_prompt_drops_claude_only_parts(tmp_path: Path) -> None:
    agy = system_prompt(make_config(tmp_path, backend="agy", acp_command=["agy", "acp"], mcp_proxy="socat"))
    claude = system_prompt(make_config(tmp_path))
    assert "AskUserQuestion" in claude and "AskUserQuestion" not in agy
    assert "Claude Code" not in agy and "Agent tool" not in agy
    assert "mentioning `@baughn`" in agy and "mcp_bridge_schedule" in agy


def test_agy_config_refuses_claude_only_tools(tmp_path: Path) -> None:
    from agent_bridge.config import ConfigError
    with pytest.raises(ConfigError, match="advisor"):
        make_config(tmp_path, backend="agy", acp_command=["agy"], mcp_proxy="socat", advisor="x")
    with pytest.raises(ConfigError, match="acp_command"):
        make_config(tmp_path, backend="agy")
    with pytest.raises(ConfigError, match="permission rules"):
        make_config(tmp_path, backend="agy", acp_command=["agy"], mcp_proxy="socat", ask=["Bash(rm *)"])
