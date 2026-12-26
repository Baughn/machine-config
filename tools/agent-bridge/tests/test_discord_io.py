from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
import pytest

from agent_bridge.discord_io import DiscordChat, mentioned_users
from agent_bridge.render import ChatError, Outgoing

from conftest import ALICE, GUESTS, OWNER, make_config


def test_a_bots_managed_role_counts_as_mentioning_the_bot() -> None:
    user = SimpleNamespace(id=1)
    bot_role = SimpleNamespace(id=50, tags=SimpleNamespace(bot_id=100))
    admin_role = SimpleNamespace(id=8, tags=None)
    plain_role = SimpleNamespace(id=9, tags=SimpleNamespace(bot_id=None))
    assert mentioned_users([user], [bot_role, admin_role, plain_role]) == frozenset({"1", "100"})
    assert mentioned_users([], [admin_role]) == frozenset()


# --- threads -----------------------------------------------------------------

CHANNEL_ID = 50


def thread(thread_id: int, parent: int = CHANNEL_ID) -> Any:
    made = object.__new__(discord.Thread)
    made.id, made.parent_id, made.name, made.owner_id = thread_id, parent, "Dupers", 7
    return made


def chat(channels: dict[int, Any], fetched: dict[int, Any] | None = None) -> DiscordChat:
    async def fetch_channel(channel_id: int) -> Any:
        if fetched is None or channel_id not in fetched:
            raise discord.NotFound(SimpleNamespace(status=404, reason="nope"), "unknown")
        return fetched[channel_id]

    made = object.__new__(DiscordChat)
    made.channel = SimpleNamespace(id=CHANNEL_ID)
    made.where = {}
    made.owners = {}
    made.guests = {70: SimpleNamespace(channel_id="70", name="Family")}
    made.client = SimpleNamespace(get_channel=channels.get, fetch_channel=fetch_channel)
    return made


def test_posts_go_where_they_are_sent() -> None:
    live, archived = thread(60), thread(61)
    c = chat({60: live}, {61: archived})
    run = asyncio.run
    assert run(c.destination(Outgoing("x"))) is c.channel
    assert run(c.destination(Outgoing("x", thread="main"))) is c.channel
    assert run(c.destination(Outgoing("x", new_thread="T"))) is c.channel
    assert run(c.destination(Outgoing("x", thread="60"))) is live
    assert run(c.destination(Outgoing("x", thread="61"))) is archived  # fetched: not cached
    c.where[99] = 60
    assert run(c.destination(Outgoing("x", reply_to="99"))) is live


def test_a_reply_must_go_where_its_message_is() -> None:
    live = thread(60)
    c = chat({60: live})
    run = asyncio.run
    c.where[99], c.where[98] = CHANNEL_ID, 60
    assert run(c.destination(Outgoing("x", reply_to="99", thread="main"))) is c.channel
    assert run(c.destination(Outgoing("x", reply_to="98", thread="60"))) is live
    assert run(c.destination(Outgoing("x", reply_to="97", thread="60"))) is live  # unknown: let it through
    for reply_to, where in (("99", "60"), ("98", "main")):
        with pytest.raises(ChatError, match="drop `thread`"):
            run(c.destination(Outgoing("x", reply_to=reply_to, thread=where)))


def test_only_this_channels_threads() -> None:
    c = chat({62: thread(62, parent=51), 63: SimpleNamespace(id=63)})
    for target in ("62", "63", "64"):
        with pytest.raises(ChatError):
            asyncio.run(c.destination(Outgoing("x", thread=target)))


def test_aiohttp_resolves_with_getaddrinfo() -> None:
    async def resolver() -> object:
        connector = aiohttp.TCPConnector()
        try:
            return connector._resolver
        finally:
            await connector.close()

    assert isinstance(asyncio.run(resolver()), aiohttp.ThreadedResolver)


# --- another server ------------------------------------------------------------

def test_another_servers_channel_is_a_place_of_its_own() -> None:
    family, inside = SimpleNamespace(id=70), thread(71, parent=70)
    c = chat({70: family, 71: inside})
    run = asyncio.run
    assert run(c.destination(Outgoing("x", thread="70"))) is family
    assert run(c.destination(Outgoing("x", thread="71"))) is inside
    assert run(c.destination(Outgoing("x", thread="70", new_thread="T"))) is family
    c.where[99] = 70
    assert run(c.destination(Outgoing("x", reply_to="99"))) is family
    with pytest.raises(ChatError):
        run(c.destination(Outgoing("x", reply_to="99", thread="main")))


def test_roles_count_only_on_their_own_server() -> None:
    config = make_config(guests=GUESTS)
    c = DiscordChat(config)

    def member(user_id: str, guild: int, *roles: int) -> Any:
        return SimpleNamespace(id=int(user_id), name="x", display_name="x", bot=False,
                               guild=SimpleNamespace(id=guild), roles=[SimpleNamespace(id=r) for r in roles])

    assert c.author(member(OWNER, 7, 8), None).role == "owner"
    assert c.author(member(OWNER, 70, 80), None).role == "owner"
    assert c.author(member(OWNER, 70, 8), None).role is None  # our admin role, on their server
    assert c.author(member(OWNER, 7, 80), None).role is None
    assert c.author(member(ALICE, 70, 80), None).role == "admin"
    assert c.author(member(ALICE, 70), None).role is None


def test_a_second_role_counts_only_where_the_roster_names_it() -> None:
    family = [{**GUESTS[0], "roster": {**GUESTS[0]["roster"], "more_admin_role_ids": ["81"]}}]  # type: ignore[dict-item]
    io = DiscordChat(make_config(guests=family))

    def member(guild: int, *roles: int) -> Any:
        return SimpleNamespace(id=5, guild=SimpleNamespace(id=guild), roles=[SimpleNamespace(id=r) for r in roles])

    assert io.is_admin(member(70, 80)) and io.is_admin(member(70, 81))
    assert not io.is_admin(member(70, 82)) and not io.is_admin(member(7, 81))


def test_messages_from_another_server_are_marked() -> None:
    config = make_config(guests=GUESTS)
    c = DiscordChat(config)
    c.ready = True
    got: list[Any] = []

    async def take(message: Any) -> None:
        got.append(message)

    c.bridge = SimpleNamespace(on_message=take)  # type: ignore[assignment]

    def write(channel: Any, guild: int, role: int) -> None:
        server = SimpleNamespace(id=guild)
        user = SimpleNamespace(id=int(OWNER), name="x", display_name="x", bot=False, guild=server,
                               roles=[SimpleNamespace(id=role)])
        asyncio.run(c.on_message(SimpleNamespace(
            id=len(got) + 1, guild=server, channel=channel, author=user, webhook_id=None, reference=None,
            content="hi", mentions=[], role_mentions=[], attachments=[])))

    write(SimpleNamespace(id=70, name="fixer"), 70, 80)
    write(thread(71, parent=70), 70, 80)
    write(SimpleNamespace(id=72, name="elsewhere"), 70, 80)
    write(SimpleNamespace(id=CHANNEL_ID, name="main"), 7, 8)
    write(SimpleNamespace(id=5, name="stranger"), 6, 8)
    assert [(m.channel_id, m.thread_id, m.guest, m.author.role) for m in got] == [
        ("50", "70", "70", "owner"), ("50", "71", "70", "owner"),
        ("72", None, None, "owner"),  # not our channel: the bridge drops it
        ("50", None, None, "owner")]
    assert got[0].thread_name == "fixer, on Family"
