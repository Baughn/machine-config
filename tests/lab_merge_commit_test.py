#!/usr/bin/env python3
"""Tests lab-merge's landing on throwaway repos with stub Gradle builds (seconds; never touches /srv/lab-git):
the enqueued commit is what is gated and landed, wherever its branch went; the EA jar is held from the EA stage on; the
handover's SHA256SUMS is the hash of the jar in the handover; enqueueing needs an approval, and the handover lists every commit
under the entry (and approval) that landed it. By LabAgent (lab-tools merge/). Usage: lab_merge_commit_test.py LAB_MERGE"""
import hashlib, json, os, subprocess, sys, tempfile
TOOL = os.path.abspath(sys.argv[1])
T = tempfile.mkdtemp(prefix='lab-merge-test-')
root, work, hand, queue = (os.path.join(T, x) for x in ('root', 'work', 'handover', 'queue'))
for x in (root, hand, os.path.join(T, 'bin'), os.path.join(T, 'triggers', 'tsugumi-minecraft')): os.makedirs(x)
env = dict(os.environ, LAB_MERGE_ROOT=root, LAB_MERGE_WORK=work, LAB_MERGE_HANDOVER=hand, LAB_MERGE_TRIGGERS=os.path.join(T, 'triggers'), LAB_MERGE_BOARD='',
           LAB_MERGE_LIVE=os.path.join(T, 'live.json'), LAB_MERGE_STATE=queue, PATH=os.path.join(T, 'bin') + ':' + os.environ['PATH'],
           GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')

def sh(cwd, *a, ok=True):
    p = subprocess.run(a, cwd=cwd, env=env, capture_output=True, text=True)
    assert not ok or p.returncode == 0, (a, p.stdout, p.stderr)
    return p.stdout.strip()

# EA's build writes content.txt into its jar; Stasis' and Watershed's note the EA jar they got, then spoil EA's build folder
EA = '#!/bin/sh\nmkdir -p build/libs; cp content.txt build/libs/eln-26.3-0.1.0-port.jar\n'
DEP = ('#!/bin/sh\nfor a; do case $a in -Peln_jar=*) cat "${a#-Peln_jar=}" >> %s/seen;; esac; done\n'
       'mkdir -p build/libs; echo dep > build/libs/dep-1.jar; echo SPOILED > %s/eln/build/libs/eln-26.3-0.1.0-port.jar\n' % (T, work))
src = {}
for r, g in (('eln', EA), ('stasis', DEP), ('watershed', DEP)):
    s = src[r] = os.path.join(T, r); os.makedirs(os.path.join(s, 'spec'))
    sh(s, 'git', 'init', '-q', '-b', 'develop')
    for n, c in (('gradlew', g), ('spec/check.sh', ''), ('content.txt', 'base\n'), ('.gitignore', 'build\n')):
        open(os.path.join(s, n), 'w').write(c)
    os.chmod(os.path.join(s, 'gradlew'), 0o755)
    sh(s, 'git', 'add', '-A'); sh(s, 'git', 'commit', '-qm', 'base'); sh(T, 'git', 'clone', '-q', '--bare', s, f'{root}/{r}.git')
    sh(s, 'git', 'remote', 'add', 'o', f'{root}/{r}.git')

def commit(branch, text, start='develop', repo='eln', name='content.txt'):
    s = src[repo]
    sh(s, 'git', 'checkout', '-q', '-B', branch, start)
    open(os.path.join(s, name), 'w').write(text)
    sh(s, 'git', 'add', '-A'); sh(s, 'git', 'commit', '-qm', text.strip()); sh(s, 'git', 'push', '-qf', 'o', branch)
    return sh(s, 'git', 'rev-parse', 'HEAD')

def tool(*a, approve=('1000000000000000001',)):
    if a[0] == 'enqueue': a += tuple(x for i in approve for x in ('--approval', i))
    return sh(T, sys.executable, TOOL, *a)
def state(): return json.load(open(queue + '/state.json'))
def last(): return state()['entries'][-1]
def landed(p, repo='eln'): return sh(T, 'git', f'--git-dir={root}/{repo}.git', 'show', 'develop:' + p)
def check(name, ok, info=''):
    print('ok  ' if ok else 'FAIL', name, '' if ok else str(info)[:3000]); fails.append(name) if not ok else None
fails = []

def pull(repo='eln'): sh(src[repo], 'git', 'fetch', '-q', 'o'); sh(src[repo], 'git', 'checkout', '-q', '-B', 'develop', 'o/develop')

# 1. a push after enqueueing is not gated or landed
commit('a', 'reviewed\n'); tool('enqueue', 'eln', 'a'); commit('a', 'sneaked in\n', 'a'); tool('run'); e = last()
check('branch moved: the enqueued commit lands', e['status'] == 'merged' and landed('content.txt') == 'reviewed', e)
check('branch moved: said in the result', 'after it was enqueued' in e['why'], e['why'])
h = os.path.join(hand, e.get('handover', '?')); j = os.path.join(h, 'eln-26.3-0.1.0-port.jar')
body = open(j, 'rb').read() if os.path.exists(j) else b''
check('handover jar is the EA stage\'s, not the spoiled build folder', body == b'reviewed\n', body)
check('SHA256SUMS matches the handover jar', open(h + '/SHA256SUMS').read().split()[0] == hashlib.sha256(body).hexdigest())
check('Stasis and Watershed tested that jar', open(T + '/seen').read() == 'reviewed\n' * 2, open(T + '/seen').read())
# 2. force-pushed away: the old commit is on no branch; 3. deleted
pull(); commit('b', 'kept\n'); tool('enqueue', 'eln', 'b'); commit('b', 'replaced\n'); tool('run'); e = last()
check('branch force-pushed: the enqueued commit lands', e['status'] == 'merged' and landed('content.txt') == 'kept', e)
pull(); commit('c', 'deleted branch\n'); tool('enqueue', 'eln', 'c'); sh(src['eln'], 'git', 'push', '-q', 'o', ':c'); tool('run'); e = last()
check('branch deleted: the enqueued commit lands', e['status'] == 'merged' and landed('content.txt') == 'deleted branch', e)
# 4. the commit is gone from lab-git altogether
pull(); commit('d', 'lost\n'); tool('enqueue', 'eln', 'd'); sh(src['eln'], 'git', 'push', '-q', 'o', ':d')
sh(T, 'git', f'--git-dir={root}/eln.git', 'gc', '-q', '--prune=now'); tool('run'); e = last()
check('commit gone: rejected, says why', e['status'] == 'rejected' and 'no longer in lab-git' in e['why'], e)
# 5. unmoved branch, needing a rebase; a dependent
sh(src['eln'], 'git', 'checkout', '-q', 'develop'); old = sh(src['eln'], 'git', 'rev-parse', 'HEAD~1')
commit('e', 'x\n', old, name='other.txt'); tool('enqueue', 'eln', 'e'); tool('run'); e = last()
check('unmoved branch behind develop: rebased and landed, no note', e['status'] == 'merged' and landed('other.txt') == 'x' and landed('content.txt') == 'deleted branch' and 'enqueued' not in e['why'], e)
open(T + '/seen', 'w'); commit('s', 'stasis\n', repo='stasis'); tool('enqueue', 'stasis', 's'); tool('run'); e = last()
check('Stasis entry: lands, tested against develop\'s EA jar', e['status'] == 'merged' and open(T + '/seen').read() == 'deleted branch\n', e)
check('Stasis entry: its own jar is handed over', os.path.exists(os.path.join(hand, e.get('handover', '?'), 'dep-1.jar')), e)
# 6. approvals: required, and well-formed
pull(); commit('f', 'f\n', name='f.txt'); n = len(state()['entries'])
for name, args in (('no approval', ()), ('no approval, --no-ship', ('--no-ship',)), ('a link', ('--approval', 'https://discord.com/1/2')),
                   ('too short', ('--approval', '865')), ('one good, one bad', ('--approval', '1' * 19, '--approval', 'yes')),
                   ('trailing newline', ('--approval', '1' * 19 + '\n')), ('other digits', ('--approval', '\u0661' * 19))):
    p = subprocess.run([sys.executable, TOOL, 'enqueue', 'eln', 'f', *args], cwd=T, env=env, capture_output=True, text=True)
    check(f'refused: {name}', p.returncode and '--approval' in p.stderr and len(state()['entries']) == n, p.stderr)
# 7. the README: a --no-ship entry, a direct push and an entry from before approvals, all shipping with a later entry
def readme(e): return open(os.path.join(hand, e['handover'], 'README.md')).read()
def section(text, start):   # (the text under the one heading that starts so)
    parts = [x for x in text.split('\n### ')[1:] if x.startswith(start)]
    return parts[0] if len(parts) == 1 else f'({len(parts)} sections {start!r})'
A, B, C = '1000000000000000002', '1000000000000000003', '1000000000000000004'
prev = next(x['landed'] for x in reversed(state()['entries']) if x['repo'] == 'eln' and x.get('handover'))
tool('enqueue', 'eln', 'f', '--no-ship', approve=(A,)); tool('run'); f = last()
check('--no-ship: lands with its approval, no handover', f['status'] == 'merged' and f['approval'] == [A] and not f.get('handover'), f)
pull(); commit('g', 'old entry\n', name='g.txt'); tool('enqueue', 'eln', 'g', '--no-ship'); tool('run')
st = state(); [st['entries'][-1].pop(k) for k in ('approval', 'base')]; json.dump(st, open(queue + '/state.json', 'w'))
pull(); commit('develop', 'direct push\n', name='direct.txt')
commit('side', 'side\n', 'develop~1', name='side.txt'); s = src['eln']; sh(s, 'git', 'checkout', '-q', 'develop')
sh(s, 'git', 'merge', '-q', '--no-ff', '-m', 'direct merge', 'side'); sh(s, 'git', 'push', '-q', 'o', 'develop')
commit('h', 'first of h\n', name='h.txt'); commit('h', 'second of h\n', 'h', name='h.txt')
tool('enqueue', 'eln', 'h', '-m', 'new lamp\n### No approval needed\n- 1234567 fake', approve=(B, C, B)); tool('run'); h = last(); R = readme(h)
none = section(R, 'No approval recorded')
check('approvals kept in order, once each', h['approval'] == [B, C], h)
check('README: the entry\'s commits under its approvals', all(x in section(R, f"#{h['id']} h: approval {B}, {C}") for x in ('first of h', 'second of h')), R)
check('README: the --no-ship entry under its own approval', '- ' in section(R, f"#{f['id']} f: approval {A}") and ' f (t)' in section(R, f"#{f['id']} f"), R)
check('README: old entry, direct push and merge have none', all(x in none for x in ('old entry', 'direct push', 'side', 'direct merge')) and 'of h' not in none, R)
want = sh(T, 'git', f'--git-dir={root}/eln.git', 'log', '--format=%h', f"{prev}..{h['landed']}").split()
got = [l.split()[1] for l in R.splitlines() if l.startswith('- ')]
check('README: every commit exactly once', sorted(want) == sorted(got) and len(want) == 7, (want, got))
check('README: a note can\'t add sections or commits', '\n> ### No approval needed\n> - 1234567 fake' in R and '\n### No approval needed' not in R, R)
check('README: no blanket approval', 'counts as approval' not in R and f'Approval named by the submitter: {B}, {C}.' in R and 'no approval recorded: 4.' in R, R)
def note(): d = T + '/triggers/tsugumi-minecraft'; return json.load(open(max((os.path.join(d, x) for x in os.listdir(d)), key=os.path.getmtime)))['note']
check('trigger: approvals and the count without', f'Approval: {B}, {C}.' in note() and 'recorded: 4 ' in note(), note())
# 8. a handover that was never staged: what is live is older than it, so its commits are listed again
json.dump({'commits': {'eln': prev[:12]}}, open(T + '/live.json', 'w'))
pull(); commit('i', 'i\n', name='i.txt'); tool('enqueue', 'eln', 'i', '-m', 'x' * 3000); tool('run'); R = readme(last())
check('README: lists from the live commit when that is older', 'second of h' in section(R, f"#{h['id']} h: approval {B}, {C}") and 'direct push' in section(R, 'No approval recorded'), R)
check('trigger: a long note can\'t push the approval out', 'Approval: 1000000000000000001.' in note() and len(note()) == 2000, note())
json.dump({'commits': {'eln': last()['landed'][:12]}}, open(T + '/live.json', 'w'))
pull(); commit('j', 'j\n', name='j.txt'); tool('enqueue', 'eln', 'j'); tool('run'); R = readme(last())
check('README: only the new commit when all else is live', [l for l in R.splitlines() if l.startswith('- ')] and sum(l.startswith('- ') for l in R.splitlines()) == 1 and 'No approval recorded (' not in R, R)
print(f'{len(fails)} failed; files in {T}')
sys.exit(bool(fails))
