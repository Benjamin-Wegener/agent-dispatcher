#!/usr/bin/env python3
"""agent-dispatcher: hand out tasks, git worktrees and reviews to many coding agents.

Every agent, whatever harness or model it runs in, only gets one instruction:
"Read AGENTS.md and follow it." The loop is a single command:

    python3 dispatcher.py next [ID]

Local only: it never pushes. Merges happen only through `accept`, after the
configured tests pass on the merged tree.
"""
import contextlib, fcntl, fnmatch, hashlib, hmac, json, os, re, secrets, shutil, signal, subprocess, sys, tempfile, threading, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get('DISPATCHER_CONFIG', HERE / 'config.json'))


def load_config():
    if not CONFIG.exists():
        sys.exit(f'ERROR: no config at {CONFIG} (copy config.example.json to config.json)')
    c = json.loads(CONFIG.read_text())
    base = CONFIG.parent
    c['repo'] = (base / os.path.expanduser(c['repo'])).resolve()
    c['worktrees'] = (base / os.path.expanduser(c.get('worktrees', '..'))).resolve()
    c['state_dir'] = (base / os.path.expanduser(c.get('state_dir', '.'))).resolve()
    c['log'] = (base / os.path.expanduser(c.get('log', 'dispatcher-log.md'))).resolve()
    c['tasks'] = (base / os.path.expanduser(c.get('tasks', 'tasks.json'))).resolve()
    c['roadmap'] = (base / os.path.expanduser(c.get('roadmap', 'ROADMAP.md'))).resolve()
    c.setdefault('main', 'main')
    c.setdefault('lease_seconds', 2700)
    c.setdefault('ask_seconds', 900)           # time to answer before a silent agent loses its task
    c.setdefault('max_silent_seconds', 10800)  # after this, running processes no longer count
    c.setdefault('max_extension_minutes', 180)
    c.setdefault('watchdog_cleanup', True)     # watchdog stops leftover runs in outdated task folders
    c.setdefault('cleanup_grace_seconds', 600)
    c.setdefault('wait_seconds', 90)
    c.setdefault('max_agents', 12)
    c.setdefault('max_rejections', 4)
    c.setdefault('test_timeout', 1200)
    c.setdefault('tests', [])
    c.setdefault('env', {})
    c.setdefault('rules', [])
    c.setdefault('protected', [])
    c.setdefault('min_yes', 2)
    c.setdefault('council_after', 2)
    c.setdefault('council_size', 3)
    c.setdefault('live', 'short')        # short | full | off: progress of long test runs
    c.setdefault('code_patterns', [])    # changed files that need a test ...
    c.setdefault('test_patterns', [])    # ... among these, unless the commit says NO-TEST: <reason>
    c.setdefault('command', f'python3 -I {HERE / "dispatcher.py"}')
    return c


C = load_config()
REPO, MAIN = C['repo'], C['main']
LEASE, WAIT, MAX = C['lease_seconds'], C['wait_seconds'], C['max_agents']
CMD = C['command']


def load_tasks():
    """tasks.json: {"name": {"needs": [...], "files": [...], "brief": "..."}}"""
    t = json.loads(C['tasks'].read_text()) if C['tasks'].exists() else {}
    for k, v in t.items():
        if not isinstance(v.get('files'), list) or not isinstance(v.get('brief'), str):
            sys.exit(f'ERROR: task {k} needs "files" (list) and "brief" (string)')
        v.setdefault('needs', [])
        for d in v['needs']:
            if d not in t:
                sys.exit(f'ERROR: task {k} needs unknown task {d}')
    return t


TASKS = load_tasks()


class Error(Exception):
    pass


def git(*a, where=None):
    r = subprocess.run(['git', '-C', str(where or REPO), *map(str, a)], capture_output=True, text=True)
    if r.returncode:
        raise Error('git ' + a[0] + ': ' + (r.stderr.strip() or r.stdout.strip()))
    return r.stdout.strip()


def log(text):
    with open(C['log'], 'a') as f:
        f.write(f'- {time.strftime("%Y-%m-%d %H:%M:%S")} {text}\n')


def name_of(s, who):
    return s.get('names', {}).get(who, '?')


LOCKED = ('dispatcher locked: %s was not written or signed by the dispatcher. Do not repair or change anything; '
          'tell the coordinator or the human.')


def _mac(data):
    return hmac.new((C['state_dir'] / '.key').read_bytes(), data, hashlib.sha256).hexdigest()


def _signed_code():
    """Everything that decides how the dispatcher behaves: itself, the config and the task list."""
    parts = [Path(__file__).resolve(), CONFIG, C['tasks']]
    return b'\0'.join(p.read_bytes() if p.exists() else b'' for p in parts)


def _signature_ok(name, data):
    try:
        return _mac(data) in (C['state_dir'] / name).read_text().split()
    except OSError:
        return False


@contextlib.contextmanager
def state():
    C['state_dir'].mkdir(parents=True, exist_ok=True)
    with open(C['state_dir'] / '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        p = C['state_dir'] / 'state.json'
        raw = p.read_bytes() if p.exists() else b''
        # Signing is mandatory: no config key turns it off.
        if not (C['state_dir'] / '.key').exists():
            raise Error('dispatcher not signed yet. The human checks the config and tasks and runs `sign` once.')
        if not _signature_ok('code.sig', _signed_code()):
            raise Error(LOCKED % 'the code, config or task list')
        if not _signature_ok('state.sig', raw):
            raise Error(LOCKED % 'state.json')
        s = json.loads(raw) if raw else {'agents': {}, 'tasks': {}}
        update_proposals(s)
        for k in TASKS:
            s['tasks'].setdefault(k, dict(status='open', attempt=0, rejected=0))
        for k, t in s['tasks'].items():
            if t['status'] == 'work' and time.time() - s['agents'].get(t['who'], 0) > LEASE - 120:
                s['agents'][t['who']] = max(s['agents'].get(t['who'], 0), last_edit(t['dir']))
            if t['status'] in ('work', 'review') and not still_working(s, k, t):
                if t['status'] == 'work':
                    hand_over(k, t)
                t['status'] = 'open' if t['status'] == 'work' else 'ready'
        update_councils(s)
        yield s
        tmp = C['state_dir'] / 'state.tmp'
        data = json.dumps(s, indent=1).encode()
        tmp.write_bytes(data)
        # new and old signature: stopping between the two steps does not lock the dispatcher
        (C['state_dir'] / 'state.sig').write_text(_mac(data) + '\n' + _mac(raw) + '\n')
        os.replace(tmp, p)


def cwds():
    """{pid: working directory} of all visible processes (/proc on Linux, lsof elsewhere)."""
    d = {}
    if os.path.isdir('/proc/self'):
        for n in os.listdir('/proc'):
            if n.isdigit():
                with contextlib.suppress(OSError):
                    d[int(n)] = os.readlink(f'/proc/{n}/cwd')
        return d
    r = subprocess.run([shutil.which('lsof') or '/usr/sbin/lsof', '-d', 'cwd', '-Fpn'], capture_output=True, text=True, timeout=30)
    pid = None
    for line in r.stdout.splitlines():
        if line.startswith('p'):
            pid = int(line[1:])
        elif line.startswith('n') and pid:
            d[pid] = line[1:]
    return d


def inside(path, folder):
    return path == folder or path.startswith(folder + os.sep)


def busy(folder):
    """Is a process still working in this folder? If it cannot be checked: yes."""
    try:
        o = os.path.realpath(folder)
        return any(inside(c, o) for c in cwds().values())
    except (OSError, subprocess.TimeoutExpired):
        return True


def still_working(s, k, t):
    """Checked before a task is taken away: a promise by the agent, processes still running in its
    folder, otherwise ask first and wait ask_seconds for an answer."""
    w, now = t['who'], time.time()
    seen = s['agents'].get(w, 0)
    if now - seen <= LEASE or now < s.get('promised', {}).get(w, 0):
        return True
    if now - seen < C['max_silent_seconds']:
        where = t.get('dir') if t['status'] == 'work' else t.get('review_dir')
        checks = s.setdefault('process_checks', {})
        last = checks.get(w)
        if not last or now - last[0] > 120 or last[2] != where:
            running = bool(where) and busy(where)
            if running and (not last or not last[1] or last[2] != where):
                log(f'{k}: {w} is silent but processes run in its folder, lease extended')
            last = checks[w] = [now, running, where]
        if last[1]:
            s.get('asked', {}).pop(w, None)
            return True
    asked = s.setdefault('asked', {})
    if asked.get(w, 0) <= seen:
        asked[w] = now
        _notify(s, 'human', w, f"Automatic check: are you still working on {k}? Answer within {C['ask_seconds'] // 60} min with: "
                               f"{CMD} time {w} MINUTES 'what is running' (up to {C['max_extension_minutes']}). "
                               'Otherwise the task is handed to another agent.')
        log(f"{k}: {w} is silent, asked, {C['ask_seconds'] // 60} min to answer")
    return now - asked[w] < C['ask_seconds']


def extend(who, minutes='', *reason):
    """An agent says how long it needs without reporting."""
    if not minutes.isdigit() or not int(minutes):
        raise Error("usage: time ID MINUTES 'what is running'")
    m = min(int(minutes), C['max_extension_minutes'])
    with state() as s:
        heartbeat(s, who)
        k = next((k for k, t in s['tasks'].items() if t.get('who') == who and t['status'] in ('work', 'review')), None)
        if not k:
            raise Error(f'{who} has no task; run: next {who}')
        s.setdefault('promised', {})[who] = time.time() + m * 60
        s.get('asked', {}).pop(who, None)
    log(f"{k}: {who} gets {m} min: {' '.join(reason)[:150]}")
    print(f'ok, {k} stays with you for at least {m} min.')


RUN_NAMES = ('xargs', 'perl', 'make', 'sleep', 'cargo', 'go', 'ninja', 'cmake', 'ctest', 'pytest', 'cc', 'gcc', 'g++')
SHELLS = ('sh', 'bash', 'zsh', 'dash')


def is_run(command, folder):
    """Only test, measurement and build runs; never app bundles or shells without a script or -c."""
    parts = command.split()
    if not parts or '.app/' in command:
        return False
    name = os.path.basename(parts[0]).lstrip('-')
    if name in SHELLS:
        return any(not a.startswith('-') or (not a.startswith('--') and 'c' in a) for a in parts[1:])
    if parts[0].startswith(folder + os.sep) or name.startswith(('test_', 'clang')):
        return True
    if name.lower().startswith('python'):
        return folder in command
    return name in RUN_NAMES


def process_table():
    r = subprocess.run(['ps', '-axo', 'pid=,ppid=,command='], capture_output=True, text=True, timeout=20)
    d = {}
    for line in r.stdout.splitlines():
        a = line.split(None, 2)
        if len(a) == 3:
            d[int(a[0])] = (int(a[1]), a[2])
    return d


def cleanup(s):
    """Stop runs left over in task folders that nobody owns any more. Only folders this dispatcher created."""
    current = set()
    for t in s['tasks'].values():
        if t['status'] in ('work', 'ready') and t.get('dir'):
            current.add(os.path.realpath(t['dir']))
        if t['status'] == 'review' and t.get('review_dir'):
            current.add(os.path.realpath(t['review_dir']))
    stale = [f for f in (os.path.realpath(f) for f in s.get('folders', [])) if f not in current]
    here, now = {}, time.time()
    if stale:
        for pid, c in cwds().items():
            for f in stale:
                if inside(c, f):
                    here.setdefault(f, []).append(pid)
    old = s.get('stale', {})
    s['stale'] = {f: old.get(f, now) for f in here}
    table = process_table() if here else {}
    for f, pids in here.items():
        if now - s['stale'][f] < C['cleanup_grace_seconds']:
            continue
        targets = {p for p in pids if p in table and p != os.getpid() and is_run(table[p][1], f)}
        while True:  # their children belong to the run
            more = {p for p, (parent, _) in table.items() if parent in targets} - targets
            if not more:
                break
            targets |= more
        n = 0
        for p in targets:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(p, signal.SIGTERM)
                n += 1
        if n:
            log(f'WATCHDOG: stopped {n} processes in the outdated folder {Path(f).name}')


def watchdog():
    """Run every few minutes by cron or launchd: leases are checked even when no agent calls."""
    if (C['state_dir'] / 'STOP').exists():
        return
    with state() as s:
        if C['watchdog_cleanup']:
            cleanup(s)
        s['watchdog'] = time.time()


def last_edit(where):
    """Newest change to an uncommitted file in a task folder: a working agent counts as alive."""
    try:
        r = subprocess.run(['git', '-C', where, 'status', '--porcelain', '-z', '-uall', '--no-renames'],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    newest = 0
    for e in r.stdout.split('\0'):
        if len(e) > 3:
            with contextlib.suppress(OSError):
                newest = max(newest, (Path(where) / e[3:]).lstat().st_mtime)
    return min(newest, time.time())


def built(p):
    """Build products and binaries do not belong in history."""
    if any(x.endswith('.dSYM') for x in p.parts) or p.suffix in ('.o', '.a', '.so', '.dylib', '.exe', '.dll'):
        return True
    if not p.is_file():
        return False
    with open(p, 'rb') as f:
        return b'\0' in f.read(8000)


def save(k, t):
    """Snapshot a task folder as a commit without touching its index or files."""
    w = Path(t['dir'])
    head = git('rev-parse', 'HEAD', where=w)
    if subprocess.run(['git', '-C', str(w), 'rev-parse', '-q', '--verify', 'MERGE_HEAD'], capture_output=True).returncode == 0:
        return head, ['(a merge was in progress, only the last commit)']
    raw = subprocess.run(['git', '-C', str(w), 'status', '--porcelain', '-z', '-uall', '--no-renames'],
                         capture_output=True, text=True, check=True, timeout=20).stdout
    ok, rest = [], []
    for e in raw.split('\0'):
        if len(e) > 3:
            n, p = e[3:], w / e[3:]
            allowed = any(fnmatch.fnmatch(n, m) for m in TASKS[k]['files'])
            small = not p.is_symlink() and (not p.exists() or p.stat().st_size < 2_000_000)
            (ok if allowed and small and not built(p) else rest).append(n)
    if not ok:
        return head, rest
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(d, 'index'))

        def g(*a, text=None):
            return subprocess.run(['git', '-C', str(w), *a], env=env, input=text, capture_output=True,
                                  text=True, check=True, timeout=20).stdout.strip()
        g('read-tree', 'HEAD')
        g('add', '-A', '--', *ok)
        c = g('commit-tree', g('write-tree'), '-p', head,
              text=f'WIP: {k}, saved automatically when the lease expired\n\nUntested, finish before submitting.\n')
    git('branch', f"saved-{k}-{t['attempt']}-{time.time_ns()}", c)
    return c, rest


def hand_over(k, t):
    old = t.get('reason', '')
    if old.startswith('(handover)'):
        old = old.partition(' BEFORE: ')[2]
    try:
        c, rest = save(k, t)
        if c == git('rev-parse', MAIN):
            c = None
        else:
            t['commit'] = c
    except Exception as e:  # releasing a task must never fail on the snapshot
        c, rest = None, [f'(snapshot failed: {type(e).__name__})']
    note = f'Their state is in your branch ({c[:9]}, untested).' if c else 'There was no new state to save.'
    if rest:
        note += ' Not carried over: ' + ', '.join(rest) + '.'
    t['reason'] = (f"(handover) Not a rejection, {t['who']} stopped reporting. {note} "
                   f"Old folder {Path(t['dir']).name} is read-only. FIRST git merge {MAIN}, then finish."
                   + (f' BEFORE: {old}' if old else ''))
    log(f"{k} from {t['who']} handed over after the lease expired, snapshot {c[:9] if c else 'none'}")


def heartbeat(s, who):
    if who not in s['agents']:
        raise Error('unknown ID')
    s['agents'][who] = time.time()


def need(s, who, status):
    heartbeat(s, who)
    for k, t in s['tasks'].items():
        if t.get('who') == who and t['status'] == status:
            return k, t
    raise Error(f'{who} has no task in status {status}; run: next {who}')


def assign(s, who):
    for k, t in s['tasks'].items():
        if t.get('who') == who and t['status'] in ('work', 'review'):
            return k, t
    tasks = s['tasks']
    for k, t in tasks.items():
        if t['status'] == 'ready' and t.get('author') != who \
                and (not (TASKS.get(k, {}).get('review_gate') or t.get('review_gate')) or t.get('review_approved')):
            n = t.get('reviews', 0) + 1
            w = C['worktrees'] / f'wt-review-{k}-{n}'
            git('worktree', 'add', '--detach', w, t['commit'])
            s.setdefault('folders', []).append(str(w))
            t.update(status='review', who=who, reviews=n, review_dir=str(w))
            log(f'{who} ({name_of(s, who)}) reviews {k}')
            return k, t
    for k, t in tasks.items():
        if t['status'] == 'open' and k in TASKS and all(tasks.get(d, {}).get('status') == 'done' for d in TASKS[k]['needs']) \
                and not council_needed(s, k, t):
            n = t['attempt'] + 1
            w, b = C['worktrees'] / f'wt-task-{k}-{n}', f'task-{k}-{n}'
            git('worktree', 'add', w, '-b', b, t.get('commit') or MAIN)
            s.setdefault('folders', []).append(str(w))
            t.update(status='work', who=who, attempt=n, dir=str(w))
            log(f'{who} ({name_of(s, who)}) works on {k} in {w.name}')
            if t.get('rejected', 0) >= 2 and not t.get('plan'):
                qs = s.setdefault('questions', [])
                nr = max((q['nr'] for q in qs), default=0) + 1
                qs.append(dict(nr=nr, **{'from': who}, time=time.time(), answers=[], text=(
                    f"Automatic: task {k} was rejected {t['rejected']} times, {who} now makes attempt {n}. "
                    f"Last rejection: {t.get('reason', '?')[:1500]} -- Please talk this through with {who} briefly: what exactly "
                    f"is missing, what is the smallest way to get it accepted, which trap (e.g. a test that passes for the wrong "
                    f"reason) to avoid? Folder: {w}")))
                log(f'conversation {nr} started automatically for {k} (attempt {n})')
            return k, t


def show(who, k, t):
    print(f'ID {who}')
    rules = ' '.join(C['rules'])
    if t['status'] == 'work':
        print(f"TASK {k}\nFOLDER {t['dir']}\nBRIEF {TASKS[k]['brief']}\nALLOWED FILES {', '.join(TASKS[k]['files'])}")
        if t.get('reason'):
            print('LAST REJECTED: ' + t['reason'])
            print(f'On a conflict: git merge {MAIN} in FOLDER and resolve it there.')
        if t.get('plan'):
            print(t['plan'] + '\nStick to this plan; justify every departure in the commit message.')
        if rules:
            print('RULES ' + rules)
        print(f"LONG RUNS: announce them first: {CMD} time {who} MINUTES 'what runs' (up to {C['max_extension_minutes']})")
        print(f'THEN commit, then: {CMD} submit {who}')
    else:
        print(f"REVIEW {k}\nFOLDER {t['review_dir']}\nDIFF git diff {MAIN}...{t['commit']}\nBRIEF WAS {TASKS[k]['brief']}")
        if rules:
            print('RULES ' + rules)
        if t.get('plan'):
            print('COUNCIL PLAN of this task (measure the diff against it):\n' + t['plan'])
        print('Read the whole diff. Reject stubs, fake successes, special cases and anything left undone.')
        print(f"THEN {CMD} accept {who}  OR  {CMD} reject {who} 'reason'")


def next_(who=None):
    end = time.time() + WAIT
    told = False
    while True:
        if (C['state_dir'] / 'STOP').exists():
            print('END: stopped by the user')
            return
        with state() as s:
            if who:
                heartbeat(s, who)
            else:
                # Bare `next` mints an identity but assigns nothing: handing a task to an ID
                # the caller never saw strands the task on a phantom agent. Re-run with the ID.
                if sum(time.time() - x < LEASE for x in s['agents'].values()) >= MAX:
                    print('END: enough agents active, change nothing')
                    return
                who = secrets.token_hex(3)
                s['agents'][who] = time.time()
                print(f"ID {who}\nRun again with your ID to get work: {CMD} next {who}", flush=True)
                return
            if who not in s.get('names', {}) and not told:
                print(f"NAME: report your model name once (what you are called or who trained you, e.g. 'Claude Opus 5.5' or 'GPT-5'): "
                      f"{CMD} name {who} 'model name'. Your ID stays {who}.", flush=True)
            cm = None if any(t.get('who') == who and t['status'] in ('work', 'review') for t in s['tasks'].values()) else assign_council(s, who)
            if cm:
                show_council(s, who, *cm)
                return
            m = assign(s, who)
            if m:
                show(who, *m)
                return
            q = assign_help(s, who)
            if q:
                show_help(s, who, q)
                return
            v = assign_vote(s, who)
            if v:
                print(f"ID {who}\nVOTE {v['nr']}: proposal from {v['from']} ({name_of(s, v['from'])})\n"
                      f"NAME {v['name']}\nNEEDS {', '.join(v['needs']) or '-'}\nALLOWED FILES {', '.join(v['files'])}\nBRIEF {v['brief']}\n"
                      f"{VOTE_RULE}\nThen: {CMD} vote {who} {v['nr']} yes|no 'short reason'. Then: next {who}")
                return
            if all(t['status'] in ('done', 'halt') for t in s['tasks'].values()) and not any(
                    p['status'] == 'voting' for p in s.get('proposals', [])):
                print(f'ID {who}\nEND: nothing left to hand out. {PROPOSE_HINT}')
                return
        if not told:
            told = True
            print(f'Nothing free for {who} right now. Looking for up to {WAIT} s, this is not a hang.', flush=True)
        if time.time() >= end:
            print(f'ID {who}\n{PROPOSE_HINT}\nWAIT: run again right away: next {who}')
            return
        time.sleep(5)


def check_files(k, commit):
    names = git('diff', '--name-only', '--no-renames', f'{MAIN}...{commit}').splitlines()
    if not names:
        raise Error('nothing committed')
    foreign = [n for n in names if not any(fnmatch.fnmatch(n, m) for m in TASKS[k]['files'])]
    if foreign:
        raise Error('files not allowed: ' + ', '.join(foreign))


def check_tests(k, commit):
    """Cheap check before review: code changed but no test changed, while the
    task may touch tests. Opt-in through code_patterns/test_patterns."""
    if not C['code_patterns'] or not C['test_patterns']:
        return
    names = git('diff', '--name-only', '--no-renames', f'{MAIN}...{commit}').splitlines()
    code = [n for n in names if any(fnmatch.fnmatch(n, m) for m in C['code_patterns'])]
    tests = [n for n in names if any(fnmatch.fnmatch(n, m) for m in C['test_patterns'])]
    may_test = any(any(fnmatch.fnmatch(t, m) or fnmatch.fnmatch(m, t) for t in C['test_patterns'])
                   for m in TASKS[k]['files'])
    if code and may_test and not tests:
        if not re.search(r'NO-TEST:\s*\S.{19,}', git('log', '--format=%B', f'{MAIN}..{commit}')):
            raise Error('code without a test: you changed ' + ', '.join(code[:4]) + ' but no test. Write a test with '
                        'hand-derived expected values that is red without your change and green with it, and put both '
                        "runs in your report. If no sensible test exists, say why in the commit: 'NO-TEST: <reason, 20+ chars>'.")


def submit(who):
    with state() as s:
        k, t = need(s, who, 'work')
        if git('status', '--porcelain', where=t['dir']):
            raise Error('commit everything first, do not leave test output lying around')
        c = git('rev-parse', 'HEAD', where=t['dir'])
        check_files(k, c)
        check_tests(k, c)
        t.update(status='ready', commit=c, author=who, review_approved=False)
        log(f'READY {c[:9]} {k} from {who} ({name_of(s, who)})')
    print(f'SUBMITTED. Now: next {who}')


def send_back(t, reason):
    t['rejected'] += 1
    if t.get('plan'):
        t['plan_old'] = t.pop('plan')
        t.pop('council', None)
    t.update(status='halt' if t['rejected'] >= C['max_rejections'] else 'open', reason=reason)


def reject(who, *reason):
    reason = ' '.join(reason).strip()
    if not reason:
        raise Error("give a reason: reject ID 'reason'")
    with state() as s:
        k, t = need(s, who, 'review')
        send_back(t, reason)
        log(f"REJECTED {t['commit'][:9]} {k}: {reason} (now {t['status']})")
    print(f'REJECTED. Now: next {who}')


def conflict(who, files):
    """A merge conflict is not bad code and does not count towards halting."""
    names = ', '.join(files)
    with state() as s:
        k, t = need(s, who, 'review')
        t.update(status='open', reason=f'MERGE CONFLICT (not a rejection) in {names}: FIRST git merge {MAIN} in FOLDER, '
                                       'keep both sides, run the tests, commit, submit.')
        log(f"CONFLICT {t['commit'][:9]} {k}: {names} (not counted as a rejection)")
    print(f'CONFLICT, sent back without a rejection. Now: next {who}')


LIVE_DIR = C['state_dir'] / 'live'
LIVE_MARKS = re.compile(r'^(===|ok\b|ok:|FAIL|BUILD|TIMEOUT|ABORT|\d+/\d+ |.*: done$)', re.I)


def live(text, source='dispatcher'):
    """One progress line on stderr and in live/LIVE.log (tail -f it)."""
    if C['live'] == 'off':
        return
    line = f"{time.strftime('%H:%M:%S')} {source}: {text}"
    try:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LIVE_DIR / 'LIVE.log', 'a') as f:
            f.write(line + '\n')
    except OSError:
        pass
    print(line, file=sys.stderr, flush=True)


def run_one(cmd, cwd, env):
    """Run one test command. Every line goes to live/run-<name>.log; marked
    lines (or all, with live=full) and a heartbeat every 30 s to LIVE.log, so
    a long run is never silent. Returns (ok, last output)."""
    mark = re.sub(r'[^A-Za-z0-9_.-]+', '_', f'{cwd.name}-{cmd}')[:80]
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, env=env, text=True, errors='replace', bufsize=1,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    tail, seen = [''], dict(lines=0, last='')
    run_log = None
    if C['live'] != 'off':
        try:
            LIVE_DIR.mkdir(parents=True, exist_ok=True)
            run_log = open(LIVE_DIR / f'run-{mark}.log', 'w')
        except OSError:
            run_log = None

    def read():
        for line in p.stdout:
            line = line.rstrip('\n')
            seen['lines'] += 1
            seen['last'] = line[:120]
            tail[0] = (tail[0] + line + '\n')[-6000:]
            if run_log:
                run_log.write(line + '\n')
                run_log.flush()
            if C['live'] == 'full' or (C['live'] != 'off' and LIVE_MARKS.search(line)):
                live(line[:200], mark)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    start = time.time()
    live('start', mark)
    while reader.is_alive():
        reader.join(30)
        if reader.is_alive():
            if time.time() - start > C['test_timeout']:
                os.killpg(p.pid, signal.SIGKILL)
                reader.join(5)
                live(f"time limit {C['test_timeout']} s, stopped", mark)
                return False, f"time limit {C['test_timeout']} s: {cmd}"
            live(f"running for {int((time.time() - start) / 60)} min, {seen['lines']} lines, last: {seen['last']}", mark)
    p.wait()
    if run_log:
        run_log.close()
    live(f'done, exit code {p.returncode}, {int(time.time() - start)} s', mark)
    return p.returncode == 0, tail[0][-1500:]


def run_tests(w):
    env = dict(os.environ)
    env.update({k: os.path.expanduser(str(v)) for k, v in C['env'].items()})
    out = 'no tests configured'
    for t in C['tests']:
        cwd = Path(w) / t.get('cwd', '.')
        if t.get('optional') and not cwd.exists():
            continue
        ok, out = run_one(t['run'], cwd, env)
        if not ok:
            return False, out
    return True, out


def accept(who, rnd='1'):
    # One merge test at a time: parallel runs slow each other down, and the
    # second one would have to retest on the new main anyway.
    with open(C['state_dir'] / '.merge', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _accept(who, rnd)


def _accept(who, rnd='1'):
    with state() as s:
        k, t = need(s, who, 'review')
        c, w = t['commit'], t['review_dir']
        check_files(k, c)
        base = git('rev-parse', MAIN)
    try:
        git('checkout', '--detach', base, where=w)
        try:
            git('merge', '--no-ff', '-m', f'Merge {k} ({c[:9]})', c, where=w)
        except Error:
            files = git('diff', '--name-only', '--diff-filter=U', where=w).split()
            if not files:
                raise
            git('merge', '--abort', where=w)
            return conflict(who, files)
        new = git('rev-parse', 'HEAD', where=w)
        ok, out = run_tests(w)
    except Error as e:
        ok, out = False, str(e)
    again = False
    with state() as s:
        k, t = need(s, who, 'review')
        if not ok:
            send_back(t, 'merge/tests red: ' + out)
            log(f'REJECTED {c[:9]} {k}: merge/tests red')
            print(f'RED, sent back.\n{out}\nNow: next {who}')
            return
        if git('symbolic-ref', '--short', 'HEAD') != MAIN or git('status', '--porcelain', '-uno'):
            raise Error('the main checkout is not clean on the main branch, nothing merged')
        if git('rev-parse', MAIN) != base:
            if int(rnd) >= 3:
                raise Error('main moved: run accept again')
            again = True
        else:
            git('merge', '--ff-only', new)
            t['status'] = 'done'
            log(f'MERGED {c[:9]} {k}, reviewed by {who} ({name_of(s, who)}), tests green')
    if again:
        print('Another merge was faster, testing once more on the new main.', flush=True)
        return _accept(who, str(int(rnd) + 1))
    print(f'MERGED. Now: next {who}')


def ping(who):
    pending_votes = []
    with state() as s:
        heartbeat(s, who)
        for p in s.get('proposals', []):
            if p['status'] == 'voting' and p['from'] != who and who not in p['yes'] + p['no']:
                pending_votes.append(p)
    print('ok')
    for p in pending_votes:
        print(f"OPEN VOTE #{p['nr']} ({p['name']}): {p['brief']}")
        print(f"  vote: {CMD} vote {who} {p['nr']} yes|no 'reason'")
    read_answers(who, only_new=True)


COUNCIL_JOIN = 20 * 60
COUNCIL_ROUND2 = 40 * 60
COUNCIL_MAX = 2 * 3600
TALK_MAX = 8


def active_count(s):
    return sum(time.time() - x < LEASE for x in s['agents'].values())


def council_needed(s, k, t):
    after = C['council_after']
    if t.get('plan'):
        return False
    dual = TASKS.get(k, {}).get('dual') or t.get('dual')
    big = TASKS.get(k, {}).get('big') or t.get('big')
    if not dual and not big and (not after or t.get('rejected', 0) < after):
        return False
    return t.get('council') is not None or active_count(s) >= 2


def _notify(s, sender, to, text):
    ms = s.setdefault('messages', [])
    nr = max((m['nr'] for m in ms), default=0) + 1
    ms.append(dict(nr=nr, **{'from': sender}, to=to, text=text, time=time.time(), read=False))


def _rejection_reasons(k):
    try:
        lines = [x.strip() for x in C['log'].read_text().splitlines() if 'REJECTED' in x and f' {k}: ' in x]
    except OSError:
        lines = []
    return [re.sub(r'^- \d{4}-\d\d-\d\d \d\d:\d\d:\d\d ', '', x)[:600] for x in lines[-4:]]


def council_close(s, k, t):
    c = t['council']
    nm = s.get('names', {})
    rnd = 2 if any(b['round'] == 2 for b in c['posts']) else 1
    posts = [b for b in c['posts'] if b['round'] == rnd]
    if posts:
        plan = (f'COUNCIL RESULT ({len(posts)} agents, round {rnd}). What the posts agree on is binding. On a conflict take the '
                'way most of them AGREE with, otherwise the smallest one. Reviewers: if the submission departs from the plan or lacks a '
                'proof it names (a test that fails before and passes after, a change at the named place), reject it.\n')
        plan += '\n'.join(f"--- {nm.get(b['who'], '?')} ({b['who']}):\n{b['text']}" for b in posts)
    else:
        plan = 'COUNCIL without posts: nobody took part. Work normally and read the rejection reasons carefully.'
    t['plan'] = plan[:9000]
    c['done'] = True
    (C['log'].parent / f'council-{k}.md').write_text(f'# Council {k}\n\n{plan}\n')
    log(f'COUNCIL {k} done ({len(posts)} posts, round {rnd}), plan in council-{k}.md next to the log')
    _notify(s, 'council', 'human', f'Council on {k} finished ({len(posts)} posts): council-{k}.md next to the log')


def update_councils(s):
    now = time.time()
    for k, t in s['tasks'].items():
        c = t.get('council')
        if not c or c['done']:
            continue

        def posted(r):
            return {b['who'] for b in c['posts'] if b['round'] == r}
        for w in list(c['members']):
            if now - s['agents'].get(w, 0) > LEASE and w not in posted(c['round']):
                c['members'].remove(w)
        if not c['members'] and not c['posts']:
            t.pop('council')
            continue
        if now - c['start'] > COUNCIL_MAX or (now - c['start'] > COUNCIL_JOIN and len(c['members']) < 2 and c['round'] == 1):
            council_close(s, k, t)
            continue
        full = len(c['members']) >= c['size'] or (now - c['start'] > COUNCIL_JOIN and len(c['members']) >= 2)
        if c['round'] == 1 and full and posted(1) >= set(c['members']):
            c['round'] = 2
            c['r2'] = now
            for w in c['members']:
                _notify(s, 'council', w, f'COUNCIL {k}: round 2 is open, the other posts are in. Continue with: next {w}')
            log(f'COUNCIL {k} round 2')
        elif c['round'] == 2 and (posted(2) >= set(c['members']) or now - c.get('r2', now) > COUNCIL_ROUND2):
            council_close(s, k, t)


def assign_council(s, who):
    tasks = s['tasks']
    for k, t in tasks.items():
        c = t.get('council')
        if c and not c['done'] and who in c['members'] and not any(b['who'] == who and b['round'] == c['round'] for b in c['posts']):
            return k, t
    for k, t in sorted(tasks.items()):
        if t['status'] == 'open' and k in TASKS and all(tasks.get(d, {}).get('status') == 'done' for d in TASKS[k]['needs']) \
                and council_needed(s, k, t):
            c = t.get('council')
            if c is None:
                is_dual = TASKS.get(k, {}).get('dual') or t.get('dual')
                seats = 2 if is_dual else min(C['council_size'], max(2, active_count(s)))
                c = t['council'] = dict(start=time.time(), members=[], round=1, posts=[], done=False, size=seats)
                log(f"COUNCIL {k} opened ({t.get('rejected', 0)} rejections, {c['size']} seats{' [dual]' if is_dual else ''})")
            if c['round'] == 1 and who not in c['members'] and len(c['members']) < c['size']:
                c['members'].append(who)
                log(f'{who} ({name_of(s, who)}) joins council {k}')
                return k, t
    return None


def show_council(s, who, k, t):
    c = t['council']
    r = c['round']
    nm = s.get('names', {})
    print(f'ID {who}')
    print(f"COUNCIL {k}: round {r} of 2, members {len(c['members'])}/{c['size']}")
    print('RULES: advice only. Do NOT write code, create no folder or branch, commit nothing. Read (source, diffs, reports, public '
          'documentation), think, write. The other members are other agents; you see their posts in round 2.')
    print(f"TASK {k}\nBRIEF {TASKS[k]['brief']}\nALLOWED FILES {', '.join(TASKS[k]['files'])}")
    if t.get('commit'):
        print(f"LAST REJECTED STATE: git -C {REPO} diff {MAIN}...{t['commit']}")
    for g in _rejection_reasons(k):
        print('REJECTED: ' + g)
    if t.get('plan_old'):
        print('PREVIOUS COUNCIL PLAN (it was followed and the submission still failed; ask yourself why):\n' + t['plan_old'][:3000])
    if r == 1:
        print('ROUND 1 (alone, without seeing the others): write 1) the cause of the failed attempts, concrete, with evidence '
              '(file/function/rejection reason); 2) the SMALLEST way that really meets the brief, in numbered steps with files; '
              '3) traps the reviewer will find otherwise; 4) the proof (a test that fails before and passes after).')
    else:
        print('ROUND 2: the posts of the others from round 1:')
        for b in c['posts']:
            if b['round'] == 1 and b['who'] != who:
                print(f"--- {nm.get(b['who'], '?')} ({b['who']}):\n{b['text']}")
        print('Now write your FINAL position: where you agree, where you disagree (with a reason), and ONE shared plan in numbered '
              "steps. End with 'AGREE: <ID of the post whose plan you follow>' or 'OWN PLAN'.")
    print(f"POST: {CMD} council {who} 'text' (200 to 3000 characters), then: next {who}")


def council(who, *text):
    text = ' '.join(text).strip()[:3000]
    if len(text) < 200:
        raise Error("usage: council ID 'text' (at least 200 characters: cause, smallest way, traps, proof)")
    with state() as s:
        heartbeat(s, who)
        for k, t in s['tasks'].items():
            c = t.get('council')
            if c and not c['done'] and who in c['members'] and not any(b['who'] == who and b['round'] == c['round'] for b in c['posts']):
                r = c['round']
                c['posts'].append(dict(who=who, round=r, text=text, time=time.time()))
                log(f'COUNCIL {k} post round {r} from {who}: {text[:120]}')
                update_councils(s)
                print(f'Post for council {k} (round {r}) saved. Now: next {who}')
                return
    raise Error('you have no open council seat')


def assign_help(s, who):
    qs = s.get('questions', [])
    # 1. I am already helping and the asker wrote last: stay in the conversation
    for q in qs:
        if q.get('by') == who and not q.get('closed') and q['answers'] and q['answers'][-1]['by'] == q['from']:
            q['since'] = time.time()
            return q
    # 2. A new question, or one whose helper went quiet
    for q in qs:
        if q.get('closed') or q['from'] == who:
            continue
        free = not q.get('by') or time.time() - q.get('since', 0) > LEASE
        if (not q['answers'] or q.get('by')) and free:
            q.update(by=who, since=time.time())
            log(f"{who} helps with question {q['nr']}")
            return q


def show_help(s, who, q):
    print(f"ID {who}\nHELP {q['nr']} from {q['from']} ({name_of(s, q['from'])}):\n{q['text']}")
    for a in q['answers'][-6:]:
        print(f"  {a['by']} ({name_of(s, a['by'])}): {a['text'][:1500]}")
    print("A short conversation between two agents to get things moving: look it up (read only, change nothing in other "
          f"folders, no merge), then answer concretely: {CMD} answer {who} {q['nr']} 'answer'. If the asker replies, "
          f"next {who} brings you back here. Solved: done {who} {q['nr']}. At most {TALK_MAX} posts. Then: next {who}")


def post_to_talk(s, q, sender, text):
    """Store a post and deliver it to the other side as a message."""
    to = q.get('by') if sender == q['from'] else q['from']
    # delivered as a message below, so it does not show up a second time in 'answers'
    q['answers'].append(dict(by=sender, text=text, time=time.time(), read=bool(to and to != sender)))
    if to and to != sender:
        ms = s.setdefault('messages', [])
        nr = max((m['nr'] for m in ms), default=0) + 1
        ms.append(dict(nr=nr, **{'from': sender}, to=to, text=f"[conversation {q['nr']}] {text}", time=time.time(), read=False))
    if len(q['answers']) >= TALK_MAX:
        q['closed'] = True


def ask(who, *text):
    text = ' '.join(text).strip()[:4000]
    if not text:
        raise Error("usage: ask ID 'question or research request'")
    with state() as s:
        heartbeat(s, who)
        qs = s.setdefault('questions', [])
        nr = max((q['nr'] for q in qs), default=0) + 1
        qs.append(dict(nr=nr, **{'from': who}, text=text, time=time.time(), answers=[]))
    log(f'{who} asks ({nr}): {text[:120]}')
    print(f'Question {nr} posted. An idle agent will answer. See answers with: answers {who} (ping {who} shows them too). Keep working.')


def answer(who, nr, *text):
    text = ' '.join(text).strip()[:8000]
    if not text:
        raise Error("usage: answer ID NR 'answer'")
    with state() as s:
        heartbeat(s, who)
        q = next((q for q in s.get('questions', []) if str(q['nr']) == str(nr)), None)
        if not q:
            raise Error(f'no question {nr}')
        if q.get('closed'):
            raise Error(f'conversation {nr} is closed; ask a new question')
        if who != q['from']:
            q.update(by=who, since=time.time())
        post_to_talk(s, q, who, text)
        asker = q['from']
    log(f'{who} writes in conversation {nr}: {text[:120]}')
    if who == asker:
        print(f'ok, your helper gets it. Keep working; the reply arrives with your next command. Solved: done {who} {nr}')
    else:
        print(f'ok. The asker may reply; next {who} brings you back. Continue with: next {who}')


def done_talk(who, nr):
    with state() as s:
        heartbeat(s, who)
        q = next((q for q in s.get('questions', []) if str(q['nr']) == str(nr)), None)
        if not q or who not in (q['from'], q.get('by')):
            raise Error(f'conversation {nr} is not yours')
        q['closed'] = True
    log(f'conversation {nr} closed by {who}')
    print(f'ok. Continue with: next {who}')


def read_answers(who, only_new=False):
    with state() as s:
        for q in s.get('questions', []):
            if q['from'] != who:
                continue
            new = [a for a in q['answers'] if not a.get('read')]
            shown = new if only_new else q['answers']
            if not only_new and not shown:
                print(f"Question {q['nr']}: no answer yet")
            for a in shown:
                print(f"ANSWER to question {q['nr']} from {a['by']} ({name_of(s, a['by'])}):\n{a['text']}")
                a['read'] = True


def set_name(who, *model):
    model = ' '.join(model).strip()[:60]
    if not model:
        raise Error("usage: name ID 'model name'")
    with state() as s:
        if who not in s['agents']:
            raise Error(f'unknown ID {who}')
        s.setdefault('names', {})[who] = model
        heartbeat(s, who)
    log(f'{who} is {model}')
    print(f'ok, {who} = {model}. Continue with: next {who}')


PROPOSE_HINT = ("PROPOSE: if you see a useful task that is missing (from a review, a report, a test gap), propose it: "
                f"{CMD} propose ID short-name 'path/pattern*,tests/x/*' 'brief: what is wrong, what done looks like, how it is tested' "
                "[needed-task,...]. The majority of active agents decides.")
VOTE_RULE = ("Vote YES only if the task is not already covered, is clearly testable, has narrow and fitting allowed files, "
             "fits one session, and follows the project rules. Otherwise NO with a reason.")
WILDCARD = re.compile(r'[*?\[]')


def bad_pattern(f):
    """Why an allowed-files pattern from a proposal is refused, or None if it is fine."""
    if f.startswith(('/', '~')) or '\\' in f or ':' in f:
        return 'must be a relative path inside the repo'
    parts = f.split('/')
    if any(x in ('', '.', '..') for x in parts):
        return 'no empty, . or .. path segments'
    if any(x.startswith('.git') for x in parts):
        return 'git metadata is off limits'
    if WILDCARD.search(parts[0]):
        return 'must start with a literal folder or file name (no repo-wide wildcards)'
    for prot in C['protected']:
        if fnmatch.fnmatch(f, prot) or fnmatch.fnmatch(prot, f):
            return f'touches protected files ({prot})'
    return None
PROPOSAL_TTL = 3 * 3600


def update_proposals(s):
    """Decide open proposals by majority and turn accepted ones into tasks."""
    active = [w for w, x in s['agents'].items() if time.time() - x < LEASE]
    for p in s.get('proposals', []):
        if p['status'] == 'voting':
            # voters: the other active agents. With fewer of them than min_yes, all of them must agree;
            # with none, the proposal waits for another agent (or expires).
            voters = len([w for w in active if w != p['from']])
            needed = max(1, min(C['min_yes'], voters))
            yes, no = len(p['yes']), len(p['no'])
            if p['name'] in TASKS:
                p.update(status='rejected', reason='name taken meanwhile')
            elif voters and yes >= needed and yes * 2 > voters and yes > no:
                p['status'] = 'accepted'
                log(f"PROPOSAL {p['nr']} {p['name']} ACCEPTED ({yes} yes, {no} no)")
            elif (voters and no * 2 >= voters) or time.time() - p['time'] > PROPOSAL_TTL:
                p['status'] = 'rejected'
                log(f"PROPOSAL {p['nr']} {p['name']} rejected ({yes} yes, {no} no)")
        if p['status'] == 'accepted' and p['name'] not in TASKS:
            TASKS[p['name']] = dict(needs=list(p['needs']), files=list(p['files']),
                                    brief=p['brief'] + f" (Proposal {p['nr']} by {p['from']}, accepted by majority.)")


def assign_vote(s, who):
    for p in s.get('proposals', []):
        if p['status'] == 'voting' and p['from'] != who and who not in p['yes'] + p['no']:
            return p


def propose(who, name='', files='', brief='', needs=''):
    name, brief = name.strip().lower(), brief.strip()[:4000]
    files = [f.strip() for f in files.split(',') if f.strip()]
    needs = [n.strip() for n in needs.split(',') if n.strip()]
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{2,40}', name) or not files or len(brief) < 40:
        raise Error("usage: propose ID short-name 'pattern1,pattern2' 'brief (40+ characters)' [needed1,needed2]")
    bad = [f'{f} ({why})' for f in files if (why := bad_pattern(f))]
    if bad:
        raise Error('file patterns not allowed: ' + '; '.join(bad))
    with state() as s:
        if who not in s['agents']:
            raise Error(f'unknown ID {who}')
        heartbeat(s, who)
        ps = s.setdefault('proposals', [])
        if name in TASKS or any(p['name'] == name and p['status'] == 'voting' for p in ps):
            raise Error(f'{name} already exists')
        missing = [n for n in needs if n not in TASKS]
        if missing:
            raise Error('unknown needed task: ' + ', '.join(missing))
        if sum(p['status'] == 'voting' and p['from'] == who for p in ps) >= 2:
            raise Error('you already have 2 open proposals, wait for the votes')
        nr = max((p['nr'] for p in ps), default=0) + 1
        ps.append(dict(nr=nr, **{'from': who}, name=name, needs=needs, files=files, brief=brief,
                       time=time.time(), yes=[], no=[], reasons=[], status='voting'))
    log(f'{who} proposes ({nr}): {name} [{", ".join(files)}] {brief[:120]}')
    print(f'Proposal {nr} posted. Idle agents will vote. Continue with: next {who}')


def vote(who, nr, choice='', *reason):
    choice, reason = choice.strip().lower(), ' '.join(reason).strip()[:1000]
    if choice not in ('yes', 'no') or not reason:
        raise Error("usage: vote ID NR yes|no 'short reason'")
    with state() as s:
        heartbeat(s, who)
        p = next((p for p in s.get('proposals', []) if str(p['nr']) == str(nr)), None)
        if not p or p['status'] != 'voting':
            raise Error(f'no open proposal {nr}')
        if p['from'] == who or who in p['yes'] + p['no']:
            raise Error('own proposal or already voted')
        p[choice].append(who)
        p['reasons'].append(dict(by=who, vote=choice, text=reason))
        update_proposals(s)
        result = p['status']
    log(f'{who} votes {choice} on proposal {nr}: {reason[:120]}')
    print(f'ok ({result}). Continue with: next {who}')


def drop(nr, *reason):
    """For humans: drop a proposal, also an accepted one nobody has started yet."""
    with state() as s:
        p = next((p for p in s.get('proposals', []) if str(p['nr']) == str(nr)), None)
        if not p:
            raise Error(f'no proposal {nr}')
        t = s['tasks'].get(p['name'])
        if t and t['status'] != 'open':
            raise Error(f"{p['name']} is already {t['status']}")
        p['status'] = 'dropped'
        s['tasks'].pop(p['name'], None)
        TASKS.pop(p['name'], None)
    log(f"PROPOSAL {nr} dropped: {' '.join(reason)}")
    print('ok')


QUIET = ('sign', 'coordinator', 'post', 'message', 'drop', 'status', 'report', 'history', 'roadmap')


def message(sender, to, *text):
    """Direct message. sender/to: an agent ID or 'human'. Delivered on the recipient's next command."""
    text = ' '.join(text).strip()[:4000]
    if not text:
        raise Error("usage: message FROM TO 'text'  (TO = an agent ID or human)")
    with state() as s:
        for w in (sender, to):
            if w != 'human' and w not in s['agents']:
                raise Error(f'unknown ID {w}')
        if sender != 'human':
            heartbeat(s, sender)
        ms = s.setdefault('messages', [])
        nr = max((m['nr'] for m in ms), default=0) + 1
        ms.append(dict(nr=nr, **{'from': sender}, to=to, text=text, time=time.time(), read=False))
    log(f'MESSAGE {nr} {sender} -> {to}: {text[:150]}')
    print(f'Message {nr} to {to} stored, delivered on their next command.')


def post(who='human', everything=''):
    """Show messages to who (default: new ones to the human)."""
    with state() as s:
        for m in s.get('messages', []):
            if m['to'] == who and (everything or not m['read']):
                print(f"MESSAGE {m['nr']} from {m['from']} ({name_of(s, m['from'])}) "
                      f"{time.strftime('%H:%M', time.localtime(m['time']))}:\n{m['text']}")
                m['read'] = True


def deliver(who):
    try:
        with state() as s:
            new = [m for m in s.get('messages', []) if m['to'] == who and not m['read']]
            for m in new:
                m['read'] = True
    except Exception:
        return
    for m in new:
        hint = ('Then continue your work.' if m['from'] == 'council' else
                f"Reply: {CMD} message {who} {m['from']} 'reply'. Then continue your work.")
        print(f"\nMESSAGE {m['nr']} from {m['from']}:\n{m['text']}\n{hint}")


def _log_lines(hours):
    limit = time.time() - float(hours) * 3600
    if not C['log'].exists():
        return
    for line in C['log'].read_text(errors='replace').splitlines():
        m = re.match(r'- (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*)', line)
        if m:
            with contextlib.suppress(ValueError):
                if time.mktime(time.strptime(m[1], '%Y-%m-%d %H:%M:%S')) >= limit:
                    yield m[1][11:16], m[2]


IMPORTANT = ('MERGED', 'REJECTED', 'CONFLICT', 'PROPOSAL', 'MESSAGE', 'NEW ')


def history(hours='3'):
    """Important events of the last hours, without routine lines."""
    for hhmm, text in _log_lines(hours):
        if text.startswith(IMPORTANT) or ' proposes ' in text:
            print(f'{hhmm} {text[:220]}')


def report(hours='3'):
    """A ready-made status report for the human."""
    labels = dict(work='in progress', review='in review', ready='waiting for review')
    with state() as s:
        names = s.get('names', {})
        tasks = s['tasks']
        count = {}
        for t in tasks.values():
            count[t['status']] = count.get(t['status'], 0) + 1
        active = [w for w, x in s['agents'].items() if time.time() - x < LEASE]
        running = [(k, t) for k, t in tasks.items() if t['status'] in labels]
        halted = [k for k, t in tasks.items() if t['status'] == 'halt']
        waiting = [k for k, t in tasks.items() if t['status'] == 'open']
        voting = [p for p in s.get('proposals', []) if p['status'] == 'voting']
        inbox = sum(m['to'] == 'human' and not m['read'] for m in s.get('messages', []))
    merged, rejected, decided = [], {}, []
    for hhmm, text in _log_lines(hours):
        w = text.split()
        if w[0] == 'MERGED' and len(w) > 2:
            merged.append(f"{w[2].rstrip(',')} ({hhmm})")
        elif w[0] == 'REJECTED' and len(w) > 2:
            rejected[w[2].rstrip(':')] = rejected.get(w[2].rstrip(':'), 0) + 1
        elif w[0] == 'PROPOSAL' and len(w) > 3:
            decided.append(f'{w[2]} {w[3].lower()}')
    print(f'STATUS REPORT (last {hours} h), {time.strftime("%Y-%m-%d %H:%M")}')
    print(f"Tasks: {len(tasks)} total, {count.get('done', 0)} done, {count.get('work', 0)} in progress, "
          f"{count.get('review', 0) + count.get('ready', 0)} in or waiting for review, {count.get('open', 0)} open, "
          f"{count.get('halt', 0)} halted. Active agents: {len(active)} ({', '.join(sorted(set(names.get(w, w) for w in active)))})")
    if running:
        print('Running now:')
        for k, t in running:
            by = f" by {names.get(t.get('who'), t.get('who', ''))}" if t['status'] != 'ready' else ''
            attempt = f", attempt {t['attempt']}" if t.get('attempt', 0) > 1 else ''
            print(f"  {k}: {labels[t['status']]}{by}{attempt}")
    for k, t in tasks.items():
        c = t.get('council')
        if c and not c['done']:
            print(f"  {k}: council (advice before the next attempt), round {c['round']}, {len(c['members'])} members, "
                  f"{sum(b['round'] == c['round'] for b in c['posts'])} posts")
    if waiting:
        print('Open (free or waiting for needs): ' + ', '.join(waiting))
    if merged:
        print('Merged: ' + ', '.join(merged))
    if rejected:
        print('Rejected: ' + ', '.join(f'{k} ({n}x)' for k, n in rejected.items()))
    if decided or voting:
        print('Proposals: ' + '; '.join(decided + [f"{p['name']} voting ({len(p['yes'])} yes/{len(p['no'])} no)" for p in voting]))
    if halted:
        print('Halted (needs a human): ' + ', '.join(halted))
    if inbox:
        print(f'{inbox} new message(s) to the human: post')
    if C['roadmap'].exists():
        now = re.search(r'## Now\n(.*?)(\n## |\Z)', C['roadmap'].read_text(), re.S)
        if now:
            print('Roadmap, next up:\n' + now[1].strip())
    print('\nINSTRUCTIONS: summarise this for the human briefly, in their language: bullet points, most important first '
          '(progress, problems, what happens next), task names in `code`, no agent IDs, invent nothing. '
          'Details: history [hours], roadmap, post.')


def roadmap():
    """Print the roadmap file with the live status of every task it names in backticks."""
    if not C['roadmap'].exists():
        raise Error(f"no roadmap at {C['roadmap']} (set \"roadmap\" in config.json)")
    with state() as s:
        tasks = s['tasks']
    text = C['roadmap'].read_text()
    print(text)
    named = [n for n in dict.fromkeys(re.findall(r'`([A-Za-z0-9_.-]+)`', text)) if n in tasks]
    if named:
        print('Status of the tasks named above:')
        for n in named:
            print(f"  {n}: {tasks[n]['status']}")


def status():
    with state() as s:
        names = s.get('names', {})
        for k, t in s['tasks'].items():
            w = t.get('who', '-')
            print(f"{k:24} {t['status']:7} {w} {names.get(w, '') if w != '-' else ''}")
        for k, t in s['tasks'].items():
            c = t.get('council')
            if c and not c['done']:
                print(f"council {k:24} round {c['round']}, members {', '.join(c['members'])}, {len(c['posts'])} posts")
        for p in s.get('proposals', []):
            if p['status'] in ('voting', 'accepted'):
                print(f"proposal {p['nr']:<3} {p['name']:24} {p['status']:8} {len(p['yes'])} yes / {len(p['no'])} no, by {p['from']} {names.get(p['from'], '')}")
        inbox = sum(m['to'] == 'human' and not m['read'] for m in s.get('messages', []))
        if inbox:
            print(f'{inbox} new message(s) to you: post')
        print('active agents:')
        for w, x in s['agents'].items():
            if time.time() - x < LEASE:
                print(f"  {w}  {names.get(w, '(no name reported)')}")


def big(name='', value='yes'):
    """Coordinator: mark a task as big (council before the first attempt), or 'no' to undo."""
    if name not in TASKS:
        raise Error('usage: big TASK [yes|no]')
    with state() as s:
        t = s['tasks'][name]
        t['big'] = value != 'no'
        log(f"{name} {'marked big (council before the first attempt)' if t['big'] else 'no longer big'}")
    print('ok')


def _coordinator():
    p = C['state_dir'] / 'coordinator.json'
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def coordinator(who=None):
    """Show, claim or renew the coordinator role. A silent coordinator can be replaced after one lease."""
    C['state_dir'].mkdir(parents=True, exist_ok=True)
    with open(C['state_dir'] / '.coordinator.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        c = _coordinator()
        if not who:
            print(f"coordinator: {c['id']}" if c else 'no coordinator')
            return
        if c and c['id'] != who and time.time() - c['seen'] < LEASE:
            raise Error(f"{c['id']} is the coordinator")
        (C['state_dir'] / 'coordinator.json').write_text(json.dumps({'id': who, 'seen': time.time()}))
    if c.get('id') != who:
        log(f"{who} is now coordinator (before: {c.get('id', 'nobody')})")
    print(f'{who} is coordinator')


def _require_coordinator(who):
    if _coordinator().get('id') != who:
        raise Error('only the coordinator may do this (claim the role with: coordinator ID)')
    coordinator(who)


def approve_review(who, task=''):
    """Coordinator: approve a review-gated task so the next reviewer can pick it up."""
    _require_coordinator(who)
    with state() as s:
        t = s['tasks'].get(task)
        if not t or t['status'] != 'ready':
            raise Error(f'{task or "TASK"} is not waiting in ready')
        t['review_approved'] = True
    log(f'{task}: review approved by coordinator {who}')
    print(f'{task} review approved')


def release(who, task=''):
    """Coordinator: free a stale task or review, so nobody has to edit state.json by hand."""
    _require_coordinator(who)
    with state() as s:
        t = s['tasks'].get(task)
        if not t or t['status'] not in ('work', 'review'):
            raise Error(f'{task or "TASK"} is not in work or review')
        old = t.get('who')
        if t['status'] == 'work':
            hand_over(task, t)
        t['status'] = 'open' if t['status'] == 'work' else 'ready'
    log(f'{task}: released by coordinator {who} (was with {old})')
    print(f'{task} released')


def sign(who=None):
    """Sign code, config, tasks and state after a checked change. The human runs it without an ID."""
    if who:
        _require_coordinator(who)
    d = C['state_dir']
    d.mkdir(parents=True, exist_ok=True)
    key = d / '.key'
    if not key.exists():
        key.touch(mode=0o600)
        key.write_bytes(secrets.token_bytes(32))
    with open(d / '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        p = d / 'state.json'
        if not p.exists():
            p.write_text(json.dumps({'agents': {}, 'tasks': {}}))
        json.loads(p.read_text())  # never sign broken JSON
        (d / 'code.sig').write_text(_mac(_signed_code()) + '\n')
        (d / 'state.sig').write_text(_mac(p.read_bytes()) + '\n')
    log(f"signed by {who or 'human'}")
    print('signed')


COMMANDS = dict(sign=sign, release=release, approve_review=approve_review, coordinator=coordinator, time=extend, watchdog=watchdog, big=big, council=council, next=next_, submit=submit, reject=reject, accept=accept, ping=ping, status=status,
                name=set_name, ask=ask, answer=answer, answers=read_answers,
                propose=propose, vote=vote, drop=drop,
                message=message, post=post, done=done_talk, help=ask, report=report, history=history, roadmap=roadmap)

if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'next'
    failed = False
    try:
        COMMANDS[cmd](*sys.argv[2:])
    except (Error, KeyError, TypeError) as e:
        print(f'ERROR: {e}', file=sys.stderr)
        failed = True
    if len(sys.argv) > 2 and cmd not in QUIET:
        deliver(sys.argv[2])
    sys.exit(1 if failed else 0)
