"""The real bridge against a fake chat and a scripted fake session."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
from pathlib import Path
import re
from typing import Any

import pytest

from agent_bridge.approval import STOP, Verdict
from agent_bridge import bridge as bridge_module
from agent_bridge.bridge import Bridge, Entry
from agent_bridge.config import DEFAULT_MODEL, ConfigError, parse
from agent_bridge.prompt import system_prompt
from agent_bridge.policy import Attachment, Incoming, Route, classify, may_approve, route
from agent_bridge.render import ChatError, Outgoing
from agent_bridge.session import Permission, ToolError, TurnResult

from conftest import (ALICE, CAROL, CHANNEL, FIXER, GUEST, GUESTS, LAB, ME, OWNER, FakeChat, FakeSession, Harness,
                      config_data, make_config, message, silent)


async def run_turn(h: Harness) -> None:
    await h.bridge.one_turn()


def status_id(h: Harness) -> str:
    return next(i for i, m in h.chat.sent.items() if "working for" in m.content)


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


# --- turns -----------------------------------------------------------------


async def test_a_turn_that_posts(harness: Harness) -> None:
    async def script(session: FakeSession, prompt: str) -> TurnResult:
        result = await session.bridge.tool_post({"kind": "report", "headline": "All good"})
        assert result.endswith("unread: 0")
        return TurnResult("session-1")

    harness.session.script = script
    trigger = await harness.say(ALICE, "@me how are the worlds?", mention=True)
    await run_turn(harness)
    assert f"[{trigger.id}] alice (human, admin), may ask you to act: @me how are the worlds?" in harness.session.prompts[0]
    sid = status_id(harness)
    assert harness.chat.sent[sid].reply_to == trigger.id
    assert harness.chat.final(sid).startswith("✓ tsugumi-minecraft · working for alice")
    assert "📄 **All good**" in harness.chat.texts()
    assert json.loads((harness.config.state / "session.json").read_text())["session_id"] == "session-1"
    assert len(list((harness.config.state / "turns").glob("*.log"))) == 1


async def test_a_silent_turn_posts_nothing_else(harness: Harness) -> None:
    await harness.say(OWNER, "fyi", mention=True)
    await run_turn(harness)
    assert len(harness.chat.sent) == 1
    assert harness.chat.final(status_id(harness)).startswith("💤")


async def test_a_usage_limit_holds_the_messages_and_retries_after_the_reset(harness: Harness) -> None:
    resets = harness.clock.now + 1800

    async def limited(session: FakeSession, prompt: str) -> TurnResult:
        return TurnResult("session-1", error="usage limit reached (5-hour)", limited=True, resets_at=resets)

    harness.session.script = limited
    trigger = await harness.say(OWNER, "go", mention=True)
    await run_turn(harness)
    sid = status_id(harness)
    assert harness.chat.final(sid).startswith("⏳")
    assert "will retry" in harness.chat.final(sid)
    assert harness.bridge.limit_holds()
    assert [e.message.id for e in harness.bridge.buffer if e.trigger] == [trigger.id]
    assert harness.bridge.card(harness.clock.now)["state"].startswith("usage limit; retrying")
    assert 0 < harness.bridge.sleep_time() <= 60  # rechecks at least every minute
    harness.clock.now = resets + 61
    assert not harness.bridge.limit_holds()
    harness.session.script = silent
    await run_turn(harness)
    assert harness.session.prompts[1].count("A usage limit cut off your last turn") == 1
    assert f"[{trigger.id}]" in harness.session.prompts[1]
    assert not harness.bridge.buffer


async def test_a_usage_limit_without_a_reset_time_backs_off(harness: Harness) -> None:
    async def limited(session: FakeSession, prompt: str) -> TurnResult:
        return TurnResult("session-1", error="usage limit reached", limited=True)

    harness.session.script = limited
    await harness.say(OWNER, "go", mention=True)
    waits = []
    for _ in range(6):
        await run_turn(harness)
        waits.append(harness.bridge.limited_until - harness.clock.now)
        harness.clock.now = harness.bridge.limited_until
    assert waits == [300, 600, 1200, 2400, 3600, 3600]
    harness.session.script = silent
    await run_turn(harness)
    assert harness.bridge.limit_backoff == 0


async def test_errors(harness: Harness) -> None:
    async def failing(session: FakeSession, prompt: str) -> TurnResult:
        return TurnResult("session-1", error="api overloaded")

    async def raising(session: FakeSession, prompt: str) -> TurnResult:
        raise RuntimeError("cli died")

    for script in (failing, raising):
        harness.chat.sent.clear()
        harness.session.script = script
        await harness.say(OWNER, "go", mention=True)
        await run_turn(harness)
        assert harness.chat.final(status_id(harness)).startswith("✗")
    assert "error: RuntimeError: cli died" in harness.chat.final(status_id(harness))


async def test_a_failed_turn_shows_why(harness: Harness) -> None:
    async def limited(session: FakeSession, prompt: str) -> TurnResult:
        return TurnResult("session-1", error="usage limit reached (5-hour), resets 2026-10-05 17:00 UTC")

    harness.session.script = limited
    await harness.say(OWNER, "go", mention=True)
    await run_turn(harness)
    assert harness.chat.final(status_id(harness)).endswith(
        "error: usage limit reached (5-hour), resets 2026-10-05 17:00 UTC")
    card = harness.bridge.card(harness.clock.now)
    assert card["level"] == "warn"
    assert any(line["text"].startswith("last turn failed: usage limit") for line in card["lines"])
    harness.session.script = silent
    await harness.say(OWNER, "again", mention=True)
    await run_turn(harness)
    assert harness.bridge.card(harness.clock.now)["level"] == "ok"


async def test_context_is_delivered_with_the_next_turn(harness: Harness) -> None:
    await harness.say(CAROL, "chatter")  # admin, not a mention: context
    await harness.say(LAB, "lab here")  # agent, not a mention: context
    await harness.say(CAROL, "nobody listens", admin=False)  # no admin role: ignored
    assert not harness.bridge.wake.is_set()
    await harness.say(ALICE, "@me go", mention=True)
    await run_turn(harness)
    prompt = harness.session.prompts[0]
    assert "carol (human, admin), context only: chatter" in prompt
    assert "lab (agent, agent), context only: lab here" in prompt
    assert "nobody listens" not in prompt


async def test_messages_arriving_mid_turn(harness: Harness) -> None:
    arrived = asyncio.Event()

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await arrived.wait()
        result = await session.bridge.tool_post({"kind": "status", "headline": "working"})
        assert result.endswith("unread: 2")
        inbox = await session.bridge.tool_inbox({})
        assert "also this" in inbox and inbox.endswith("unread: 0")
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me first", mention=True)
    turn = asyncio.create_task(run_turn(harness))
    await settle()
    await harness.say(ALICE, "@me also this", mention=True)
    await harness.say(CAROL, "and chatter")
    arrived.set()
    await turn
    # inbox delivered the trigger, so no follow-up turn is due.
    assert not any(e.trigger for e in harness.bridge.buffer)


async def test_unread_trigger_starts_a_follow_up_turn(harness: Harness) -> None:
    arrived = asyncio.Event()

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        if len(session.prompts) == 1:
            await arrived.wait()
        return TurnResult("session-1")

    harness.session.script = script
    runner = asyncio.create_task(harness.bridge.run())
    await harness.say(ALICE, "@me first", mention=True)
    await settle()
    await harness.say(ALICE, "@me second", mention=True)
    arrived.set()
    await settle()
    runner.cancel()
    assert len(harness.session.prompts) == 2
    assert "@me second" in harness.session.prompts[1] and "@me first" not in harness.session.prompts[1]


async def test_attachments_from_humans_are_downloaded(harness: Harness) -> None:
    attachment = Attachment("crash.log", "https://cdn/crash.log", 10)
    big = Attachment("huge.bin", "https://cdn/huge.bin", 10**9)
    trigger = await harness.say(ALICE, "@me look", mention=True, attachments=(attachment, big))
    await run_turn(harness)
    path = harness.config.state / "inbox" / f"{trigger.id}-crash.log"
    assert path.read_text() == "downloaded https://cdn/crash.log"
    assert str(path) in harness.session.prompts[0]
    assert "huge.bin (not downloaded" in harness.session.prompts[0]


async def test_attachments_from_agents_are_downloaded_only_when_addressed(harness: Harness) -> None:
    aside = await harness.say(LAB, "lab notes", attachments=(Attachment("notes.md", "https://cdn/notes.md", 10),))
    trigger = await harness.say(LAB, "@me patch", mention=True,
                                attachments=(Attachment("fix.patch", "https://cdn/fix.patch", 10),))
    await run_turn(harness)
    inbox = harness.config.state / "inbox"
    assert (inbox / f"{trigger.id}-fix.patch").read_text() == "downloaded https://cdn/fix.patch"
    assert not (inbox / f"{aside.id}-notes.md").exists()
    assert str(inbox / f"{trigger.id}-fix.patch") in harness.session.prompts[0]


async def test_post_errors_go_back_to_the_agent(harness: Harness) -> None:
    with pytest.raises(ToolError, match="attachment"):
        await harness.bridge.tool_post({"kind": "report", "headline": "h", "overview": "x" * 2000})
    with pytest.raises(ToolError, match="secret"):
        await harness.bridge.tool_post({"kind": "report", "headline": "tok-discord-secret"})
    assert harness.chat.sent == {}


# --- approvals ---------------------------------------------------------------


class Asker:
    """A script that requests one permission and records the answer."""

    def __init__(self, name: str = "Bash", tool_input: dict[str, Any] | None = None) -> None:
        self.name = name
        self.input = tool_input or {"command": "systemctl restart minecraft@erisia"}
        self.result: Permission | None = None
        self.asked = asyncio.Event()

    async def __call__(self, session: FakeSession, prompt: str) -> TurnResult:
        task = asyncio.create_task(session.bridge.permission(self.name, self.input, "restart to apply"))
        await settle()
        self.asked.set()
        self.result = await task
        return TurnResult("session-1")


async def start_approval(h: Harness, asker: Asker) -> tuple[asyncio.Task[None], str]:
    h.session.script = asker
    await h.say(ALICE, "@me restart erisia", mention=True)
    turn = asyncio.create_task(run_turn(h))
    await asker.asked.wait()
    request = next(i for i, m in h.chat.sent.items() if "asks" in m.content)
    return turn, request


async def test_approval_allowed(harness: Harness) -> None:
    asker = Asker()
    turn, request = await start_approval(harness, asker)
    assert harness.chat.sent[request].reply_to == status_id(harness)
    assert request in harness.chat.approvals
    assert "1 approval pending" in harness.bridge.status.render(0)  # type: ignore[union-attr]
    # Bots, non-approvers and humans without the role are ignored.
    for reactor in (harness.author(LAB), harness.author(ME), harness.author(CAROL, admin=False)):
        assert await harness.bridge.on_decide(request, reactor, Verdict.ALLOW) == "Only approvers can decide."
    await settle()
    assert asker.result is None
    assert await harness.bridge.on_decide(request, harness.author(ALICE), Verdict.ALLOW) == "Allowed."
    await turn
    assert asker.result == Permission(True)
    assert harness.chat.final(request).endswith("✅ approved by alice")


async def test_approval_denied(harness: Harness) -> None:
    asker = Asker()
    turn, request = await start_approval(harness, asker)
    await harness.bridge.on_decide(request, harness.author(OWNER), Verdict.DENY)
    await turn
    assert asker.result == Permission(False, "Denied by baughn.")


async def test_approval_denied_with_a_reason(harness: Harness) -> None:
    asker = Asker()
    turn, request = await start_approval(harness, asker)
    await harness.bridge.on_decide(request, harness.author(OWNER), Verdict.DENY, "  review the source first ")
    await turn
    assert asker.result == Permission(False, "Denied by baughn: review the source first")
    assert harness.chat.final(request).endswith("❌ denied by baughn: review the source first")


async def test_approval_times_out(tmp_path: Path) -> None:
    h = Harness(tmp_path, approval_timeout=0.05)
    asker = Asker()
    turn, request = await start_approval(h, asker)
    await turn
    assert asker.result is not None and not asker.result.allow
    assert "No approver answered" in asker.result.message


async def test_stop_while_an_approval_is_pending(harness: Harness) -> None:
    asker = Asker()
    turn, request = await start_approval(harness, asker)
    await harness.say(ALICE, "!stop tsugumi-minecraft")
    await turn
    assert asker.result is not None and not asker.result.allow and "stopped by alice" in asker.result.message
    assert harness.session.interrupted.is_set()
    assert harness.chat.final(status_id(harness)).startswith("⏹")


async def test_stop_command_from_a_non_approver_is_ignored(harness: Harness) -> None:
    asker = Asker()
    turn, request = await start_approval(harness, asker)
    await harness.say(CAROL, "!stop all", admin=False)
    await harness.say(LAB, "!stop all")
    await settle()
    assert asker.result is None
    await harness.bridge.on_decide(request, harness.author(ALICE), Verdict.ALLOW)
    await turn


QUESTIONS = [
    {"question": "Restart now?", "header": "Restart", "multiSelect": False,
     "options": [{"label": "Yes"}, {"label": "Tonight"}]},
    {"question": "Which worlds?", "header": "Worlds", "multiSelect": True,
     "options": [{"label": "erisia"}, {"label": "incognito"}]},
]


async def test_ask_user_question(harness: Harness) -> None:
    asker = Asker("AskUserQuestion", {"questions": QUESTIONS})
    turn, request = await start_approval(harness, asker)
    assert harness.chat.questions[request] == QUESTIONS
    assert await harness.bridge.on_select(request, harness.author(CAROL, admin=False), 0, ["Yes"]) == "Only approvers can answer."
    assert await harness.bridge.on_select(request, harness.author(LAB), 0, ["Yes"]) == "Only approvers can answer."
    assert "remaining" in await harness.bridge.on_select(request, harness.author(ALICE), 0, ["Tonight"])
    # Allow/Deny buttons don't answer questions.
    assert "no longer open" in await harness.bridge.on_decide(request, harness.author(ALICE), Verdict.ALLOW)
    assert await harness.bridge.on_select(request, harness.author(OWNER), 1, ["erisia", "incognito"]) == "Answer sent."
    await turn
    assert asker.result is not None and asker.result.allow
    assert asker.result.updated_input == {"questions": QUESTIONS, "answers": {
        "Restart now?": "Tonight", "Which worlds?": ["erisia", "incognito"]}}
    # The channel records who chose what.
    assert harness.chat.final(request).endswith(
        "✅ answered:\n**1.** → Tonight (alice)\n**2.** → erisia, incognito (baughn)")


async def test_ask_user_question_times_out(tmp_path: Path) -> None:
    h = Harness(tmp_path, approval_timeout=0.05)
    asker = Asker("AskUserQuestion", {"questions": QUESTIONS})
    turn, _ = await start_approval(h, asker)
    await turn
    assert asker.result is not None and not asker.result.allow


async def test_malformed_question_is_denied(harness: Harness) -> None:
    result = await harness.bridge.permission("AskUserQuestion", {"questions": []}, None)
    assert not result.allow


async def test_dont_ask_never_reaches_an_approver(tmp_path: Path) -> None:
    h = Harness(tmp_path, permission_mode="dontAsk")
    for name, tool_input in [("Bash", {"command": "id"}), ("AskUserQuestion", {"questions": QUESTIONS}),
                             ("WebFetch", {"url": "https://example.org"})]:
        result = await h.bridge.permission(name, tool_input, None)
        assert not result.allow and "setup requests" in result.message
    assert h.chat.approvals == [] and h.chat.sent == {}


async def test_auto_approve_asks_nobody_but_keeps_questions(tmp_path: Path) -> None:
    h = Harness(tmp_path, permission_mode="default", ask=[], auto_approve=True)
    for h.bridge.unattended, h.bridge.handoff in ((False, False), (True, False), (False, True)):
        assert (await h.bridge.permission("Bash", {"command": "rm -rf x"}, None)).allow
        if h.bridge.unattended or h.bridge.handoff:
            assert not (await h.bridge.permission("AskUserQuestion", {"questions": QUESTIONS}, None)).allow
    assert h.chat.approvals == [] and h.chat.sent == {}
    h.bridge.handoff = False
    call = asyncio.create_task(h.bridge.permission("AskUserQuestion", {"questions": QUESTIONS}, None))
    await settle()
    assert len(h.bridge.pending) == 1 and not call.done()
    call.cancel()


# --- stop, commands, limits ---------------------------------------------------


async def interruptible(session: FakeSession, prompt: str) -> TurnResult:
    await session.bridge.tool_started("Bash", {"command": "sleep 600"})
    await session.interrupted.wait()
    return TurnResult("session-1", interrupted=True)


async def test_stop_reaction_on_our_message(harness: Harness) -> None:
    harness.session.script = interruptible
    await harness.say(ALICE, "@me sleep", mention=True)
    turn = asyncio.create_task(run_turn(harness))
    await settle()
    assert "Bash `sleep 600`" in harness.bridge.status.render(0)  # type: ignore[union-attr]
    await harness.bridge.on_reaction(status_id(harness), True, harness.author(LAB), STOP)
    await harness.bridge.on_reaction(status_id(harness), False, harness.author(ALICE), STOP)
    await settle()
    assert not turn.done()
    await harness.bridge.on_reaction(status_id(harness), True, harness.author(ALICE), STOP)
    await turn
    assert harness.chat.final(status_id(harness)).startswith("⏹")
    # The session continues.
    harness.session.script = lambda s, p: asyncio.sleep(0, TurnResult("session-1"))
    await harness.say(ALICE, "@me again", mention=True)
    await run_turn(harness)
    assert len(harness.session.prompts) == 2


async def test_stop_button(harness: Harness) -> None:
    harness.session.script = interruptible
    await harness.say(ALICE, "@me sleep", mention=True)
    turn = asyncio.create_task(run_turn(harness))
    await settle()
    status = status_id(harness)
    assert harness.chat.sent[status].stop_button
    for reactor in (harness.author(LAB), harness.author(CAROL, admin=False)):
        assert await harness.bridge.on_stop(status, reactor) == "Only approvers can stop it."
    assert "already over" in await harness.bridge.on_stop("m999", harness.author(ALICE))
    await settle()
    assert not turn.done()
    assert status not in harness.chat.buttons_dropped  # status updates keep the button
    assert await harness.bridge.on_stop(status, harness.author(ALICE), "  ") == "Stopped."
    await turn
    assert harness.chat.final(status).startswith("⏹")
    assert status in harness.chat.buttons_dropped
    assert not any(e.trigger for e in harness.bridge.buffer)  # no note: no new turn
    assert "already over" in await harness.bridge.on_stop(status, harness.author(ALICE))


async def test_stop_button_with_a_note_starts_the_next_turn(harness: Harness) -> None:
    harness.session.script = interruptible
    await harness.say(ALICE, "@me sleep", mention=True, thread="t1", thread_name="work")
    turn = asyncio.create_task(run_turn(harness))
    await settle()
    status = status_id(harness)
    note = await harness.bridge.on_stop(status, harness.author(OWNER), "review the installer first")
    assert "next turn" in note
    await turn
    assert harness.session.interrupted.is_set()
    harness.session.script = lambda s, p: asyncio.sleep(0, TurnResult("session-1"))
    await run_turn(harness)
    prompt = harness.session.prompts[-1]
    assert "may ask you to act: baughn stopped your previous turn and says: review the installer first" in prompt
    # The next turn's status answers the stopped one, in the same thread.
    nxt = [i for i, m in harness.chat.sent.items() if "working for" in m.content][-1]
    assert nxt != status
    assert harness.chat.sent[nxt].reply_to == status and harness.chat.sent[nxt].thread == "t1"


async def test_pause_resume_and_status(harness: Harness) -> None:
    await harness.say(OWNER, "!pause tsugumi-minecraft")
    await harness.say(ALICE, "@me work", mention=True)
    assert not harness.bridge.wake.is_set()
    await harness.say(ALICE, "!status")
    assert "paused" in harness.chat.texts()[-1]
    await harness.say(ALICE, "!resume all")
    assert harness.bridge.wake.is_set()
    # Commands for other identities are not ours.
    await harness.say(ALICE, "!pause tsugumi-lab")
    assert not harness.bridge.paused


async def test_reset_starts_a_new_session(harness: Harness) -> None:
    await harness.say(ALICE, "@me hi", mention=True)
    await run_turn(harness)
    await harness.say(OWNER, "!reset tsugumi-minecraft")
    assert harness.session.connects[-1] is None
    assert json.loads((harness.config.state / "session.json").read_text()) == {"session_id": None, "last_turn": None}


async def test_status_log(harness: Harness) -> None:
    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await session.bridge.tool_started("Read", {"file_path": "/srv/x"})
        await session.bridge.tool_finished("Read", False)
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me read", mention=True)
    await run_turn(harness)
    await harness.say(ALICE, "!status tsugumi-minecraft log")
    log = list(harness.chat.sent.values())[-1]
    assert b"Read" in log.files[0].data


async def test_circuit_breaker(tmp_path: Path) -> None:
    h = Harness(tmp_path, limits={"posts_per_minute": 2})

    async def chatty(session: FakeSession, prompt: str) -> TurnResult:
        for _ in range(5):
            try:
                await session.bridge.tool_post({"kind": "status", "headline": "spam"})
            except ToolError:
                pass
        return TurnResult("session-1")

    h.session.script = chatty
    await h.say(ALICE, "@me go", mention=True)
    await run_turn(h)
    texts = h.chat.texts()
    assert texts.count("💬 **spam**") == 2
    notices = [t for t in texts if "circuit breaker" in t]
    assert len(notices) == 1 and notices[0].startswith(f"<@{OWNER}>")
    h.bridge.wake.clear()
    await h.say(ALICE, "@me more", mention=True)
    assert not h.bridge.wake.is_set()
    await h.say(ALICE, "!resume tsugumi-minecraft")
    assert h.bridge.breaker.tripped is None and h.bridge.wake.is_set()


async def test_restart_resumes_the_session(tmp_path: Path) -> None:
    first = Harness(tmp_path)
    await first.say(ALICE, "@me hi", mention=True)
    await run_turn(first)
    second = Harness(tmp_path)
    await second.bridge.start()
    assert second.session.connects == ["session-1"]
    third = Harness(tmp_path)
    third.session.fail_resume = True
    await third.bridge.start()
    assert third.session.connects == ["session-1", None]


async def cut_off_turn(h: Harness) -> None:
    """Start a turn and kill it midway, as a bridge stopping mid-turn would."""
    started = asyncio.Event()

    async def hang(session: FakeSession, prompt: str) -> TurnResult:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    h.session.script = hang
    task = asyncio.create_task(run_turn(h))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_turn_cut_off_by_a_restart_is_resumed_once(tmp_path: Path) -> None:
    first = Harness(tmp_path)
    await first.say(ALICE, "@me deploy it", mention=True)
    await cut_off_turn(first)
    assert first.bridge.turn_file.exists()

    second = Harness(tmp_path)
    await second.bridge.start()
    assert not second.bridge.turn_file.exists()
    await cut_off_turn(second)  # the resumed turn is cut off as well
    assert "was cut off" in second.session.prompts[-1]

    third = Harness(tmp_path)
    await third.bridge.start()
    assert not any(e.trigger for e in third.bridge.buffer)
    assert any("not resuming it again" in text for text in third.chat.texts())

    # A turn that ends normally leaves nothing behind.
    await third.say(ALICE, "@me hi", mention=True)
    await run_turn(third)
    assert not third.bridge.turn_file.exists()
    fourth = Harness(tmp_path)
    await fourth.bridge.start()
    assert not any(e.trigger for e in fourth.bridge.buffer)


async def test_a_deploy_restarts_the_bridge_between_turns(harness: Harness, tmp_path: Path) -> None:
    old, new, unit = tmp_path / "old.service", tmp_path / "new.service", tmp_path / "unit.service"
    old.write_text("old")
    new.write_text("new")
    unit.symlink_to(old)
    bridge = harness.bridge
    bridge.unit_file = unit
    bridge.unit_version = bridge.read_unit()
    assert not bridge.update_ready()

    unit.unlink()
    unit.symlink_to(new)
    assert bridge.update_ready()
    bridge.paused = True
    assert not bridge.update_ready()
    bridge.paused = False
    await harness.say(ALICE, "@me hi", mention=True)
    assert not bridge.update_ready()  # a trigger is queued: that turn runs first

    bridge.wake.set()
    await asyncio.wait_for(bridge.run(), 5)
    assert bridge.restart_requested
    assert len(harness.session.prompts) == 1


# --- two agents ---------------------------------------------------------------


class Relay:
    """A channel shared by two bridges: each post reaches both, from its agent."""

    def __init__(self) -> None:
        self.bridges: list[Bridge] = []
        self.posts = 0
        self.counter = 0

    def chat(self, sender_id: str) -> FakeChat:
        relay = self

        class RelayChat(FakeChat):
            async def send(self, message: Outgoing) -> str:
                message_id = await super().send(message)
                if "**" in message.content:  # a post, not a status message
                    relay.posts += 1
                    other = LAB if sender_id == ME else ME
                    for bridge in relay.bridges:
                        author = bridge_author(bridge, sender_id)
                        await bridge.on_message(Incoming(message_id + sender_id, CHANNEL, None, author,
                                                         message.content, mentions=frozenset({other})))
                return message_id

        return RelayChat()


def bridge_author(bridge: Bridge, discord_id: str) -> Any:
    return classify(bridge.config, discord_id, "x", is_bot=True, webhook_id=None, is_admin=False)


async def test_two_agents_are_stopped_by_the_streak_breaker(tmp_path: Path) -> None:
    relay = Relay()

    async def reply(session: FakeSession, prompt: str) -> TurnResult:
        await session.bridge.tool_post({"kind": "status", "headline": "your turn"})
        return TurnResult("s")

    for identity, discord_id in (("tsugumi-minecraft", ME), ("tsugumi-lab", LAB)):
        (tmp_path / identity / "work").mkdir(parents=True)
        (tmp_path / identity / "state").mkdir()
        data = config_data(id=identity, workdir=str(tmp_path / identity / "work"), limits={"bot_streak": 6})
        config = parse(data, tmp_path / identity / "state")
        bridge = Bridge(config, relay.chat(discord_id), FakeSession)
        assert isinstance(bridge.session, FakeSession)
        bridge.session.script = reply
        relay.bridges.append(bridge)
    runners = [asyncio.create_task(b.run()) for b in relay.bridges]
    alice = classify(relay.bridges[0].config, ALICE, "alice", is_bot=False, webhook_id=None, is_admin=True)
    human = Incoming("h1", CHANNEL, None, alice, "@me talk", mentions=frozenset({ME}))
    for bridge in relay.bridges:
        await bridge.on_message(human)
    for _ in range(50):
        await settle()
    for runner in runners:
        runner.cancel()
    # Each bridge counts only the other's requests: 6 each, plus one in flight.
    assert 12 <= relay.posts <= 14, relay.posts


# --- failures -------------------------------------------------------------------


async def test_startup_failure_is_not_swallowed(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    async def broken(resume: str | None) -> None:
        raise RuntimeError("claude not found")

    h.session.connect = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="claude not found"):
        await h.bridge.start()


async def test_a_crashed_cli_is_reconnected(harness: Harness) -> None:
    async def crash(session: FakeSession, prompt: str) -> TurnResult:
        raise ConnectionError("CLI exited")

    await harness.bridge.start()
    harness.session.script = crash
    await harness.say(ALICE, "@me go", mention=True)
    await run_turn(harness)
    assert harness.session.disconnects == 1
    assert harness.session.connects == [None, None]
    assert harness.chat.final(status_id(harness)).startswith("✗")


async def test_a_failed_status_post_does_not_kill_the_loop(harness: Harness) -> None:
    calls = 0
    send = harness.chat.send

    async def flaky(message: Outgoing) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("discord hiccup")
        return await send(message)

    harness.chat.send = flaky  # type: ignore[method-assign]
    runner = asyncio.create_task(harness.bridge.run())
    await harness.say(ALICE, "@me one", mention=True)
    await settle()
    await harness.say(ALICE, "@me two", mention=True)
    await settle()
    assert not runner.done()
    runner.cancel()
    # Nothing was lost: the retry carries both messages.
    assert len(harness.session.prompts) == 1
    assert "@me one" in harness.session.prompts[0] and "@me two" in harness.session.prompts[0]


# --- session rollover ------------------------------------------------------------

HOUR = 3600.0


async def handoff_turn(h: Harness) -> None:
    await h.say(ALICE, "@me hi", mention=True)
    await run_turn(h)


def write_handoff(h: Harness, text: str) -> None:
    (h.config.workdir / "notes").mkdir(parents=True, exist_ok=True)
    (h.config.workdir / "notes/handoff.md").write_text(text)


async def test_idle_session_writes_a_handoff_then_starts_afresh(harness: Harness) -> None:
    await handoff_turn(harness)
    harness.clock.now += 5 * HOUR
    await harness.bridge.maybe_rollover()
    assert len(harness.session.prompts) == 1

    async def handoff(session: FakeSession, prompt: str) -> TurnResult:
        assert "handoff.md" in prompt
        for call in (session.bridge.tool_post({"kind": "report", "headline": "bye"}),
                     session.bridge.tool_inbox({}),
                     session.bridge.tool_rcon({"world": "erisia", "command": "list"})):
            with pytest.raises(ToolError, match="handoff"):
                await call
        denied = await session.bridge.permission("Bash", {"command": "rm -rf /"}, None)
        assert not denied.allow
        write_handoff(harness, "check the 06:00 restart")
        return TurnResult("session-1")

    harness.session.script = handoff
    harness.clock.now += 1.01 * HOUR
    await harness.say(CAROL, "chatter meanwhile")
    await harness.bridge.maybe_rollover()
    assert len(harness.session.prompts) == 2
    assert harness.session.connects[-1] is None
    assert harness.bridge.session_id is None
    assert len(harness.chat.sent) == 1  # only the first turn's status message
    assert len(harness.bridge.buffer) == 1  # the chatter waits for the new session
    assert any("handoff" in path.read_text() for path in (harness.config.state / "turns").glob("*.log"))

    harness.session.script = silent_script
    await harness.say(ALICE, "@me again", mention=True)
    await run_turn(harness)
    first = harness.session.prompts[-1]
    assert "new session" in first and "check the 06:00 restart" in first and "chatter meanwhile" in first
    await harness.say(ALICE, "@me and again", mention=True)
    await run_turn(harness)
    assert "new session" not in harness.session.prompts[-1]


async def silent_script(session: FakeSession, prompt: str) -> TurnResult:
    return TurnResult("session-2")


async def test_no_rollover_without_a_turn_or_while_paused(harness: Harness) -> None:
    harness.clock.now += 10 * HOUR
    await harness.bridge.maybe_rollover()
    assert harness.session.prompts == []
    await handoff_turn(harness)
    harness.bridge.paused = True
    harness.clock.now += 10 * HOUR
    await harness.bridge.maybe_rollover()
    assert len(harness.session.prompts) == 1


async def test_no_rollover_when_disabled(tmp_path: Path) -> None:
    h = Harness(tmp_path, idle_reset=0)
    await handoff_turn(h)
    h.clock.now += 100 * HOUR
    await h.bridge.maybe_rollover()
    assert len(h.session.prompts) == 1


async def test_a_failed_handoff_keeps_the_session_and_retries_later(harness: Harness) -> None:
    await handoff_turn(harness)

    async def broken(session: FakeSession, prompt: str) -> TurnResult:
        return TurnResult("session-1", "API overloaded")

    harness.session.script = broken
    harness.clock.now += 7 * HOUR
    await harness.bridge.maybe_rollover()
    assert harness.bridge.session_id == "session-1" and None not in harness.session.connects
    await harness.bridge.maybe_rollover()
    assert len(harness.session.prompts) == 2
    harness.clock.now += 1.01 * HOUR
    await harness.bridge.maybe_rollover()
    assert len(harness.session.prompts) == 3


async def test_stop_interrupts_the_handoff(harness: Harness) -> None:
    await handoff_turn(harness)

    async def slow(session: FakeSession, prompt: str) -> TurnResult:
        await session.interrupted.wait()
        return TurnResult("session-1", interrupted=True)

    harness.session.script = slow
    harness.clock.now += 7 * HOUR
    task = asyncio.create_task(harness.bridge.maybe_rollover())
    await settle()
    await harness.say(OWNER, "!stop tsugumi-minecraft")
    await task
    assert harness.bridge.session_id == "session-1"


async def test_restart_counts_idle_time_from_the_saved_turn(tmp_path: Path) -> None:
    first = Harness(tmp_path)
    await handoff_turn(first)
    second = Harness(tmp_path)
    second.clock.now = first.clock.now + 7 * HOUR
    await second.bridge.start()
    assert second.bridge.rollover_due()
    # A state file from before last_turn existed: idle time counts from the restart.
    (tmp_path / "state/session.json").write_text(json.dumps({"session_id": "session-1"}))
    third = Harness(tmp_path)
    third.clock.now = first.clock.now + 7 * HOUR
    await third.bridge.start()
    assert not third.bridge.rollover_due()
    assert "new session" not in (await _one(third))


async def _one(h: Harness) -> str:
    await h.say(ALICE, "@me hi", mention=True)
    await run_turn(h)
    return h.session.prompts[-1]


async def test_a_fresh_start_includes_the_handoff(harness: Harness) -> None:
    write_handoff(harness, "x" * 10_000)
    prompt = await _one(harness)
    assert "truncated at 8192 bytes" in prompt


async def test_context_backlog_is_capped(harness: Harness) -> None:
    for i in range(60):
        await harness.say(CAROL, f"chatter {i}")
    await harness.say(ALICE, "@me catch up", mention=True)
    assert "61 unread" in (await _status(harness))
    await run_turn(harness)
    prompt = harness.session.prompts[-1]
    assert "(10 earlier context messages omitted" in prompt
    assert "chatter 9:" not in prompt and "chatter 10" in prompt and "catch up" in prompt


async def _status(h: Harness) -> str:
    await h.say(ALICE, "!status")
    return h.chat.texts()[-1]


async def test_a_waiting_trigger_is_served_before_a_rollover(harness: Harness) -> None:
    await handoff_turn(harness)
    harness.clock.now += 7 * HOUR
    await harness.say(ALICE, "@me back again", mention=True)
    assert not harness.bridge.rollover_due()
    await run_turn(harness)
    assert harness.bridge.session_id == "session-1"


async def test_a_session_lost_mid_turn_is_not_rolled_over_before_it_is_used(harness: Harness) -> None:
    await handoff_turn(harness)

    async def crash(session: FakeSession, prompt: str) -> TurnResult:
        session.fail_resume = True
        raise ConnectionError("CLI exited")

    harness.session.script = crash
    await harness.say(ALICE, "@me go", mention=True)
    await run_turn(harness)
    assert harness.bridge.session_id is None and harness.bridge.fresh
    harness.clock.now += 7 * HOUR
    assert not harness.bridge.rollover_due()


async def test_a_bare_at_name_mentions_any_other_agent(tmp_path: Path) -> None:
    # Baughn, msg 1566145707025629275: @Garibaldi should ping even though nobody may ask it.
    h = Harness(tmp_path)
    out = h.bridge.render({"kind": "status", "headline": "@tsugumi-lab, done; @tsugumi-minecraft is me"})
    assert out.content.startswith(f"💬 **<@{LAB}>, done; @tsugumi-minecraft is me**")
    assert out.mention_users == (LAB,)


async def test_a_bare_at_name_mentions_a_human(tmp_path: Path) -> None:
    # Baughn, msg 1573752156958367745: "@baughn" in a question should ping him.
    h = Harness(tmp_path)
    out = h.bridge.render({"kind": "question", "headline": "@Baughn: which one?"})
    assert f"<@{OWNER}>: which one?" in out.content
    assert out.mention_users == (OWNER,)


# --- ask_agent -------------------------------------------------------------------


def from_lab(h: Harness, content: str, reply_to: str | None, message_id: str = "r1") -> Incoming:
    return Incoming(message_id, CHANNEL, None, h.author(LAB), content, reply_to_id=reply_to)


async def test_ask_agent_waits_for_the_reply_to_its_question(tmp_path: Path) -> None:
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    task = asyncio.create_task(h.bridge.tool_ask_agent(
        {"agent": "tsugumi-lab", "headline": "Which view-distance?", "overview": "for erisia"}))
    await settle()
    question_id, question = list(h.chat.sent.items())[-1]
    assert question.content.startswith(f"<@{LAB}> ❓ **Which view-distance?**")
    assert question.mention_users == (LAB,)
    # Its status message, a human's reply, and a lab post elsewhere are not the answer.
    await h.bridge.on_message(from_lab(h, "⚙ tsugumi-lab · working for tsugumi-minecraft · 00:01", question_id, "s1"))
    await h.bridge.on_message(Incoming("x1", CHANNEL, None, h.author(ALICE), "10?", reply_to_id=question_id))
    await h.bridge.on_message(from_lab(h, "💬 **unrelated**", None, "x2"))
    await settle()
    assert not task.done()
    await h.bridge.on_message(from_lab(h, "📄 **12 chunks**", question_id))
    result = await task
    assert result.startswith("tsugumi-lab answered (message r1):\n📄 **12 chunks**")
    assert "unread: 2" in result  # the others arrive as context; the status message is dropped
    assert h.bridge.waiters == {}


async def test_ask_agent_times_out(tmp_path: Path) -> None:
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    result = await h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "hello?", "timeout_minutes": 0.0001})
    assert result.startswith("No answer from tsugumi-lab")
    question_id = list(h.chat.sent)[-1]
    await h.bridge.on_message(from_lab(h, "📄 **late**", question_id))
    assert "late" in h.bridge.buffer[-1].line


async def test_ask_agent_is_stopped_and_limited(tmp_path: Path) -> None:
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    with pytest.raises(ToolError, match="you can ask: tsugumi-lab"):
        await h.bridge.tool_ask_agent({"agent": "saya", "headline": "hi"})
    task = asyncio.create_task(h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "hi"}))
    await settle()
    await h.bridge.stop("stopped by baughn")
    with pytest.raises(ToolError, match="stopped by baughn"):
        await task


async def test_ask_agent_gives_up_when_the_other_bridge_does_not_acknowledge(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "ACK_TIMEOUT", 0.01)
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    result = await h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "anyone there?"})
    assert result.startswith("tsugumi-lab didn't acknowledge your question")
    assert h.bridge.waiters == {}


async def test_ask_agent_waits_once_acknowledged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "ACK_TIMEOUT", 0.05)
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    task = asyncio.create_task(h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "slow one"}))
    await settle()
    question_id = list(h.chat.sent)[-1]
    # Someone else's reaction, or another emoji, is no acknowledgement; the lab's is.
    await h.bridge.on_reaction(question_id, True, h.author(ALICE), bridge_module.RECEIVED)
    await h.bridge.on_reaction(question_id, True, h.author(LAB), "👍")
    await h.bridge.on_reaction(question_id, True, h.author(LAB), bridge_module.RECEIVED)
    await asyncio.sleep(0.1)
    assert not task.done()
    await h.bridge.on_message(from_lab(h, "📄 **done**", question_id))
    assert "done" in await task


async def test_other_agents_chatter_does_not_hold_requests(tmp_path: Path) -> None:
    h = Harness(tmp_path, triggers=["owner", "agent"], approvers=["owner"], limits={"bot_streak": 3})
    for _ in range(10):
        await h.say(LAB, "busy elsewhere")
    asked = await h.say(LAB, "a question for you", mention=True)
    assert h.chat.reactions == [(asked.id, bridge_module.RECEIVED)]
    assert h.bridge.buffer[-1].trigger


async def test_requests_past_the_streak_limit_are_held_visibly(tmp_path: Path) -> None:
    h = Harness(tmp_path, triggers=["owner", "agent"], approvers=["owner"], limits={"bot_streak": 2})
    for _ in range(2):
        await h.say(LAB, "again", mention=True)
    held = await h.say(LAB, "and again", mention=True)
    assert h.chat.reactions[-1] == (held.id, bridge_module.HELD)
    assert not h.bridge.buffer[-1].trigger
    await h.say(ALICE, "carry on")  # a human resets it
    asked = await h.say(LAB, "now?", mention=True)
    assert h.chat.reactions[-1] == (asked.id, bridge_module.RECEIVED)


async def test_ask_agent_reports_a_held_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "ACK_TIMEOUT", 5)
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    task = asyncio.create_task(h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "test this"}))
    await settle()
    question_id = list(h.chat.sent)[-1]
    await h.bridge.on_reaction(question_id, True, h.author(LAB), bridge_module.HELD)
    result = await asyncio.wait_for(task, 1)
    assert result.startswith("tsugumi-lab got your question") and "human message resets" in result
    assert h.bridge.waiters == {}


async def test_agent_triggers_are_acknowledged(tmp_path: Path) -> None:
    h = Harness(tmp_path, triggers=["owner", "agent"], approvers=["owner"])
    asked = await h.say(LAB, "a question for you", mention=True)
    await h.say(LAB, "just chatting")
    await h.say(OWNER, "you too", mention=True)
    assert h.chat.reactions == [(asked.id, bridge_module.RECEIVED)]


@pytest.mark.parametrize("names", [["nobody"], ["tsugumi-minecraft"]])
def test_ask_agents_must_be_other_roster_agents(tmp_path: Path, names: list[str]) -> None:
    with pytest.raises(ConfigError):
        parse(config_data(ask_agents=names), tmp_path)


class Channel:
    """One channel for several bridges, keeping mentions and replies."""

    def __init__(self) -> None:
        self.bridges: dict[str, Bridge] = {}
        self.authors: dict[str, str] = {}
        self.counter = itertools.count(1)

    def chat(self, sender_id: str) -> FakeChat:
        channel = self

        class ChannelChat(FakeChat):
            async def send(self, message: Outgoing) -> str:
                message_id = f"c{next(channel.counter)}"
                self.sent[message_id] = message
                channel.authors[message_id] = sender_id
                for bridge in channel.bridges.values():
                    author = classify(bridge.config, sender_id, "x", is_bot=True, webhook_id=None, is_admin=False)
                    await bridge.on_message(Incoming(
                        message_id, CHANNEL, None, author, message.content,
                        mentions=frozenset(message.mention_users), reply_to_id=message.reply_to,
                        reply_to_author=channel.authors.get(message.reply_to or "")))
                return message_id

            async def react(self, message_id: str, emoji: str) -> None:
                for bridge in channel.bridges.values():
                    author = classify(bridge.config, sender_id, "x", is_bot=True, webhook_id=None, is_admin=False)
                    ours = channel.authors.get(message_id) == bridge.config.me.discord_id
                    await bridge.on_reaction(message_id, ours, author, emoji)

        return ChannelChat()


async def test_an_owner_only_agent_asks_another_and_gets_the_answer(tmp_path: Path) -> None:
    channel = Channel()
    answers: list[str] = []

    async def asker(session: FakeSession, prompt: str) -> TurnResult:
        answers.append(await session.bridge.tool_ask_agent(
            {"agent": "tsugumi-minecraft", "headline": "What view-distance does erisia run?"}))
        return TurnResult("s-asker")

    async def answerer(session: FakeSession, prompt: str) -> TurnResult:
        question = re.search(r"\[(c\d+)\] tsugumi-lab \(agent, agent\), may ask you to act", prompt)
        assert question is not None, prompt
        await session.bridge.tool_post({"kind": "report", "headline": "12 chunks", "reply_to": question[1]})
        return TurnResult("s-answerer")

    # saya's production shape: agents may trigger it, so the answerer's status
    # message (a reply to the question) must not start a turn.
    identities = (("tsugumi-lab", LAB, asker, dict(triggers=["owner", "agent"], approvers=["owner"],
                                                   ask_agents=["tsugumi-minecraft"])),
                  ("tsugumi-minecraft", ME, answerer, {}))
    for identity, discord_id, script, extra in identities:
        (tmp_path / identity / "work").mkdir(parents=True)
        (tmp_path / identity / "state").mkdir()
        config = parse(config_data(id=identity, workdir=str(tmp_path / identity / "work"), **extra),
                       tmp_path / identity / "state")
        bridge = Bridge(config, channel.chat(discord_id), FakeSession)
        assert isinstance(bridge.session, FakeSession)
        bridge.session.script = script
        channel.bridges[identity] = bridge
    runners = [asyncio.create_task(b.run()) for b in channel.bridges.values()]
    lab = channel.bridges["tsugumi-lab"]
    owner = classify(lab.config, OWNER, "baughn", is_bot=False, webhook_id=None, is_admin=True)
    await lab.on_message(Incoming("h1", CHANNEL, None, owner, "ask it", mentions=frozenset({LAB})))
    for _ in range(50):
        await settle()
    for runner in runners:
        runner.cancel()
    assert len(answers) == 1 and "tsugumi-minecraft answered" in answers[0] and "12 chunks" in answers[0]
    assert isinstance(lab.session, FakeSession) and len(lab.session.prompts) == 1
    assert not any(e.trigger for e in lab.buffer)


async def test_an_agent_may_ask_back_the_agent_that_asked_it(tmp_path: Path) -> None:
    # Baughn, msg 1561181515147382795: clarifying questions are fine; the asker's wait
    # ends when our question arrives (test_an_agent_request_ends_the_wait).
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    results: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        results.append(await session.bridge.tool_ask_agent(
            {"agent": "tsugumi-lab", "headline": "which world?", "timeout_minutes": 0.0001}))
        return TurnResult("s")

    h.session.script = script
    await h.say(LAB, "a question for you", mention=True)
    await run_turn(h)
    assert results[0].startswith("No answer from tsugumi-lab")


async def test_ask_agent_returns_when_the_turn_ends_unanswered(tmp_path: Path) -> None:
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    task = asyncio.create_task(h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "well?"}))
    await settle()
    question_id = list(h.chat.sent)[-1]
    await h.bridge.on_reaction(question_id, True, h.author(ALICE), bridge_module.ENDED)
    await settle()
    assert not task.done()
    await h.bridge.on_reaction(question_id, True, h.author(LAB), bridge_module.ENDED)
    result = await asyncio.wait_for(task, 1)
    assert result.startswith("tsugumi-lab ended its turn without replying")
    assert h.bridge.waiters == {}


async def test_a_turn_marks_the_agent_requests_it_did_not_answer(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    answered = await h.say(LAB, "first", mention=True)
    ignored = await h.say(LAB, "second", mention=True)
    later: list[Incoming] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await session.bridge.tool_post({"kind": "report", "headline": "done", "reply_to": answered.id})
        later.append(await h.say(LAB, "third, from the inbox", mention=True))
        await session.bridge.tool_inbox({})
        await h.say(LAB, "fourth, never read", mention=True)
        return TurnResult("s")

    h.session.script = script
    await h.say(OWNER, "and me", mention=True)
    await run_turn(h)
    ended = [m for m, emoji in h.chat.reactions if emoji == bridge_module.ENDED]
    assert sorted(ended) == sorted([ignored.id, later[0].id])
    assert h.bridge.agent_requests == set()


async def test_an_agent_request_ends_the_wait(tmp_path: Path) -> None:
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    task = asyncio.create_task(h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "well?"}))
    await settle()
    await h.say(OWNER, "not a request from an agent")
    await h.say(LAB, "chatter, no mention")
    await settle()
    assert not task.done()
    asked = await h.say(LAB, "but first, tell me this", mention=True)
    result = await asyncio.wait_for(task, 1)
    assert result.startswith("Stopped waiting for tsugumi-lab") and asked.id in result
    assert h.bridge.buffer[-1].message is asked and h.bridge.buffer[-1].trigger
    assert h.bridge.waiters == {}


@pytest.mark.parametrize("both_busy", [True, False])
async def test_two_agents_asking_each_other_do_not_deadlock(tmp_path: Path, both_busy: bool) -> None:
    channel = Channel()
    results: dict[str, list[str]] = {"tsugumi-lab": [], "tsugumi-minecraft": []}
    busy: list[str] = []

    def script(me: str, other: str) -> Any:
        async def run(session: FakeSession, prompt: str) -> TurnResult:
            if "baughn" in prompt:
                busy.append(me)
                while both_busy and len(busy) < 2:  # both mid-turn before either asks
                    await asyncio.sleep(0)
                results[me].append(await session.bridge.tool_ask_agent({"agent": other, "headline": f"{me} asks"}))
            if question := re.search(r"\[(c\d+)\][^\n]*may ask you to act[^\n]*{other} asks".format(other=other),
                                     prompt):
                await session.bridge.tool_post({"kind": "report", "headline": f"{me} answers",
                                                "reply_to": question[1]})
            return TurnResult("s")
        return run

    identities = (("tsugumi-lab", LAB), ("tsugumi-minecraft", ME))
    for identity, discord_id in identities:
        (tmp_path / identity / "work").mkdir(parents=True)
        (tmp_path / identity / "state").mkdir()
        other = "tsugumi-minecraft" if identity == "tsugumi-lab" else "tsugumi-lab"
        config = parse(config_data(id=identity, workdir=str(tmp_path / identity / "work"), triggers=["owner", "agent"],
                                   approvers=["owner"], ask_agents=[other]), tmp_path / identity / "state")
        bridge = Bridge(config, channel.chat(discord_id), FakeSession)
        assert isinstance(bridge.session, FakeSession)
        bridge.session.script = script(identity, other)
        channel.bridges[identity] = bridge
    runners = [asyncio.create_task(b.run()) for b in channel.bridges.values()]
    for bridge in channel.bridges.values():
        owner = classify(bridge.config, OWNER, "baughn", is_bot=False, webhook_id=None, is_admin=True)
        await bridge.on_message(Incoming(f"h-{bridge.config.id}", CHANNEL, None, owner, "ask the other",
                                         mentions=frozenset({bridge.config.me.discord_id})))
    for _ in range(100):
        await settle()
    for runner in runners:
        runner.cancel()
    # Whoever was waiting when the other's question arrived stopped waiting; the other
    # then got its answer from the first one's next turn. Nobody waited out the timeout.
    assert [len(r) for r in results.values()] == [1, 1]
    assert any(r[0].startswith("Stopped waiting for") for r in results.values()), results
    for identity, bridge in channel.bridges.items():
        assert isinstance(bridge.session, FakeSession) and bridge.waiters == {}
        other = "tsugumi-minecraft" if identity == "tsugumi-lab" else "tsugumi-lab"
        assert (f"{other} answers" in results[identity][0]
                or any(f"{other} answers" in p for p in bridge.session.prompts)), (results, bridge.session.prompts)


def test_agents_but_not_admins_trigger_a_saya_like_identity(tmp_path: Path) -> None:
    config = parse(config_data(triggers=["owner", "agent"], approvers=["owner"]), tmp_path)
    admin = message(config, ALICE, "@me fix it", mention=True)
    agent = message(config, LAB, "@me fix it", mention=True)
    assert route(config, admin, bot_streak=0, paused=False).route is Route.CONTEXT
    assert route(config, agent, bot_streak=0, paused=False).route is Route.TRIGGER
    assert not may_approve(config, admin.author)


class Commands:
    def __init__(self, states: list[str], commit: str = "a" * 40) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.states = states
        self.commit = commit

    async def __call__(self, *argv: str) -> tuple[int, str]:
        self.calls.append(argv)
        if argv[:1] == ("git",):
            return 0, self.commit + "\n"
        if argv[:3] == ("systemctl", "show", "-P") and argv[3] == "ActiveState":
            return 0, (self.states.pop(0) if self.states else "inactive") + "\n"
        if argv[:3] == ("systemctl", "show", "-P"):
            return 0, "success\n"
        return 0, ""


def ship_harness(tmp_path: Path) -> Harness:
    logs = tmp_path / "logs"
    logs.mkdir()
    return Harness(tmp_path, ship={"unit": "agent-ship", "repo": str(tmp_path / "repo"), "logs": str(logs)})


async def test_ship_starts_the_unit_and_reports_its_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.bridge.SHIP_POLL", 0)
    h = ship_harness(tmp_path)
    commands = Commands(["activating", "active", "active"])
    h.bridge.run_command = commands
    (tmp_path / "logs" / f"{'a' * 40}.log").write_text("pushed; deployed saya")
    result = await h.bridge.tool_ship({"bookmark": "tsugumi-minecraft/fix-it"})
    unit = f"agent-ship@{'a' * 40}.service"
    assert ("agent-publish",) in commands.calls
    assert ("systemctl", "start", "--no-block", unit) in commands.calls
    assert result.startswith(f"{unit}: success\npushed; deployed saya")


async def test_a_ship_cut_off_by_a_restart_reports_on_the_next_start(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.bridge.SHIP_POLL", 0)
    h = ship_harness(tmp_path)
    commands = Commands(["activating"] * 1000)
    h.bridge.run_command = commands
    call = asyncio.create_task(h.bridge.tool_ship({"bookmark": "tsugumi-minecraft/fix-it"}))
    while not h.bridge.ship_file.exists():
        await asyncio.sleep(0)
    call.cancel()  # the deploy restarts the bridge mid-call
    with pytest.raises(asyncio.CancelledError):
        await call
    assert h.bridge.ship_file.exists()
    (tmp_path / "logs" / f"{'a' * 40}.log").write_text("all machines deployed")
    again = Harness(tmp_path, ship=h.config.ship.__dict__ | {"repo": str(h.config.ship.repo),
                                                             "logs": str(h.config.ship.logs)})
    again.bridge.run_command = Commands(["active"])
    await again.bridge.start()
    assert again.bridge.ship_task is not None
    await again.bridge.ship_task
    [entry] = again.bridge.buffer
    assert entry.trigger and entry.scheduled and "all machines deployed" in entry.line
    assert "fix-it" in entry.line and not again.bridge.ship_file.exists()


async def test_a_pause_leaves_a_waiting_ship_to_the_bridge(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.bridge.SHIP_POLL", 0)
    h = ship_harness(tmp_path)
    h.bridge.config = dataclasses.replace(h.config, trigger_sources={"chat": "x"}, prompt_sources={"chat": 5})
    h.bridge.run_command = Commands(["activating"] * 20 + ["active"])
    (tmp_path / "logs" / f"{'a' * 40}.log").write_text("all machines deployed")
    call = asyncio.create_task(h.bridge.tool_ship({"bookmark": "tsugumi-minecraft/fix-it"}))
    while not h.bridge.ship_file.exists():
        await asyncio.sleep(0)
    h.bridge.running = True
    h.bridge.buffer.append(Entry(h.msg(OWNER), True, "chat", scheduled=True, source="chat"))
    await h.bridge.make_way()
    assert "carries on" in await call
    assert h.bridge.ship_task is not None
    await h.bridge.ship_task
    assert "all machines deployed" in h.bridge.buffer[-1].line and not h.bridge.ship_file.exists()


async def test_ship_refuses_other_bookmarks_and_bad_hashes(tmp_path: Path) -> None:
    h = ship_harness(tmp_path)
    h.bridge.run_command = Commands([], commit="not-a-hash")
    for bookmark in ("master", "tsugumi-lab/x", "tsugumi-minecraft/../x"):
        with pytest.raises(ToolError, match="bookmark must be"):
            await h.bridge.tool_ship({"bookmark": bookmark})
    with pytest.raises(ToolError, match="no bookmark"):
        await h.bridge.tool_ship({"bookmark": "tsugumi-minecraft/x"})


# --- effort, advisor, subagents ------------------------------------------------


async def test_effort_is_shown_and_reset_next_turn(tmp_path: Path) -> None:
    h = Harness(tmp_path, max_effort="high")
    seen: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        with pytest.raises(ToolError, match="level"):
            await h.bridge.tool_effort({"level": "max", "reason": "x"})
        with pytest.raises(ToolError, match="why"):
            await h.bridge.tool_effort({"level": "high", "reason": " "})
        await h.bridge.tool_effort({"level": "high", "reason": "planning the migration"})
        assert h.bridge.status is not None
        seen.append(h.bridge.status.render(h.clock()))
        seen.append(h.bridge.describe())
        return TurnResult("session-1")

    h.session.script = script
    await h.say(ALICE, "@me plan it", mention=True)
    await run_turn(h)
    assert "effort: high (planning the migration)" in seen[0]
    assert "at high effort" in seen[1]
    assert h.session.efforts == ["high"]
    h.session.script = silent
    await h.say(ALICE, "@me thanks", mention=True)
    await run_turn(h)
    assert h.session.efforts == ["high", "medium"]
    await h.say(ALICE, "@me again", mention=True)
    await run_turn(h)
    assert h.session.efforts == ["high", "medium"]  # already at medium: no request


ALT = "claude-fable-5-2"


async def test_model_switch_needs_the_owner_and_reverts_after_idle(tmp_path: Path) -> None:
    h = Harness(tmp_path, alt_model=ALT)
    seen: list[str] = []

    async def refused(session: FakeSession, prompt: str) -> TurnResult:
        with pytest.raises(ToolError, match="only Baughn"):
            await h.bridge.tool_model({"model": ALT, "reason": "asked"})
        with pytest.raises(ToolError, match="model must be"):
            await h.bridge.tool_model({"model": "claude-other", "reason": "x"})
        return TurnResult("session-1")

    h.session.script = refused
    await h.say(ALICE, "@me switch to fable", mention=True)
    await run_turn(h)
    assert h.session.models == []

    async def switch(session: FakeSession, prompt: str) -> TurnResult:
        with pytest.raises(ToolError, match="why"):
            await h.bridge.tool_model({"model": ALT, "reason": " "})
        await h.bridge.tool_model({"model": ALT, "reason": "Baughn asked"})
        assert h.bridge.status is not None
        seen.append(h.bridge.status.render(h.clock()))
        return TurnResult("session-1")

    h.session.script = switch
    await h.say(OWNER, "@me use fable for this", mention=True)
    await run_turn(h)
    assert h.session.models == [ALT]
    assert f"model: {ALT} (Baughn asked)" in seen[0]
    assert f"on {ALT}" in h.bridge.describe()

    # Another agent's turn neither refuses switching back nor resets the model.
    h.session.script = silent
    await h.say(LAB, "@me a question", mention=True)
    await run_turn(h)
    assert h.session.models == [ALT]

    # A restarted bridge puts its new CLI back on the alternative model.
    second = Harness(tmp_path, alt_model=ALT)
    second.clock.now = h.clock.now
    await second.bridge.start()
    assert second.session.models == [ALT]

    h.clock.now += 4.9 * HOUR
    await h.bridge.maybe_revert_model()
    assert h.session.models == [ALT]
    h.clock.now += 0.2 * HOUR
    await h.bridge.maybe_revert_model()
    assert h.session.models == [ALT, None]
    assert h.bridge.alt_since is None
    assert not (h.config.state / "model.json").exists()
    assert any("back on the default model" in m.content for m in h.chat.sent.values())


async def test_no_advisor_on_the_alternative_model(tmp_path: Path) -> None:
    h = Harness(tmp_path, alt_model=ALT, advisor="claude-opus-5-5", ask_agents=["neon"])
    replies: list[str] = []

    async def switch(session: FakeSession, prompt: str) -> TurnResult:
        replies.append(await h.bridge.tool_model({"model": ALT, "reason": "Baughn asked"}))
        return TurnResult("session-1")

    h.session.script = switch
    await h.say(OWNER, "@me use fable", mention=True)
    await run_turn(h)
    assert h.session.advisors == [None]
    assert "ask Neon" in replies[0]

    # A restarted bridge turns it off in its new CLI too.
    second = Harness(tmp_path, alt_model=ALT, advisor="claude-opus-5-5")
    second.clock.now = h.clock.now
    await second.bridge.start()
    assert second.session.models == [ALT] and second.session.advisors == [None]

    async def back(session: FakeSession, prompt: str) -> TurnResult:
        await h.bridge.tool_model({"model": DEFAULT_MODEL, "reason": "done"})
        return TurnResult("session-1")

    h.session.script = back
    await h.say(OWNER, "@me back", mention=True)
    await run_turn(h)
    assert h.session.advisors == [None, "claude-opus-5-5"]

    # The idle revert puts it back as well.
    h.session.script = switch
    await h.say(OWNER, "@me fable again", mention=True)
    await run_turn(h)
    h.clock.now += 6 * HOUR
    await h.bridge.maybe_revert_model()
    assert h.session.advisors == [None, "claude-opus-5-5", None, "claude-opus-5-5"]


async def test_switching_back_needs_no_owner_and_new_session_resets(tmp_path: Path) -> None:
    h = Harness(tmp_path, alt_model=ALT, model="claude-opus-5-5")

    async def switch(session: FakeSession, prompt: str) -> TurnResult:
        await h.bridge.tool_model({"model": ALT, "reason": "Baughn asked"})
        return TurnResult("session-1")

    h.session.script = switch
    await h.say(OWNER, "@me use fable", mention=True)
    await run_turn(h)

    async def back(session: FakeSession, prompt: str) -> TurnResult:
        await h.bridge.tool_model({"model": "default", "reason": "done"})
        await h.bridge.tool_model({"model": "default", "reason": "done"})  # already there: no request
        return TurnResult("session-1")

    h.session.script = back
    await h.say(LAB, "@me finished?", mention=True)
    await run_turn(h)
    assert h.session.models == [ALT, "claude-opus-5-5"]
    assert h.bridge.alt_since is None

    h.session.script = switch
    await h.say(OWNER, "@me fable again", mention=True)
    await run_turn(h)
    await h.bridge.new_session()
    assert h.bridge.alt_since is None
    assert not (h.config.state / "model.json").exists()


async def test_a_refused_switch_after_restart_falls_back(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state/model.json").write_text(json.dumps({"model": ALT, "since": 1.0}))
    h = Harness(tmp_path, alt_model=ALT)
    h.session.fail_model = True
    await h.bridge.start()
    assert h.bridge.alt_since is None
    # A saved switch to a model the config no longer names is ignored.
    (tmp_path / "state/model.json").write_text(json.dumps({"model": "claude-old", "since": 1.0}))
    assert Harness(tmp_path, alt_model=ALT).bridge.alt_since is None


async def test_advisor_and_subagent_calls_show_in_status(harness: Harness) -> None:
    seen: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await harness.bridge.advisor_called()
        seen.append(harness.bridge.status.render(harness.clock()) if harness.bridge.status else "")
        await harness.bridge.tool_started("Grep", {"pattern": "foo"}, subagent=True)
        seen.append(harness.bridge.status.render(harness.clock()) if harness.bridge.status else "")
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me look", mention=True)
    await run_turn(harness)
    assert "consulting the advisor" in seen[0] and "advisor ×1" in seen[0]
    assert "last: subagent: Grep `foo`" in seen[1]



async def test_a_long_turn_gets_a_fresh_status_message(harness: Harness,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    # Discord stops accepting edits to an hour-old message; the status would freeze.
    monkeypatch.setattr(bridge_module, "STATUS_INTERVAL", 0.001)

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await asyncio.sleep(0.02)
        harness.clock.now += 46 * 60
        await asyncio.sleep(0.02)
        return TurnResult("session-1")

    harness.session.script = script
    trigger = await harness.say(ALICE, "@me port it", mention=True)
    await run_turn(harness)
    first, second = [i for i, m in harness.chat.sent.items() if "working for" in m.content]
    assert harness.chat.deleted == [first]
    assert harness.chat.sent[second].reply_to == trigger.id
    assert harness.chat.final(second).startswith("💤")


async def test_a_failed_status_edit_renews_an_old_message(harness: Harness,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "STATUS_INTERVAL", 0.001)
    failing: set[str] = set()
    edit = harness.chat.edit

    async def rate_limited(message_id: str, content: str) -> None:
        if message_id in failing:
            raise ChatError("429")
        await edit(message_id, content)

    harness.chat.edit = rate_limited  # type: ignore[method-assign]

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await asyncio.sleep(0.02)
        failing.add(status_id(harness))
        await harness.bridge.tool_started("Grep", {"pattern": "a"}, subagent=False)
        await asyncio.sleep(0.02)
        assert len(harness.chat.deleted) == 0  # young: only logged
        harness.clock.now += 11 * 60
        await harness.bridge.tool_started("Grep", {"pattern": "b"}, subagent=False)
        await asyncio.sleep(0.02)
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me look", mention=True)
    await run_turn(harness)
    first, second = [i for i, m in harness.chat.sent.items() if "working for" in m.content]
    assert harness.chat.deleted == [first]
    assert "Grep `b`" in harness.chat.sent[second].content


# --- Discord threads ---------------------------------------------------------

THREAD = "155559000000000001"


async def test_a_turn_in_a_thread_answers_there(harness: Harness) -> None:
    results: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        results.append(await session.bridge.tool_post({"kind": "report", "headline": "In the thread"}))
        results.append(await session.bridge.tool_post({"kind": "status", "headline": "Main",
                                                       "thread": "main"}))
        results.append(await session.bridge.tool_post({"kind": "plan", "headline": "New stream",
                                                       "thread": "new: Autosave spike",
                                                       "attachments": [{"name": "p.md", "content": "x"}]}))
        return TurnResult("session-1")

    harness.session.script = script
    trigger = await harness.say(ALICE, "@me look", mention=True, thread=THREAD, thread_name="Dupers")
    await run_turn(harness)
    prompt = harness.session.prompts[0]
    assert f'[{trigger.id} in thread "Dupers" {THREAD}] alice' in prompt
    assert f'This turn started in thread "Dupers" ({THREAD})' in prompt
    sid = status_id(harness)
    assert harness.chat.sent[sid].thread == THREAD and harness.chat.sent[sid].reply_to == trigger.id
    posts = [m for i, m in harness.chat.sent.items() if i != sid]
    assert [(m.thread, m.new_thread) for m in posts] == [(THREAD, None), ("main", None),
                                                         (None, "Autosave spike")]
    assert results[0].startswith(f"posted as message m2 in thread {THREAD}")
    assert results[1].startswith("posted as message m3\n") or results[1].startswith("posted as message m3")
    assert 'starts thread m4 "Autosave spike"' in results[2]
    assert harness.bridge.turn_thread is None


async def test_a_reply_follows_its_message_not_the_turn_thread(harness: Harness) -> None:
    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await session.bridge.tool_post({"kind": "report", "headline": "x", "reply_to": "777"})
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me look", mention=True, thread=THREAD)
    await run_turn(harness)
    reply = [m for m in harness.chat.sent.values() if m.reply_to == "777"][0]
    assert reply.thread is None  # the chat routes it by the message replied to


async def test_ask_agent_defaults_to_the_turn_thread(tmp_path: Path) -> None:
    h = Harness(tmp_path, ask_agents=["tsugumi-lab"])
    h.bridge.turn_thread = THREAD
    result = await h.bridge.tool_ask_agent({"agent": "tsugumi-lab", "headline": "Which clone?",
                                            "timeout_minutes": 0.0001})
    assert "No answer" in result
    asked = [m for m in h.chat.sent.values() if "Which clone?" in m.content]
    assert asked[0].thread == THREAD and asked[0].mention_users == (LAB,)
    assert asked[0].content.startswith(f"<@{LAB}> ")


async def test_discord_refusals_reach_the_agent(harness: Harness) -> None:
    errors: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        harness.chat.refuse = "the bot may lack Create Public Threads. Ask Baughn to grant it."
        with pytest.raises(ToolError) as error:
            await session.bridge.tool_post({"kind": "status", "headline": "x", "thread": "new: T"})
        errors.append(str(error.value))
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me look", mention=True)
    await run_turn(harness)
    assert "Create Public Threads" in errors[0]


async def test_history_reads_a_thread(harness: Harness) -> None:
    await harness.bridge.tool_history({"thread": THREAD})
    await harness.bridge.tool_history({})
    assert harness.chat.histories == [THREAD, None]
    with pytest.raises(ToolError):
        await harness.bridge.tool_history({"thread": "new: x"})


def test_a_thread_alone_does_not_address_me(harness: Harness) -> None:
    config = harness.config
    plain = harness.msg(ALICE, "what about steel?", thread=THREAD)
    assert route(config, plain, bot_streak=0, paused=False).route is Route.CONTEXT
    named = harness.msg(ALICE, "what about steel?", thread=THREAD, mention=True)
    assert route(config, named, bot_streak=0, paused=False).route is Route.TRIGGER


async def test_a_gone_thread_moves_the_turn_to_the_main_channel(harness: Harness) -> None:
    sends = 0
    original = harness.chat.send

    async def send(message: Outgoing) -> str:
        nonlocal sends
        sends += 1
        if message.thread == THREAD:
            raise ChatError("there is no thread")
        return await original(message)

    harness.chat.send = send  # type: ignore[method-assign]
    await harness.say(ALICE, "@me look", mention=True, thread=THREAD)
    await run_turn(harness)
    assert sends == 2 and harness.chat.sent[status_id(harness)].thread == "main"
    assert "This turn started in thread" not in harness.session.prompts[0]


async def test_messages_addressed_to_the_agent_are_announced_mid_turn(harness: Harness) -> None:
    news: list[str | None] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        bridge = session.bridge
        news.append(await bridge.tool_finished("Bash", False))
        await harness.say(CAROL, "just chatting")  # context only: not announced
        await harness.say(ALICE, "@me also: the pack syncs to clients\nmore detail", mention=True,
                          thread=THREAD, thread_name="E36")
        news.append(await bridge.tool_finished("Bash", False, subagent=True))
        news.append(await bridge.tool_finished("Bash", False))
        news.append(await bridge.tool_finished("Read", False))  # told once
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me start", mention=True)
    await run_turn(harness)
    assert news[0] is None and news[1] is None and news[3] is None
    assert news[2] is not None
    assert 'in thread "E36"] alice (human, admin): @me also: the pack syncs to clients' in news[2]
    assert "more detail" not in news[2] and "chatting" not in news[2] and "`inbox`" in news[2]
    assert not harness.bridge.announced


async def test_the_status_card_shows_turns_and_waiting_approvals(harness: Harness) -> None:
    bridge = harness.bridge
    card = bridge.card(harness.clock.now)
    assert card["state"] == "idle" and card["level"] == "ok" and card["title"]
    cards: list[dict[str, Any]] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        cards.append(bridge.card(harness.clock.now))
        task = asyncio.create_task(bridge.permission("Bash", {"command": "systemctl start x"}, None))
        await settle()
        harness.clock.now += 180
        cards.append(bridge.card(harness.clock.now))
        assert bridge.card_changed.is_set()
        await bridge.on_decide(harness.chat.approvals[0], harness.author(OWNER), Verdict.ALLOW)
        await task
        cards.append(bridge.card(harness.clock.now))
        return TurnResult("session-1")

    harness.session.script = script
    trigger = await harness.say(ALICE, "@me go", mention=True)
    await run_turn(harness)
    assert cards[0]["state"].startswith("working for alice") and cards[0]["level"] == "info"
    assert cards[0]["lines"][0]["link"] == f"https://discord/{trigger.id}"
    waiting = cards[1]["lines"][0]
    assert cards[1]["level"] == "alert" and waiting["level"] == "alert"
    assert waiting["text"].startswith("approval waiting 3 min: Bash `systemctl start x`")
    assert waiting["link"] == f"https://discord/{harness.chat.approvals[0]}"
    assert not any("approval" in line["text"] for line in cards[2]["lines"])
    after = bridge.card(harness.clock.now)
    assert after["state"] == "idle" and after["ttl"] > 300
    assert bridge.turn_trigger is None


async def test_the_presence_shows_idle_schedules_and_a_topic(harness: Harness) -> None:
    bridge = harness.bridge
    assert bridge.presence(harness.clock.now) == "Idle"
    await bridge.tool_schedule({"in_minutes": 90, "note": "check the deploy"})
    assert bridge.presence_changed.is_set()
    due = bridge.schedules.next_due()
    assert due is not None
    assert bridge.presence(harness.clock.now) == "Idle; next turn " + bridge_module.time.strftime(
        "%H:%M UTC", bridge_module.time.gmtime(due))
    seen: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        seen.append(bridge.presence(harness.clock.now))
        await settle()
        seen.append(bridge.presence(harness.clock.now))
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(ALICE, "@me put something useful in your Discord status", mention=True)
    await run_turn(harness)
    assert seen == ["Busy: working for alice", "Busy: Discord presence for the bots"]
    assert harness.session.topics == ["@me put something useful in your Discord status"]
    assert bridge.topic is None and bridge.presence(harness.clock.now).startswith("Idle; next turn")


async def test_an_agents_request_gets_no_model_topic(harness: Harness) -> None:
    seen: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await settle()
        seen.append(harness.bridge.presence(harness.clock.now))
        return TurnResult("session-1")

    harness.session.script = script
    await harness.say(LAB, "@me a question", mention=True)
    await run_turn(harness)
    assert harness.session.topics == [] and seen[0].startswith("Busy: working for")


async def test_the_presence_loop_sends_only_changes(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "PRESENCE_DEBOUNCE", 0.0)
    task = asyncio.create_task(harness.bridge.presence_loop())
    await settle()
    harness.bridge.changed()
    await settle()
    harness.bridge.paused = True
    harness.bridge.changed()
    await settle()
    task.cancel()
    assert harness.chat.presences == ["Idle", "Paused"]


def test_unknown_tool_arguments_are_refused() -> None:
    """A guessed argument name (content for overview) must fail loudly, not post a bodiless message."""
    from agent_bridge.session import POST_SCHEMA, check_arguments
    known = set(POST_SCHEMA["properties"])
    check_arguments({"kind": "report", "headline": "h", "overview": "body"}, known)
    with pytest.raises(ToolError, match="unknown argument content; this tool takes .*overview"):
        check_arguments({"kind": "report", "headline": "h", "content": "body"}, known)
    with pytest.raises(ToolError, match="unknown arguments question, text"):
        check_arguments({"headline": "h", "text": "x", "question": "y"}, known)


# --- another server --------------------------------------------------------------

@pytest.fixture
def guest(tmp_path: Path) -> Harness:
    return Harness(tmp_path, guests=GUESTS, triggers=["owner", "agent"], approvers=["owner"])


async def test_a_turn_for_another_server_stays_there(guest: Harness) -> None:
    errors: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        bridge = session.bridge
        await bridge.tool_post({"kind": "report", "headline": "Here"})
        await bridge.tool_post({"kind": "report", "headline": "Stream", "thread": "new: Firewall"})
        await bridge.tool_post({"kind": "report", "headline": "Reply", "reply_to": "777"})
        await bridge.tool_history({})
        for thread in ("main", THREAD):
            with pytest.raises(ToolError, match="only"):
                await bridge.tool_post({"kind": "report", "headline": "Leak", "thread": thread})
            errors.append(thread)
        return TurnResult("session-1")

    guest.session.script = script
    await guest.say(FIXER, "@me open a port", mention=True, guest=GUEST)
    await run_turn(guest)
    assert errors == ["main", THREAD]
    assert {m.thread for m in guest.chat.sent.values()} == {GUEST}  # the status message too
    assert guest.chat.histories[-1] == GUEST
    assert guest.session.topics == []
    assert guest.bridge.turn_guest is None and not guest.bridge.turn_confined


async def test_the_owner_may_carry_things_over(guest: Harness) -> None:
    async def script(session: FakeSession, prompt: str) -> TurnResult:
        await session.bridge.tool_post({"kind": "report", "headline": "Over", "thread": "main"})
        return TurnResult("session-1")

    guest.session.script = script
    await guest.say(OWNER, "@me tell the others", mention=True, guest=GUEST)
    await run_turn(guest)
    assert [m.thread for m in guest.chat.sent.values()] == [GUEST, "main"]


async def test_servers_never_share_a_turn(guest: Harness) -> None:
    seen: list[str] = []

    async def script(session: FakeSession, prompt: str) -> TurnResult:
        if len(guest.session.prompts) == 1:
            await guest.say(FIXER, "@me late family news", mention=True, guest=GUEST)
            seen.append(str(await session.bridge.tool_finished("Bash", False)))
            seen.append(await session.bridge.tool_inbox({}))
        return TurnResult("session-1")

    guest.session.script = script
    await guest.say(OWNER, "@me main work", mention=True)
    await guest.say(FIXER, "@me family work", mention=True, guest=GUEST)
    await guest.say(FIXER, "chatting about Dad", guest=GUEST)
    await guest.say(ALICE, "main chatter")
    await run_turn(guest)
    await run_turn(guest)
    first, second = guest.session.prompts
    assert "main work" in first and "main chatter" in first and "family" not in first
    assert "family work" in second and "late family news" in second and "main" not in second.split("Messages marked")[0]
    assert "chatting about Dad" not in first + second
    assert seen[0] == "None" and "(no new messages)" in seen[1] and "unread: 0" in seen[1]


async def test_a_broken_other_server_never_falls_back_to_this_one(guest: Harness) -> None:
    guest.chat.refuse = "no access"
    await guest.say(FIXER, "@me family work", mention=True, guest=GUEST)
    await run_turn(guest)
    assert guest.session.prompts == [] and guest.chat.sent == {} and guest.bridge.buffer == []
    guest.chat.refuse = None
    await guest.say(OWNER, "@me main work", mention=True)
    await run_turn(guest)
    assert len(guest.session.prompts) == 1


async def test_a_cut_off_turn_resumes_on_its_server(guest: Harness) -> None:
    guest.bridge.turn_guest = guest.bridge.turn_thread = GUEST
    guest.bridge.write_turn_file(guest.clock(), "Fixer", resumed=False)
    guest.bridge.turn_guest = guest.bridge.turn_thread = None
    await guest.bridge.resume_turn()
    await run_turn(guest)
    assert {m.thread for m in guest.chat.sent.values()} == {GUEST}


def test_guests_are_checked_and_described() -> None:
    config = make_config(guests=GUESTS)
    assert "**Family**, channel 70" in system_prompt(config)
    assert "Other Discord servers" not in system_prompt(make_config())
    other_owner = {**GUESTS[0]["roster"], "humans": {"x": {"discord_id": "9", "role": "owner"}}}
    for bad in ([{**GUESTS[0], "roster": other_owner}],
                [{**GUESTS[0], "channel_id": CHANNEL}], GUESTS * 2):
        with pytest.raises(ConfigError):
            make_config(guests=bad)


async def test_follow_ups_of_another_server_stay_there(guest: Harness) -> None:
    async def script(session: FakeSession, prompt: str) -> TurnResult:
        if len(guest.session.prompts) == 1:
            await session.bridge.tool_schedule({"in_minutes": 5, "note": "family check"})
            posted = await session.bridge.tool_post({"kind": "report", "headline": "S", "thread": "new: Port"})
            made = posted.split("thread ")[-1].split()[0]
            await session.bridge.tool_post({"kind": "report", "headline": "More", "thread": made})
        else:
            with pytest.raises(ToolError):
                await session.bridge.tool_post({"kind": "report", "headline": "Leak", "thread": "main"})
        return TurnResult("session-1")

    guest.session.script = script
    await guest.say(FIXER, "@me look later", mention=True, guest=GUEST)
    await run_turn(guest)
    assert "family check" not in guest.bridge.schedules.public(guest.clock())
    assert "another server" in guest.bridge.last_log[0]
    guest.clock.now += 600
    guest.bridge.fire_schedules()
    await run_turn(guest)
    assert "family check" in guest.session.prompts[1]
    threads = [m.thread for m in guest.chat.sent.values()]
    assert "main" not in threads and None not in threads


async def test_reading_the_inbox_can_confine_a_turn(guest: Harness) -> None:
    async def script(session: FakeSession, prompt: str) -> TurnResult:
        assert not session.bridge.turn_confined
        await guest.say(FIXER, "@me and this", mention=True, guest=GUEST)
        assert "and this" in await session.bridge.tool_inbox({})
        assert session.bridge.turn_confined
        return TurnResult("session-1")

    guest.session.script = script
    await guest.say(OWNER, "@me hello", mention=True, guest=GUEST)
    await run_turn(guest)
    assert len(guest.session.prompts) == 1
