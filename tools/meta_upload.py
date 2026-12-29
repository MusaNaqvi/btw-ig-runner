"""Instagram + Facebook Page Reels upload (Graph API, local file, resumable rupload). Stdlib only.
Settings: tools/meta_upload.json. Notes: vault/Pipeline/Posting.md, vault/Pipeline/Instagram API setup.md.

  python tools/meta_upload.py check                         token, permissions, IG quota, Page token
  python tools/meta_upload.py post <package.json> [--ig] [--fb] [--dry]   post ONE part now (default: all platforms)
  python tools/meta_upload.py queue [--dry] [--ig|--fb] [--wait-slot]   post every part whose slot is due (see window_h);
        FB goes up fb_schedule_days ahead as SCHEDULED (Facebook publishes it); --wait-slot = GitHub runner, sleeps to the slot
        cloud.ig true = GitHub posts Instagram at the slot; the laptop is the backup, grace_h later (vault/Pipeline/Cloud posting plan.md)
  python tools/meta_upload.py comments [--dry]              first comment (pinned_comment + missing music credit) once per post
  python tools/meta_upload.py status                        log

Secrets from .env: IG_TOKEN (user token: instagram_basic, instagram_content_publish, pages_read_engagement,
pages_show_list; + pages_manage_posts for FB), IG_USER_ID, FB_PAGE_ID. Never printed.
Gate: the same as yt_upload.py (package PASS, qc PASS for the same mp4, package newer than mp4).
Order: part N goes up on a platform only after part N-1 is up there.
Never twice: output/upload/meta-log.json, one entry per piece|ig / piece|fb; the container / video id is saved
before the upload, and a lost publish reply is checked against the API before trying again.
Exit 0 = ok, 1 = failed or held, 3 = token or permission problem.
"""
import datetime as dt, glob, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from yt_upload import ROOT, gate, jload, jsave, say, packages  # noqa: E402

CFG = json.load(open(os.path.join(ROOT, 'tools', 'meta_upload.json'), encoding='utf-8'))
LOG = os.path.join(ROOT, 'output', 'upload', 'meta-log.json')
G = f'https://graph.facebook.com/{CFG["graph"]}/'
NEED_IG = {'instagram_basic', 'instagram_content_publish', 'pages_read_engagement', 'pages_show_list'}
NEED_FB = {'pages_manage_posts', 'pages_read_engagement', 'pages_show_list'}


class MetaError(Exception):
    def __init__(self, code, msg, auth=False):
        super().__init__(f'{code}: {msg}'[:300])
        self.code, self.auth = code, auth


def env():
    """Keys from .env; on the GitHub runner (no .env) from the job's secrets in os.environ."""
    d = {}
    p = os.path.join(ROOT, '.env')
    if not os.path.isfile(p):
        return {k: os.environ[k] for k in ('IG_TOKEN', 'IG_USER_ID', 'FB_PAGE_ID') if os.environ.get(k)}
    for ln in open(p, encoding='utf-8'):
        if '=' in ln and not ln.lstrip().startswith('#'):
            k, v = ln.strip().split('=', 1)
            d[k.strip()] = v.strip().strip('"\'')
    return d


ENV = env()
TOKEN = ENV.get('IG_TOKEN', '')
IG_ID = ENV.get('IG_USER_ID', '')
PAGE_ID = CFG.get('fb_page_id') or ENV.get('FB_PAGE_ID', '')
IN_CLOUD = os.environ.get('GITHUB_ACTIONS') == 'true'      # the GitHub Actions IG runner (Cloud posting plan step 2)
CLOUD = CFG.get('cloud') or {}


def cloud_checkpoint():
    """Runner only: push meta-log.json to the repo now (container made, before the wait), so the laptop sees it."""
    if IN_CLOUD:
        import subprocess
        try:
            subprocess.run([sys.executable, os.path.join(ROOT, 'tools', 'cloud_sync.py'), 'push'], timeout=120)
        except Exception as x:   # never stop a post for this
            say(f'  checkpoint push failed: {x!r}')


def req(method, url, params=None, token=None, data=None, headers=None, timeout=300, net_tries=None):
    """Graph call with retry on 5xx / transient errors. Token goes in the body or header, never in a printed URL."""
    params = dict(params or {})
    if token and not headers:
        params['access_token'] = token
    body = data
    if method == 'GET':
        url += ('&' if '?' in url else '?') + urllib.parse.urlencode(params)
    elif data is None:
        body = urllib.parse.urlencode(params).encode()
    for i in range(CFG['max_retries'] + 1):
        r = urllib.request.Request(url, data=None if method == 'GET' else body, method=method, headers=headers or {})
        try:
            return json.load(urllib.request.urlopen(r, timeout=timeout))
        except urllib.error.HTTPError as e:
            try:
                rep = json.loads(e.read())            # not `body`: a retry must send the request again
                err = rep.get('error') or {'message': (rep.get('debug_info') or {}).get('type')}   # rupload replies use debug_info
            except ValueError:
                err = {}
            transient = e.code >= 500 or err.get('is_transient') or err.get('code') in (1, 2, 4, 17, 32, 613)
            if transient and i < CFG['max_retries']:
                time.sleep(min(2 ** i, 120))
                continue
            auth = err.get('code') in (10, 190, 200) or 200 <= (err.get('code') or 0) < 300
            raise MetaError(f'{e.code}/{err.get("code")}/{err.get("error_subcode")}', err.get('message') or e.reason, auth)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if i < (CFG['max_retries'] if net_tries is None else net_tries):
                time.sleep(min(2 ** i, 120))
                continue
            raise MetaError('net', str(e))


def g(path, **p):
    return req('GET', G + path, p, TOKEN)


def page_token():
    global PAGE_ID
    if not PAGE_ID:   # no id set: take the Page the token was granted (me/accounts), by name if several
        pages = g('me/accounts', fields='id,name,access_token').get('data', [])
        pick = [p for p in pages if p.get('name') == CFG.get('fb_page_name')] or pages[:1]
        if not pick:   # me/accounts is often empty (2026-12-11 gotcha): Page id from the token's granular scopes
            gs = g('debug_token', input_token=TOKEN).get('data', {}).get('granular_scopes', [])
            ids = [i for s in gs if s.get('scope') == 'pages_manage_posts' for i in s.get('target_ids', [])]
            for i in ids:
                p = g(i, fields='id,name,access_token')
                if p.get('access_token'):
                    PAGE_ID = p['id']
                    return p['access_token']
            raise MetaError('perm', 'token has no Page: re-make IG_TOKEN with pages_manage_posts and tick the Page', auth=True)
        PAGE_ID = pick[0]['id']
        return pick[0]['access_token']
    t = g(PAGE_ID, fields='access_token').get('access_token')
    if not t:
        raise MetaError('perm', 'no Page token: re-make IG_TOKEN with pages_manage_posts and tick the Page', auth=True)
    return t


def caption(meta, kind):
    """IG/FB text: ig_caption (fallback description). Lines with a link placeholder are dropped (links are not
    clickable in Reels captions); any other placeholder left = refuse."""
    text = meta.get('ig_caption') or meta.get('description') or ''
    lines = [ln for ln in text.split('\n') if not re.search(r'\{(next|prev|playlist)_url\}', ln)]
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
    left = re.findall(r'\{[a-z_]+\}', text)
    if left:
        raise MetaError('placeholder', f'{kind} caption still has {left}')
    return text[:2200]


def wait(fn, done, bad, max_s=None):
    t0 = time.time()
    while time.time() - t0 < (max_s or CFG['poll_max_s']):
        try:
            s = fn()
        except MetaError as x:                   # hourly call limit (code 4): the file is still processing, look again later
            if '/4/' not in str(x):
                raise
            time.sleep(60)
            continue
        if s in done:
            return s
        if s in bad:
            raise MetaError('processing', f'state {s}')
        time.sleep(CFG['poll_s'])
    raise MetaError('processing', 'timed out')


def rupload(url, mp4, tok):
    size = os.path.getsize(mp4)
    data = open(mp4, 'rb').read()
    for i in range(4):   # IG rupload answers 400 right after the container is made (seen 2026-12-16); a retry works
        try:
            return req('POST', url, data=data, headers={'Authorization': f'OAuth {tok}', 'offset': '0',
                                                        'file_size': str(size), 'Content-Type': 'application/octet-stream'},
                       timeout=120, net_tries=0)     # Meta may never answer (LL6 2026-12-21): the container state tells
        except MetaError as e:
            if not str(e).startswith('400') or 'ProcessingFailedError' in str(e) or i == 3:
                raise
            time.sleep(10 * (i + 1))


def until_slot(slot, e, save, force=False):
    """Same-minute go-live (2026-12-17): True once the slot has come. Sleeps up to golive_wait_s for it (the 6:57 PM
    task); further off = False (prepped, a later run publishes)."""
    ahead = (slot - dt.datetime.now(dt.timezone.utc)).total_seconds()
    if ahead <= 0:
        return True
    if ahead > CFG.get('golive_wait_s', 600) and not force:
        e['prepped'] = True
        save()
        say(f'  prepped, goes live {slot.astimezone().strftime("%I:%M %p")}')
        return False
    cloud_checkpoint()
    say(f'  waiting {ahead:.0f} s for the slot {slot.astimezone().strftime("%I:%M:%S %p")}')
    time.sleep(max(0.0, (slot - dt.datetime.now(dt.timezone.utc)).total_seconds()))
    return True


# ---------- covers (designed jpg from package.py, 1080x1920) ----------
def multipart(url, fields, path, tok):
    import uuid
    b = uuid.uuid4().hex
    body = b''.join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
    body += (f'--{b}\r\nContent-Disposition: form-data; name="source"; filename="cover.jpg"\r\n'
             f'Content-Type: image/jpeg\r\n\r\n').encode() + open(path, 'rb').read() + f'\r\n--{b}--\r\n'.encode()
    return req('POST', url, data=body, headers={'Content-Type': f'multipart/form-data; boundary={b}',
                                                 'Authorization': f'Bearer {tok}'})


def cover_file(meta):
    c = meta.get('cover')
    return os.path.join(ROOT, c) if c and os.path.isfile(os.path.join(ROOT, c)) else None


def ig_cover_url(meta, e):
    """IG cover_url needs a public JPEG: the cover goes up as an UNPUBLISHED Page photo (never shown on the Page) and
    its fbcdn link is used (2026-12-18, tested: container FINISHED). None = no cover (post still goes, frame cover)."""
    f = cover_file(meta)
    if not f:
        return None
    try:
        tok = page_token()
        if not e.get('cover_photo'):
            e['cover_photo'] = multipart(G + f'{PAGE_ID}/photos', {'published': 'false'}, f, tok)['id']
        imgs = req('GET', G + e['cover_photo'], {'fields': 'images'}, tok).get('images', [])
        return max(imgs, key=lambda i: i['width'])['source'] if imgs else None
    except MetaError as x:
        say(f'  ig cover skipped: {x}')
        return None


def fb_cover(meta, e, save, tok):
    """FB Page Reel cover: /{video}/thumbnails with is_preferred (2026-12-18, tested on LL1/LL2)."""
    f = cover_file(meta)
    if e.get('cover_set') or not f:
        return
    try:
        multipart(G + f'{e["video_id"]}/thumbnails', {'is_preferred': 'true'}, f, tok)
        e['cover_set'] = True
        save()
        say('  fb cover set')
    except MetaError as x:
        say(f'  fb cover skipped: {x}')


# ---------- Instagram ----------
def ig_copy(mp4):
    """IG fallback: a 720x1280 yuv420p copy, used only when Meta refuses the 1080p file (2026-12-18). Meta processes a rupload inside the upload request and
    gives up after ~35 s: full 1080p reels over ~45 s answer 400 ProcessingFailedError (LL1/LL2, 59 s cuts, 112k
    audio, 1080 re-encode all failed); the 720p copy of LL2 (91 s) uploads and FINISHES. Made once, beside the log."""
    w, h = CFG.get('ig_size', [720, 1280])
    out = os.path.join(ROOT, 'output', 'upload', 'ig',
                       re.sub(r'[^\w-]+', '_', os.path.relpath(mp4, ROOT).replace('renders', '').strip('\\/')) + f'-{w}.mp4')
    if os.path.exists(out) and os.path.getmtime(out) > os.path.getmtime(mp4):
        return out
    os.makedirs(os.path.dirname(out), exist_ok=True)
    import subprocess
    cmd = ['ffmpeg', '-v', 'error', '-y', '-i', mp4, '-vf', f'scale={w}:{h}', '-c:v', 'libx264', '-profile:v', 'high',
           '-pix_fmt', 'yuv420p', '-preset', 'medium', '-crf', '23', '-g', '48', '-c:a', 'aac', '-b:a', '112k',
           '-movflags', '+faststart', out + '.tmp.mp4']
    if subprocess.run(cmd).returncode:
        raise MetaError('ffmpeg', f'IG copy failed for {mp4}')
    os.replace(out + '.tmp.mp4', out)
    return out


def public_url(mp4):
    """Main IG route (2026-12-21): the 1080p file as a public link (the runner repo's Release), only when its sha256 is
    this file's. Meta fetches it in the background, so the ~35 s limit inside a direct upload does not apply (LL6: direct
    1080p refused, 720p hung 15 min; link FINISHED in 85 s). None = not there, use the direct upload."""
    if not CLOUD.get('repo'):
        return None
    import hashlib
    name = os.path.relpath(mp4, ROOT).replace(os.sep, '/').replace('/', '__')
    h = {'User-Agent': 'video-gen', 'Accept': 'application/vnd.github+json'}
    if os.environ.get('GH_TOKEN'):
        h['Authorization'] = 'Bearer ' + os.environ['GH_TOKEN']
    try:
        u = f'https://api.github.com/repos/{CLOUD["repo"]}/releases/tags/{CLOUD.get("release_tag", "posting")}'
        rel = json.load(urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=30))
        a = next((a for a in rel['assets'] if a['name'] == name), None)
        if a and a.get('digest') == 'sha256:' + hashlib.sha256(open(mp4, 'rb').read()).hexdigest():
            return a['browser_download_url']
        say('  ig link: file not in the release or not the same version')
    except Exception as x:
        say(f'  ig link: {x}')
    return None


def ig_live(meta, e, save):
    """Never twice across laptop + cloud: True (and the log filled in) when a recent post on the IG account already
    has this caption's opening (the other side posted it, or a log push was lost)."""
    head = caption(meta, 'ig')[:80]
    for m in g(f'{IG_ID}/media', fields='id,caption,permalink', limit='15').get('data', []):
        if head and (m.get('caption') or '')[:80] == head:
            e.update(media_id=m['id'], url=m.get('permalink'))
            save()
            say(f'  ig already live (found on the account): {m.get("permalink")}')
            return True
    return False


def post_ig(meta, mp4, e, save, slot=None, fresh=2):
    if e.get('media_id'):
        return
    if ig_live(meta, e, save):
        return
    if e.get('container'):                      # resume: container made earlier
        st = g(e['container'], fields='status_code').get('status_code')
        if st == 'PUBLISHED':
            raise MetaError('check', 'container already PUBLISHED but no media id logged: check the IG profile, then set media_id in meta-log.json')
        if st in ('EXPIRED', 'ERROR'):
            e.pop('container'); e.pop('uploaded', None)
    link = None if e.get('uploaded') or not fresh else public_url(mp4)
    if link:
        p = {'media_type': 'REELS', 'video_url': link, 'caption': caption(meta, 'ig'),
             'share_to_feed': 'true' if CFG['share_to_feed'] else 'false'}
        cov = ig_cover_url(meta, e)
        if cov:
            p['cover_url'] = cov
        elif meta.get('thumb_offset_ms') is not None:
            p['thumb_offset'] = str(int(meta['thumb_offset_ms']))
        try:
            e.update(container=req('POST', G + f'{IG_ID}/media', p, TOKEN)['id'], uploaded=True, ig_res='1080p link')
            e.pop('upload_uri', None)
            save()
            say('  ig sent as 1080p link')
        except MetaError as x:
            if x.auth:
                raise
            say(f'  ig link refused by Meta ({x}); direct upload')
    # Rule (user, 2026-12-18): first the same 1080p file Facebook gets; only if Meta refuses it, the 720p copy.
    tries = [('1080p', lambda: mp4), ('720p', lambda: ig_copy(mp4))]
    if e.get('ig_res') == '720p':                # resume after the 1080p try already failed
        tries = tries[1:]
    for n, (res, src) in enumerate(tries):
        if e.get('uploaded'):
            break
        if not e.get('container'):
            p = {'media_type': 'REELS', 'upload_type': 'resumable', 'caption': caption(meta, 'ig'),
                 'share_to_feed': 'true' if CFG['share_to_feed'] else 'false'}
            cov = ig_cover_url(meta, e)
            if cov:
                p['cover_url'] = cov
            elif meta.get('thumb_offset_ms') is not None:
                p['thumb_offset'] = str(int(meta['thumb_offset_ms']))
            r = req('POST', G + f'{IG_ID}/media', p, TOKEN)
            e.update(container=r['id'], upload_uri=r.get('uri') or f'https://rupload.facebook.com/ig-api-upload/{CFG["graph"]}/{r["id"]}')
        e['ig_res'] = res
        save()
        f = src()
        say(f'  ig upload {res} {os.path.getsize(f) // 1048576} MiB')
        try:
            rupload(e['upload_uri'], f, TOKEN)
        except MetaError as x:   # 400 ProcessingFailedError: Meta gave up processing inside the request (~35 s)
            if not str(x).startswith(('400', 'net')):
                raise
            try:                 # it can still finish (seen by other devs): give it 2 min before moving on
                wait(lambda: g(e['container'], fields='status_code').get('status_code'), {'FINISHED'}, {'ERROR', 'EXPIRED'},
                     max_s=120 if n < len(tries) - 1 else None)
            except MetaError:
                e.pop('container', None); e.pop('upload_uri', None)
                say(f'  ig {res} refused by Meta ({x})' + ('; trying the next size' if n < len(tries) - 1 else ''))
                if n == len(tries) - 1:
                    e.pop('ig_res', None)
                    save()
                    raise x
                e['ig_res'] = tries[n + 1][0]
                save()
                continue
        e['uploaded'] = True
        save()
    try:
        wait(lambda: g(e['container'], fields='status_code').get('status_code'), {'FINISHED'}, {'ERROR', 'EXPIRED'},
             max_s=480 if fresh else None)
    except MetaError as x:                       # Meta can hang on one container (LL6 2026-12-21: 15 min): send it again
        if x.auth or not fresh:
            raise
        say(f'  ig container stuck ({x}); fresh upload, {fresh} left')
        for k in ('container', 'upload_uri', 'uploaded'):
            e.pop(k, None)
        save()
        return post_ig(meta, mp4, e, save, slot, fresh - 1)
    if slot and not until_slot(slot, e, save):
        return 'prepped'
    if ig_live(meta, e, save):                   # the other side published while this one waited
        return
    try:
        r = req('POST', G + f'{IG_ID}/media_publish', {'creation_id': e['container']}, TOKEN)
    except MetaError:
        if g(e['container'], fields='status_code').get('status_code') != 'PUBLISHED':
            raise
        raise MetaError('check', 'publish reply lost but container PUBLISHED: check the IG profile, then set media_id')
    e['media_id'] = r['id']
    save()
    e['url'] = g(r['id'], fields='permalink').get('permalink')


# ---------- Facebook Page ----------
def post_fb(meta, mp4, e, save, slot=None):
    if e.get('published'):
        return
    tok = page_token()
    if not e.get('video_id'):
        r = req('POST', G + f'{PAGE_ID}/video_reels', {'upload_phase': 'start'}, tok)
        e.update(video_id=r['video_id'], upload_uri=r.get('upload_url') or f'https://rupload.facebook.com/video-upload/{CFG["graph"]}/{r["video_id"]}')
        save()
    if not e.get('uploaded'):
        say(f'  fb upload {os.path.getsize(mp4) // 1048576} MiB')
        rupload(e['upload_uri'], mp4, tok)
        e['uploaded'] = True
        save()
    if not e.get('finished'):
        p = {'upload_phase': 'finish', 'video_id': e['video_id'], 'video_state': 'PUBLISHED', 'description': caption(meta, 'fb')}
        ahead = (slot - dt.datetime.now(dt.timezone.utc)).total_seconds() if slot else 0
        if ahead > 600:                          # Facebook itself publishes it at the slot second (needs >= 10 min ahead)
            p.update(video_state='SCHEDULED', scheduled_publish_time=str(int(slot.timestamp())))
        elif slot:
            until_slot(slot, e, save, force=True)
        req('POST', G + f'{PAGE_ID}/video_reels', p, tok)
        e['finished'] = True
        save()
        fb_cover(meta, e, save, tok)
        if p['video_state'] == 'SCHEDULED':
            e.update(scheduled_for=slot.isoformat(), url=f'https://www.facebook.com/reel/{e["video_id"]}')
            say(f'  fb scheduled for {slot.astimezone().strftime("%Y-%m-%d %I:%M %p")}')
            return
    fb_cover(meta, e, save, tok)                 # resume: a run that stopped before the cover
    if e.get('scheduled_for'):
        return

    def phase():
        s = req('GET', G + e['video_id'], {'fields': 'status'}, tok).get('status', {})
        if s.get('video_status') == 'error' or (s.get('processing_phase') or {}).get('status') == 'error':
            return 'error'
        return 'done' if (s.get('publishing_phase') or {}).get('status') == 'complete' else 'wait'
    wait(phase, {'done'}, {'error'})
    e['published'] = True
    e['url'] = f'https://www.facebook.com/reel/{e["video_id"]}'


# ---------- one part ----------
def lead_min(pl):
    """How many minutes before the slot `queue` starts on a platform. FB with fb_schedule_days > 0: Facebook's own
    servers publish it (scheduled_publish_time must be > 10 min and < 29 days ahead, Meta Reels guide, checked
    2026-12-20), so it goes up as soon as it is packaged. Otherwise prep_min (IG prep, same-minute go-live)."""
    if pl == 'fb' and CFG.get('fb_schedule_days'):
        return min(float(CFG['fb_schedule_days']), 28) * 1440
    return CFG.get('prep_min', 70)


def post_one(pkg_path, plats, dry=False, due_only=False):
    pkg = jload(pkg_path, {})
    piece = os.path.basename(os.path.normpath(pkg.get('piece') or pkg_path))
    if all(jload(LOG, {}).get(f'{piece}|{pl}', {}).get('state') == 'done' for pl in plats):
        return True                              # already up everywhere: no gate, no missed-slot HOLD (2026-12-18/20)
    if due_only and str(pkg.get('season')) in map(str, jload(os.path.join(ROOT, 'tools', 'pipeline.json'), {}).get('frozen_seasons', [])):
        return True                              # taken-down season: never posted by the queue, no hourly HOLD line (2026-12-28)
    ok, why, pkg, mp4 = gate(pkg_path)
    meta = pkg.get('meta', {})
    if not ok:
        say(f'HOLD {piece}: ' + '; '.join(why))
        return False
    age = 0
    if due_only:
        when = dt.datetime.fromisoformat(meta.get('schedule') or '1970-01-01T00:00:00+00:00')
        age = (dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 3600
        if age * 60 < -max(lead_min(pl) for pl in plats):
            say(f'wait {piece}: slot {meta.get("schedule_local")}')
            return True
        if age > CFG['window_h']:
            say(f'HOLD {piece}: slot {meta.get("schedule_local")} missed by {age:.0f} h (needs a new slot, or post it with `post`)')
            return False
    log = jload(LOG, {})
    res = True
    for pl in plats:
        key = f'{piece}|{pl}'
        e = log.get(key, {})
        if e.get('state') == 'done':
            if e.get('scheduled_for') and meta.get('schedule') and \
                    dt.datetime.fromisoformat(e['scheduled_for']) > dt.datetime.now(dt.timezone.utc) and \
                    dt.datetime.fromisoformat(e['scheduled_for']) != dt.datetime.fromisoformat(meta['schedule']):
                say(f'HOLD {key}: Facebook still has it scheduled for {e["scheduled_for"]}, but the part was re-slotted to '
                    f'{meta["schedule"]}: change the time in Meta Business Suite (or delete it there and clear the log entry)')
                res = False
            else:
                say(f'skip {key}: already up {e.get("url", "")}')
            continue
        if due_only and age * 60 < -lead_min(pl):
            say(f'wait {key}: slot {meta.get("schedule_local")}')
            continue
        if IN_CLOUD and not CLOUD.get('ig'):
            say(f'off {key}: cloud.ig is false in meta_upload.json (the laptop posts)')
            continue
        # user 2026-12-29: GitHub posts at the slot second (ig-slot.yml, one waiting run per Reel); the laptop only steps in grace_h later if it is not up
        if pl == 'ig' and due_only and CLOUD.get('ig') and not IN_CLOUD and 0 < CLOUD.get('grace_h', 0) and age < CLOUD['grace_h']:
            say(f'cloud {key}: the GitHub runner posts it; the laptop takes over {CLOUD.get("grace_h", 3)} h after the slot')
            continue
        prev = [k for k, v in log.items() if k.endswith('|' + pl) and v.get('season') == pkg.get('season')
                and v.get('part') == (pkg.get('part') or 0) - 1 and v.get('state') == 'done']
        if (pkg.get('part') or 1) > 1 and not prev:
            say(f'HOLD {key}: part {pkg.get("part") - 1} is not up on {pl} yet')
            res = False
            continue
        try:
            caption(meta, pl)
        except MetaError as x:
            say(f'HOLD {key}: {x}')
            res = False
            continue
        if dry:
            say(f'ready {key}: {meta.get("title")}')
            continue

        def save():
            log[key] = e
            jsave(LOG, log)
        e.update(season=pkg.get('season'), part=pkg.get('part'), title=meta.get('title'), mp4=meta.get('video'), state='posting')
        save()
        say(f'posting {key}: {meta.get("title")}')
        try:
            go = when + dt.timedelta(minutes=CLOUD.get('backup_min', 3)) if due_only and IN_CLOUD else when if due_only else None
            slot = go if go and go > dt.datetime.now(dt.timezone.utc) else None
            if (post_ig if pl == 'ig' else post_fb)(meta, mp4, e, save, slot) == 'prepped':
                continue
            e.update(state='done', when=dt.datetime.now().isoformat(timespec='seconds'))
            save()
            say(f'  done {e.get("url", "")}')
        except MetaError as x:
            e['error'] = str(x)
            save()
            say(f'FAIL {key}: {x}')
            FAILED.append((key, when if due_only else None))
            if x.auth:
                raise
            res = False
    return res


# ---------- first comment (pinned_comment + music credit if the caption lacks it) ----------
NEED_CMT = {'ig': 'instagram_manage_comments', 'fb': 'pages_manage_engagement'}


def granted():
    return {p['permission'] for p in g('me/permissions').get('data', []) if p.get('status') == 'granted'}


def comment_text(meta, posted_caption):
    """pinned_comment, plus the Music: credit line when the live caption does not carry it (posts made before
    the credit fix, e.g. LL1 on IG). Empty = nothing to say."""
    parts = [meta.get('pinned_comment') or '']
    credit = [ln for ln in (meta.get('ig_caption') or meta.get('description') or '').split('\n') if ln.startswith('Music:')]
    if credit and credit[0] not in (posted_caption or ''):
        parts.append(credit[0])
    return '\n\n'.join(p for p in parts if p).strip()


def comments(dry=False):
    """Post ONE first comment on every IG/FB post that is up and has none logged. Never twice (comment_id in the
    log). A token without the permission = skip with a note, not a failure (the next IG_TOKEN adds it)."""
    log = jload(LOG, {})
    perms = granted()
    pk = {os.path.basename(os.path.normpath(p.get('piece') or '')): p
          for p in (jload(x, {}) for x in packages())}
    tok, res = None, True
    for key, e in log.items():
        piece, pl = key.split('|')
        if e.get('state') != 'done' or e.get('comment_id') or e.get('draft') or e.get('archived'):
            continue
        if e.get('scheduled_for') and dt.datetime.fromisoformat(e['scheduled_for']) > dt.datetime.now(dt.timezone.utc):
            continue                             # FB Reel scheduled by Facebook, not live yet: comment after the slot
        if NEED_CMT[pl] not in perms:
            say(f'skip {key}: token lacks {NEED_CMT[pl]} (add it to the next IG_TOKEN)')
            continue
        meta = (pk.get(piece) or {}).get('meta', {})
        try:
            if pl == 'ig':
                posted = g(e['media_id'], fields='caption').get('caption', '')
            else:
                tok = tok or page_token()
                posted = req('GET', G + e['video_id'], {'fields': 'description'}, tok).get('description', '')
            text = comment_text(meta, posted)
            if not text:
                say(f'skip {key}: nothing to comment'); continue
            if dry:
                say(f'ready {key}: {text[:80]!r}'); continue
            if pl == 'ig':
                r = req('POST', G + f'{e["media_id"]}/comments', {'message': text}, TOKEN)
            else:
                r = req('POST', G + f'{e["video_id"]}/comments', {'message': text}, tok)
            e['comment_id'] = r.get('id')
            jsave(LOG, log)
            say(f'commented {key}: {text[:60]!r} (pin it by hand in the app)')
        except MetaError as x:
            say(f'FAIL comment {key}: {x}'); res = False
    return res


def rehearse():
    """Everything of a real Instagram post but the publish call, on the next waiting Reel: Meta takes the file and gets it ready.
    Nothing is public (an unpublished container is dropped by Meta after 24 h) and the log is not written."""
    now = dt.datetime.now(dt.timezone.utc)
    todo = []
    for p in packages():
        meta = jload(p, {}).get('meta', {})
        when = dt.datetime.fromisoformat(meta.get('schedule') or '1970-01-01T00:00:00+00:00')
        if when > now + dt.timedelta(hours=3):      # far from its slot: post_ig always stops before the publish call
            todo.append((when, p))
    if not todo:
        say('rehearse: no Reel waits'); return False
    when, p = min(todo)
    ok, why, pkg, mp4 = gate(p)
    if not ok:
        say('rehearse FAIL: ' + '; '.join(why)); return False
    e = {}
    r = post_ig(pkg['meta'], mp4, e, lambda: None, when)
    say(f'rehearse {os.path.basename(p)}: ' + (f'PASS, Meta has the video ready ({e.get("ig_res")}), not published' if r == 'prepped' else f'not prepped ({r})'))
    return r == 'prepped'


FAILED = []              # (key, slot) of posts Meta or the network refused in this pass
RETRY_UNTIL_MIN = 55     # the runner keeps trying until this long after the slot; the laptop takes over at grace_h (60)


def queue_cloud(one_pass):
    """GitHub runner: a refused post (rate limit "too many requests" 2026-12-21, Meta or network trouble) is tried again
    every few minutes until 55 min after the slot, not given up. Never twice: post_ig looks at the account first."""
    n = 0
    while True:
        FAILED.clear()
        ok = one_pass()
        slots = [s for _, s in FAILED if s]
        if not slots:
            return ok
        pause = min(120 * 2 ** n, 600)
        left = (min(slots) - dt.datetime.now(dt.timezone.utc)).total_seconds() + RETRY_UNTIL_MIN * 60
        if left < pause:
            say('retry: out of time, the laptop takes over'); return False
        n += 1
        say(f'retry {n} in {pause} s ({left / 60:.0f} min left)')
        time.sleep(pause)


# ---------- commands ----------
def check():
    ok = True
    try:
        perms = {p['permission'] for p in g('me/permissions').get('data', []) if p.get('status') == 'granted'}
    except MetaError as x:
        say(f'FAIL token: {x}  (Meta app or account blocked/expired: open developers.facebook.com, log in, check the app alerts)')
        return False
    for name, need in (('ig', NEED_IG), ('fb', NEED_FB)):
        miss = need - perms
        say(f'{name} permissions: ' + ('ok' if not miss else f'missing {sorted(miss)}'))
        ok &= not miss or name == 'fb' and 'fb' not in CFG['platforms']
    try:
        u = g(IG_ID, fields='username')
        q = g(f'{IG_ID}/content_publishing_limit', fields='quota_usage,config').get('data', [{}])[0]
        say(f'ig account @{u.get("username")}: posts today {q.get("quota_usage")}/{(q.get("config") or {}).get("quota_total")}')
    except MetaError as x:
        say(f'FAIL ig: {x}'); ok = False
    if 'fb' in CFG['platforms']:
        try:
            page_token(); say('fb page token: ok')
        except MetaError as x:
            say(f'FAIL fb: {x}'); ok = False
    return ok


def status():
    for k, e in jload(LOG, {}).items():
        say(f'{k}: {e.get("state")} {e.get("url", "")} {e.get("title", "")} {e.get("error", "")}')


def main(a):
    cmd = a[0] if a else 'status'
    plats = [p for p in ('ig', 'fb') if f'--{p}' in a] or CFG['platforms']
    if '--wait-slot' in a:   # GitHub runner: starts ~30 min early, preps, then sleeps to the slot second
        CFG['golive_wait_s'] = CLOUD.get('wait_slot_s', 5400)
    if not TOKEN or not IG_ID:
        say('FAIL: IG_TOKEN / IG_USER_ID missing in .env'); sys.exit(3)
    try:
        if cmd == 'check':
            sys.exit(0 if check() else 3)
        elif cmd == 'post':
            sys.exit(0 if post_one(a[1], plats, dry='--dry' in a) else 1)
        elif cmd == 'queue':
            def one_pass():
                res = [post_one(p, plats, dry='--dry' in a, due_only=True) for p in packages()]
                return bool(res and all(res))
            sys.exit(0 if (queue_cloud(one_pass) if IN_CLOUD and '--wait-slot' in a else one_pass()) else 1)
        elif cmd == 'rehearse':
            sys.exit(0 if rehearse() else 1)
        elif cmd == 'comments':
            sys.exit(0 if comments(dry='--dry' in a) else 1)
        else:
            status()
    except MetaError as x:
        say(f'STOP (token/permission): {x}. Run `check`.')
        sys.exit(3)


if __name__ == '__main__':
    main(sys.argv[1:])
