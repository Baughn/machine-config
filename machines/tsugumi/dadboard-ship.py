"""dadboard-ship COMMIT: push Fixer's Dadboard commit to GitHub main and OTA-push web/app after Svein's ✅.

Runs as root (strictly outside Fixer's `fixer` Unix user), started via polkit.
Posts the approval request + full diff via the root-owned Discord webhook so Fixer
cannot edit or forge it, waits for Svein's ✅ reaction, pushes to Baughn/dadboard main
using the root-owned personal fine-grained GitHub PAT, and immediately signs & pushes
any updated `web/app/` bundle straight to Dad's wall tablet.

Until he approves, the commit is untrusted: its web tests run as a throwaway user
without network or secrets (SANDBOX).
"""

import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import stat as stat_module
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

GIT = "@git@"
NODE = "@node@"
SYSTEMD_RUN = "@systemdRun@"
DADBOARD_SERVER = "@dadboardServer@"
ORIGIN_URL = "https://github.com/Baughn/dadboard.git"
BUNDLE = Path("@bundle@")
DB_PATH = Path("/var/lib/dadboard/dadboard.sqlite")
OWNER = "@owner@"
CHANNEL = "@channel@"
STATE = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/dadboard-ship"))
CREDENTIALS = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/run/credentials"))
WEBHOOK = CREDENTIALS / "webhook"
TOKEN = CREDENTIALS / "discord-token"
GH_PAT = CREDENTIALS / "gh-pat"
BUNDLE_KEY = CREDENTIALS / "bundle-key"

API = "https://discord.com/api/v10"
USER_AGENT = "dadboard-ship (https://github.com/Baughn/dadboard, 1)"
APPROVE, REFUSE = "✅", "❌"
POLL, APPROVAL_TIMEOUT = 15, 60 * 60
RATE_LIMIT_RETRIES, RATE_LIMIT_MAX_WAIT = 5, 60.0
COMMIT = re.compile(r"[0-9a-f]{40}\Z")
REFUSED = 3
BUNDLE_MAX = 200 * 1024 * 1024
# Fixer's code runs before anyone has read it: no privileges, network, secrets or lasting files.
SANDBOX = [
    "DynamicUser=yes",
    "PrivateNetwork=yes",
    # Its network is empty, so this leaves nothing: above all no Unix sockets (D-Bus).
    # systemd-run doesn't take "none".
    "RestrictAddressFamilies=AF_INET",
    "ProtectSystem=strict",
    "ProtectHome=yes",
    "PrivateTmp=yes",
    "PrivateDevices=yes",
    "PrivateIPC=yes",
    "ProtectProc=invisible",
    "ProtectKernelTunables=yes",
    "ProtectControlGroups=yes",
    "RestrictNamespaces=yes",
    "NoNewPrivileges=yes",
    "CapabilityBoundingSet=",
    "InaccessiblePaths=-/var/lib/dadboard -/var/lib/fixer",
    "MemoryMax=1G",
    "TasksMax=128",
    "RuntimeMaxSec=300",
]


class Refused(Exception):
    pass


def git(repo, *args, check=True, env=None):
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        errors="replace",
        env=env,
    )
    if check and result.returncode != 0:
        raise Refused(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def request(url, data=None, headers=None, method=None):
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            if error.code != 429 or attempt == RATE_LIMIT_RETRIES:
                raise
            wait = 5.0
            try:
                wait = float(json.loads(error.read())["retry_after"])
            except Exception:
                pass
            time.sleep(min(max(wait, 0.5), RATE_LIMIT_MAX_WAIT))
            continue
        return json.loads(body) if body else None


def webhook_url():
    return WEBHOOK.read_text().strip()


def webhook_id(url):
    match = re.search(r"/webhooks/(\d+)/", url)
    if match is None:
        raise Refused("dadboard-ship webhook URL has no id")
    return match[1]


def multipart(payload, files):
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
        f'Content-Type: application/json\r\n\r\n{json.dumps(payload)}\r\n'.encode()
    ]
    for idx, (name, data) in enumerate(files):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="files[{idx}]"; '
            f'filename="{name}"\r\nContent-Type: text/plain\r\n\r\n'.encode()
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def post(content, files=()):
    payload = {
        "content": content[:2000],
        "username": "dadboard deploy",
        "allowed_mentions": {"users": [OWNER]},
    }
    body, kind = multipart(payload, files)
    msg = request(webhook_url() + "?wait=true", body, {"Content-Type": kind}, "POST")
    return msg["id"]


def bot(path):
    return request(API + path, headers={"Authorization": f"Bot {TOKEN.read_text().strip()}"})


def reactors(message_id, emoji):
    users = bot(f"/channels/{CHANNEL}/messages/{message_id}/reactions/{urllib.parse.quote(emoji)}?limit=100")
    return [u["id"] for u in users]


def await_verdict(message_id, hook):
    deadline = time.monotonic() + APPROVAL_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(POLL)
        message = bot(f"/channels/{CHANNEL}/messages/{message_id}")
        if message.get("webhook_id") != hook:
            raise Refused("approval message is not from the ship webhook")
        if message.get("edited_timestamp"):
            raise Refused("approval message was edited")
        present = {r["emoji"]["name"] for r in message.get("reactions", [])}
        who = {e: reactors(message_id, e) for e in (APPROVE, REFUSE) if e in present}
        if OWNER in who.get(REFUSE, ()):
            return REFUSE
        if OWNER in who.get(APPROVE, ()):
            return APPROVE
    return None


def authed_origin_url():
    pat = GH_PAT.read_text().strip()
    return f"https://x-access-token:{pat}@github.com/Baughn/dadboard.git"


def copy_bundle():
    """Fixer owns the outbox: take a plain file from there, never a link or a repository."""
    try:
        fd = os.open(BUNDLE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise Refused(f"no readable agent bundle ({error.strerror}); run agent-publish first")
    with open(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode) or info.st_size > BUNDLE_MAX:
            raise Refused("agent bundle is not a plain file of reasonable size")
        copy = STATE / "agent.bundle"
        copy.write_bytes(source.read(BUNDLE_MAX))
    return copy


def prepare(repo, commit):
    if not (repo / ".git").exists():
        subprocess.run([GIT, "clone", ORIGIN_URL, str(repo)], check=True, capture_output=True)
    git(repo, "fetch", "--prune", "origin")
    git(repo, "fetch", str(copy_bundle()), "+refs/heads/*:refs/agent/*")
    if git(repo, "cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode != 0:
        raise Refused(f"{commit} is not in Fixer's bundle; run agent-publish")
    main_ref = git(repo, "rev-parse", "origin/main").stdout.strip()
    if main_ref == commit:
        raise Refused("that commit is already origin/main")
    if git(repo, "merge-base", "--is-ancestor", "origin/main", commit, check=False).returncode != 0:
        raise Refused("commit does not fast-forward origin/main; rebase onto main@origin first")
    log = git(repo, "log", "--format=%h %s", f"origin/main..{commit}").stdout.strip()
    stat = git(repo, "diff", "--stat", "origin/main", commit).stdout.strip()
    diff = git(repo, "diff", "origin/main", commit).stdout
    changed = git(repo, "diff", "--name-only", "origin/main", commit).stdout.splitlines()
    return log, stat, diff, changed


def run_web_tests(repo):
    test_file = repo / "web" / "test" / "board.test.mjs"
    if not test_file.exists():
        return
    properties = [arg for p in SANDBOX for arg in ("-p", p)]
    res = subprocess.run(
        [SYSTEMD_RUN, "--quiet", "--pipe", "--wait", "--collect", *properties,
         "--working-directory", str(repo), NODE, "--test", str(test_file)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if res.returncode != 0:
        raise Refused(f"web tests failed:\n{(res.stdout + res.stderr)[-1200:]}")


def own_database():
    """Keep SQLite writable by dadboard.service, which owns this folder: never follow a link."""
    owner = pwd.getpwnam("dadboard")
    for path in DB_PATH.parent.glob("dadboard.sqlite*"):
        os.chown(path, owner.pw_uid, owner.pw_gid, follow_symlinks=False)


def sync_and_push_ota(repo, out):
    res = subprocess.run(
        [DADBOARD_SERVER, "sync-bundle", str(repo / "web" / "app"), str(BUNDLE_KEY), str(DB_PATH), "1"],
        capture_output=True,
        text=True,
    )
    print(res.stdout, file=out, flush=True)
    if res.returncode != 0:
        raise RuntimeError(f"sync-bundle failed: {res.stderr.strip()}")
    own_database()
    m = re.search(r"Published updated signed bundle (v\d+) \(seq=(\d+)", res.stdout)
    if m:
        ver, seq = m.group(1), int(m.group(2))
        payload = json.dumps({"type": "bundle_available", "manifest_seq": seq, "version": ver}).encode()
        req = urllib.request.Request(
            "http://127.0.0.1:8787/api/family/tablet/command",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
        return f"signed & OTA-pushed `{ver}` (seq {seq}) to Dad's tablet"
    return "web bundle unchanged"


def ship(commit, out):
    repo = STATE / "dadboard"
    log, stat, diff, changed = prepare(repo, commit)
    # core.symlinks=false: root packs web/app, so a link there must not reach other files.
    git(repo, "-c", "core.symlinks=false", "checkout", "--detach", "--force", commit)
    run_web_tests(repo)

    needs_server_deploy = any(p.startswith("server/") for p in changed)
    has_web_change = any(p.startswith("web/app/") for p in changed)
    action_note = "push to `Baughn/dadboard` `main`"
    if has_web_change:
        action_note += " + OTA-push `web/app/` to Dad's tablet"
    if needs_server_deploy:
        action_note += " *(the server change goes live once Saya updates the `dadboard` input in machine-config)*"

    hook = webhook_id(webhook_url())
    prompt = "\n".join([
        f"<@{OWNER}> 🚀 **Fixer asks to {action_note}**",
        f"commit `{commit}`",
        "```", log[:600], "```",
        "```", stat[-700:], "```",
        f"React {APPROVE} to approve, {REFUSE} to refuse. Full diff attached.",
    ])
    msg_id = post(prompt, [(f"{commit[:12]}.diff", diff.encode())])
    print(f"approval message {msg_id} posted; waiting for owner", file=out, flush=True)

    verdict = await_verdict(msg_id, hook)
    if verdict != APPROVE:
        raise Refused("refused by Svein" if verdict == REFUSE else "no approval within 1 hour")

    # Push to protected main branch with personal PAT
    push_res = subprocess.run(
        [GIT, "-C", str(repo), "push", authed_origin_url(), f"{commit}:refs/heads/main"],
        capture_output=True,
        text=True,
    )
    if push_res.returncode != 0:
        # Sanitize token before logging
        err = push_res.stderr.replace(GH_PAT.read_text().strip(), "***")
        raise RuntimeError(f"git push failed: {err.strip()}")
    print(f"pushed {commit} to origin/main", file=out, flush=True)

    ota_note = sync_and_push_ota(repo, out) if has_web_change else "no web/app changes"
    extra = " (The server change is not live yet: ask Saya to update the `dadboard` input.)" if needs_server_deploy else ""
    post(f"✅ Shipped `{commit[:12]}` to `main` — {ota_note}.{extra}")


def main(argv):
    if len(argv) != 2 or COMMIT.fullmatch(argv[1]) is None:
        print("usage: dadboard-ship COMMIT (40 hex digits)", file=sys.stderr)
        return 2
    commit = argv[1]
    os.umask(0o022)
    log_path = STATE / f"{commit}.log"
    with open(STATE / "lock", "w") as lock, open(log_path, "w") as out:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            ship(commit, out)
        except Refused as error:
            print(f"refused: {error}", file=out, flush=True)
            post(f"🛑 `{commit[:12]}` not shipped: {error}")
            return REFUSED
        except Exception as error:
            print(f"failed: {type(error).__name__}: {error}", file=out, flush=True)
            post(f"✗ shipping `{commit[:12]}` failed: {type(error).__name__}: {error}"[:1900])
            raise
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
