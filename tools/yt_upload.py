"""YouTube upload (Data API v3, OAuth). Stdlib only. Settings: tools/yt_upload.json. Steps: vault/Pipeline/Posting.md.

  python tools/yt_upload.py auth                 one-time sign-in in the browser (the user signs in; token -> .secrets/yt-token.json)
  python tools/yt_upload.py test <package.json> [--ignore-qc]   upload ONE episode as PRIVATE (no publish time), then verify
  python tools/yt_upload.py queue [--dry]        upload every part that passed qc + package, scheduled (private + publishAt)
  python tools/yt_upload.py verify <piece> [--test]   read the video back from the API (status, title, playlist)
  python tools/yt_upload.py status               upload log + today's quota

Secrets: OAuth client from .secrets/yt-client.json (the JSON downloaded from Google Cloud) or YT_CLIENT_ID /
YT_CLIENT_SECRET in .env. Refresh token in .secrets/yt-token.json. Neither is ever printed.
Upload log (one entry per piece and kind, never uploads twice): output/upload/log.json. Quota per Pacific day: output/upload/quota.json.
Gate: package json status PASS, output/qc/<piece>.json result PASS for the same mp4 and newer than it, schedule in the future.
Exit 0 = ok, 1 = failed or held, 2 = quota used up for today (try after midnight Pacific), 3 = not signed in.
"""
import base64, datetime as dt, glob, hashlib, http.server, json, os, re, secrets, sys, time, urllib.error, urllib.parse, urllib.request, webbrowser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = json.load(open(os.path.join(ROOT, 'tools', 'yt_upload.json'), encoding='utf-8'))
SECRETS = os.path.join(ROOT, '.secrets')
CLIENT_FILE = os.path.join(SECRETS, 'yt-client.json')
TOKEN_FILE = os.path.join(SECRETS, 'yt-token.json')
OUT = os.path.join(ROOT, 'output', 'upload')
LOG = os.path.join(OUT, 'log.json')
QUOTA = os.path.join(OUT, 'quota.json')
API = 'https://www.googleapis.com/youtube/v3/'
UPLOAD = 'https://www.googleapis.com/upload/youtube/v3/'


class QuotaDone(Exception):
    pass


class ApiError(Exception):
    def __init__(self, code, reason, msg):
        super().__init__(f'{code} {reason}: {msg}'[:300])
        self.code, self.reason = code, reason


# ---------- small helpers ----------
def rel(p):
    return os.path.normpath(os.path.join(ROOT, p))


def jload(p, default):
    try:
        return json.load(open(p, encoding='utf-8'))
    except (OSError, ValueError):
        return default


def jsave(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + '.tmp'
    json.dump(data, open(tmp, 'w', encoding='utf-8'), indent=1, ensure_ascii=False)
    os.replace(tmp, p)


def say(msg):
    print(msg, flush=True)


def pacific_day(t=None):
    """YouTube quota resets at midnight Pacific. US DST: 2nd Sunday of March 10:00 UTC to 1st Sunday of November 09:00 UTC."""
    t = t or dt.datetime.now(dt.timezone.utc)
    y = t.year
    mar = dt.datetime(y, 3, 8, 10, tzinfo=dt.timezone.utc)
    start = mar + dt.timedelta(days=(6 - mar.weekday()) % 7)
    nov = dt.datetime(y, 11, 1, 9, tzinfo=dt.timezone.utc)
    end = nov + dt.timedelta(days=(6 - nov.weekday()) % 7)
    off = -7 if start <= t < end else -8
    return (t + dt.timedelta(hours=off)).strftime('%Y-%m-%d')


# ---------- quota ledger ----------
def quota_today():
    q = jload(QUOTA, {})
    return q, q.setdefault(pacific_day(), {'units': 0, 'uploads': 0, 'done': False})


def spend(kind, n=1):
    """Count before the call; stop before the daily limit (keep_free units stay unused)."""
    q, d = quota_today()
    Q = CFG['quota']
    if d['done']:
        raise QuotaDone('quota marked used up for this Pacific day')
    if kind == 'upload':
        if d['uploads'] + 1 > Q['uploads_per_day']:
            raise QuotaDone(f'uploads today {d["uploads"]} = limit')
        d['uploads'] += 1
    else:
        cost = Q['cost'].get(kind, Q['cost']['list']) * n
        if d['units'] + cost > Q['units_per_day'] - Q['keep_free']:
            raise QuotaDone(f'units today {d["units"]} + {cost} would pass {Q["units_per_day"] - Q["keep_free"]}')
        d['units'] += cost
    jsave(QUOTA, q)


def mark_quota_done():
    q, d = quota_today()
    d['done'] = True
    jsave(QUOTA, q)


# ---------- OAuth ----------
def client():
    c = jload(CLIENT_FILE, {})
    c = c.get('installed') or c.get('web') or {}
    cid, sec = c.get('client_id'), c.get('client_secret')
    if not cid:
        env = {}
        if os.path.exists(os.path.join(ROOT, '.env')):
            for ln in open(os.path.join(ROOT, '.env'), encoding='utf-8'):
                if '=' in ln:
                    k, v = ln.split('=', 1)
                    env[k.strip()] = v.strip().strip('"')
        cid, sec = env.get('YT_CLIENT_ID'), env.get('YT_CLIENT_SECRET')
    if not cid:
        say('no OAuth client: save the downloaded JSON as .secrets/yt-client.json (see vault/Pipeline/Posting.md)')
        sys.exit(3)
    return cid, sec


def post_form(url, data):
    req = urllib.request.Request(url, urllib.parse.urlencode(data).encode(), method='POST')
    for attempt in range(4):   # retry DNS blips (getaddrinfo failed) / net drops: 2, 4, 8 s
        try:
            return json.load(urllib.request.urlopen(req, timeout=60))
        except urllib.error.HTTPError as e:
            body = jload_bytes(e.read())
            raise ApiError(e.code, body.get('error', ''), body.get('error_description', '')) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == 3:
                raise ApiError(0, 'network', repr(e)) from None
            time.sleep(2 ** (attempt + 1))


def jload_bytes(b):
    try:
        return json.loads(b.decode('utf-8', 'replace'))
    except ValueError:
        return {}


def auth():
    cid, sec = client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(16)
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if 'code' in q or 'error' in q:
                got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write('Signed in. You can close this tab and go back to Claude.'.encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(('127.0.0.1', 0), H)
    redirect = f'http://127.0.0.1:{srv.server_port}'
    url = 'https://accounts.google.com/o/oauth2/v2/auth?' + urllib.parse.urlencode({
        'client_id': cid, 'redirect_uri': redirect, 'response_type': 'code', 'scope': CFG['scope'],
        'access_type': 'offline', 'prompt': 'consent', 'state': state,
        'code_challenge': challenge, 'code_challenge_method': 'S256'})
    say('Opening the Google sign-in page in your browser. If it does not open, paste this link into it:')
    say(url)
    webbrowser.open(url)
    srv.timeout = 600
    t0 = time.time()
    while 'code' not in got and 'error' not in got and time.time() - t0 < 600:
        srv.handle_request()
    if got.get('error') or got.get('state') != state or 'code' not in got:
        say(f'sign-in failed: {got.get("error") or "no code / state mismatch / timeout"}')
        sys.exit(3)
    tok = post_form('https://oauth2.googleapis.com/token', {
        'code': got['code'], 'client_id': cid, 'client_secret': sec or '', 'redirect_uri': redirect,
        'grant_type': 'authorization_code', 'code_verifier': verifier})
    if not tok.get('refresh_token'):
        say('Google sent no refresh token. Remove the app at myaccount.google.com/permissions and run auth again.')
        sys.exit(3)
    os.makedirs(SECRETS, exist_ok=True)
    jsave(TOKEN_FILE, {'refresh_token': tok['refresh_token'], 'scope': tok.get('scope'),
                       'saved': dt.datetime.now().isoformat(timespec='seconds')})
    say('signed in; token saved to .secrets/yt-token.json (not shown)')


_ACCESS = {}


def access_token():
    if _ACCESS.get('exp', 0) > time.time() + 60:
        return _ACCESS['tok']
    t = jload(TOKEN_FILE, {})
    if not t.get('refresh_token'):
        say('not signed in: run  python tools/yt_upload.py auth')
        sys.exit(3)
    cid, sec = client()
    try:
        r = post_form('https://oauth2.googleapis.com/token', {
            'client_id': cid, 'client_secret': sec or '', 'refresh_token': t['refresh_token'], 'grant_type': 'refresh_token'})
    except ApiError as e:
        if e.reason == 'network':       # the sign-in is fine, the line is down
            say('no internet: YouTube not reached, run again later'); sys.exit(4)
        say(f'token refresh failed ({e.reason}): run  python tools/yt_upload.py auth  again')
        sys.exit(3)
    _ACCESS.update(tok=r['access_token'], exp=time.time() + int(r.get('expires_in', 3600)))
    return _ACCESS['tok']


# ---------- API calls with retry ----------
RETRY_REASONS = {'rateLimitExceeded', 'userRateLimitExceeded', 'backendError', 'internalError'}
STOP_REASONS = {'quotaExceeded', 'uploadLimitExceeded', 'dailyLimitExceeded'}


def call(method, url, kind=None, body=None, data=None, ctype=None, headers=None, raw=False, retry=True):
    """One API request. kind = quota kind counted before the call (None = free / counted elsewhere)."""
    if kind:
        spend(kind)
    for attempt in range(CFG['max_retries']):
        h = {'Authorization': 'Bearer ' + access_token()}
        h.update(headers or {})
        payload = data
        if body is not None:
            payload = json.dumps(body).encode()
            h['Content-Type'] = 'application/json; charset=UTF-8'
        elif ctype:
            h['Content-Type'] = ctype
        req = urllib.request.Request(url, payload, headers=h, method=method)
        try:
            r = urllib.request.urlopen(req, timeout=300)
            return r if raw else jload_bytes(r.read())
        except urllib.error.HTTPError as e:
            if raw and e.code == 308:
                return e
            err = jload_bytes(e.read()).get('error', {})
            reason = (err.get('errors') or [{}])[0].get('reason', '') if isinstance(err, dict) else ''
            msg = err.get('message', '') if isinstance(err, dict) else str(err)
            if reason in STOP_REASONS:
                mark_quota_done()
                raise QuotaDone(f'{e.code} {reason}') from None
            if retry and (e.code in (500, 502, 503, 504) or reason in RETRY_REASONS):
                wait = min(2 ** attempt + secrets.randbelow(1000) / 1000, 120)
                say(f'  {e.code} {reason or ""}: retry in {wait:.0f} s')
                time.sleep(wait)
                continue
            raise ApiError(e.code, reason, msg) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if not retry:
                raise ApiError(0, 'network', repr(e)) from None
            wait = min(2 ** attempt + 1, 120)
            say(f'  network: {e!r}: retry in {wait:.0f} s')
            time.sleep(wait)
    raise ApiError(0, 'retries', f'gave up after {CFG["max_retries"]} tries: {url.split("?")[0]}')


def get(path, **params):
    return call('GET', API + path + '?' + urllib.parse.urlencode(params), kind='list')


# ---------- resumable upload ----------
def upload_video(mp4, meta_body, entry, save):
    size = os.path.getsize(mp4)
    uri = entry.get('session_uri')
    if not uri:
        spend('upload')
        r = call('POST', UPLOAD + 'videos?uploadType=resumable&part=snippet,status&notifySubscribers=false',
                 body=meta_body, raw=True,
                 headers={'X-Upload-Content-Length': str(size), 'X-Upload-Content-Type': 'video/mp4'})
        uri = r.headers['Location']
        entry.update(state='started', session_uri=uri, started=dt.datetime.now().isoformat(timespec='seconds'))
        save()  # written BEFORE any byte goes out: a crash resumes this session instead of a second insert
    chunk = CFG['chunk_mib'] * 1024 * 1024
    offset, tries = None, 0
    while True:
        try:
            if offset is None:  # ask the session where it stands (also after a crash)
                r = call('PUT', uri, data=b'', raw=True, headers={'Content-Range': f'bytes */{size}'})
            else:
                with open(mp4, 'rb') as f:
                    f.seek(offset)
                    part = f.read(chunk)
                end = offset + len(part) - 1
                r = call('PUT', uri, data=part, ctype='video/mp4', raw=True, retry=False,
                         headers={'Content-Range': f'bytes {offset}-{end}/{size}'})
        except ApiError as e:
            if e.code in (404, 410):  # session expired before the video was made: start a new one
                entry.pop('session_uri', None)
                entry['state'] = 'session_expired'
                save()
                return upload_video(mp4, meta_body, entry, save)
            tries += 1
            if tries > CFG['max_retries']:
                raise
            offset = None
            time.sleep(min(2 ** tries, 120))
            continue
        if r.status in (200, 201):
            v = jload_bytes(r.read())
            return v
        rng = r.headers.get('Range')  # 308: bytes=0-N received
        new = int(rng.split('-')[1]) + 1 if rng else 0
        if offset is not None and new <= offset:
            tries += 1
            if tries > CFG['max_retries']:
                raise ApiError(0, 'stalled', 'upload makes no progress')
        offset = new
        say(f'  {offset * 100 // size}% ({offset // 1048576}/{size // 1048576} MiB)')


# ---------- the gate ----------
def gate(pkg_path, ignore_qc=False):
    """Return (ok, reasons, pkg, mp4)."""
    pkg = jload(pkg_path, {})
    meta = pkg.get('meta', {})
    why = []
    if pkg.get('status') != 'PASS':
        why.append(f'package status {pkg.get("status")}')
    mp4 = rel(meta.get('video') or '')
    if not meta.get('video') or not os.path.isfile(mp4):
        why.append(f'video missing: {meta.get("video")}')
    name = os.path.basename(os.path.normpath(pkg.get('piece') or ''))
    qc = jload(os.path.join(ROOT, 'output', 'qc', name + '.json'), {})
    qc_why = []
    if qc.get('result') != 'PASS':
        qc_why.append(f'qc {qc.get("result") or "not run"} (output/qc/{name}.json)')
    elif rel((qc.get('mp4') or '').replace('\\', '/')) != mp4:   # qc json has Windows paths; the Linux runner needs /
        qc_why.append(f'qc checked {qc.get("mp4")}, not {meta.get("video")}')
    elif os.path.isfile(mp4) and dt.datetime.fromisoformat(qc['when']).timestamp() < os.path.getmtime(mp4):
        qc_why.append('mp4 changed after qc')
    if ignore_qc and qc_why:
        say(f'  qc not PASS, ignored for this private test: {qc_why[0]}')
    else:
        why += qc_why
    if os.path.isfile(mp4) and os.path.getmtime(pkg_path) < os.path.getmtime(mp4):   # cover frame cut from an older render
        why.append('mp4 changed after packaging (repackage: tools/package.py)')
    if not meta.get('title') or len(meta['title']) > 100:
        why.append('title missing or over 100 characters')
    if len(','.join(f'"{t}"' if ' ' in t else t for t in meta.get('tags', []))) > 500:
        why.append('tags over 500 characters')
    return not why, why, pkg, mp4


def fill_description(meta, playlist_id, next_url=None, prev_url=None):
    d = meta.get('description', '').replace('{playlist_url}', f'https://www.youtube.com/playlist?list={playlist_id}')
    lines = []
    for ln in d.split('\n'):
        if '{prev_url}' in ln:
            if not prev_url:
                continue  # part N-1 not uploaded (by hand or not yet): line dropped
            ln = ln.replace('{prev_url}', prev_url)
        if '{next_url}' in ln:
            if not next_url:
                continue  # dropped until the next part is up (backfill)
            ln = ln.replace('{next_url}', next_url)
        lines.append(ln)
    d = '\n'.join(lines)
    if '{' in d and '}' in d and re.search(r'\{[a-z_]+\}', d):
        raise ApiError(0, 'placeholder', f'description still has {re.findall(r"{[a-z_]+}", d)}')
    return d[:5000]


def ensure_playlist(name, desc, privacy, log):
    pl = log.setdefault('_playlists', {})
    if name in pl:
        return pl[name]
    token = ''
    while True:
        r = get('playlists', part='snippet', mine='true', maxResults=50, **({'pageToken': token} if token else {}))
        for it in r.get('items', []):
            if it['snippet']['title'] == name:
                pl[name] = it['id']
                return it['id']
        token = r.get('nextPageToken')
        if not token:
            break
    r = call('POST', API + 'playlists?part=snippet,status', kind='playlists.insert',
             body={'snippet': {'title': name, 'description': desc or '', 'defaultLanguage': CFG['language']},
                   'status': {'privacyStatus': privacy}})
    pl[name] = r['id']
    say(f'  playlist made: {name} ({privacy})')
    return r['id']


def wait_processed(vid):
    t0 = time.time()
    while time.time() - t0 < CFG['processing_wait_s']:
        it = (get('videos', part='processingDetails,status', id=vid).get('items') or [{}])[0]
        st = it.get('processingDetails', {}).get('processingStatus')
        if st in ('succeeded', 'failed', 'terminated') or it.get('status', {}).get('uploadStatus') in ('rejected', 'failed'):
            return st
        time.sleep(30)
    return 'timeout'


def set_thumb(vid, cover):
    if not cover or not os.path.isfile(rel(cover)):
        return 'no cover file'
    data = open(rel(cover), 'rb').read()
    if len(data) > 2 * 1024 * 1024:
        return 'cover over 2 MB'
    ctype = 'image/png' if cover.lower().endswith('.png') else 'image/jpeg'
    try:
        call('POST', UPLOAD + f'thumbnails/set?videoId={vid}', kind='thumbnails.set', data=data, ctype=ctype)
        return 'set'
    except ApiError as e:  # 403 forbidden often = channel not phone-verified (custom thumbnails off)
        return f'failed: {e}'


# ---------- one episode ----------
def upload_one(pkg_path, test=False, ignore_qc=False, dry=False):
    ok, why, pkg, mp4 = gate(pkg_path, ignore_qc=ignore_qc and test)
    piece = os.path.normpath(pkg.get('piece') or pkg_path)
    key = f'{os.path.basename(piece)}|{"test" if test else "real"}'
    meta = pkg.get('meta', {})
    if not ok:
        say(f'HOLD {key}: ' + '; '.join(why))
        return False
    log = jload(LOG, {})
    entry = log.get(key, {})
    if entry.get('video_id') and entry.get('state') == 'done':
        say(f'skip {key}: already uploaded ({entry["video_id"]})')
        return True
    publish_at = None
    if not test:
        if not CFG['audited']:
            say(f'HOLD {key}: API project not audited yet (uploads would be locked private). See Posting.md.')
            return False
        when = dt.datetime.fromisoformat(meta.get('schedule') or '1970-01-01T00:00:00+00:00')
        if when <= dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=30):
            say(f'HOLD {key}: slot {meta.get("schedule_local") or meta.get("schedule")} is past; needs a new slot (schedule step)')
            return False
        publish_at = when.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    if dry:
        say(f'ready {key}: {meta["title"]}' + (f' publishAt {publish_at}' if publish_at else ' (private, no publish time)'))
        return True

    def save():
        log[key] = entry
        jsave(LOG, log)

    name = meta.get('playlist') or ''
    pl_name = (CFG['test_playlist_prefix'] + name) if test else name
    pl_id = ensure_playlist(pl_name, meta.get('playlist_desc'), 'private' if test else CFG['playlist_privacy'], log) if name else None
    save()
    prev = prev_url(log, pkg, test)
    desc = fill_description(meta, pl_id or '', prev_url=prev)
    status = {'privacyStatus': 'private', 'selfDeclaredMadeForKids': False, 'containsSyntheticMedia': False,
              'embeddable': True, 'license': 'youtube', 'publicStatsViewable': True}
    if publish_at:
        status['publishAt'] = publish_at
    body = {'snippet': {'title': meta['title'], 'description': desc, 'tags': meta.get('tags', []),
                        'categoryId': CFG['category_id'], 'defaultLanguage': CFG['language'],
                        'defaultAudioLanguage': CFG['language']},
            'status': status}
    entry.update(piece=piece, package=os.path.relpath(pkg_path, ROOT), title=meta['title'], playlist=pl_name,
                 part=pkg.get('part'), season=pkg.get('season'), desc_template=meta.get('description'),
                 publish_at=publish_at, prev_url=prev)
    if not entry.get('video_id'):
        say(f'uploading {key}: {meta["title"]} ({os.path.getsize(mp4) // 1048576} MiB)')
        v = upload_video(mp4, body, entry, save)
        entry.update(video_id=v['id'], state='uploaded', uploaded=dt.datetime.now().isoformat(timespec='seconds'))
        entry.pop('session_uri', None)
        save()
        say(f'  video id {v["id"]}')
    vid = entry['video_id']
    if pl_id and not entry.get('playlist_item'):
        r = call('POST', API + 'playlistItems?part=snippet', kind='playlistItems.insert',
                 body={'snippet': {'playlistId': pl_id, 'resourceId': {'kind': 'youtube#video', 'videoId': vid}}})
        entry['playlist_item'] = r['id']
        save()
    if not entry.get('thumb'):
        st = wait_processed(vid)
        entry['processing'] = st
        entry['thumb'] = set_thumb(vid, meta.get('cover')) if st == 'succeeded' else f'skipped: processing {st}'
        save()
        say(f'  processing {st}; cover {entry["thumb"]}')
    if not test:
        backfill_previous(log, entry, vid, save)
    entry['state'] = 'done'
    save()
    return True


def prev_url(log, pkg, test):
    """Link of part N-1 of the same season from the upload log (same mode: test or real); None if not uploaded."""
    suf = '|test' if test else '|real'
    for k, e in log.items():
        if (k.endswith(suf) and e.get('season') == pkg.get('season') and e.get('part') == (pkg.get('part') or 0) - 1
                and e.get('video_id')):
            return f'https://youtube.com/shorts/{e["video_id"]}'
    return None


def backfill_previous(log, entry, vid, save):
    """Part N is up: put its link into part N-1's 'Next:' line (videos.update, 50 units)."""
    for k, e in log.items():
        if (k.endswith('|real') and e.get('season') == entry.get('season') and e.get('part') == (entry.get('part') or 0) - 1
                and not e.get('next_backfilled') and e.get('video_id')):
            pkg = jload(rel(e['package']), {})
            meta = pkg.get('meta', {})
            pl_id = log.get('_playlists', {}).get(e.get('playlist'), '')
            desc = fill_description(meta, pl_id, next_url=f'https://youtube.com/shorts/{vid}', prev_url=e.get('prev_url'))
            cur = (get('videos', part='snippet', id=e['video_id']).get('items') or [{}])[0].get('snippet', {})
            cur['description'] = desc
            call('PUT', API + 'videos?part=snippet', kind='videos.update', body={'id': e['video_id'], 'snippet': cur})
            e['next_backfilled'] = vid
            save()
            say(f'  backfilled Next link into {k}')


# ---------- commands ----------
def packages():
    items = []
    for p in glob.glob(os.path.join(ROOT, 'output', 'package', 's*', '*.json')):
        d = jload(p, {})
        if d.get('meta'):
            items.append((d.get('season') or 0, d.get('part') or 0, p))
    return [p for _, _, p in sorted(items)]


def verify(piece, test=False):
    log = jload(LOG, {})
    key = f'{os.path.basename(os.path.normpath(piece))}|{"test" if test else "real"}'
    e = log.get(key)
    if not e or not e.get('video_id'):
        say(f'no upload logged for {key}')
        return False
    vid = e['video_id']
    it = (get('videos', part='snippet,status,processingDetails', id=vid).get('items') or [None])[0]
    if not it:
        say(f'FAIL {key}: video {vid} not found on the channel')
        return False
    s, st = it['snippet'], it['status']
    pl_id = log.get('_playlists', {}).get(e.get('playlist'))
    in_pl = bool(pl_id and get('playlistItems', part='id', playlistId=pl_id, videoId=vid).get('items'))
    res = {'video_id': vid, 'title_ok': s['title'] == e['title'], 'title': s['title'],
           'privacy': st.get('privacyStatus'), 'publishAt': st.get('publishAt'), 'upload': st.get('uploadStatus'),
           'made_for_kids': st.get('madeForKids'), 'processing': it.get('processingDetails', {}).get('processingStatus'),
           'in_playlist': in_pl, 'playlist': e.get('playlist'),
           'problem': st.get('failureReason') or st.get('rejectionReason')}
    want_private = test or not e.get('publish_at')
    ok = (res['title_ok'] and (in_pl or not e.get('playlist')) and res['made_for_kids'] is False and not res['problem']
          and res['upload'] in ('uploaded', 'processed') and (res['privacy'] == 'private' if want_private else True))
    e['verified'] = dict(res, ok=ok, when=dt.datetime.now().isoformat(timespec='seconds'))
    log[key] = e
    jsave(LOG, log)
    say(('PASS ' if ok else 'FAIL ') + json.dumps(res, ensure_ascii=False))
    return ok


def status():
    log = jload(LOG, {})
    for k, e in log.items():
        if not k.startswith('_'):
            say(f'{k}: {e.get("state")} {e.get("video_id", "")} {e.get("title", "")} verified={e.get("verified", {}).get("ok")}')
    _, d = quota_today()
    say(f'quota {pacific_day()} (Pacific): {d["units"]} units, {d["uploads"]} uploads, used up: {d["done"]}; audited: {CFG["audited"]}')


def comments(dry=False):
    """Post pinned_comment as a channel comment ONCE on each real part that is public now (private/scheduled
    videos take no comments). Pinning has no API: the log line says to pin it in Studio. commentThreads.insert = 50 units."""
    log = jload(LOG, {})
    pk = {os.path.basename(os.path.normpath(p.get('piece') or '')): p for p in (jload(x, {}) for x in packages())}
    todo = {k: e for k, e in log.items() if k.endswith('|real') and e.get('video_id') and not e.get('comment_id')}
    if not todo:
        return True
    live = {i['id']: i['status']['privacyStatus'] for i in get('videos', part='status', id=','.join(
        e['video_id'] for e in todo.values()))['items']}
    chan = None
    for k, e in todo.items():
        text = (pk.get(k.split('|')[0]) or {}).get('meta', {}).get('pinned_comment')
        if live.get(e['video_id']) != 'public' or not text:
            continue
        if dry:
            say(f'ready comment {k}: {text!r}'); continue
        chan = chan or get('channels', part='id', mine='true')['items'][0]['id']
        r = call('POST', API + 'commentThreads?part=snippet', kind='commentThreads.insert', body={'snippet': {
            'channelId': chan, 'videoId': e['video_id'], 'topLevelComment': {'snippet': {'textOriginal': text}}}})
        e['comment_id'] = r.get('id')
        jsave(LOG, log)
        say(f'commented {k}: {text!r} -> pin it: https://studio.youtube.com/video/{e["video_id"]}/comments')
    return True


def main(a):
    cmd = a[0] if a else 'status'
    try:
        if cmd == 'auth':
            auth()
        elif cmd == 'test':
            ok = upload_one(a[1], test=True, ignore_qc='--ignore-qc' in a)
            ok = ok and verify(jload(a[1], {}).get('piece') or a[1], test=True)
            sys.exit(0 if ok else 1)
        elif cmd == 'queue':
            res = [upload_one(p, dry='--dry' in a) for p in packages()]
            sys.exit(0 if res and all(res) else 1)
        elif cmd == 'comments':
            sys.exit(0 if comments(dry='--dry' in a) else 1)
        elif cmd == 'verify':
            sys.exit(0 if verify(a[1], test='--test' in a) else 1)
        else:
            status()
    except QuotaDone as e:
        say(f'STOP: quota for {pacific_day()} (Pacific) used up: {e}. Next run after midnight Pacific.')
        sys.exit(2)
    except ApiError as e:
        say(f'FAIL: {e}')
        sys.exit(1)


if __name__ == '__main__':
    main(sys.argv[1:])
