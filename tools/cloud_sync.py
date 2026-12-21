"""Cloud posting plan step 2 (vault/Pipeline/Cloud posting plan.md): the laptop <-> GitHub link for the IG runner.
Stdlib + the `gh` CLI. Settings: tools/meta_upload.json "cloud".

  python tools/cloud_sync.py pull       laptop: merge the repo's output/upload/meta-log.json into the local log
  python tools/cloud_sync.py push       laptop + runner: merge the local log into the repo's copy (sha-checked PUT)
  python tools/cloud_sync.py release    laptop: the week's IG files (package json, mp4, qc json, cover) -> Release
                                        `release_tag`; only changed files go up, files no longer needed are deleted
  python tools/cloud_sync.py fetch      runner: download the Release files to their paths, check sha256, restore mtimes
  python tools/cloud_sync.py code       laptop: push changed runner files (CODE below, workflow from cloud/) to the repo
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
        '.github/workflows/ig-post.yml': 'cloud/.github/workflows/ig-post.yml'}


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
        B.download(t)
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
    if s and not dry:
        import time
        time.sleep(s)
    r = 1 if os.environ.get('RELAY_TEST') == 'true' else relay_wait(ig_slots(), dt.datetime.now(dt.timezone.utc)) if s is None else None
    if r is not None and (not dry or os.environ.get('RELAY_TEST') == 'true'):
        relay(B, r)


def arm(B, dry):
    """Laptop, every tick: a slot is near and no runner is waiting -> start one now (a direct start is instant), so the
    backup stands ready even when the laptop goes off before the slot."""
    S, t = ig_slots(), dt.datetime.now(dt.timezone.utc)
    if next_wait(S, t) is None and relay_wait(S, t) is None:
        return
    rc, out, err = B.gh('run', 'list', '-R', REPO, '-w', 'ig-post.yml', '-L', '10', '--json', 'status')
    if rc:
        raise Fail(f'run list: {err}')
    if any(r['status'] != 'completed' for r in json.loads(out)):
        return
    if dry:
        say('arm: would start the backup runner'); return
    rc, out, err = B.gh('workflow', 'run', 'ig-post.yml', '-R', REPO, '-f', 'dry=false')
    if rc:
        raise Fail(f'start: {err}')
    say('arm: backup runner started')


def main(a):
    dry = '--dry' in a
    B = Local(a[a.index('--local') + 1]) if '--local' in a else GH()
    if not isinstance(B, Local) and not REPO:
        say('cloud_sync: no repo set (meta_upload.json cloud.repo)'); return 1
    cmd = a[0] if a else 'pull'
    try:
        if cmd == 'sync':
            pull(B, dry); code(B, dry); release(B, dry)
        else:
            {'pull': pull, 'push': push, 'release': release, 'fetch': fetch, 'code': code, 'hold': hold, 'arm': arm}[cmd](B, dry)
    except Fail as x:
        say(f'cloud_sync {cmd} FAIL: {x}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
