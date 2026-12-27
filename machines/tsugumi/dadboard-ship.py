"""dadboard-ship COMMIT: push Fixer's Dadboard commit to GitHub main and OTA-push web/app after Svein's ✅.

Runs as root (strictly outside Fixer's `fixer` Unix user), started via polkit.
Posts the approval request + full diff via the root-owned Discord webhook so Fixer
cannot edit or forge it, waits for Svein's ✅ reaction, pushes to Baughn/dadboard main
using the root-owned personal fine-grained GitHub PAT, and immediately signs & pushes
any updated `web/app/` bundle straight to Dad's wall tablet.

Until he approves, the commit is untrusted: its web tests run as a throwaway user
without network or secrets (SANDBOX), and its Android app is compiled in Nix's sandbox.

A new version of the Android app gets a second approval of its own. Only then is it signed
and put where the supervisor app on the tablet looks for updates. A commit that is already
on main can be shipped again to repeat that question.
"""

import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat as stat_module
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

GIT = "@git@"
NODE = "@node@"
SYSTEMD_RUN = "@systemdRun@"
DADBOARD_SERVER = "@dadboardServer@"
NIX_BUILD = "@nixBuild@"
APK_EXPR = "@apkExpr@"
BUILD_TOOLS = "@buildTools@"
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
APK_KEYSTORE = CREDENTIALS / "apk-keystore"
APK_KEYSTORE_PASS = CREDENTIALS / "apk-keystore-pass"
APK_SETTINGS = CREDENTIALS / "apk-config"
APK_PACKAGE = "info.brage.dadboard"
APK_CONFIG_NAME = "assets/config.json"
APK_PUBLISHED = STATE / "apk-published"  # the newest version offered to the tablet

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


class Apk(NamedTuple):
    path: Path
    version: int
    sha256: str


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


def build_apk(repo, commit):
    """Compile the unsigned app in Nix's sandbox: it runs the commit's own build scripts."""
    source = STATE / "source.tar"
    git(repo, "archive", "--format=tar", "--prefix=source/", "-o", str(source), commit)
    res = subprocess.run(
        [NIX_BUILD, APK_EXPR, "--arg", "src", str(source), "--no-out-link"],
        capture_output=True,
        text=True,
        errors="replace",
        env={"NIX_REMOTE": "daemon", "HOME": "/tmp", "PATH": os.environ.get("PATH", "")},
    )
    if res.returncode != 0:
        raise Refused(f"the Android app doesn't build:\n{res.stderr[-1200:]}")
    return inspect_apk(Path(res.stdout.strip()))


def inspect_apk(built):
    badging = (built / "badging").read_text(errors="replace")
    match = re.match(r"package: name='([^']*)' versionCode='([1-9][0-9]{0,8})' ", badging)
    if match is None or match[1] != APK_PACKAGE:
        raise Refused(f"the Android app isn't {APK_PACKAGE} with a version code")
    # Android lets a debuggable app be downgraded, and adb read its data.
    if re.search(r"^(application-debuggable|testOnly)", badging, re.M):
        raise Refused("the Android app is a debug or test-only build")
    path = built / "dadboard-unsigned.apk"
    return Apk(path, int(match[2]), hashlib.sha256(path.read_bytes()).hexdigest())


def published_version():
    try:
        return int(APK_PUBLISHED.read_text())
    except FileNotFoundError:
        return 0


def publish_apk(apk):
    """Add the settings, sign, and put the app where dadboard.service serves it."""
    with tempfile.TemporaryDirectory() as tmp:
        merged, aligned = Path(tmp) / "merged.apk", Path(tmp) / "aligned.apk"
        data = apk.path.read_bytes()
        if hashlib.sha256(data).hexdigest() != apk.sha256:
            raise RuntimeError("the app changed after it was approved")
        with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(merged, "w") as target:
            for entry in source.infolist():
                if entry.filename != APK_CONFIG_NAME:  # the build's placeholder
                    target.writestr(entry, source.read(entry))
            target.writestr(APK_CONFIG_NAME, APK_SETTINGS.read_bytes())
        for command in (
            [f"{BUILD_TOOLS}/zipalign", "-P", "16", "4", str(merged), str(aligned)],
            [f"{BUILD_TOOLS}/apksigner", "sign", "--ks", str(APK_KEYSTORE), "--ks-key-alias", "dadboard",
             "--ks-pass", f"file:{APK_KEYSTORE_PASS}", str(aligned)],
            [f"{BUILD_TOOLS}/apksigner", "verify", str(aligned)],
        ):
            res = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
            if res.returncode != 0:
                raise RuntimeError(f"{Path(command[0]).name} failed: {res.stderr.strip()[-600:]}")
        folder = DB_PATH.parent / "apk"
        folder.mkdir(mode=0o755, exist_ok=True)
        partial = folder / f".{apk.version}.partial"
        partial.unlink(missing_ok=True)
        shutil.copyfile(aligned, partial)
        partial.rename(folder / f"{apk.version}.apk")
    APK_PUBLISHED.write_text(f"{apk.version}\n")


def offer_apk(commit, apk, out):
    """The app has no automatic rollback, so installing it takes an approval of its own."""
    if apk.version <= published_version():
        return f"The Android app was not offered: version {apk.version} is not newer than the published one."
    if not APK_KEYSTORE.exists():
        return "The Android app builds, but its signing key isn't set up, so it can't be published."
    msg_id = post("\n".join([
        f"<@{OWNER}> 📱 **Install Android app version {apk.version} on Dad's tablet?**",
        f"commit `{commit}`, unsigned APK sha256 `{apk.sha256}`",
        "This replaces the dashboard app itself, and there is no automatic rollback.",
        f"React {APPROVE} to sign and publish it (the tablet installs it at its next check), {REFUSE} to leave the tablet as it is.",
    ]))
    print(f"APK approval message {msg_id} posted; waiting for owner", file=out, flush=True)
    if await_verdict(msg_id, webhook_id(webhook_url())) != APPROVE:
        return f"Android app version {apk.version} was not approved; the tablet keeps the one it has."
    publish_apk(apk)
    print(f"published app version {apk.version}", file=out, flush=True)
    return f"Android app version {apk.version} is signed and published."


def ship(commit, out):
    repo = STATE / "dadboard"
    log, stat, diff, changed = prepare(repo, commit)
    if commit == git(repo, "rev-parse", "origin/main").stdout.strip():
        # Already pushed: only an app that wasn't approved or published yet is left to offer.
        apk = build_apk(repo, commit)
        if apk.version <= published_version():
            raise Refused("that commit is already origin/main, and it has no newer Android app")
        post(f"`{commit[:12]}`: {offer_apk(commit, apk, out)}")
        return
    # core.symlinks=false: root packs web/app, so a link there must not reach other files.
    git(repo, "-c", "core.symlinks=false", "checkout", "--detach", "--force", commit)
    run_web_tests(repo)

    needs_server_deploy = any(p.startswith("server/") for p in changed)
    has_web_change = any(p.startswith("web/app/") for p in changed)
    has_app_change = any(p.startswith(("android/", "web/factory/")) for p in changed)
    apk = build_apk(repo, commit) if has_app_change else None
    action_note = "push to `Baughn/dadboard` `main`"
    if has_web_change:
        action_note += " + OTA-push `web/app/` to Dad's tablet"
    if needs_server_deploy:
        action_note += " *(the server change goes live once Saya updates the `dadboard` input in machine-config)*"

    if apk is not None:
        action_note += f" *(the Android app builds, version {apk.version}; installing it is asked separately)*"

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
    if apk is not None:
        post(f"`{commit[:12]}`: {offer_apk(commit, apk, out)}")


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
