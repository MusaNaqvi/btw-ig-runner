"""Credit lines owed for a piece's music, read from the tracks in its piece.json (2026-12-31: sfx.py used to drop them from credits.json).
One place for every tool: sfx.py, package.py, nc_pack.py, rs_pipeline.py, meta_upload.py. Standard library only (sfx.py runs in its own venv).

  python tools/track_credit.py pieces/<name> [...]    print the lines and faults"""
import json, os, re, sys

LIBRARY = {'incompetech': ('Kevin MacLeod (incompetech.com)', 'CC BY 4.0')}        # folder in the music cache -> creator, licence
MARK = 'Music: "'


def line(title, creator):
    return f'{MARK}{title}" {creator}, Licensed under Creative Commons: By Attribution 4.0 http://creativecommons.org/licenses/by/4.0/'


def files(piece):
    """the music files sfx.py track() really mixes: "parts" when there are any, else "file" """
    try:
        pj = json.load(open(os.path.join(piece, 'piece.json'), encoding='utf-8'))
    except OSError:
        return []
    t = (pj.get('sfx') or {}).get('track') or {}
    parts = [q.get('file') or t.get('file') for q in sorted(t.get('parts') or [], key=lambda q: q.get('at', 0))]
    return [str(f).replace('\\', '/') for f in dict.fromkeys(parts or [t.get('file')]) if f]


def entries(piece):
    """credits.json entries, {key: {title, creator, license, credit_line}}"""
    fs, out = files(piece), {}
    for f in fs:
        title, src = os.path.splitext(os.path.basename(f))[0], os.path.basename(os.path.dirname(f))
        if src in LIBRARY:
            who, lic = LIBRARY[src]; e = {'title': title, 'creator': who, 'license': lic, 'credit_line': line(title, who)}
        elif re.search(r'(^|/)music/score\.wav$', f):
            e = {'title': title, 'creator': '', 'license': 'own work'}
        else:
            e = {'title': title, 'creator': '', 'license': 'check licence'}
        out['music-track' if len(fs) == 1 else f'music-{title}'] = e
    return out


def lines(piece):
    """(credit lines, faults): a track from an unknown place is a fault, never a silent gap"""
    out, bad = [], []
    for e in entries(piece).values():
        if e.get('credit_line'):
            if e['credit_line'] not in out: out.append(e['credit_line'])
        elif e['license'] != 'own work':
            bad.append(f'music "{e["title"]}": licence unknown, add its folder to LIBRARY in tools/track_credit.py')
    return out, bad


def is_music(key, entry):
    """a credits.json entry about the music (these are read from piece.json instead, so a swapped track leaves no old name)"""
    return key == 'music-track' or key == f'music-{entry.get("title")}'


def missing(text, owed):
    """the owed lines that the text does not carry yet"""
    return [x for x in owed if x.split(', Licensed')[0] not in (text or '')]


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    for p in sys.argv[1:]:
        got, bad = lines(p); print(p, *got, *('FAULT ' + b for b in bad), sep='\n  ')
