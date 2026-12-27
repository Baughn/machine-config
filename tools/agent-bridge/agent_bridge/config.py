"""Instance config (TOML rendered by modules/agent-channel.nix) and its guards."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import tomllib
from typing import Any

from . import spool
from .irc import IrcConfig
from .sources import SourcesConfig

ROLES = ("owner", "admin", "agent")
DEFAULT_MODEL = "default"  # the model tool's name for config.model (None: the CLI's default)
MODES = ("default", "auto", "acceptEdits", "plan", "dontAsk")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
BACKENDS = ("claude", "agy")  # Claude Code (session.SdkSession) or Antigravity over ACP (acp_session)
BASE_EFFORT = "medium"  # every turn starts here; the default on Opus 5.5


IRC_TURN_RESERVE = 2  # turns per hour IRC wakes leave for everything else (bridge.poll_irc)
TURN_RESERVE = 10  # turns per hour prompt_sources leave for messages


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Human:
    name: str
    discord_id: str
    role: str  # "owner" or "admin"


@dataclass(frozen=True)
class Agent:
    name: str  # the id: units, state dirs, ask_agent
    discord_id: str
    description: str
    display_name: str = ""  # the bot's Discord username; defaults to the id
    # Its messages are context for every bridge, never triggers: an agent that reads hostile
    # text all day (the security watch) can't make the others act.
    context_only: bool = False

    @property
    def shown(self) -> str:
        return self.display_name or self.name


@dataclass(frozen=True)
class Roster:
    guild_id: str
    admin_role_id: str
    watchdog_webhook_id: str | None
    humans: tuple[Human, ...]
    agents: tuple[Agent, ...]
    agents_role_id: str | None = None
    context_webhook_ids: frozenset[str] = frozenset()  # like the watchdog: context, never triggers
    more_admin_role_ids: frozenset[str] = frozenset()  # count the same as admin_role_id

    @property
    def admin_roles(self) -> frozenset[str]:
        return self.more_admin_role_ids | {self.admin_role_id}

    @property
    def owner(self) -> Human:
        return next(h for h in self.humans if h.role == "owner")

    def human(self, discord_id: str) -> Human | None:
        return next((h for h in self.humans if h.discord_id == discord_id), None)

    def agent(self, discord_id: str) -> Agent | None:
        return next((a for a in self.agents if a.discord_id == discord_id), None)


@dataclass(frozen=True)
class Guest:
    """A channel on another Discord server where this identity can be addressed as well
    (Baughn, msg 1586401078633562153). Its roster is its own: roles don't carry over."""

    channel_id: str
    name: str  # the server, as the agent sees it
    roster: Roster


@dataclass(frozen=True)
class Limits:
    bot_streak: int = 30
    turns_per_hour: int = 60
    posts_per_minute: int = 10
    posts_per_hour: int = 120


@dataclass(frozen=True)
class Ship:
    """The ship tool: a unit that pushes and deploys a commit after the owner approves."""

    unit: str  # started as <unit>@<commit>.service
    repo: Path  # the agent's clone; bookmarks named <id>/<topic>
    logs: Path  # the unit writes <logs>/<commit>.log


@dataclass(frozen=True)
class Board:
    """The agent board: a unix socket (identity by uid) or a URL with a bearer token."""

    socket: Path | None = None
    url: str | None = None
    token: bool = False  # the token is the board-token credential


@dataclass(frozen=True)
class Config:
    id: str
    workdir: Path
    state: Path
    channel_id: str
    roster: Roster
    triggers: frozenset[str]
    approvers: frozenset[str]
    owner_only: bool = False
    permission_mode: str = "default"
    # Approve every tool call that isn't denied; questions still go to the approvers. Only for
    # agents whose OS user and sandbox are the boundary (Baughn, msg 1584945413721690123).
    auto_approve: bool = False
    allow: tuple[str, ...] = ()
    ask: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    prompt: str = ""
    cli_path: str | None = None
    model: str | None = None
    approval_timeout: float = 3600.0
    attachment_limit: int = 8 * 1024 * 1024
    extra_dirs: tuple[Path, ...] = ()
    rcon_root: Path | None = None  # worlds live in <rcon_root>/<world>
    rcon_read_only: tuple[str, ...] = ()
    rcon_ask: tuple[str, ...] = ()  # always a human, even in auto mode
    skills: tuple[str, ...] = ()  # project skills in <workdir>/.claude/skills
    ask_agents: tuple[str, ...] = ()  # agents the ask_agent tool may ask
    guests: tuple[Guest, ...] = ()
    read_channels: bool = False  # the discord_read tool (channels.py)
    ship: Ship | None = None
    advisor: str | None = None  # model for the server-side advisor tool
    max_effort: str = "medium"  # the effort tool may raise effort up to this; medium: no tool
    # The model tool switches to this on the owner's request; None: no tool (Baughn, msg 1569435737986957353).
    alt_model: str | None = None
    alt_model_revert: float = 5 * 3600  # seconds without a turn before the bridge switches back
    # Local trigger sources (spool.py): name -> what the agent is asked to do when one fires.
    trigger_sources: dict[str, str] = field(default_factory=dict)
    # Sources whose turns run while nobody can approve: permission requests are refused.
    unattended_sources: tuple[str, ...] = ()
    # Sources whose turns get a Discord thread of their own: name -> title (the date is added).
    thread_sources: dict[str, str] = field(default_factory=dict)
    # A spool other users may write to: source -> the users who may fire it there (spool.py).
    shared_spool: Path | None = None
    trigger_writers: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Sources someone is waiting on: looked for every second, each with an hourly cap of its own.
    prompt_sources: dict[str, int] = field(default_factory=dict)
    idle_reset: float = 6 * 3600  # seconds without a turn before a handoff and new session; 0: never
    board: Board | None = None
    sources: SourcesConfig | None = None  # the fetch_source/package_source tools
    irc: IrcConfig | None = None  # one IRC channel and the irc_read/irc_send tools (irc.py)
    limits: Limits = field(default_factory=Limits)
    fake: bool = False
    backend: str = "claude"
    acp_command: tuple[str, ...] = ()  # agy: the ACP server, e.g. agy acp --dangerously-skip-permissions
    mcp_proxy: str | None = None  # agy: socat, which connects agy's stdio MCP to the bridge's socket

    @property
    def effort_levels(self) -> tuple[str, ...]:
        """What the effort tool offers: the base level up to max_effort."""
        base = EFFORT_LEVELS.index(BASE_EFFORT)
        return EFFORT_LEVELS[base:EFFORT_LEVELS.index(self.max_effort) + 1]

    @property
    def me(self) -> Agent:
        agent = next((a for a in self.roster.agents if a.name == self.id), None)
        if agent is None:
            raise ConfigError(f"{self.id} is not in the roster")
        return agent


def _strings(data: dict[str, Any], key: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{key} must be a list of strings")
    return tuple(value)


def parse_roster(data: dict[str, Any]) -> Roster:
    humans = tuple(Human(name, str(h["discord_id"]), h["role"])
                   for name, h in data.get("humans", {}).items())
    agents = tuple(Agent(name, str(a["discord_id"]), a.get("description", ""), a.get("display_name", ""),
                         bool(a.get("context_only", False)))
                   for name, a in data.get("agents", {}).items())
    roster = Roster(
        guild_id=str(data["guild_id"]),
        admin_role_id=str(data["admin_role_id"]),
        watchdog_webhook_id=str(data["watchdog_webhook_id"]) if data.get("watchdog_webhook_id") else None,
        agents_role_id=str(data["agents_role_id"]) if data.get("agents_role_id") else None,
        context_webhook_ids=frozenset(_strings(data, "context_webhook_ids")),
        more_admin_role_ids=frozenset(_strings(data, "more_admin_role_ids")),
        humans=humans,
        agents=agents,
    )
    if [h.role for h in humans].count("owner") != 1:
        raise ConfigError("the roster needs exactly one owner")
    if any(h.role not in ("owner", "admin") for h in humans):
        raise ConfigError("human roles are owner or admin")
    ids = [h.discord_id for h in humans] + [a.discord_id for a in agents]
    if len(ids) != len(set(ids)):
        raise ConfigError("duplicate Discord IDs in the roster")
    return roster


def _guests(value: Any, roster: Roster, channel_id: str) -> tuple[Guest, ...]:
    if not isinstance(value, list) or not all(isinstance(g, dict) for g in value):
        raise ConfigError("guests must be a list of tables")
    guests = tuple(Guest(str(g["channel_id"]), str(g["name"]), parse_roster(g["roster"])) for g in value)
    for ids in ([roster.guild_id, *(g.roster.guild_id for g in guests)], [channel_id, *(g.channel_id for g in guests)]):
        if len(ids) != len(set(ids)):
            raise ConfigError("guests must be on different servers")
    if any(g.roster.owner.discord_id != roster.owner.discord_id for g in guests):
        raise ConfigError("every server must have the same owner")
    return guests


def _titles(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.strip()
                                              for k, v in value.items()):
        raise ConfigError("thread_sources must map names to non-empty thread titles")
    return {k: " ".join(v.split()) for k, v in value.items()}


def _caps(data: Any) -> dict[str, int]:
    if not isinstance(data, dict) or not all(
            isinstance(k, str) and type(v) is int and v > 0 for k, v in data.items()):
        raise ConfigError("prompt_sources must map sources to turns per hour")
    return dict(data)


def _writers(value: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, list) and v and all(isinstance(u, str) and u for u in v)
            for k, v in value.items()):
        raise ConfigError("trigger_writers must map sources to lists of user names")
    return {k: tuple(v) for k, v in value.items()}


def _sources(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.strip()
                                              for k, v in value.items()):
        raise ConfigError("trigger_sources must map names to non-empty instructions")
    return dict(value)


def _board(value: Any) -> Board | None:
    if not value:
        return None
    if not isinstance(value, dict):
        raise ConfigError("board must be a table")
    board = Board(socket=Path(value["socket"]) if value.get("socket") else None,
                  url=str(value["url"]) if value.get("url") else None, token=bool(value.get("token", False)))
    if (board.socket is None) == (board.url is None):
        raise ConfigError("board needs exactly one of socket and url")
    if board.url is not None and not board.token:
        raise ConfigError("a board url needs a token")
    return board


def _sources_tools(value: Any) -> SourcesConfig | None:
    if not value:
        return None
    if not isinstance(value, dict) or not value.get("dir"):
        raise ConfigError("sources needs a dir")
    return SourcesConfig(dir=Path(value["dir"]), max_bytes=int(value.get("max_bytes", 2 * 1024**3)),
                         timeout=float(value.get("timeout", 600)), nixpkgs=value.get("nixpkgs") or None,
                         system=str(value.get("system", "x86_64-linux")))


IRC_KEYS = {"host", "port", "channel", "nick", "wake_on_mention", "wakes_per_hour", "quiet", "max_wait",
            "sends_per_turn", "sends_per_hour"}


def _irc(value: Any) -> IrcConfig | None:
    if not value:
        return None
    if not isinstance(value, dict) or not {"host", "port", "channel", "nick"} <= set(value):
        raise ConfigError("irc needs host, port, channel and nick")
    if unknown := set(value) - IRC_KEYS:
        raise ConfigError(f"irc: unknown keys {sorted(unknown)}")
    irc = IrcConfig(**value)
    if not irc.channel.startswith("#") or any(c in irc.channel for c in " ,\x07"):
        raise ConfigError("irc channel must be one #channel")
    if not irc.nick or any(c in irc.nick for c in " :!@#\r\n") or len(irc.nick) > 30:
        raise ConfigError("irc nick is not a valid nick")
    if irc.wakes_per_hour < 0 or irc.sends_per_turn < 1 or irc.sends_per_hour < 1:
        raise ConfigError("irc limits must be positive")
    return irc


def parse(data: dict[str, Any], state: Path) -> Config:
    limits = Limits(**data.get("limits", {}))
    config = Config(
        id=data["id"],
        workdir=Path(data["workdir"]),
        state=state,
        channel_id=str(data["channel_id"]),
        roster=(roster := parse_roster(data["roster"])),
        guests=_guests(data.get("guests", []), roster, str(data["channel_id"])),
        triggers=frozenset(_strings(data, "triggers")),
        approvers=frozenset(_strings(data, "approvers")),
        owner_only=bool(data.get("owner_only", False)),
        permission_mode=data.get("permission_mode", "default"),
        auto_approve=bool(data.get("auto_approve", False)),
        allow=_strings(data, "allow"),
        ask=_strings(data, "ask"),
        deny=_strings(data, "deny"),
        prompt=Path(data["prompt_file"]).read_text() if data.get("prompt_file") else "",
        cli_path=data.get("cli_path"),
        model=data.get("model"),
        approval_timeout=float(data.get("approval_timeout", 3600)),
        limits=limits,
        fake=bool(data.get("fake", False)),
        extra_dirs=tuple(Path(d) for d in _strings(data, "extra_dirs")),
        rcon_root=Path(data["rcon_root"]) if data.get("rcon_root") else None,
        rcon_read_only=_strings(data, "rcon_read_only"),
        rcon_ask=_strings(data, "rcon_ask"),
        skills=_strings(data, "skills"),
        ask_agents=_strings(data, "ask_agents"),
        read_channels=bool(data.get("read_channels", False)),
        ship=Ship(str(data["ship"]["unit"]), Path(data["ship"]["repo"]), Path(data["ship"]["logs"]))
        if data.get("ship") else None,
        idle_reset=float(data.get("idle_reset", 6 * 3600)),
        advisor=data.get("advisor") or None,
        max_effort=data.get("max_effort", "medium"),
        alt_model=data.get("alt_model") or None,
        alt_model_revert=float(data.get("alt_model_revert", 5 * 3600)),
        trigger_sources=_sources(data.get("trigger_sources", {})),
        unattended_sources=_strings(data, "unattended_sources"),
        thread_sources=_titles(data.get("thread_sources", {})),
        shared_spool=Path(data["shared_spool"]) if data.get("shared_spool") else None,
        trigger_writers=_writers(data.get("trigger_writers", {})),
        prompt_sources=_caps(data.get("prompt_sources", {})),
        board=_board(data.get("board")),
        sources=_sources_tools(data.get("sources")),
        irc=_irc(data.get("irc")),
        backend=str(data.get("backend", "claude")),
        acp_command=_strings(data, "acp_command"),
        mcp_proxy=data.get("mcp_proxy") or None,
    )
    validate(config)
    return config


def validate(config: Config) -> None:
    config.me  # noqa: B018 - raises if absent
    for group in (config.triggers, config.approvers):
        if not group <= set(ROLES):
            raise ConfigError(f"unknown roles: {sorted(group - set(ROLES))}")
    if "agent" in config.approvers:
        raise ConfigError("agents can never approve")
    if config.permission_mode not in MODES:
        # bypassPermissions approves before can_use_tool is consulted.
        raise ConfigError(f"permission mode {config.permission_mode!r} is not allowed")
    if config.auto_approve and (config.ask or (config.rcon_root is not None and config.rcon_ask)
                                or config.permission_mode != "default" or config.backend != "claude"):
        # Ask rules would look enforced and aren't; auto mode's classifier would still refuse calls.
        raise ConfigError("auto_approve needs the claude backend, permission_mode default and no ask or rcon_ask rules")
    for name in config.ask_agents:
        if name == config.id or not any(a.name == name for a in config.roster.agents):
            raise ConfigError(f"ask_agents: {name} is not another agent in the roster")
    if config.max_effort not in EFFORT_LEVELS[EFFORT_LEVELS.index(BASE_EFFORT):]:
        raise ConfigError(f"max_effort must be one of {EFFORT_LEVELS[EFFORT_LEVELS.index(BASE_EFFORT):]}")
    if config.alt_model is not None and (config.alt_model == config.model or config.alt_model == DEFAULT_MODEL):
        raise ConfigError("alt_model must differ from model")
    if config.alt_model_revert <= 0:
        raise ConfigError("alt_model_revert must be positive")
    if not set(config.unattended_sources) <= set(config.trigger_sources):
        raise ConfigError("unattended_sources must name trigger_sources")
    if not set(config.thread_sources) <= set(config.trigger_sources):
        raise ConfigError("thread_sources must name trigger_sources")
    if not set(config.trigger_writers) <= set(config.trigger_sources):
        raise ConfigError("trigger_writers must name trigger_sources")
    if bool(config.trigger_writers) != (config.shared_spool is not None):
        raise ConfigError("shared_spool and trigger_writers go together")
    if not set(config.prompt_sources) <= set(config.trigger_sources):
        raise ConfigError("prompt_sources must name trigger_sources")
    if config.prompt_sources and \
            sum(config.prompt_sources.values()) + spool.PER_HOUR + TURN_RESERVE > config.limits.turns_per_hour:
        raise ConfigError(f"prompt_sources' caps must leave {spool.PER_HOUR} + {TURN_RESERVE} of "
                          "limits.turns_per_hour for other turns, so they can't trip the breaker")
    if config.irc is not None and config.irc.wake_on_mention \
            and config.irc.wakes_per_hour + IRC_TURN_RESERVE > config.limits.turns_per_hour:
        raise ConfigError(f"irc wakes_per_hour must leave {IRC_TURN_RESERVE} of limits.turns_per_hour "
                          "for other turns, so IRC can't trip the breaker")
    if config.owner_only and (config.triggers != {"owner"} or config.approvers != {"owner"}):
        raise ConfigError("owner_only requires triggers = approvers = [owner]")
    if config.backend not in BACKENDS:
        raise ConfigError(f"backend must be one of {BACKENDS}")
    if config.backend == "agy":
        if not config.acp_command or not config.mcp_proxy:
            raise ConfigError("the agy backend needs acp_command and mcp_proxy")
        if config.advisor or config.alt_model or config.max_effort != BASE_EFFORT:
            raise ConfigError("the agy backend has no advisor, model or effort tool")
        if config.ask or config.deny or config.permission_mode != "default":
            # agy runs with --dangerously-skip-permissions: rules here would look enforced and aren't.
            raise ConfigError("the agy backend has no permission rules (ask, deny, permission_mode)")
    workdir = config.workdir.resolve()
    if workdir == Path.home().resolve() or workdir == Path("/"):
        raise ConfigError("the workdir must be a dedicated directory, never $HOME")


def load(path: Path, state: Path) -> Config:
    with path.open("rb") as stream:
        return parse(tomllib.load(stream), state)


def check_workdir_settings(workdir: Path) -> None:
    """Refuse project settings that would add permission rules: Nix is the single list."""
    for settings in sorted((workdir / ".claude").glob("settings*.json")):
        try:
            data = json.loads(settings.read_text())
        except json.JSONDecodeError as error:
            raise ConfigError(f"{settings} is not valid JSON: {error}") from error
        if not isinstance(data, dict):
            continue
        if "permissions" in data or "defaultMode" in data:
            raise ConfigError(f"{settings} sets permissions; permission rules live in the Nix config")
