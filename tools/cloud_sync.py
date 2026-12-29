"""Cloud posting plan step 2 (vault/Pipeline/Cloud posting plan.md): the laptop <-> GitHub link for the IG runner.
Stdlib + the `gh` CLI. Settings: tools/meta_upload.json "cloud".

  python tools/cloud_sync.py pull       laptop: merge the repo's output/upload/meta-log.json into the local log
  python tools/cloud_sync.py push       laptop + runner: merge the local log into the repo's copy (sha-checked PUT)
  python tools/cloud_sync.py release    laptop: the week's IG files (package json, mp4, qc json, cover) -> Release
                                        `release_tag`; only changed files go up, files no longer needed are deleted
  python tools/cloud_sync.py fetch      runner: download the Release files to their paths, check sha256, restore mtimes
  python tools/cloud_sync.py code       laptop: push changed runner files (CODE below, workflow from cloud/) to the repo
  python tools/cloud_sync.py arm        laptop, every tick: start the backup run for a near slot, then keep the safety alarm right
  python tools/cloud_sync.py alarm      only the safety alarm (see alarm() below)
  python tools/cloud_sync.py sync       laptop: pull + code + release (pipeline.py social step, before `queue`)
  --local DIR   test mode: a folder stands in for GitHub (DIR/repo = repo files, DIR/release = Release files)
  --dry         say what would change, change nothing

Merge rule (never twice): per log key, an entry with state done wins; else the one with more fields (further along);
a tie keeps this side's. Exit 0 = ok, 1 = failed (the laptop goes on the old way; the runner still posts).
"""
import base64, datetime as dt, hashlib, json, os, shutil, subprocess, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from yt_upload import ROOT, jload, jsave, say, packages  # noqa: E402

CFG = json.load(open(os.path.join(ROOT, 'tools', 'meta_upload.json'), encoding='utf-8'))
CL = CFG.get('cloud') or {}
LOG_REL = 'output/upload/meta-log.json'
LOG = os.path.join(ROOT, *LOG_REL.split('/'))
TAG = CL.get('release_tag', 'posting')
REPO = os.environ.get('GITHUB_REPOSITORY') or CL.get('repo', '')


class Fail(Exception):
    pass


# ---------- backends ----------
class GH:
    def gh(self, *a, data=None, timeout=300):
        try:
            r = subprocess.run(['gh', *a], input=data, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as x:
            raise Fail(f'gh {a[0]}: {x!r}')
        return r.returncode, r.stdout.decode('utf-8', 'replace'), r.stderr.decode('utf-8', 'replace')

    def get_file(self, rel):
        rc, out, err = self.gh('api', f'repos/{REPO}/contents/{rel}')
        if rc:
            if 'Not Found' in err or '404' in err:
                return None, None
            raise Fail(f'read {rel}: {err.strip()[:200]}')
        d = json.loads(out)
        return base64.b64decode(d['content']), d['sha']

    def put_file(self, rel, data, sha, msg):
        body = {'message': msg, 'content': base64.b64encode(data).decode()}
        if sha:
            body['sha'] = sha
        rc, out, err = self.gh('api', '-X', 'PUT', f'repos/{REPO}/contents/{rel}', '--input', '-',
                               data=json.dumps(body).encode())
        if rc:
            raise Fail(('conflict' if ('409' in err or 'does not match' in err) else 'write') + f' {rel}: {err.strip()[:200]}')

    def assets(self):
        rc, out, err = self.gh('release', 'view', TAG, '-R', REPO, '--json', 'assets')
        if rc:
            if 'not found' in err.lower():
                return None
            raise Fail(f'release view: {err.strip()[:200]}')
        return {a['name'] for a in json.loads(out).get('assets', [])}

    def create_release(self):
        rc, out, err = self.gh('release', 'create', TAG, '-R', REPO, '--title', 'IG posting files',
                               '--notes', 'Made by tools/cloud_sync.py release. The week\'s Reels for the IG runner.')
        if rc:
            raise Fail(f'release create: {err.strip()[:200]}')

    def upload(self, path):
        rc, out, err = self.gh('release', 'upload', TAG, path, '--clobber', '-R', REPO, timeout=3600)
        if rc:
            raise Fail(f'upload {os.path.basename(path)}: {err.strip()[:200]}')

    def delete(self, name):
        rc, out, err = self.gh('release', 'delete-asset', TAG, name, '-y', '-R', REPO)
        if rc:
            raise Fail(f'delete {name}: {err.strip()[:200]}')

    def download(self, dest):
        rc, out, err = self.gh('release', 'download', TAG, '-R', REPO, '-D', dest, '--clobber', timeout=1800)
        if rc:
            raise Fail(f'download: {err.strip()[:200]}')


class Local(GH):
    """Test stand-in for GitHub: plain folders."""
    def __init__(self, d):
        self.repo, self.rel = os.path.join(d, 'repo'), os.path.join(d, 'release')

    def get_file(self, rel):
        p = os.path.join(self.repo, rel)
        if not os.path.isfile(p):
            return None, None
        b = open(p, 'rb').read()
        return b, hashlib.sha1(b).hexdigest()

    def put_file(self, rel, data, sha, msg):
        cur = self.get_file(rel)[1]
        if cur != sha:
            raise Fail(f'conflict {rel}')
        p = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, 'wb').write(data)

    def assets(self):
        return set(os.listdir(self.rel)) if os.path.isdir(self.rel) else None

    def create_release(self):
        os.makedirs(self.rel, exist_ok=True)

    def upload(self, path):
        shutil.copy2(path, os.path.join(self.rel, os.path.basename(path)))

    def delete(self, name):
        os.remove(os.path.join(self.rel, name))

    def download(self, dest):
        for n in os.listdir(self.rel):
            shutil.copy2(os.path.join(self.rel, n), os.path.join(dest, n))


# ---------- log merge ----------
def better(a, b):
    """True when entry b should replace entry a."""
    da, db = a.get('state') == 'done', b.get('state') == 'done'
    if da != db:
        return db
    return len(b) > len(a)


def merge(mine, theirs):
    out, changed = dict(mine), []
    for k, e in theirs.items():
        if k not in out or better(out[k], e):
            if out.get(k) != e:
                changed.append(k)
            out[k] = e
    return out, changed


def pull(B, dry):
    data, _ = B.get_file(LOG_REL)
    if data is None:
        say('pull: no log in the repo yet'); return
    mine = jload(LOG, {})
    new, changed = merge(mine, json.loads(data))
    for k in changed:
        say(f'pull: {k} -> {new[k].get("state")} {new[k].get("url", "")}')
    if changed and not dry:
        jsave(LOG, new)
    if not changed:
        say('pull: up to date')


def push(B, dry):
    for i in range(4):   # the other side may write between our read and write: re-read and merge again
        data, sha = B.get_file(LOG_REL)
        theirs = json.loads(data) if data else {}
        new, changed = merge(theirs, jload(LOG, {}))
        if not changed and data is not None:
            say('push: repo log up to date'); return
        say(f'push: {", ".join(changed) or "first log"}')
        if dry:
            return
        try:
            B.put_file(LOG_REL, json.dumps(new, indent=1, ensure_ascii=False).encode('utf-8'), sha,
                       f'meta-log: {", ".join(changed)[:60] or "first"}' + (' (runner)' if os.environ.get('GITHUB_ACTIONS') else ' (laptop)'))
            return
        except Fail as x:
            if not str(x).startswith('conflict') or i == 3:
                raise
            say('push: repo log changed meanwhile, merging again')


# ---------- week files ----------
def asset_name(rel):
    return rel.replace('/', '__')


def sha256(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def week_files():
    """rel paths the runner needs: every part whose IG post is not done and whose slot is within ahead_days (and not
    older than window_h)."""
    log, now, rels = jload(LOG, {}), dt.datetime.now(dt.timezone.utc), []
    for p in packages():
        pkg = jload(p, {})
        meta = pkg.get('meta', {})
        piece = os.path.basename(os.path.normpath(pkg.get('piece') or p))
        if log.get(f'{piece}|ig', {}).get('state') == 'done' or not meta.get('schedule') or pkg.get('status') != 'PASS':
            continue
        h = (dt.datetime.fromisoformat(meta['schedule']) - now).total_seconds() / 3600
        if h > CL.get('ahead_days', 8) * 24 or -h > CFG.get('window_h', 168):
            continue
        for rel in (os.path.relpath(p, ROOT), meta.get('video'), f'output/qc/{piece}.json', meta.get('cover')):
            if rel and os.path.isfile(os.path.join(ROOT, rel)):
                rels.append(rel.replace('\\', '/'))
    return rels


def release(B, dry):
    have = B.assets()
    old = {}
    if have and 'manifest.json' in have:   # the old manifest's repo copy (cheap: no asset download)
        data, _ = B.get_file('release-manifest.json')
        old = {f['asset']: f for f in json.loads(data)['files']} if data else {}
    files = []
    for rel in week_files():
        p = os.path.join(ROOT, rel)
        st = os.stat(p)
        o = old.get(asset_name(rel), {})
        same = o.get('size') == st.st_size and abs(o.get('mtime', 0) - st.st_mtime) < 1
        files.append({'rel': rel, 'asset': asset_name(rel), 'size': st.st_size, 'mtime': st.st_mtime,
                      'sha256': o['sha256'] if same else sha256(p)})
    up = [f for f in files if old.get(f['asset'], {}).get('sha256') != f['sha256'] or f['asset'] not in (have or set())]
    gone = sorted((have or set()) - {f['asset'] for f in files} - {'manifest.json'})
    if not up and not gone and have is not None and 'manifest.json' in have:
        say(f'release: up to date ({len(files)} files)'); return
    say(f'release: {len(up)} to upload ({sum(f["size"] for f in up) // 1048576} MiB), {len(gone)} to delete, '
        f'{len(files)} in the week')
    for f in up:
        say(f'  + {f["rel"]}')
    for n in gone:
        say(f'  - {n}')
    if dry:
        return
    if have is None:
        B.create_release()
    man = json.dumps({'made': dt.datetime.now().isoformat(timespec='seconds'), 'files': files}, indent=1).encode()
    with tempfile.TemporaryDirectory() as t:
        for f in up:
            dst = os.path.join(t, f['asset'])
            shutil.copy2(os.path.join(ROOT, f['rel']), dst)
            B.upload(dst)
            os.remove(dst)
        open(os.path.join(t, 'manifest.json'), 'wb').write(man)
        B.upload(os.path.join(t, 'manifest.json'))
    for n in gone:
        B.delete(n)
    _, sha = B.get_file('release-manifest.json')
    B.put_file('release-manifest.json', man, sha, 'release manifest (laptop)')


# repo path -> laptop path: what the runner needs (the project folder itself is never a git repo)
CODE = {'tools/meta_upload.py': 'tools/meta_upload.py', 'tools/meta_upload.json': 'tools/meta_upload.json',
        'tools/yt_upload.py': 'tools/yt_upload.py', 'tools/yt_upload.json': 'tools/yt_upload.json',
        'tools/cloud_sync.py': 'tools/cloud_sync.py', 'README.md': 'cloud/README.md', '.gitignore': 'cloud/.gitignore',
        '.github/workflows/ig-post.yml': 'cloud/.github/workflows/ig-post.yml',
        '.github/workflows/ig-slot.yml': 'cloud/.github/workflows/ig-slot.yml'}


def code(B, dry):
    """Push changed runner files to the repo (git blob sha compare: one GET per file)."""
    n = 0
    for rel, src in CODE.items():
        data = open(os.path.join(ROOT, *src.split('/')), 'rb').read()
        cur, sha = B.get_file(rel)
        if cur == data:
            continue
        say(f'code: {rel}' + (' (new)' if cur is None else ''))
        n += 1
        if not dry:
            B.put_file(rel, data, sha, f'{rel} (laptop)')
    if not n:
        say('code: up to date')


def fetch(B, dry):
    with tempfile.TemporaryDirectory() as t:
        for i in range(5):                         # one bad download must not cost the day's Reel (2026-12-29)
            try:
                B.download(t); break
            except Exception as x:
                if i == 4:
                    raise
                say(f'fetch: try {i + 1} failed ({str(x)[:120]}), again in {30 * (i + 1)} s')
                time.sleep(30 * (i + 1))
        man = json.load(open(os.path.join(t, 'manifest.json'), encoding='utf-8'))
        bad = 0
        for f in man['files']:
            src, dst = os.path.join(t, f['asset']), os.path.join(ROOT, *f['rel'].split('/'))
            if not os.path.isfile(src) or sha256(src) != f['sha256']:
                say(f'fetch: BAD {f["rel"]} (missing or sha256 differs)'); bad += 1; continue
            if dry:
                say(f'fetch: ok {f["rel"]}'); continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            os.utime(dst, (f['mtime'], f['mtime']))   # gate() compares mtimes: keep the laptop's
        say(f'fetch: {len(man["files"]) - bad} files placed, {bad} bad (manifest {man.get("made")})')
        if bad:
            raise Fail(f'{bad} files bad')


HOLD_MAX_H, PREP_MIN = 4.4, 60      # a GitHub job may run 6 h: hold + prep + publish must fit


def next_wait(slots, now):
    """Seconds to wait before the Reel is prepped; 0 = one is due now; None = too far away (a later run takes it)."""
    if not slots:
        return None
    s = (min(slots) - now).total_seconds() - PREP_MIN * 60
    return 0 if s <= 0 else s if s <= HOLD_MAX_H * 3600 else None


RELAY_H = 10     # further off than one job can wait: the run sleeps, then starts the next run (one relay a day at most)


def relay_wait(slots, now):
    """Seconds to sleep before handing over to a new run; None = no relay needed. Pure."""
    if not slots or next_wait(slots, now) is not None:
        return None
    s = (min(slots) - now).total_seconds() - (HOLD_MAX_H * 60 + PREP_MIN - 10) * 60   # 10 min inside the next run's reach
    return s if (min(slots) - now).total_seconds() <= RELAY_H * 3600 else None


def relay(B, s):
    import time
    say(f'hold: slot too far for one job, sleeping {s / 60:.0f} min, then starting the next run')
    time.sleep(s)
    rc, out, err = B.gh('workflow', 'run', 'ig-post.yml', '-R', REPO, '-f', 'dry=' + os.environ.get('RELAY_DRY', 'false'))
    if rc:
        raise Fail(f'relay: {err.strip()[:200]}')
    say('hold: next run started')


def ig_slots():
    if os.environ.get('SLOT_IN_MIN'):            # workflow test: a pretend slot that many minutes from the start of the run
        return [dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=float(os.environ['SLOT_IN_MIN']) + PREP_MIN)]
    log, out = jload(LOG, {}), []
    for p in packages():
        pkg = jload(p, {})
        s = pkg.get('meta', {}).get('schedule')
        piece = os.path.basename(os.path.normpath(pkg.get('piece') or p))
        if s and pkg.get('status') == 'PASS' and log.get(f'{piece}|ig', {}).get('state') != 'done':
            t = dt.datetime.fromisoformat(s)
            if (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 3600 <= CFG.get('window_h', 168):
                out.append(t)
    return out


def hold(B, dry):
    """Runner: started hours early (GitHub starts timers up to 5 h late), it sleeps here until PREP_MIN before the slot."""
    s = next_wait(ig_slots(), dt.datetime.now(dt.timezone.utc))
    say('hold: nothing due in this window' if s is None else f'hold: waiting {s / 60:.0f} min')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
            f.write(f'go={"no" if s is None else "yes"}\n')
    test = bool(os.environ.get('SLOT_IN_MIN'))
    if s is not None and not dry:
        for d in {t.astimezone(PKT).date() for t in ig_slots() if (t - dt.datetime.now(dt.timezone.utc)).total_seconds() > 0}:
            ntfy_drop(d)                         # this run stands ready: the safety alarm for today is not needed
    if s and (not dry or test):
        import time
        time.sleep(s)
        say(f'hold: awake at {dt.datetime.now(PKT):%I:%M:%S %p} PKT, ready for the slot')
    r = 1 if os.environ.get('RELAY_TEST') == 'true' else relay_wait(ig_slots(), dt.datetime.now(dt.timezone.utc)) if s is None else None
    if r is not None and (not dry or os.environ.get('RELAY_TEST') == 'true'):
        relay(B, r)


# ---------- safety alarm (2026-12-21) ----------
# The phone alert that comes when the laptop AND GitHub are both silent. ntfy.sh keeps a delayed message on ITS server
# (up to 3 days) and sends it at the set time unless it is taken back. So: every tick the laptop sets one alert per
# Instagram slot of the next days, ALARM_MIN before the slot, and takes it back only when it has SEEN a real backup run
# waiting on GitHub. Laptop off + no GitHub timer = nobody takes it back = the phone rings while there is time to press
# "Run workflow". The runner takes it back too when the repo secret NTFY_TOPIC is set (the user sets it).
PKT = dt.timezone(dt.timedelta(hours=5))
ALARM_MIN, ALARM_AHEAD_H = 90, 70               # ntfy takes at most 3 days
ALARMS = os.path.join(ROOT, 'output', 'upload', 'ig-alarms.json')


def topic():
    if os.environ.get('GITHUB_ACTIONS'):
        return os.environ.get('NTFY_TOPIC', ''), 'https://ntfy.sh'
    import notify
    e = notify.env()
    return e.get('NTFY_TOPIC', ''), e.get('NTFY_SERVER', 'https://ntfy.sh').rstrip('/')


def ntfy(method, path='', data=None, headers=None):
    import urllib.request
    t, srv = topic()
    if not t:
        return False
    for i in range(3):
        try:
            urllib.request.urlopen(urllib.request.Request(f'{srv}/{t}{path}', data=data, headers=headers or {}, method=method), timeout=20).read()
            return True
        except Exception as x:                   # never print the address: the topic is private
            err = type(x).__name__
            import time
            time.sleep(3 * (i + 1))
    say(f'alarm: ntfy did not answer ({err})')
    return False


def ntfy_drop(day):
    """Take the alarm back, then look on the server that it is gone (a DELETE seconds after the POST can miss it)."""
    import time, urllib.request
    sid = f'ig-{day:%Y%m%d}'
    t, srv = topic()
    for i in range(4):
        if not ntfy('DELETE', f'/{sid}'):
            return False
        time.sleep(2 * (i + 1))
        try:
            ls = urllib.request.urlopen(f'{srv}/{t}/json?poll=1&scheduled=1', timeout=20).read().decode().splitlines()
        except Exception as x:
            say(f'alarm: could not look ({type(x).__name__})'); continue
        if not any(j.get('sequence_id') == sid and j['event'] == 'message' and j['time'] > time.time() for j in map(json.loads, ls)):
            return True
    say('alarm: still on the server after 4 tries')
    return False


def ntfy_set(slot, at):
    url = f'https://github.com/{REPO}/actions/workflows/ig-post.yml'
    return ntfy('POST', '', (f'Nobody is ready to post the {slot.astimezone(PKT):%I:%M %p} Reel: the laptop is silent and has seen no '
                             'GitHub run. Turn the laptop on, or tap this, press "Run workflow", untick "Dry run" and press the '
                             'green button. A run that is already in progress there means all is fine.').encode(),
                {'Title': 'Instagram: no backup is ready tonight', 'Priority': 'urgent', 'Tags': 'rotating_light',
                 'X-Sequence-ID': f'ig-{slot.astimezone(PKT):%Y%m%d}', 'Delay': str(int(at.timestamp())), 'Click': url})


def alarm_plan(slots, now, ready, have, waiting=()):
    """What to do with each slot's alarm. Pure. ready: a real backup run is waiting now. have: {day: 'set'|'off'} from the
    last look. waiting: slots that have their own waiting run (ig-slot.yml). -> [(slot, 'set'|'off'|'now')]; 'now' = the alarm time has passed and nobody is ready."""
    out = []
    for t in sorted(slots):
        left, day = (t - now).total_seconds() / 60, f'{t.astimezone(PKT):%Y%m%d}'
        if left <= 0 or left > ALARM_AHEAD_H * 60:
            continue
        covered = t in waiting or ready and (next_wait([t], now) is not None or relay_wait([t], now) is not None)
        want = 'off' if covered else 'set' if left > ALARM_MIN + 1 else 'now'
        if have.get(day) != want:
            out.append((t, want))
    return out


def run_ready(B):
    """A real (not dry) backup run is running or queued."""
    rc, out, err = B.gh('run', 'list', '-R', REPO, '-w', 'ig-post.yml', '-L', '15', '--json', 'status,displayTitle')
    if rc:
        raise Fail(f'run list: {err.strip()[:200]}')
    return any(r['status'] != 'completed' and 'dry' not in r['displayTitle'] for r in json.loads(out))


def alarm(B, dry, ready=None):
    have = jload(ALARMS, {})
    if ready is None:
        try:
            ready = run_ready(B)
        except Fail as x:                        # GitHub does not answer: not seen = not ready
            say(f'alarm: {x}'); ready = False
    try:
        titles = slot_runs(B)
        waiting = {t for p, t in slot_parts() if slot_title(p, t) in titles}
    except Fail as x:
        say(f'alarm: {x}'); waiting = set()
    for t, what in alarm_plan(ig_slots(), dt.datetime.now(dt.timezone.utc), ready, have, waiting):
        day = t.astimezone(PKT)
        say(f'alarm: {day:%d %b} ' + {'set': f'set for {(t - dt.timedelta(minutes=ALARM_MIN)).astimezone(PKT):%I:%M %p}',
                                      'off': 'taken back, a backup run is waiting', 'now': 'no backup run yet, sent now'}[what])
        if dry:
            continue
        if what == 'now':
            import notify
            ok = {'ntfy', 'repair'} & set(notify.send('Instagram: no backup run', f'The {day:%I:%M %p} Reel has no GitHub backup run yet. The laptop is on and posts it itself.',
                                       key=f'igalarm-{day:%Y%m%d}', urgent=True))
        else:
            ok = ntfy_drop(day) if what == 'off' else ntfy_set(t, t - dt.timedelta(minutes=ALARM_MIN))
        if ok:
            have[f'{day:%Y%m%d}'] = what
    if not dry:
        jsave(ALARMS, {k: v for k, v in have.items() if k >= f'{dt.datetime.now(PKT) - dt.timedelta(days=2):%Y%m%d}'})


SLOT_WAKE_MIN = 50   # the waiting run wakes this long before the slot (the queue step then waits to the second)


def slot_runs(B):
    """Titles of the ig-slot runs that wait or run on GitHub now."""
    rc, out, err = B.gh('run', 'list', '-R', REPO, '-w', 'ig-slot.yml', '-L', '60', '--json', 'status,displayTitle')
    if rc:
        raise Fail(f'slot list: {err.strip()[:200]}')
    return {r['displayTitle'] for r in json.loads(out) if r['status'] != 'completed'}


def slot_parts():
    """[(piece, slot)] of every Reel still to come within ahead_days (GitHub waits at most 30 days)."""
    log, now, out = jload(LOG, {}), dt.datetime.now(dt.timezone.utc), []
    for p in packages():
        pkg = jload(p, {})
        s = pkg.get('meta', {}).get('schedule')
        piece = os.path.basename(os.path.normpath(pkg.get('piece') or p))
        if s and pkg.get('status') == 'PASS' and log.get(f'{piece}|ig', {}).get('state') != 'done':
            t = dt.datetime.fromisoformat(s)
            if now < t <= now + dt.timedelta(days=CL.get('ahead_days', 8)):
                out.append((piece, t))
    return sorted(out, key=lambda x: x[1])


def slot_title(piece, t):
    return f'ig-slot {piece} {t.astimezone(PKT):%Y-%m-%d %H:%M}'


def slots(B, dry):
    """Laptop: one waiting GitHub run per Reel (environment wait timer), started as soon as the Reel is packaged."""
    import time
    want = [(p, t) for p, t in slot_parts()]
    have = slot_runs(B)
    todo = [(p, t) for p, t in want if slot_title(p, t) not in have]
    if not todo:
        say(f'slots: up to date ({len(want)} Reels wait on GitHub)'); return
    for piece, t in todo:
        left = (t - dt.datetime.now(dt.timezone.utc)).total_seconds() / 60 - SLOT_WAKE_MIN
        env = f'slot-{piece}'
        if dry:
            say(f'slots: would hand over {slot_title(piece, t)}, wait {max(1, int(left))} min'); continue
        rc, out, err = B.gh('api', '-X', 'PUT', f'repos/{REPO}/environments/{env}', '--input', '-',
                            data=json.dumps({'wait_timer': min(43200, max(1, int(left)))}).encode())
        if rc:
            raise Fail(f'slots environment: {err.strip()[:200]}')
        rc, out, err = B.gh('workflow', 'run', 'ig-slot.yml', '-R', REPO, '-f', f'env={env}', '-f', 'key=' + slot_title(piece, t)[8:])
        if rc:
            raise Fail(f'slots start: {err.strip()[:200]}')
    if dry:
        return
    for _ in range(12):
        time.sleep(4)
        have = slot_runs(B)
        miss = [slot_title(p, t) for p, t in want if slot_title(p, t) not in have]
        if not miss:
            break
    for piece, t in todo:
        if slot_title(piece, t) not in miss:
            say(f'slots: {slot_title(piece, t)[8:]} waits on GitHub')
    if miss:
        raise Fail('slots not on the list: ' + ', '.join(miss))


def arm(B, dry):
    """Laptop, every tick: a slot is near and no runner is waiting -> start one now (a direct start is instant), so the
    backup stands ready even when the laptop goes off before the slot. Then the safety alarm, by what GitHub really shows."""
    S, t = ig_slots(), dt.datetime.now(dt.timezone.utc)
    ready = None
    try:
        near = next_wait(S, t) is not None or relay_wait(S, t) is not None
        ready = run_ready(B)
        if not ready and S:                      # the next Reel has its own waiting run (ig-slot.yml): no second one needed
            have, nxt = slot_runs(B), [x for x in slot_parts()][:1]
            ready = bool(nxt) and slot_title(*nxt[0]) in have
        if near and not ready:
            if dry:
                say('arm: would start the backup runner')
            else:
                rc, out, err = B.gh('workflow', 'run', 'ig-post.yml', '-R', REPO, '-f', 'dry=false')
                if rc:
                    raise Fail(f'start: {err.strip()[:200]}')
                import time
                for _ in range(12):              # "started" only when GitHub lists the run
                    time.sleep(5)
                    ready = run_ready(B)
                    if ready:
                        break
                say('arm: backup runner started' if ready else 'arm: FAIL backup runner was asked for but is not on the list')
    finally:
        alarm(B, dry, ready=bool(ready))         # also when GitHub is down: the alarm stays set


def main(a):
    dry = '--dry' in a
    B = Local(a[a.index('--local') + 1]) if '--local' in a else GH()
    if not isinstance(B, Local) and not REPO:
        say('cloud_sync: no repo set (meta_upload.json cloud.repo)'); return 1
    cmd = a[0] if a else 'pull'
    try:
        if cmd == 'sync':
            pull(B, dry); code(B, dry); release(B, dry); slots(B, dry)
        else:
            {'pull': pull, 'push': push, 'release': release, 'fetch': fetch, 'code': code, 'hold': hold, 'arm': arm, 'slots': slots, 'alarm': alarm}[cmd](B, dry)
    except Fail as x:
        say(f'cloud_sync {cmd} FAIL: {x}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
