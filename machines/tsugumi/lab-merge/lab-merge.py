#!/usr/bin/env python3
"""lab-merge: the lab agents' merge queue for /srv/lab-git (EA, Stasis, Watershed).

Landing means "cleared for the next jar" (Baughn 1573300121792159795): enqueue a branch only after Baughn's yes and
any client check. The runner rebases it onto the target branch, runs the gate, and fast-forwards the target only if
everything is green.

  lab-merge enqueue REPO BRANCH --approval ID [--approval ID ...] [-m NOTE] [--no-ship]
                                            queue the commit lab-git branch BRANCH of REPO (eln, stasis, watershed) is at
                                            now; later pushes to it are not included: enqueue again. NOTE goes into
                                            the handover README: what changes for players, server/pack.
                                            --approval: the Discord message id of Baughn's yes (for an answered
                                            question, the question's message). For the standing yes, cite its message
                                            and say in NOTE why it applies. ErisiAgent looks it up before staging; the
                                            queue itself doesn't check it.
                                            --no-ship: lands without a handover (tests, tools); it ships in the next
                                            jar all the same, so it needs --approval too
  lab-merge run --detach                    start the runner (lab-merge.service) unless it is working; it takes every
                                            pending entry, one at a time. To stop it: systemctl stop lab-merge
  lab-merge status [-n N]                   the queue, the runner, the last N results
  lab-merge cancel ID                       drop a pending entry
  lab-merge log ID                          print an entry's gate log path and its tail
  lab-merge card                            send the board's queue card now (it is sent on every state change anyway)

On landing (unless --no-ship) the runner writes /srv/lab-handover-queue/<id>-<repo>-<branch>/ (the gated jar,
SHA256SUMS, README) and wakes ErisiAgent (trigger lab-handover); the submitter gets a merge-result trigger either way.

The gate (all with the candidate applied; dependents built against the candidate EA jar):
  eln:       EA build test runGameTestServer, then Stasis (build test runGameTestServer) and Watershed (build test)
  stasis:    EA (develop) jar, then Stasis build test runGameTestServer (Stasis develop)
  watershed: EA (develop) jar, then Watershed build test (it has no GameTests)
The landed develop also goes to GitHub. Break-glass: a direct push still works; say so in the channel.
"""
# How it runs (lab-merge.nix): as the user lab-merge, which alone can write the state, the handovers and their triggers.
# The agents' `lab-merge` command sends its arguments to a socket, answered by `serve` here; lab-merge.service does `run`.
# Run directly (the tests), it takes the same commands as whoever runs it. Environment: see the constants below.
import argparse, contextlib, fcntl, glob, hashlib, json, os, pwd, re, shutil, socket, struct, subprocess, sys, time

ROOT = os.environ.get('LAB_MERGE_ROOT', '/srv/lab-git')   # (another root: a test copy of the repos)
QDIR = os.environ.get('LAB_MERGE_STATE', '/var/lib/lab-merge')
STATE = os.path.join(QDIR, 'state.json')
LOGS = os.path.join(QDIR, 'logs')
REPOS = {'eln': 'develop', 'stasis': 'develop', 'watershed': 'develop'}   # (Baughn 2026-12-19: all three work on develop)
ELN_JAR = 'build/libs/eln-26.3-0.1.0-port.jar'
GITHUB = {'eln': 'https://github.com/Electrical-Age/ElectricalAge.git', 'stasis': 'https://github.com/Electrical-Age/StasisDelvers.git',
          'watershed': 'https://github.com/Electrical-Age/Watershed.git'}
JDK25, JDK21 = os.environ.get('JDK25', ''), os.environ.get('JDK21', '')
def jdk_home(p):
    """A nixpkgs JDK package root (the unit's JDK21/JDK25) or a JDK home; returns the home."""
    return os.path.join(p, 'lib', 'openjdk') if os.path.isdir(os.path.join(p, 'lib', 'openjdk')) else p
JDK25, JDK21 = jdk_home(JDK25), jdk_home(JDK21)
WORK = os.environ.get('LAB_MERGE_WORK', os.path.join(QDIR, 'work'))   # (the runner's clones)
GRADLE_HOME = os.environ.get('LAB_MERGE_GRADLE_HOME', os.path.join(WORK, 'gradle-home'))
IMPORT = os.environ.get('LAB_MERGE_IMPORT', '')   # (a state.json to start from when there is none: the queue before it had its own user)
PUSH_GITHUB = os.environ.get('LAB_MERGE_GITHUB') == '1'
AGENT = 'lab-merge'   # (the committer of rebased commits)
# Who may use the queue: unix user -> agent id.
AGENT_IDS = json.loads(os.environ.get('LAB_MERGE_USERS', '{"mclab": "tsugumi-lab", "mclab-assistant": "tsugumi-lab-assistant"}'))
os.umask(0o022)


def user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


CALLER = user_name(os.getuid())   # (who asks; serve() sets it from the socket, never from what the caller says)


def now():
    return time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())


class Locked:
    """An exclusive flock on a file in the queue directory."""
    def __init__(self, name, wait=True):
        self.path, self.wait = os.path.join(QDIR, name), wait

    def __enter__(self):
        # (0600: whoever can open a file can hold its lock, and so stop the queue)
        self.f = os.fdopen(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600), 'r+')
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
        except BlockingIOError:
            self.f.close()
            self.f = None
            return None
        return self

    def __exit__(self, *a):
        if self.f is not None:
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()


def load():
    if not os.path.exists(STATE):
        return {'next': 1, 'entries': []}
    with open(STATE) as f:
        return json.load(f)


def save(st):
    tmp = STATE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


def update(fn):
    """Applies fn to the state under the state lock, then refreshes the board's queue card; returns what fn returns."""
    with Locked('state.lock'):
        st = load()
        r = fn(st)
        save(st)
    card(st)
    return r


BOARD_SOCK = os.environ.get('LAB_MERGE_BOARD', '/run/agent-board/api.sock')   # ('' turns the card off)
STAGES = {'eln': ['eln', 'stasis', 'watershed'], 'stasis': ['eln', 'stasis'], 'watershed': ['eln', 'watershed']}


def card_lines(st):
    """The queue card (saya's format, board #73): active jobs with their stages, then the last 5 finished."""
    lines = []
    for e in st['entries']:
        if e['status'] not in ('pending', 'running'):
            continue
        done, cur, flaky = e.get('passed', []), e.get('stage_repo', ''), e.get('flaky', [])
        parts = []
        for r in STAGES[e['repo']]:
            v = ('flaky' if r in flaky and r in done else 'ok' if r in done
                 else 'run' if r == cur and e['status'] == 'running' else 'wait')
            parts.append(f'{r} {v}')
        lines.append(f"#{e['id']} {e['repo']} {e['branch']}: " + ' · '.join(parts))
    fin = [e for e in st['entries'] if e['status'] in ('merged', 'rejected')][-5:]
    for e in reversed(fin):
        t = e.get('finished_t') or finished_t(e.get('finished', ''))
        if e['status'] == 'merged':
            lines.append(f"merged #{e['id']} {e['repo']} {e.get('landed', '')[:8]} {e['branch']} @{t}")
        else:
            lines.append(f"rejected #{e['id']} {e['repo']} {e['branch']} @{t}: {e.get('why', '')[:120]}")
    return lines


def finished_t(stamp):
    """Unix time of a '%Y-%m-%d %H:%M:%SZ' stamp (entries from before finished_t was kept), else 0."""
    import calendar
    try:
        return calendar.timegm(time.strptime(stamp, '%Y-%m-%d %H:%M:%SZ'))
    except ValueError:
        return 0


def card(st):
    """PUT /status/queue over the board's unix socket (the peer uid names the agent); never fails the queue."""
    if not BOARD_SOCK or not os.path.exists(BOARD_SOCK):
        return
    import http.client
    try:
        c = http.client.HTTPConnection('localhost', timeout=5)
        c.sock = socket.socket(socket.AF_UNIX)
        c.sock.settimeout(5)
        c.sock.connect(BOARD_SOCK)
        lines = card_lines(st)
        active = sum(1 for e in st['entries'] if e['status'] in ('pending', 'running'))
        body = {'title': 'Merge queue', 'state': f'{active} job{"s" * (active != 1)} queued or running' if active else 'idle',
                'level': 'info' if active else 'ok',
                'lines': [dict(text=l, **({'level': 'warn'} if l.startswith('rejected') else {})) for l in lines], 'ttl': 86400}
        c.request('PUT', '/status/queue', json.dumps(body),
                  {'Content-Type': 'application/json'})
        r = c.getresponse()
        body = r.read()
        c.close()
        if r.status >= 300:
            print(now(), f'queue card refused: {r.status} {body[:200]!r}', file=sys.stderr)
    except Exception as ex:
        print(now(), 'queue card not sent:', ex, file=sys.stderr)


def git(cwd, *args, check=True):
    p = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def bare(repo):
    return os.path.join(ROOT, repo + '.git')


def setup():
    os.makedirs(QDIR, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    if IMPORT and not os.path.exists(STATE) and os.path.exists(IMPORT):
        with Locked('state.lock'):
            if not os.path.exists(STATE):
                with open(IMPORT) as f:
                    save(json.load(f))


# ---- commands

def approval_id(s):
    """An --approval argument: a Discord message id (a snowflake, 17-20 digits)."""
    if not re.fullmatch(r'[0-9]{17,20}', s):
        raise argparse.ArgumentTypeError(f'{s!r} is not a Discord message id (17-20 digits)')
    return s


def branch_name(s):
    """A BRANCH argument: a plain branch name (it ends up in git arguments and file names)."""
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._/+-]{0,199}', s):
        raise argparse.ArgumentTypeError(f'{s!r} is not a plain branch name')
    return s


def approvals(e):
    """An entry's approvals as text."""
    return ', '.join(e.get('approval') or []) or 'no approval recorded'


def cmd_enqueue(a):
    if a.repo not in REPOS:
        sys.exit(f'unknown repo {a.repo}; one of {", ".join(REPOS)}')
    sha = git(bare(a.repo), 'rev-parse', '--verify', '-q', f'refs/heads/{a.branch}^{{commit}}', check=False)
    if not sha:
        sys.exit(f'{a.branch} is not a branch of {bare(a.repo)}: push it there first')

    def add(st):
        e = {'id': st['next'], 'repo': a.repo, 'branch': a.branch, 'sha': sha, 'by': CALLER,
             'note': a.m or '', 'queued': now(), 'status': 'pending', 'ship': not a.no_ship,
             'approval': list(dict.fromkeys(a.approval))}
        st['next'] += 1
        st['entries'].append(e)
        return e
    e = update(add)
    print(f"queued #{e['id']}: {a.repo} {a.branch} ({sha[:9]}) -> {REPOS[a.repo]}, approval {approvals(e)}. Run it: lab-merge run --detach")


def cmd_status(a):
    st = load() if os.path.exists(STATE) else {'entries': []}
    with Locked('run.lock', wait=False) as l:
        running = l is None
    act = [e for e in st['entries'] if e['status'] in ('pending', 'running')]
    done = [e for e in st['entries'] if e['status'] not in ('pending', 'running')][-a.n:]
    print('runner:', 'RUNNING' if running else 'idle')
    if not running and any(e['status'] == 'running' for e in act):
        print('  (an entry says running but no runner holds the lock: its runner died; the next run rejects it)')
    for e in act:
        print(f"  #{e['id']} {e['status']:8s} {e['repo']} {e['branch']} by {e['by']} since {e.get('started', e['queued'])}, approval {approvals(e)}"
              + (f" [{e['stage']}]" if e.get('stage') else ''))
    if not act:
        print('  (queue empty)')
    print('recent:')
    for e in done:
        print(f"  #{e['id']} {e['status']:9s} {e['repo']} {e['branch']} -> {e.get('landed', '-')[:9]} {e.get('finished', '')}"
              f" {e.get('why', '')}")


def cmd_cancel(a):
    def c(st):
        for e in st['entries']:
            if e['id'] == a.id and e['status'] == 'pending':
                e['status'], e['finished'] = 'cancelled', now()
                return True
        return False
    print('cancelled' if update(c) else f'#{a.id} is not pending')


def cmd_log(a):
    for e in load()['entries']:
        if e['id'] == a.id:
            p = e.get('log')
            print(p or '(no log yet)')
            if p and os.path.exists(p):
                print(subprocess.run(['tail', '-n', '25', p], capture_output=True, text=True).stdout)
            return
    print(f'no entry #{a.id}')


# ---- the runner

def clone(repo):
    d = os.path.join(WORK, repo)
    if not os.path.isdir(os.path.join(d, '.git')):
        os.makedirs(WORK, exist_ok=True)
        git(WORK, 'clone', '-q', bare(repo), repo)
        git(d, 'config', 'user.name', AGENT)
        git(d, 'config', 'user.email', AGENT + '@erisia.local')
    # (the labs own the bare repos: their hooks don't run as us. Against accidents; other settings there can still run commands)
    git(d, 'config', 'remote.origin.receivepack', 'git -c core.hooksPath=/dev/null receive-pack')
    git(d, 'fetch', '-q', '--prune', 'origin')
    git(d, 'reset', '-q', '--hard')
    git(d, 'clean', '-qfd', '-e', 'build', '-e', 'run', '-e', '.gradle', '-e', '.lake')   # (.lake: the Lean spec's Mathlib, 3.5 GB)
    return d


def gradle(d, log, tasks, eln_jar=None):
    env = dict(os.environ, JAVA_HOME=JDK25, JDK25=JDK25, JDK21=JDK21, GRADLE_USER_HOME=GRADLE_HOME)
    # (the JDKs named as toolchains: Stasis wants a Java 21 toolchain, which a fresh Gradle home doesn't find by itself)
    cmd = ['./gradlew', '--no-daemon', '--console=plain', *tasks, f'-Porg.gradle.java.installations.paths={JDK21},{JDK25}',
           '-Porg.gradle.java.installations.auto-download=false'] + ([f'-Peln_jar={eln_jar}'] if eln_jar else [])
    with open(log, 'a') as f:
        f.write(f'\n==== {now()} {d}: {" ".join(cmd)}\n')
        f.flush()
        t0 = time.time()
        rc = subprocess.run(cmd, cwd=d, stdout=f, stderr=subprocess.STDOUT, env=env).returncode
        f.write(f'==== exit {rc}\n')
        if rc:
            failed_test_reports(d, f, t0)
    return rc


def failed_test_reports(d, f, since, cap=40000):
    """Appends this run's failing JUnit XML reports to the log: Gradle's console keeps only the assertion's line, the XML
    has the message, the stack and the test's stdout (jqwik's seed and shrunk sample). The next gate overwrites
    build/test-results, so this is the only copy (LabAssistant 1580328733762527336, queue #179). Subprojects too (#254)."""
    roots = [os.path.join(d, 'build', 'test-results')] + sorted(glob.glob(os.path.join(d, '*', 'build', 'test-results')))
    for dirpath, _, files in (w for root in roots for w in os.walk(root)):
        for n in sorted(files):
            p = os.path.join(dirpath, n)
            try:
                if not n.endswith('.xml') or os.path.getmtime(p) < since:
                    continue
                with open(p, errors='replace') as x:
                    body = x.read()
            except OSError:
                continue
            if '<failure' not in body and '<error' not in body:
                continue
            f.write(f'==== failing test report {os.path.relpath(p, d)}'
                    + (f' (first {cap} of {len(body)} chars)' if len(body) > cap else '') + '\n')
            f.write(body[:cap] + '\n')


SPECS = 'spec', 'fluidcore/spec'   # (the Lean project's place, now and before it moved)


def spec_dir(d):
    """Where this checkout keeps the Lean project, or None. Mathlib's cache (.lake, untracked) follows it when it moved."""
    here = next((s for s in SPECS if os.path.exists(os.path.join(d, s, 'check.sh'))), None)
    if here:
        lake = os.path.join(d, here, '.lake')
        for other in SPECS:
            old = os.path.join(d, other, '.lake')
            if not os.path.exists(lake) and os.path.isdir(old):
                os.rename(old, lake)
    return here


def spec_check(d, log):
    """EA's Lean specs (fluid core and electrical solver): the proofs, their axioms, and the Lean limiter against Java's bit for
    bit (Baughn 1584625981526646915: the queue can run Lean). About 3 minutes; elan from the unit's path, Mathlib's prebuilt
    cache kept in the clone's .lake."""
    spec = spec_dir(d)
    if not spec:
        with open(log, 'a') as f:
            f.write(f'\n==== {now()} {d}: no check.sh in {" or ".join(SPECS)}\n')
        return 1
    env = dict(os.environ, JAVA_HOME=JDK25, JDK25=JDK25, JDK21=JDK21, GRADLE_USER_HOME=GRADLE_HOME)
    # (elan writes its own store paths into the toolchains it downloads, so ELAN_HOME is named after elan's: an updated elan
    # starts afresh, and the old one's 1.8 GB goes)
    home = os.environ.get('ELAN_HOME', '')
    for old in glob.glob(os.path.join(glob.escape(os.path.dirname(home)), '*')) if home else []:
        if old != home:
            shutil.rmtree(old, ignore_errors=True)
    cmd = ['bash', spec + '/check.sh']
    with open(log, 'a') as f:
        f.write(f'\n==== {now()} {d}: {" ".join(cmd)}\n')
        f.flush()
        rc = subprocess.run(cmd, cwd=d, stdout=f, stderr=subprocess.STDOUT, env=env).returncode
        f.write(f'==== exit {rc}\n')
    return rc


FLAKY = []   # (stages that failed once and passed on the retry, for this entry)


def gradle_retry(d, log, tasks, what, eln_jar=None):
    """gradle(), once more if it fails (a flaky GameTest); a pass on the retry is noted, not hidden."""
    if gradle(d, log, tasks, eln_jar) == 0:
        return 0
    with open(log, 'a') as f:
        f.write(f'==== {what} failed; retrying once (flaky?)\n')
    rc = gradle(d, log, tasks, eln_jar)
    if rc == 0:
        FLAKY.append(what)
    return rc


def stage(eid, name, repo=None, passed=None):
    """Records the running stage (name for status; repo and the repos passed so far for the card)."""
    def s(st):
        for e in st['entries']:
            if e['id'] == eid:
                e['stage'] = name
                if repo is not None:
                    e['stage_repo'] = repo
                if passed is not None:
                    e['passed'], e['flaky'] = list(passed), list(FLAKY)
    update(s)


GATE = ['build', 'test', 'runGameTestServer']
TASKS = {'eln': GATE, 'stasis': GATE, 'watershed': ['build', 'test']}   # (Watershed has no GameTests: the server exits 255)


LIVE_NOTES = []   # (for this entry: notes that don't reject, e.g. the live commit is unknown, or the branch has moved)


def live_commit(repo):
    """The commit of the jar live on Incognito for repo, or None if unknown (no versions file, or no entry)."""
    try:
        with open(LIVE) as f:
            v = json.load(f)
    except (OSError, ValueError):
        return None
    # (saya's format: {"world", "updated", "commits": {"eln": "4588d9709ac7", ...}}, abbreviated as the jars record
    # them; git resolves the abbreviation. A flat {"eln": sha} works too, for tests.)
    return (v.get('commits') if isinstance(v.get('commits'), dict) else v).get(repo) or None


def live_check(repo, d, head):
    """Does head contain everything live (by patch, so a rebased copy counts)? (ok, note). A landing that would drop live
    commits is refused (LabAssistant/ErisiAgent 2026-11-21: Stasis c057bb7 had shipped from a branch that never landed)."""
    live = live_commit(repo)
    if not live:
        return True, 'live commit unknown (no ' + LIVE + '): not checked'
    if subprocess.run(['git', 'cat-file', '-e', live + '^{commit}'], cwd=d).returncode:
        subprocess.run(['git', 'fetch', '-q', 'origin', '+refs/heads/*:refs/remotes/origin/*'], cwd=d)
        if subprocess.run(['git', 'cat-file', '-e', live + '^{commit}'], cwd=d).returncode:
            return True, f'live {repo} {live[:9]} is not in lab-git: not checked (where was it built from?)'
    missing = [l[2:12] for l in git(d, 'cherry', head, live).splitlines() if l.startswith('+')]
    if missing:
        return False, (f'would drop {len(missing)} commit(s) live on Incognito ({repo} {live[:9]}): {", ".join(missing[:6])}. '
                       f'Merge the live commit into {REPOS[repo]} first')
    return True, ''


def checkout_enqueued(e, d):
    """Checks out the commit that was enqueued as _merge, wherever its branch is now (what was reviewed is what lands; Saya
    1585155315001720914). Returns why not, or ''."""
    sha, tip = e['sha'], git(d, 'rev-parse', '-q', '--verify', 'origin/' + e['branch'], check=False)
    if subprocess.run(['git', 'cat-file', '-e', sha + '^{commit}'], cwd=d, capture_output=True).returncode:
        git(d, 'fetch', '-q', 'origin', sha, check=False)   # (the branch was replaced or deleted)
        if subprocess.run(['git', 'cat-file', '-e', sha + '^{commit}'], cwd=d, capture_output=True).returncode:
            return f'the enqueued commit {sha[:9]} is no longer in lab-git; enqueue again'
    git(d, 'checkout', '-q', '--no-track', '-B', '_merge', sha)
    if tip != sha:
        LIVE_NOTES.append(f"{e['branch']} {'moved to ' + tip[:9] if tip else 'was deleted'} after it was enqueued; "
                          f'gated the enqueued {sha[:9]}')
    return ''


def held_jar():
    """The gated EA jar, copied out of the build folder before anything else runs: the dependents' gate and the handover use it."""
    return os.path.join(WORK, 'eln-jar', os.path.basename(ELN_JAR))


def gate(e, log):
    """Rebases the entry onto its target and runs the gate. Returns (ok, why, manifest, merge clone)."""
    LIVE_NOTES.clear()
    repo, target = e['repo'], REPOS[e['repo']]
    d = clone(repo)
    why_not = checkout_enqueued(e, d)
    if why_not:
        return False, why_not, {}, d
    git(d, 'rebase', '-q', 'origin/' + target, check=False)
    if os.path.isdir(os.path.join(d, '.git', 'rebase-merge')) or os.path.isdir(os.path.join(d, '.git', 'rebase-apply')):
        git(d, 'rebase', '--abort', check=False)
        return False, f'conflicts rebasing onto {target}', {}, d
    head, base = git(d, 'rev-parse', 'HEAD'), git(d, 'rev-parse', 'origin/' + target)
    if head == base:
        return False, f'nothing new over {target}', {}, d
    manifest = {repo: head}
    ok, why_live = live_check(repo, d, head)
    if not ok:
        return False, why_live, manifest, d
    if why_live:
        LIVE_NOTES.append(why_live)
    # EA: the candidate, or the target branch for a dependent's run
    if repo == 'eln':
        eln_dir = d
    else:
        eln_dir = clone('eln')
        git(eln_dir, 'checkout', '-q', '--detach', 'origin/develop')
        manifest['eln'] = git(eln_dir, 'rev-parse', 'HEAD')
    FLAKY.clear()
    stage(e['id'], 'eln build' + (' test gametests' if repo == 'eln' else ''), 'eln', [])
    if gradle_retry(eln_dir, log, GATE if repo == 'eln' else ['build'], 'eln'):
        return False, 'EA ' + ('gate failed' if repo == 'eln' else 'develop does not build'), manifest, d
    jar = held_jar()
    shutil.rmtree(os.path.dirname(jar), ignore_errors=True)
    os.makedirs(os.path.dirname(jar))
    shutil.copy2(os.path.join(eln_dir, ELN_JAR), jar)
    if repo == 'eln':
        stage(e['id'], 'eln spec', 'eln', [])
        if spec_check(eln_dir, log):
            return False, 'EA spec check failed (spec/check.sh)', manifest, d
    passed = ['eln']
    for dep in (['stasis', 'watershed'] if repo == 'eln' else [repo]):
        dd = d if dep == repo else clone(dep)
        if dep != repo:
            git(dd, 'checkout', '-q', '--detach', 'origin/' + REPOS[dep])
            manifest[dep] = git(dd, 'rev-parse', 'HEAD')
        stage(e['id'], dep + ' gate', dep, passed)
        if gradle_retry(dd, log, TASKS[dep], dep, eln_jar=jar):
            return False, f'{dep} gate failed' + (' (against the candidate EA)' if repo == 'eln' else ''), manifest, d
        passed.append(dep)
    stage(e['id'], 'landing', '', passed)
    return True, '', manifest, d


LIVE = os.environ.get('LAB_MERGE_LIVE', '/run/minecraft-live/versions.json')   # (the commits of Incognito's running jars; saya)
HANDOVER = os.environ.get('LAB_MERGE_HANDOVER', '/srv/lab-handover-queue')   # (minecraft reads it through an ACL)
TRIGGERS = os.environ.get('LAB_MERGE_TRIGGERS', '/var/lib/agent-triggers')   # (the bridges' shared spools: <agent id>/)


def trigger(agent, source, note):
    """Wakes an agent through its bridge's shared trigger spool (write-only for us: tmp, then rename).
    Never fails the queue: a missed trigger is printed and the board card still shows the result."""
    if not TRIGGERS:
        return
    try:
        d = os.path.join(TRIGGERS, agent)
        base = os.path.join(d, f"merge-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{os.getpid()}-{source}")
        with open(base + '.json.tmp', 'w') as f:
            json.dump({'source': source, 'note': note[:2000]}, f)
        os.chmod(base + '.json.tmp', 0o644)
        os.rename(base + '.json.tmp', base + '.json')
    except OSError as ex:
        print(now(), f'trigger {source} for {agent} failed: {ex}')


def built_jar(repo, d):
    """The mod jar the gate just built: EA's is the held copy; otherwise the newest mod jar in build/libs (old versions may linger)."""
    if repo == 'eln':
        return held_jar()
    libs = os.path.join(d, 'build', 'libs')
    jars = [os.path.join(libs, j) for j in os.listdir(libs)
            if j.endswith('.jar') and not re.search(r'-(sources|dev|slim|javadoc|api)\.jar$', j)]
    if not jars:
        raise RuntimeError(f'no mod jar in {libs}')
    return max(jars, key=os.path.getmtime)


def is_ancestor(d, a, b):
    return subprocess.run(['git', 'merge-base', '--is-ancestor', a, b], cwd=d, capture_output=True).returncode == 0


def commits_by_entry(d, repo, since, landed, entries):
    """Every commit in since..landed (merges too), in Markdown, under the queue entry that landed it, newest first (the last of
    entries is the one being handed over); then those no entry with a recorded approval accounts for. Returns (text, how many
    of those). An entry's commits are its own base..landed, so a direct push between two entries is never counted as the
    later one's."""
    left = git(d, 'rev-list', f'{since}..{landed}').splitlines()
    line = lambda c: '- ' + git(d, 'show', '-s', '--format=%h %s (%an)', c)
    parts = []
    for x in reversed(entries):
        if x['repo'] != repo or not (x.get('approval') and x.get('base') and x.get('landed')):
            continue
        own = set(git(d, 'rev-list', f"{x['base']}..{x['landed']}", check=False).splitlines())
        mine = [c for c in left if c in own]
        if mine:
            left = [c for c in left if c not in own]
            parts.append(f"### #{x['id']} {x['branch']}: approval {approvals(x)} (submitted by {x['by']})\n"
                         + (quoted(x.get('note')) if x is not entries[-1] else '(the note above)') + '\n\n' + '\n'.join(map(line, mine)))
    if left:
        parts.append('### No approval recorded (direct pushes, or entries from before approvals were kept)\n' + '\n'.join(map(line, left)))
    return '\n\n'.join(parts) or '(none)', len(left)


def quoted(note):
    """A submitter's note as a Markdown quote, so that nothing in it can pass for the README's own lines."""
    return '\n'.join('> ' + l for l in (note or '(no note given)').splitlines())


def write_handover(e, d, landed, base, why, st):
    """The handover directory for ErisiAgent: the jar the gate tested, SHA256SUMS and a README. Returns (its path, the number
    of commits without a recorded approval)."""
    prev = next((x for x in reversed(st['entries']) if x['repo'] == e['repo'] and x.get('handover') and x.get('landed')), None)
    since, since_what = ((prev['landed'], 'the previous handover') if prev and is_ancestor(d, prev['landed'], landed)
                         else (base, 'the old ' + REPOS[e['repo']]))
    # (a handover that was never staged: its commits are in this jar too, so list from what is live if that is older)
    live = git(d, 'rev-parse', '-q', '--verify', (live_commit(e['repo']) or 'none') + '^{commit}', check=False)
    if live and live != since and is_ancestor(d, live, since):
        since, since_what = live, 'the jar live on Incognito, which is older than the previous handover'
    name = f"{e['id']}-{e['repo']}-{re.sub(r'[^A-Za-z0-9._-]', '_', e['branch'])}"
    out = os.path.join(HANDOVER, name)
    os.makedirs(out, exist_ok=True)
    jar = shutil.copy2(built_jar(e['repo'], d), out)   # (the copy's path: the hash is of what is handed over)
    h = hashlib.sha256(open(jar, 'rb').read()).hexdigest()
    with open(os.path.join(out, 'SHA256SUMS'), 'w') as f:
        f.write(f'{h}  {os.path.basename(jar)}\n')
    this = dict(e, base=base, landed=landed)   # (its entry in the state gets these only after the handover)
    log, unapproved = commits_by_entry(d, e['repo'], since, landed, [x for x in st['entries'] if x['id'] != e['id']] + [this])
    with open(os.path.join(out, 'README.md'), 'w') as f:
        f.write(f"""# {e['repo']}: {e['branch']} (merge queue #{e['id']}, {now()})

Jar: {os.path.basename(jar)} = lab-git {e['repo']} {REPOS[e['repo']]} {landed[:9]}, sha256 {h}.
Built and gated by the merge queue (submitted by {e['by']}){'; ' + why if why else ''}.
Approval named by the submitter: {approvals(e)}. The queue doesn't check it: look the message up before staging.
Commits below with no approval recorded: {unapproved}.

## What changes (the submitter's note)
{quoted(e.get('note'))}

## Every commit since {since_what} ({since[:9]}), by queue entry
{log or '(none)'}

## Install and rollback
Server + pack, unless the note says otherwise.
Rollback: {('the previous queue handover, ' + os.path.join(HANDOVER, prev['handover']) + ' (' + prev['landed'][:9] + ')') if prev else 'the jar live before this one'}. ErisiAgent's own record of what is live wins.
""")
    for root, dirs, files in os.walk(out):
        for x in dirs + files:
            os.chmod(os.path.join(root, x), 0o755 if x in dirs else 0o644)
    os.chmod(out, 0o755)
    return out, unapproved


def cmd_run(a):
    if os.environ.get('LAB_MERGE_RUNNER_LOG'):   # (the unit: a log the agents can read; they have no journal access)
        sys.stdout = open(os.path.join(LOGS, f'runner-{time.strftime("%Y%m%d", time.gmtime())}.log'), 'a', buffering=1)
        sys.stderr = sys.stdout
        print(now(), 'runner started')
    with Locked('run.lock', wait=False) as l:
        if l is None:
            print('another runner is working the queue; it will take new entries too')
            return
        def reap(st):
            # We hold run.lock, so no runner is alive: a 'running' entry is left over from one that died (OOM, kill).
            dead = []
            for x in st['entries']:
                if x['status'] == 'running':
                    x.update(status='rejected', finished=now(), finished_t=int(time.time()), stage='',
                             why='runner died mid-gate (stale running entry); enqueue again')
                    dead.append(x['id'])
            return dead
        for i in update(reap):
            print(now(), f'#{i} REJECTED: its runner died mid-gate; enqueue again')
        while True:
            def take(st):
                for e in st['entries']:
                    if e['status'] == 'pending':
                        e['status'], e['started'], e['runner'] = 'running', now(), AGENT
                        e['log'] = os.path.join(LOGS, f"{e['id']}-{e['repo']}-{e['branch'].replace('/', '_')}.log")
                        return dict(e)
                return None
            e = update(take)
            if e is None:
                print(now(), 'queue empty')
                return
            print(now(), f"#{e['id']} {e['repo']} {e['branch']}: gate")
            try:
                ok, why, manifest, d = gate(e, e['log'])
                landed, handover, base, unapproved = '', '', '', 0
                if FLAKY:
                    why = 'flaky, passed on retry: ' + ', '.join(FLAKY) + ('; ' + why if why else '')
                if LIVE_NOTES:
                    why = '; '.join(LIVE_NOTES) + ('; ' + why if why else '')
                if ok:
                    target = REPOS[e['repo']]
                    base = git(d, 'rev-parse', 'origin/' + target)
                    p = subprocess.run(['git', 'push', '-q', 'origin', '_merge:' + target], cwd=d, capture_output=True, text=True)
                    if p.returncode:
                        ok, why = False, f'{target} moved during the gate (a direct push?); enqueue again: ' + p.stderr.strip()[:200]
                    else:
                        landed = git(d, 'rev-parse', 'HEAD')
                        if e.get('ship', True):
                            try:
                                handover, unapproved = write_handover(e, d, landed, base, why, load())
                            except Exception as ex:   # (landed is landed; the missing handover is reported, not fatal)
                                why = (why + '; ' if why else '') + f'handover failed: {ex}'
                        if PUSH_GITHUB and e['repo'] in GITHUB:
                            g = subprocess.run(['git', 'push', '-q', GITHUB[e['repo']], '_merge:' + target], cwd=d, capture_output=True, text=True)
                            why = (why + '; ' if why else '') + ('GitHub pushed' if g.returncode == 0 else 'GitHub push failed: ' + g.stderr.strip()[:200])
                        elif e['repo'] in GITHUB:
                            why = (why + '; ' if why else '') + 'GitHub not pushed'
            except Exception as ex:   # (a broken runner rejects the entry rather than leaving it running)
                ok, why, manifest, landed, handover = False, f'runner error: {ex}', {}, '', ''

            def fin(st):
                for x in st['entries']:
                    if x['id'] == e['id']:
                        x.update(status='merged' if ok else 'rejected', finished=now(), finished_t=int(time.time()), why=why,
                                 manifest=manifest, stage='', flaky=list(FLAKY))
                        if landed:
                            x['landed'], x['base'] = landed, base   # (base..landed: exactly this entry's commits)
                        if handover:
                            x['handover'] = os.path.basename(handover)
            update(fin)
            print(now(), f"#{e['id']} {'MERGED ' + landed[:9] if ok else 'REJECTED'} {why}")
            head = f"Merge queue #{e['id']}: {e['repo']} {e['branch']} "
            if handover:
                trigger('tsugumi-minecraft', 'lab-handover',
                        head + f"landed as {REPOS[e['repo']]} {landed[:9]}. Handover: {handover} (README.md, SHA256SUMS). "
                        f"Submitted by {AGENT_IDS.get(e['by'], e['by'])}. Approval: {approvals(e)}. Commits in the jar with no "
                        f"approval recorded: {unapproved} (README lists every commit with its entry's approval). Note: {e.get('note') or '-'}")
            res = (f"MERGED as {landed[:9]}" if ok else 'REJECTED') + (f'; {why}' if why else '') + \
                (f'; handover {handover}, ErisiAgent woken' if handover else '; no handover (--no-ship)' if ok and not e.get('ship', True) else '') + \
                f". Log: lab-merge log {e['id']}"
            if e['by'] in AGENT_IDS:
                trigger(AGENT_IDS[e['by']], 'merge-result', head + res)


COMMANDS = {'enqueue': cmd_enqueue, 'status': cmd_status, 'run': cmd_run, 'cancel': cmd_cancel, 'log': cmd_log,
            'card': lambda a: (card(load()), print('\n'.join(card_lines(load())) or '(empty card sent)'))}


def execute(argv, commands):
    """Parses argv and runs it, if it is one of commands."""
    ap = argparse.ArgumentParser(prog='lab-merge', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True, metavar='COMMAND')
    parsers = {c: sub.add_parser(c) for c in commands}
    if p := parsers.get('enqueue'):
        p.add_argument('repo'); p.add_argument('branch', type=branch_name); p.add_argument('-m')
        p.add_argument('--approval', action='append', required=True, type=approval_id, metavar='ID',
                       help="Discord message id of Baughn's yes; repeatable")
        p.add_argument('--no-ship', action='store_true', help='lands without a handover (tests, tools: nothing for players)')
    if p := parsers.get('status'):
        p.add_argument('-n', type=int, default=8)
    for c in ('cancel', 'log'):
        if p := parsers.get(c):
            p.add_argument('id', type=int)
    a = ap.parse_args(argv)
    setup()
    COMMANDS[a.cmd](a)


REQUEST_LIMIT = 65536


def serve():
    """Answers one request on a connection (fd 0, from systemd): a JSON list of arguments on one line; the reply is the output
    and then "exit: N". Runs as lab-merge for a caller the kernel names, so `run` isn't on offer."""
    global CALLER
    conn = socket.socket(fileno=os.dup(0))
    uid = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[1]
    conn.settimeout(10)
    out, code = conn.makefile('w', encoding='utf-8', errors='replace'), 1
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            CALLER = user_name(uid)
            if CALLER not in AGENT_IDS:
                raise ValueError(f'{CALLER} may not use the merge queue')
            line = conn.makefile('rb').readline(REQUEST_LIMIT + 1)
            argv = json.loads(line) if len(line) <= REQUEST_LIMIT else None
            if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                raise ValueError(f'expected one JSON list of strings, at most {REQUEST_LIMIT} bytes')
            execute(argv, [c for c in COMMANDS if c != 'run'])
            code = 0
        except SystemExit as ex:   # (argparse, sys.exit)
            code = ex.code if isinstance(ex.code, int) else 0 if ex.code is None else 1
            if isinstance(ex.code, str):
                print(ex.code)
        except Exception as ex:   # (the caller gets the reason; the journal isn't theirs to read)
            print(f'error: {ex}')
        print(f'exit: {code}')
        out.flush()


if __name__ == '__main__':
    sys.stdout.reconfigure(line_buffering=True)
    if sys.argv[1:] == ['serve']:
        serve()
    else:
        execute(sys.argv[1:], list(COMMANDS))
