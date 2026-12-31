import collections, json, math, os, re, shutil, sys, time
import osmium

import heapq
# ==== official Victorian data (1.31) begin ====
# Two optional sources, both from the Victorian Government and both CC BY 4.0. Neither is shipped in the app: they're only used
# here, at build time, to check what OpenStreetMap says.
#  - Speed zones (Transport Victoria open data, monthly): the official limit on each stretch of road. Its value is the LOWEST
#    limit of the day, so a 60 road with a school zone reads 40 there. Where OSM already says more than 40 and the official
#    figure is 40, OSM's figure stays, so the sign shows the normal limit (the app has no way to know when a school zone is on).
#  - Vicmap Transport road names (weekly): the official name of each road. Only used to flag names that differ, and to fix
#    the clear spelling slips (one word a letter or two out, same road type, the official name agreed along the whole road).
# The workflow turns each download into a small text file first (python build_roads.py --prep-speed / --get-vicmap) and passes it
# in as SPEEDZONES= / VICNAMES=. Without them the build runs exactly as before.
OFF_CELL = 0.0005   # about 50 m: the grid the official lines are filed in for matching

def _off_num(v):
    if isinstance(v, bool) or v is None:
        return 0
    if isinstance(v, (int, float)):
        n = int(v)
    else:
        m_ = re.match(r'^\s*(\d{1,3})(\s*km\s*/?\s*h)?\s*$', str(v), re.I)
        n = int(m_.group(1)) if m_ else 0
    return n if 10 <= n <= 110 and n % 10 in (0, 5) else 0

def _off_lines(geom):
    if not geom:
        return []
    t, c = geom.get('type'), geom.get('coordinates')
    if t == 'LineString':
        return [c]
    if t == 'MultiLineString':
        return list(c)
    return []

def _off_fix(line):   # [[lon, lat], ...] (or [lat, lon] from some servers) -> flat [lat, lon, ...]; None if not in degrees
    fl = []
    for p in line:
        if len(p) < 2:
            continue
        a, b = float(p[0]), float(p[1])
        if b < 0 < a:
            la, lo = b, a
        elif a < 0 < b:
            la, lo = a, b
        else:
            return None
        if not (-40 < la < -33 and 140 < lo < 151):
            return None
        fl.append(round(la, 5)); fl.append(round(lo, 5))
    return fl if len(fl) >= 4 else None

def prep_speed(src, dst):
    """Speed zones GeoJSON (hundreds of MB) -> speed<TAB>lat,lon,lat,lon... one line per stretch. Read as a stream, so it fits."""
    import ijson
    def feats():
        with open(src, 'rb') as f:
            for ft in ijson.items(f, 'features.item', use_float=True):
                yield ft
    # which property holds the limit: the one whose values look most like limits, preferring a name with speed/limit in it
    score = collections.Counter()
    for i, ft in enumerate(feats()):
        for k, v in (ft.get('properties') or {}).items():
            if _off_num(v):
                score[k] += 2 if re.search(r'speed|limit|zone', k, re.I) else 1
        if i >= 500:
            break
    if not score:
        raise SystemExit('speed zones: no property looks like a speed limit')
    key = score.most_common(1)[0][0]
    print('speed zones: limit is in', repr(key), flush=True)
    n = bad = 0
    with open(dst, 'w') as out:
        for ft in feats():
            sp = _off_num((ft.get('properties') or {}).get(key))
            for ln in _off_lines(ft.get('geometry')):
                fl = _off_fix(ln)
                if not sp or not fl:
                    bad += 1
                    continue
                out.write('%d\t%s\n' % (sp, ','.join('%.5f' % v for v in fl)))
                n += 1
    print('speed zones: %d stretches kept, %d left out' % (n, bad), flush=True)
    if n < 1000:
        raise SystemExit('speed zones: too few stretches, so none are used')

VM_WFS = 'https://opendata.maps.vic.gov.au/geoserver/wfs'
def get_vicmap(dst, limit_s=2400):
    """Vicmap road lines -> name<TAB>lat,lon,... from the state's open WFS, 5,000 at a time, one request at a time."""
    import urllib.request, urllib.parse
    def get(params, tries=4):
        u = VM_WFS + '?' + urllib.parse.urlencode(params)
        for t_ in range(tries):
            try:
                with urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': 'heading-roads-build'}), timeout=120) as r:
                    return r.read()
            except Exception as e:
                print('vicmap: try %d failed: %s' % (t_ + 1, e), flush=True)
                time.sleep(20 * (t_ + 1))
        raise SystemExit('vicmap: the server could not be reached')
    caps = get({'service': 'WFS', 'request': 'GetCapabilities'}).decode('utf-8', 'replace')
    names = re.findall(r'<(?:wfs:)?Name>([^<]+)</(?:wfs:)?Name>', caps)
    layer = next((x for x in names if x.lower().split(':')[-1] == 'tr_road'), None)
    if not layer:
        raise SystemExit('vicmap: no tr_road layer offered (saw %d layers)' % len(names))
    print('vicmap: layer', layer, flush=True)
    base = {'service': 'WFS', 'version': '2.0.0', 'request': 'GetFeature', 'typeNames': layer, 'outputFormat': 'application/json', 'srsName': 'EPSG:4326'}
    one = json.loads(get(dict(base, count=1)))
    props = (one.get('features') or [{}])[0].get('properties') or {}
    low = {k.lower(): k for k in props}
    nm_k = low.get('ezi_road_name_label')
    parts = [low[x] for x in ('road_name', 'road_type', 'road_suffix') if x in low]
    sort_k = next((low[x] for x in ('ufi', 'pfi', 'objectid', 'id') if x in low), None)
    if not nm_k and not parts:
        raise SystemExit('vicmap: no road name field in ' + ', '.join(props))
    print('vicmap: name from', nm_k or parts, 'sorted by', sort_k, flush=True)
    t0, start, n = time.time(), 0, 0
    with open(dst, 'w') as out:
        while time.time() - t0 < limit_s:
            q = dict(base, count=5000, startIndex=start)
            if sort_k:
                q['sortBy'] = sort_k
            fs = json.loads(get(q)).get('features') or []
            for ft in fs:
                p = ft.get('properties') or {}
                nm = (p.get(nm_k) if nm_k else ' '.join(str(p.get(x) or '') for x in parts)) or ''
                nm = re.sub(r'\s+', ' ', str(nm)).strip()
                if not nm or re.search(r'unnamed|^unknown', nm, re.I):
                    continue
                for ln in _off_lines(ft.get('geometry')):
                    fl = _off_fix(ln)
                    if fl:
                        out.write('%s\t%s\n' % (nm.replace('\t', ' '), ','.join('%.5f' % v for v in fl)))
                        n += 1
            start += len(fs)
            if len(fs) < 5000:
                break
            time.sleep(0.5)
    print('vicmap: %d road lines from %d records in %.0f s' % (n, start, time.time() - t0), flush=True)
    if n < 1000:
        raise SystemExit('vicmap: too few road lines, so none are used')

def off_load(path):
    """Read a prepared file into a grid of ~50 m squares: square -> [(value, la0, lo0, la1, lo1)]."""
    g = {}
    if not path or not os.path.exists(path):
        return g
    with open(path, encoding='utf-8') as f:
        for row in f:
            v, _, c = row.rstrip('\n').partition('\t')
            try:
                fl = [float(x) for x in c.split(',')]
            except ValueError:
                continue
            if v.isdigit():
                v = int(v)
            for i in range(2, len(fl) - 1, 2):
                seg = (v, fl[i - 2], fl[i - 1], fl[i], fl[i + 1])
                ks = set()
                n_ = int(max(abs(fl[i] - fl[i - 2]), abs(fl[i + 1] - fl[i - 1])) / OFF_CELL) + 1
                for s_ in range(n_ + 1):
                    f_ = s_ / n_
                    ks.add((int(math.floor((fl[i - 2] + (fl[i] - fl[i - 2]) * f_) / OFF_CELL)), int(math.floor((fl[i - 1] + (fl[i + 1] - fl[i - 1]) * f_) / OFF_CELL))))
                for k in ks:
                    g.setdefault(k, []).append(seg)
    return g

def _off_near(g, la, lo, b, maxd=12, maxang=25):
    """The value of the nearest official line within maxd metres that runs the same way (either direction), or None."""
    ky, kx = int(math.floor(la / OFF_CELL)), int(math.floor(lo / OFF_CELL))
    best, bd = None, maxd
    cl = math.cos(la * math.pi / 180)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for v, a0, o0, a1, o1 in g.get((ky + dy, kx + dx), ()):
                # distance from the point to the segment, in metres, on a flat local map
                x0, y0 = (o0 - lo) * cl * 111320, (a0 - la) * 110540
                x1, y1 = (o1 - lo) * cl * 111320, (a1 - la) * 110540
                dxs, dys = x1 - x0, y1 - y0
                L2 = dxs * dxs + dys * dys
                if L2 < 0.01:
                    continue
                t_ = max(0.0, min(1.0, -(x0 * dxs + y0 * dys) / L2))
                d = math.hypot(x0 + t_ * dxs, y0 + t_ * dys)
                if d >= bd:
                    continue
                sb = math.degrees(math.atan2(dxs, dys)) % 360
                if min(abs(diff(sb, b)), abs(diff(sb, b + 180))) > maxang:
                    continue
                best, bd = v, d
    return best

def off_samples(flat, step=25):
    """Points every `step` m along a line [lat, lon, ...], each with the line's bearing there, ends left out."""
    out = []
    for i in range(2, len(flat) - 1, 2):
        la0, lo0, la1, lo1 = flat[i - 2], flat[i - 1], flat[i], flat[i + 1]
        L = hav(la0, lo0, la1, lo1)
        if L < 1:
            continue
        b = brg(la0, lo0, la1, lo1)
        k = 0.5
        while k * step < L:
            f = k * step / L
            out.append((la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f, b))
            k += 1
    return out

def off_vote(g, flat, maxd=12):
    """(winner, its share of the samples that matched, share of samples that matched, samples) for one road."""
    sm = off_samples(flat)
    if not sm:
        return None, 0, 0, 0
    c = collections.Counter()
    for la, lo, b in sm:
        v = _off_near(g, la, lo, b, maxd)
        if v is not None:
            c[v] += 1
    if not c:
        return None, 0, 0, len(sm)
    v, n = c.most_common(1)[0]
    tot = sum(c.values())
    return v, n / tot, tot / len(sm), len(sm)

def official_speed(g, flat, osm, major, school=None):
    """The limit to use for one road, and why: (speed, 'kept'|'set'|'changed'|'higher'|'school'|'school60'|'low'|'skip40'|'none').
    1.33: the official figure fills in the blanks and can lower a limit, but it never raises one OSM already has: it leaves out
    long roadworks limits (the Eastern Freeway's 80 went back to 100), new 40 km/h areas, and gives unsigned streets 100."""
    v, share, cover, ns = off_vote(g, flat)
    if v is None or share < 0.7 or cover < 0.6 or ns < 2:
        return osm, 'none'
    if v == osm:
        return osm, 'kept'
    if v == 40 and osm > 40:
        return osm, 'school'     # lowest of the day: a school or other part-time 40 zone. The normal limit stays
    if osm and v > osm:
        return osm, 'higher'     # 1.33: never raise a limit OSM has
    if osm and v < 30:
        return osm, 'low'        # 1.33: a 10 or 20 where OSM has a normal limit: a shared path or car park beside it
    if v == 60 and osm >= 80 and school and sum(hav(flat[i - 2], flat[i - 1], flat[i], flat[i + 1]) for i in range(2, len(flat) - 1, 2)) < 1200 and school(flat):
        return osm, 'school60'   # 1.33: on 80 and faster roads a school zone is 60, not 40. A short stretch beside a school keeps its normal limit
    if v == 40 and not osm and major:
        return osm, 'skip40'     # a main road the official data calls 40 and OSM has no limit: could be a school zone, so left
    return v, ('set' if not osm else 'changed')

def _lev(a, b, cap=3):
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]

def name_check(g, flat, name):
    """(official name or None, 'same'|'fix'|'differs'|'none'). 'fix' only for a clear spelling slip that the official data
    agrees on along the whole road: same number of words, same road type, one word a letter or two out."""
    if not name or not g:
        return None, 'none'
    v, share, cover, ns = off_vote(g, flat, maxd=10)
    if v is None or cover < 0.5 or ns < 2:
        return None, 'none'
    a, b = norm_road(name), norm_road(v)
    if a.replace(' ', '') == b.replace(' ', ''):
        return v, 'same'
    if share < 0.8 or cover < 0.7 or ns < 4:
        return v, 'differs' if share >= 0.6 else 'none'
    ta, tb = a.split(), b.split()
    if len(ta) == len(tb) >= 2 and ta[-1] == tb[-1]:
        d = [(x, y) for x, y in zip(ta, tb) if x != y]
        if len(d) == 1 and len(d[0][0]) >= 4 and len(d[0][1]) >= 4 and _lev(d[0][0], d[0][1]) <= 2 and not (d[0][0].isdigit() or d[0][1].isdigit()):
            return v, 'fix'
    return v, 'differs'

def _word(w):
    w = re.sub(r'[^a-z0-9]', '', w.lower())
    return ABBR.get(w, w)

def _words(n):   # Lake Goldsmith-Stockyard Hill Road: a dash splits words, an apostrophe doesn't
    return [_word(x) for x in re.sub(r"[^A-Za-z0-9 ]+", ' ', re.sub(r"['’]", '', n)).split()]

def name_words(roads):
    """Which words Victoria's road names use, and in how many different places: {word: {(square of about 10 km, road name)}}."""
    W = {}
    for name, la, lo in roads:
        for w in set(_words(name)):
            if len(w) >= 3:
                W.setdefault(w, set()).add((round(la, 1), round(lo, 1), name))
    return W

SIDES = {'north', 'south', 'east', 'west', 'nth', 'sth', 'upper', 'lower', 'old', 'new', 'inner', 'outer'}

def slip_ok(name, official, words, la, lo):
    """1.33: is the official spelling really the better one? The official list has slips of its own (Terracootta, Glouchester,
    Rosss). If its word is found in no other road name in Victoria and OSM's word is, OSM's stays. North never becomes South."""
    a, b = _words(name), _words(official)
    old, new = [x for x in a if x and x not in b], [x for x in b if x and x not in a]
    if len(old) != 1 or len(new) != 1:
        return False
    old, new = old[0], new[0]
    if old in SIDES or new in SIDES or re.search(r'([a-z])\1\1', new):
        return False
    def elsewhere(w):   # other places that use the word: not this road, or the rest of it over the next square
        return sum(1 for y, x, n in words.get(w, ()) if n != name or abs(y - la) > 0.25 or abs(x - lo) > 0.25)
    return not (elsewhere(new) == 0 and elsewhere(old) >= 1)

def fixed_name(name, official):
    """OSM's name with its one misspelt word swapped for the official spelling, in OSM's own capitals style."""
    ws = name.split()
    off = [w for w in re.sub(r'[^A-Za-z0-9 ]+', ' ', official).split()]
    na, no = [_word(w) for w in ws], [_word(w) for w in off]
    for i, w in enumerate(na):
        if w and w not in no:
            for o in off:
                ol = _word(o)
                if ol not in na and _lev(w, ol) <= 2:
                    o2 = o.capitalize() if o.isupper() or o.islower() else o
                    # the official list writes Mcdermott and Oconnor: keep OSM's own McDermott and O'Connor
                    m_ = re.match(r"^([A-Z][a-z]{0,2})(['\u2019]?)([A-Z])", ws[i])
                    if m_ and o2.lower().startswith(m_.group(1).lower()):
                        o2 = m_.group(1) + m_.group(2) + o2[len(m_.group(1)):].capitalize()
                    ws[i] = o2 if ws[i][:1].isupper() else o2.lower()
                    return ' '.join(ws)
    return name

if len(sys.argv) > 1 and sys.argv[1] in ('--prep-speed', '--get-vicmap'):
    if sys.argv[1] == '--prep-speed':
        prep_speed(sys.argv[2], sys.argv[3])
    else:
        try:   # 1.33: if it fails, why goes into data/names_report.txt with the next build
            get_vicmap(sys.argv[2])
        except (Exception, SystemExit) as e_:
            with open('vicnames.why', 'w', encoding='utf-8') as f_:
                f_.write(re.sub(r'\s+', ' ', '%s: %s' % (type(e_).__name__, e_))[:300])
            raise
    sys.exit(0)
# ==== official Victorian data (1.31) end ====
# ==== 1.51: more official lists. Helpers first ====
# Every source below is optional. One that can't be had, or that doesn't look right, is left out (or last month's copy is used) and the
# road data is built as before. What each one gave is written to data/sources_report.txt.
SRC_REPORT = []
def src_say(*a):
    s = ' '.join(str(x) for x in a)
    SRC_REPORT.append(s); print(s, flush=True)
_SWAP = json.loads(os.environ.get('SWAP_HOSTS') or '{}')   # only for testing: addresses to use instead
def net_get(u, tries=3, wait=15, timeout=60, quiet=False, none404=False):
    """The bytes at an address, or None. Asks for them squashed: four times quicker for lists."""
    import urllib.request, urllib.error, gzip
    if os.environ.get('NO_FETCH') == '1':
        return None
    for a, b in _SWAP.items():
        if u.startswith(a):
            u = b + u[len(a):]
    for t_ in range(tries):
        try:
            rq = urllib.request.Request(u, headers={'User-Agent': 'heading-roads-build', 'Accept-Encoding': 'gzip'})
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                d = r.read()
            return gzip.decompress(d) if d[:2] == b'\x1f\x8b' and not u.split('?')[0].endswith('.gz') else d
        except urllib.error.HTTPError as e:
            if none404 and e.code in (204, 404): return b''      # nothing there, rather than something wrong
            NET_WHY[0] = 'the answer was %d' % e.code
            if e.code in (400, 401, 403, 404, 410):   # asking again won't change these
                if not quiet: print('  %s says %d' % (u.split('?')[0][:90], e.code), flush=True)
                return None
            err = e
        except Exception as e:
            err = e; NET_WHY[0] = str(e)[:90]
        if not quiet: print('  try %d failed: %s' % (t_ + 1, str(err)[:160]), flush=True)
        if t_ + 1 < tries:
            time.sleep(wait * (t_ + 1))
    return None
NET_WHY = ['']         # why the last thing that couldn't be had was refused
def net_json(u, **k):
    d = net_get(u, **k)
    try:
        return json.loads(d) if d else None
    except Exception:
        return None
def low_keys(p):
    return {str(k).lower(): v for k, v in (p or {}).items()}
def newest(pkg, kinds):
    """The newest file of a kind in a data portal's package."""
    r = [x for x in ((pkg or {}).get('result') or {}).get('resources') or [] if (x.get('format') or '').strip().lower().lstrip('.') in kinds or re.search(r'\.(%s)$' % '|'.join(kinds), (x.get('url') or '').lower())]
    MON = {m: i for i, m in enumerate(('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'))}
    def when(x):   # by the month in its name ("Speed Signs November 2026", "..._20250515.csv"), then by when it was put up
        s = '%s %s' % (x.get('name') or '', (x.get('url') or '').rsplit('/', 1)[-1])
        m = re.search(r'(20[12]\d)[-_ ]?([01]\d)[-_ ]?([0-3]\d)', s)
        if m:
            return (int(m.group(1)), int(m.group(2)) - 1, int(m.group(3)))
        m = re.search(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[ _-]+(20[12]\d)', s.replace('_', ' ').lower())
        if m:
            return (int(m.group(2)), MON[m.group(1)], 0)
        d = str(x.get('last_modified') or x.get('created') or '')[:10]
        return tuple(int(v) for v in d.split('-')) if re.match(r'\d{4}-\d\d-\d\d$', d) else (0, 0, 0)
    return [x['url'] for x in sorted(r, key=when, reverse=True) if x.get('url')]
def pt_of(g):
    """[lat, lon] of a point, whichever way round it's written, or None if it isn't in Victoria."""
    c = (g or {}).get('coordinates') if isinstance(g, dict) and 'coordinates' in g else [g.get('x'), g.get('y')] if isinstance(g, dict) and 'x' in g else g
    while c and isinstance(c[0], (list, tuple)):
        c = c[0]
    try:
        a, b = float(c[0]), float(c[1])
    except Exception:
        return None
    la, lo = (b, a) if a > 90 else (a, b)
    return (la, lo) if -39.3 < la < -33.9 and 140.9 < lo < 150.1 else None

class Wfs:
    """The state's open map server. One layer at a time, in pages."""
    def __init__(self):
        self.names = None
    def ask(self, q, **k):
        import urllib.parse
        return net_get(VM_WFS + '?' + urllib.parse.urlencode(q), timeout=k.pop('timeout', 120), **k)
    def layer(self, short):
        if self.names is None:
            d = self.ask({'service': 'WFS', 'request': 'GetCapabilities'})
            self.names = re.findall(r'<(?:wfs:)?Name>([^<]+)</(?:wfs:)?Name>', d.decode('utf-8', 'replace')) if d else []
        return next((x for x in self.names if x.lower().split(':')[-1] == short), None)
    def get(self, layer, count, start=0, sort=None, cql=None, bbox=None, props=None, **k):
        q = {'service': 'WFS', 'version': '2.0.0', 'request': 'GetFeature', 'typeNames': layer, 'outputFormat': 'application/json', 'srsName': 'EPSG:4326', 'count': count}
        if start: q['startIndex'] = start
        if sort: q['sortBy'] = sort
        if cql: q['cql_filter'] = cql
        if bbox: q['bbox'] = bbox
        if props: q['propertyName'] = props
        d = self.ask(q, **k)
        try:
            return json.loads(d).get('features') or [] if d else None
        except Exception:
            return None
    def pages(self, layer, sort, cql, limit_s=600, size=5000):
        out, t0 = [], time.time()
        while time.time() - t0 < limit_s:
            f = self.get(layer, size, len(out), sort, cql)
            if f is None:
                return None
            out += f
            if len(f) < size:
                return out
        return None
WFS = Wfs()

def arc_all(url, where='1=1', geom=True, limit_s=900):
    """Every record of a layer on the transport department's map server: [(fields, geometry)], geometry as [lon, lat] numbers."""
    import urllib.parse
    out, t0, size = [], time.time(), 2000
    while time.time() - t0 < limit_s:
        q = {'where': where, 'outFields': '*', 'f': 'json', 'outSR': 4326, 'returnGeometry': 'true' if geom else 'false', 'resultOffset': len(out), 'resultRecordCount': size, 'orderByFields': 'OBJECTID', 'geometryPrecision': 5}
        d = net_json(url + '/query?' + urllib.parse.urlencode(q), timeout=120)
        if (not d or 'features' not in d) and not out:   # its counter may go by another name
            q.pop('orderByFields'); d = net_json(url + '/query?' + urllib.parse.urlencode(q), timeout=120)
        if not d or 'features' not in d:
            return None
        out += [(f.get('attributes') or {}, f.get('geometry')) for f in d['features']]
        if not d['features'] or not (d.get('exceededTransferLimit') or len(d['features']) >= size):
            return out
    return None

def arc_ids(url, limit_s=900):
    """The same, for a layer that can't be read page by page: its record numbers first, then a run of them at a time, in smaller runs where one fails."""
    import urllib.parse
    ask = lambda **q: net_json(url + '/query?' + urllib.parse.urlencode(dict(q, f='json')), tries=3, wait=8, timeout=150)
    t0, info = time.time(), net_json(url + '?f=json') or {}
    say = lambda s: src_say('  %s: %s' % (url.split('/services/')[-1].split('/')[0], s))
    if info.get('error') or not info: say('the layer answers %s' % (json.dumps(info.get('error'))[:200] if info else NET_WHY[0]))
    else: SRC_REPORT.append('  %s fields: %s; %s at a time' % (info.get('name'), ', '.join(f.get('name', '') for f in info.get('fields') or []), info.get('maxRecordCount')))
    d = ask(where='1=1', returnIdsOnly='true') or {}; ids, key = sorted(d.get('objectIds') or []), d.get('objectIdFieldName') or 'OBJECTID'
    if not ids: say('no record numbers: %s' % (json.dumps(d)[:200] if d else NET_WHY[0])); return None
    step = max(50, min(1000, int(info.get('maxRecordCount') or 1000))); out, todo, lost = [], [ids[i:i + step] for i in range(0, len(ids), step)], 0
    while todo:
        if time.time() - t0 > limit_s: say('too slow: %d of %d read' % (len(out), len(ids))); return None
        c = todo.pop(0); d = ask(where='%s>=%d AND %s<=%d' % (key, c[0], key, c[-1]), outFields='*', outSR=4326, returnGeometry='true')
        if d and 'features' in d and (len(d['features']) >= len(c) or len(c) <= 25): out += [(f.get('attributes') or {}, f.get('geometry')) for f in d['features']]
        elif len(c) > 25: todo[:0] = [c[:len(c) // 2], c[len(c) // 2:]]
        else:
            lost += len(c); why = json.dumps(d.get('error'))[:160] if d else NET_WHY[0]
            if lost > 0.05 * len(ids) + 200: say('gave up: %s' % why); return None
    say('%d of %d records read in %.0f s' % (len(out), len(ids), time.time() - t0))
    return out
def way_extra(t, hw):   # what AR needs to know about a road: on a bridge or in a tunnel, how many lanes, one way or not
    def yes(v):
        return bool(v) and v not in ('no', 'building_passage', 'culvert')
    ln = (t.get('lanes') or '').split(';')[0].strip()
    ln = int(ln) if ln.isdigit() and 1 <= int(ln) <= 14 else 0
    ow = 1 if t.get('oneway') in ('yes', '-1') or hw == 'motorway' or t.get('junction') == 'roundabout' else 0
    return (1 if yes(t.get('bridge')) or yes(t.get('tunnel')) else 0, ln, ow)
def way_time(w):   # when it was last edited in OpenStreetMap, 0 if the file doesn't say
    try:
        return max(0, int(w.timestamp.timestamp()))
    except Exception:
        return 0
NX, XT = {}, []         # the bridges, tunnels and roads with a lane count, by the points they go through
def note_extra(t, hw, pts):
    e = way_extra(t, hw)
    if e[0] or e[1]:
        XT.append(e)
        for p in pts:
            NX.setdefault((round(p[1], 5), round(p[2], 5)), []).append(len(XT) - 1)
def extra_of(flat):     # for a line on the map: (bridge or tunnel, lanes, one way) of the road it's part of, or None
    a = NX.get((flat[0], flat[1]))
    if not a:
        return None
    b = NX.get((flat[2], flat[3])) or ()
    c = [i for i in a if i in b]
    return XT[c[0]] if c else None
# ==== 1.51 helpers end ====
SRC = sys.argv[1]
OUT = sys.argv[2] if len(sys.argv) > 2 else 'data'
SIGNALS = sys.argv[3] if len(sys.argv) > 3 else None
CAMERAS = sys.argv[4] if len(sys.argv) > 4 else None
PLACES = sys.argv[5] if len(sys.argv) > 5 else None
BUMPS = sys.argv[6] if len(sys.argv) > 6 else None
LMARKS = sys.argv[7] if len(sys.argv) > 7 else None
BOUNDS = sys.argv[10] if len(sys.argv) > 10 else None   # suburb and locality boundaries
PATHS = sys.argv[8] if len(sys.argv) > 8 else None    # footpaths and driveways: used to tell what kind of lights a set is
POIS = sys.argv[9] if len(sys.argv) > 9 else None     # shops, parks, schools and so on, for the place search
RC = re.compile(r'^[A-Za-z]{0,3}\s?\d{1,3}[A-Za-z]?(\s*[;,/]\s*[A-Za-z]{0,3}\s?\d{1,3}[A-Za-z]?)*$')   # route numbers like 46, M80, B37
CARRD = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential', 'living_street'}
MAJOR = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary'}
ARTERIAL = {'trunk', 'primary', 'secondary', 'tertiary'}
COLOUR = {'secondary': 0, 'primary': 1, 'trunk': 2, 'motorway': 3}
PER_DEG = 10
# Named laneways ("Little Lithgow Street"), service roads and malls: real street names, but not tagged as streets, so they
# used to be left out. Kept only when the name reads like a street's: car parks, drive-throughs, gates and so on don't count.
LANES = {'service', 'pedestrian'}
STREETY = re.compile(r'\b(street|st|road|rd|lane|laneway|place|avenue|ave|court|ct|way|drive|close|crescent|grove|mews|alley|parade|walk|terrace|circuit|boulevard|highway|rise|square|esplanade|gardens?|row|loop|arcade|passage|chase|link|quay|promenade|green|views?|vista|glade|glen|heights|hill|retreat|circle|cove|parkway|outlook|ridge|bend|strand|mall|nook|corner|common|spur|plaza|run|edge|cutting|circus|quadrant|turn|pass|haven|point|lookout|grange|reach|crest|broadway)(\s+(north|south|east|west|n|s|e|w|upper|lower|central))?$', re.I)
NOTLANE = re.compile(r'^\d+(?!\d*(st|nd|rd|th)\b)|#|\bno\.?\s*\d|\b(private|car ?park|carpark|parking|drive.?thro?ugh|drive.?thru|gate \w|deliver\w*|loading|taxi|bus|busway|pick.?up|drop.?off|no access|staff|emergency|weighbridge|corporation lane|corporate lane|unnamed|airside|fire access)\b|^(the )?(lane ?way|lane|service road|service lane|road|access road|square|walk|loop|court)$', re.I)

def lane_name(t):
    n = (t.get('name') or '').strip()
    if not n or not (STREETY.search(n) or re.match(r'the [a-z]', n, re.I)) or NOTLANE.search(n):
        return ''
    if t.get('area') == 'yes' or t.get('service') in ('parking_aisle', 'drive-through', 'emergency_access', 'bus'):
        return ''
    if t.get('service') == 'driveway' and t.get('access') in ('no', 'private'):
        return ''
    return n

def private_name(t):   # 1.25: a private road with a street's name (Treetops Close): it's drawn on the map, so its name goes on it. Nothing else uses it
    n = (t.get('name') or '').strip()
    return n if n and t.get('highway') == 'service' and t.get('service') == 'driveway' and t.get('access') in ('no', 'private') and STREETY.search(n) and not NOTLANE.search(n) and t.get('area') != 'yes' else ''

def thin(pts):   # a line with its points at least 12 m apart, ends kept
    keep = [pts[0]]
    for p_ in pts[1:-1]:
        if hav(keep[-1][1], keep[-1][2], p_[1], p_[2]) >= 12:
            keep.append(p_)
    keep.append(pts[-1])
    fl = []
    for _, la, lo in keep:
        fl.append(round(la, 5)); fl.append(round(lo, 5))
    return fl
ALLCAMS = []   # every camera, for the zoomed-out map (data/cams.json)

def speed_of(t):
    v = (t.get('maxspeed') or '').strip()
    return int(v) if v.isdigit() and 5 <= int(v) <= 130 else 0   # plain km/h numbers only; 0 = unknown

def hav(la1, lo1, la2, lo2):
    r = math.pi / 180
    a = math.sin((la2 - la1) * r / 2) ** 2 + math.cos(la1 * r) * math.cos(la2 * r) * math.sin((lo2 - lo1) * r / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))

def brg(la1, lo1, la2, lo2):
    r = math.pi / 180
    y = math.sin((lo2 - lo1) * r) * math.cos(la2 * r)
    x = math.cos(la1 * r) * math.sin(la2 * r) - math.sin(la1 * r) * math.cos(la2 * r) * math.cos((lo2 - lo1) * r)
    return (math.atan2(y, x) / r) % 360

def diff(a, b):
    return ((a - b + 540) % 360) - 180

def cell(lat, lon):
    return (int(math.floor((lon + 180) * PER_DEG)), int(math.floor((lat + 90) * PER_DEG)))

class PassA(osmium.SimpleHandler):
    """Nodes that lie on named major roads."""
    def __init__(self):
        super().__init__()
        self.major = {}
    def way(self, w):
        t = w.tags
        if t.get('highway') not in MAJOR:
            return
        name = t.get('name') or ''
        if not name:
            ref_ = t.get('ref') or ''
            name = '' if RC.match(ref_) else ref_
        if not name:
            return
        for n in w.nodes:
            self.major.setdefault(n.ref, set()).add(name)

class PassB(osmium.SimpleHandler):
    def __init__(self, majornodes):
        super().__init__()
        self.majornodes = majornodes
        self.names = {}
        self.coords = {}
        self.lines = []
        self.minor = []
        self.bear = {}
        self.short = []
        self.rbs = []; self.rbparts = []
        self.ramps = []     # freeway ramps and slip lanes, geometry only
        self.structs = []   # named tunnels and bridges: (name, kind, flat)
        self.priv = []; self.nlane = 0
        self.tl, self.tm = [], []   # 1.51: when each line and side street was last edited in OpenStreetMap
    def way(self, w):
        t = w.tags
        hw = t.get('highway')
        if hw and hw.endswith('_link'):   # so the app knows you're on a road (it said OFF ROAD on ramps)
            try:
                pl = [(n.lat, n.lon) for n in w.nodes]
            except Exception:
                return
            if len(pl) >= 2:
                keep = [pl[0]]
                for q in pl[1:-1]:
                    if hav(keep[-1][0], keep[-1][1], q[0], q[1]) >= 12:
                        keep.append(q)
                keep.append(pl[-1])
                self.ramps.append([round(v, 5) for q in keep for v in q])
            return
        if hw in LANES:
            nm = lane_name(t)
            if nm:
                try:
                    pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
                except Exception:
                    return
                if len(pts) >= 2 and not (hw == 'pedestrian' and pts[0][0] == pts[-1][0]):
                    self.minor.append((nm, pts, 2, speed_of(t))); self.tm.append(way_time(w)); note_extra(t, hw, pts)   # 2: a laneway
                    self.nlane += 1
            elif private_name(t):
                try:
                    pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
                except Exception:
                    return
                if len(pts) >= 2:
                    self.priv.append((private_name(t), thin(pts)))
            return
        if hw not in CARRD:
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(pts) < 2:
            return
        name = t.get('name') or ''
        if not name:
            ref_ = t.get('ref') or ''
            name = '' if RC.match(ref_) else ref_
        oneway = t.get('oneway')
        roundabout = t.get('junction') == 'roundabout'
        sname, skind = '', ''
        tv, bv = t.get('tunnel'), t.get('bridge')
        if tv and tv not in ('no', 'building_passage', 'culvert'):
            nm_ = t.get('tunnel:name') or (name if re.search(r'tunnel', name, re.I) else '')
            if nm_: sname, skind = nm_, 't'
        if not sname and bv and bv != 'no':
            nm_ = t.get('bridge:name') or (name if re.search(r'bridge|viaduct|flyover', name, re.I) else '')
            if nm_: sname, skind = nm_, 'b'
        if sname and len(pts) >= 2:
            keep_ = [pts[0]]
            for p_ in pts[1:-1]:
                if hav(keep_[-1][1], keep_[-1][2], p_[1], p_[2]) >= 10:
                    keep_.append(p_)
            keep_.append(pts[-1])
            fl_ = []
            for _, la, lo in keep_:
                fl_.append(round(la, 5)); fl_.append(round(lo, 5))
            self.structs.append((sname, skind, fl_))
        if roundabout and len(pts) >= 3:
            cla_, clo_ = sum(p_[1] for p_ in pts) / len(pts), sum(p_[2] for p_ in pts) / len(pts)
            if pts[0][0] == pts[-1][0]:
                self.rbs.append((cla_, clo_, sum(hav(cla_, clo_, p_[1], p_[2]) for p_ in pts) / len(pts)))
            else:
                self.rbparts.append((pts[0][0], pts[-1][0], [(p_[1], p_[2]) for p_ in pts]))
        if hw in COLOUR:
            flat = []
            for _, la, lo in pts:
                flat.append(round(la, 5)); flat.append(round(lo, 5))
            self.lines.append((COLOUR[hw], name or '', flat, speed_of(t))); self.tl.append(way_time(w)); note_extra(t, hw, pts)
        elif name and hw in ('tertiary', 'unclassified', 'residential', 'living_street'):
            # Snap-only lines (not drawn): lets the current-road sign switch instantly on any named street.
            self.minor.append((name, pts, 1 if hw == 'tertiary' else 0, speed_of(t))); self.tm.append(way_time(w)); note_extra(t, hw, pts)
        if name:
            for ref, la, lo in pts:
                if ref in self.majornodes:
                    self.names.setdefault(ref, set()).add(name)
                    self.coords[ref] = (la, lo)
        is_main = oneway in ('yes', '-1') and hw in ARTERIAL and not roundabout
        if is_main:
            rev = oneway == '-1'
            for i, (ref, la, lo) in enumerate(pts):
                if i < len(pts) - 1:
                    b = brg(la, lo, pts[i + 1][1], pts[i + 1][2])
                else:
                    b = brg(pts[i - 1][1], pts[i - 1][2], la, lo)
                if rev:
                    b = (b + 180) % 360
                self.bear.setdefault(ref, []).append(b)
        elif not roundabout:
            length = 0.0
            for i in range(1, len(pts)):
                length += hav(pts[i - 1][1], pts[i - 1][2], pts[i][1], pts[i][2])
                if length > 70:
                    return
            m = pts[len(pts) // 2]
            self.short.append((pts[0][0], pts[-1][0], m[1], m[2]))

ABBR = {'road': 'rd', 'street': 'st', 'avenue': 'ave', 'drive': 'dr', 'highway': 'hwy', 'freeway': 'fwy',
        'boulevard': 'bvd', 'court': 'ct', 'crescent': 'cres', 'parade': 'pde', 'lane': 'ln', 'place': 'pl',
        'terrace': 'tce', 'circuit': 'cct', 'mount': 'mt', 'saint': 'st', 'the': ''}

def norm_road(s):
    toks = re.sub(r'[^a-z0-9 ]+', ' ', str(s).lower()).split()
    return ' '.join(t for t in (ABBR.get(x, x) for x in toks) if t)

print('pass A', flush=True)
A = PassA(); A.apply_file(SRC)
print('major nodes', len(A.major), flush=True)
print('pass B', flush=True)
B = PassB(A.major); B.apply_file(SRC, locations=True)
print('lines', len(B.lines), 'short ways', len(B.short), 'side streets', len(B.minor) - B.nlane, 'named laneways', B.nlane, 'named private roads', len(B.priv), flush=True)
# ---- 1.31: official speed zones and road names (only when the workflow passed them in) ----
SZ = off_load(os.environ.get('SPEEDZONES'))
VN = off_load(os.environ.get('VICNAMES'))
speed_report, name_report = [], []
HIGHER = []             # where the official limit is higher than OpenStreetMap's: (which road, its limit, the official one, name, line)
if SZ or VN:
    print('official data: speed squares', len(SZ), 'name squares', len(VN), flush=True)
    sc, nc = collections.Counter(), collections.Counter()
    fixes = {}    # ('l' or 'm', index) -> new name
    # 1.33: where the schools are (every corner of their grounds), to tell a 60 school zone on an 80 road from a real 60
    SCH = {}
    class SchoolPts(osmium.SimpleHandler):
        def put(self, la, lo):
            SCH.setdefault((int(math.floor(la / 0.003)), int(math.floor(lo / 0.003))), []).append((la, lo))
        def node(self, n):
            if n.tags.get('amenity') in ('school', 'kindergarten') and n.location.valid():
                self.put(n.location.lat, n.location.lon)
        def way(self, w):
            if w.tags.get('amenity') in ('school', 'kindergarten'):
                for n in w.nodes:
                    if n.location.valid():
                        self.put(n.location.lat, n.location.lon)
    if SZ and POIS and os.path.exists(POIS):
        SchoolPts().apply_file(POIS, locations=True)
        print('school points', sum(len(v_) for v_ in SCH.values()), flush=True)
    def near_school(flat, maxd=150):
        for la, lo, _ in off_samples(flat):
            ky, kx = int(math.floor(la / 0.003)), int(math.floor(lo / 0.003))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    for a_, o_ in SCH.get((ky + dy, kx + dx), ()):
                        if hav(la, lo, a_, o_) < maxd:
                            return True
        return False
    hundred = []   # blank side streets given the official 100, looked at again below
    WORDS = name_words([(n_, f_[0], f_[1]) for _, n_, f_, _ in B.lines if n_ and len(f_) > 1] + [(n_, p_[0][1], p_[0][2]) for n_, p_, _, _ in B.minor if n_ and p_]) if VN else {}
    def _official(name, flat, sp, major, key):
        if SZ:
            sp2, why = official_speed(SZ, flat, sp, major, near_school)
            sc[why] += 1
            if why == 'set' and sp2 == 100 and not (key[0] == 'l' and B.lines[key[1]][0] in (0, 1, 2, 3)):
                hundred.append((key, sp, name, flat))
            if why == 'higher':
                HIGHER.append((key, sp, off_vote(SZ, flat)[0], name, flat))
            if why in ('changed', 'higher', 'school60', 'low') and len(speed_report) < 12000:
                what = '%s -> %s' % (sp, sp2) if why == 'changed' else 'kept %s (official %s)' % (sp, off_vote(SZ, flat)[0])
                speed_report.append('%s\t%s\t%s\t%.5f,%.5f' % (why, name or '(no name)', what, flat[0], flat[1]))
            sp = sp2
        if VN and name:
            off, why = name_check(VN, flat, name)
            if why == 'fix' and not slip_ok(name, off, WORDS, flat[0], flat[1]):
                why = 'differs'
            new = fixed_name(name, off) if why == 'fix' else name
            if why == 'fix' and new == name:
                why = 'differs'
            nc[why] += 1
            if why == 'fix':
                fixes[key] = new
                name_report.append('fixed\t%s -> %s\t(official: %s)\t%.5f,%.5f' % (name, new, off, flat[0], flat[1]))
            elif why == 'differs' and len(name_report) < 6000:
                name_report.append('differs\t%s\t(official: %s)\t%.5f,%.5f' % (name, off, flat[0], flat[1]))
        return sp
    for i, (cls, name, flat, sp) in enumerate(B.lines):
        B.lines[i] = (cls, name, flat, _official(name, flat, sp, True, ('l', i)))
    for i, (name, pts, kind, sp) in enumerate(B.minor):
        B.minor[i] = (name, pts, kind, _official(name, [v for _, la, lo in pts for v in (la, lo)], sp, kind == 1, ('m', i)))
    # 1.33: 100 is what the official data gives a road with no sign, new housing estates included. In a street grid (eight or more
    # other streets close by, mostly 60 or less) a blank street stays blank
    if hundred:
        TG = {}
        def tcells(flat):
            return {(int(math.floor(flat[i] / 0.0025)), int(math.floor(flat[i + 1] / 0.0025))) for i in range(0, len(flat) - 1, 2)}
        for kind_, L_ in (('l', B.lines), ('m', B.minor)):
            for i, r_ in enumerate(L_):
                nm_ = r_[1] if kind_ == 'l' else r_[0]
                for c_ in tcells(r_[2] if kind_ == 'l' else [v for _, la, lo in r_[1] for v in (la, lo)]):
                    TG.setdefault(c_, []).append((kind_, i, nm_, r_[3] or 0))
        for key, old, name, flat in hundred:
            m_ = (len(flat) // 4) * 2
            cy, cx = int(math.floor(flat[m_] / 0.0025)), int(math.floor(flat[m_ + 1] / 0.0025))
            nb = {q for dy in (-1, 0, 1) for dx in (-1, 0, 1) for q in TG.get((cy + dy, cx + dx), ()) if q[:2] != key}
            slow = sum(1 for q in nb if 0 < q[3] <= 60); fast = sum(1 for q in nb if q[3] >= 80)
            if len({q[2] for q in nb if q[2]}) >= 8 and slow > fast:
                kind_, i = key
                if kind_ == 'l':
                    c_, n_, f_, _ = B.lines[i]; B.lines[i] = (c_, n_, f_, old)
                else:
                    n_, p_, k_, _ = B.minor[i]; B.minor[i] = (n_, p_, k_, old)
                sc['set'] -= 1; sc['town100'] += 1
                if len(speed_report) < 12000:
                    speed_report.append('town100\t%s\t- (official 100)\t%.5f,%.5f' % (name or '(no name)', flat[0], flat[1]))
    # too many fixes means the matching has gone wrong somewhere: make none rather than rename half of Victoria
    if len(fixes) > 1500:
        print('road names: %d fixes is too many, so none are made' % len(fixes), flush=True)
        name_report.insert(0, 'NOT APPLIED: %d fixes is more than the 1,500 allowed' % len(fixes))
        fixes = {}
    for (kind_, i), new in fixes.items():
        if kind_ == 'l':
            c_, old, f_, s_ = B.lines[i]; B.lines[i] = (c_, new, f_, s_)
        else:
            old, p_, k_, s_ = B.minor[i]; B.minor[i] = (new, p_, k_, s_)
            for ref, _, _ in p_:          # the crossing names that come from this road change with it
                if old in B.names.get(ref, ()):
                    B.names[ref].discard(old); B.names[ref].add(new)
    print('speed limits:', dict(sc), flush=True)
    print('road names:', dict(nc), 'fixed', len(fixes), flush=True)
    if SZ:
        speed_report.insert(0, 'Speed limits from Transport Victoria speed zones: ' + ', '.join('%s %d' % kv for kv in sorted(sc.items())))
        speed_report.insert(1, 'Listed: changed = lowered to the official limit. higher = official is higher, OSM kept. school60 = 60 beside a school on an 80 or faster road, OSM kept. low = official under 30, OSM kept. town100 = official 100 in a street grid, left blank.')
        speed_report.insert(2, 'Counted only: set = blank filled in. school = official 40 (lowest of the day), OSM kept. skip40 = main road with no OSM limit and an official 40, left blank.')
    if VN:
        name_report.insert(0, 'Road names checked against Vicmap Transport: ' + ', '.join('%s %d' % kv for kv in sorted(nc.items())))
if not VN and os.path.exists('vicnames.why'):   # 1.33: it used to leave an empty line, with no way to tell it hadn't run
    name_report.append('Road names were NOT checked this month. ' + open('vicnames.why', encoding='utf-8').read())
    print(name_report[0], flush=True)

# ==== 1.51: every road's pieces on a grid of about 55 m, and the official speed signs ====
WAYS, SEG = [], {}      # WAYS: [name, limit, 'l' or 'm', its place in that list, line]
SG_LA, SG_LO = 0.0005, 0.00063
def seg_build():
    for i, (cls, name, flat, sp) in enumerate(B.lines):
        WAYS.append([name, sp or 0, 'l', i, flat])
    for i, (name, pts, kind, sp) in enumerate(B.minor):
        WAYS.append([name, sp or 0, 'm', i, [v for p in pts for v in (round(p[1], 5), round(p[2], 5))]])
    for w, W in enumerate(WAYS):
        f = W[4]
        for i in range(2, len(f) - 1, 2):
            a, b, c, d = f[i - 2], f[i - 1], f[i], f[i + 1]
            n = int(max(abs(c - a) / SG_LA, abs(d - b) / SG_LO)) + 1
            for k in {int((a + (c - a) * s / n) // SG_LA) * 1000000 + int((b + (d - b) * s / n) // SG_LO) for s in range(n + 1)}:
                o = SEG.get(k); v = w << 12 | i >> 1            # packed small: there are millions of them
                if o is None: SEG[k] = v
                elif type(o) is int: SEG[k] = [o, v]
                else: o.append(v)
def seg_near(la, lo, r=30, name=None, skip=None):
    """The nearest point on a road: (metres, lat, lon, the road's direction there, which way). name: only roads of that name (road_key)."""
    kx, best = 111320 * math.cos(math.radians(la)), None
    ny, nx = int(r / 111320 / SG_LA) + 1, int(r / kx / SG_LO) + 1
    cy, cx = int(la // SG_LA), int(lo // SG_LO)
    for y in range(cy - ny, cy + ny + 1):
        for x in range(cx - nx, cx + nx + 1):
            o = SEG.get(y * 1000000 + x)
            if o is None: continue
            for v in (o,) if type(o) is int else o:
                w, i = v >> 12, (v & 4095) << 1; W = WAYS[w]
                if name is not None and road_key(W[0]) != name or skip and w in skip:
                    continue
                f = W[4]
                ax, ay, dx, dy = (f[i - 1] - lo) * kx, (f[i - 2] - la) * 111320, (f[i + 1] - f[i - 1]) * kx, (f[i] - f[i - 2]) * 111320
                l2 = dx * dx + dy * dy
                u = max(0.0, min(1.0, -(ax * dx + ay * dy) / l2)) if l2 else 0.0
                d = math.hypot(ax + u * dx, ay + u * dy)
                if d <= r and (best is None or d < best[0]):
                    best = (d, la + (ay + u * dy) / 111320, lo + (ax + u * dx) / kx, math.degrees(math.atan2(dx, dy)) % 360, w)
    return best
_RK = {}
def road_key(s):        # one spelling for a road's name: 'Mt Dandenong Rd' and 'MOUNT DANDENONG ROAD' are the same road
    k = _RK.get(s)
    if k is None:
        k = _RK[s] = norm_road(str(s or '').replace("'", '').replace('\u2019', ''))
    return k

class Near200:
    """Things on a grid of about 200 m."""
    def __init__(self):
        self.g = {}
    def add(self, la, lo, v):
        self.g.setdefault((int(la // 0.002), int(lo // 0.0026)), []).append((la, lo, v))
    def find(self, la, lo, r):
        n = int(r / 200) + 1; a, b = int(la // 0.002), int(lo // 0.0026)
        q = ((hav(p[0], p[1], la, lo), p[0], p[1], p[2]) for i in range(-n, n + 1) for k in range(-n, n + 1) for p in self.g.get((a + i, b + k), ()))
        return sorted((x for x in q if x[0] <= r), key=lambda x: x[0])

SIGN_OK = re.compile(r'^(standard speed limit|electronic speed limit|new speed limit|speed limit area|speed limit sign)', re.I)
def sign_day(v):        # when it went up, as seconds, whatever way that's written
    if v in (None, '', 0, '0'):
        return 0
    try:
        f = float(v)
        return f / 1000 if f > 1e11 else f if f > 1e8 else 0
    except (TypeError, ValueError):
        pass
    m = re.match(r'(\d{4})-?(\d\d)-?(\d\d)', str(v)) or None
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.match(r'(\d{1,2})/(\d{1,2})/(\d{4})', str(v))
        if not m:
            return 0
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        import calendar
        return calendar.timegm((y, mo, d, 0, 0, 0))
    except Exception:
        return 0
CSIGNS = []             # signs where the limit changes: [lat, lon, limit, the way you're driving, road]
EVEN = []
def even_out(G):
    """A few metres of 60 in the middle of a 50 road: pieces too short to be matched to the official list keep whatever OpenStreetMap
    had, and the limit in the app flicks over and back as you drive across them. Short stretches between two of the same limit are
    settled here: by the official list, then by the signs, and with neither only where they're very short."""
    EVEN.append(1); at = {}; n = collections.Counter()
    for w, W in enumerate(WAYS):
        if W[0] and W[1]:
            f = W[4]; W_k = road_key(W[0]); at.setdefault((f[0], f[1], W_k), []).append(w); at.setdefault((f[-2], f[-1], W_k), []).append(w)
    ln = lambda f: sum(hav(f[i - 2], f[i - 1], f[i], f[i + 1]) for i in range(2, len(f) - 1, 2))
    done = set()
    for _ in range(4):
        runs, seen = [], set()
        for w, W in enumerate(WAYS):
            if not (W[0] and W[1]) or w in seen: continue
            run, k, side = [w], road_key(W[0]), []
            seen.add(w)
            for p0 in ((W[4][0], W[4][1]), (W[4][-2], W[4][-1])):
                cur, p, got = w, p0, None
                while len(run) < 40:
                    o = [x for x in at.get((p[0], p[1], k), ()) if x != cur]
                    if len(o) == 1 and WAYS[o[0]][1] == W[1] and o[0] not in seen:
                        cur = o[0]; f = WAYS[cur][4]; seen.add(cur); run.append(cur); p = (f[-2], f[-1]) if (f[0], f[1]) == p else (f[0], f[1]); continue
                    v = {WAYS[x][1] for x in o}; got = v.pop() if len(v) == 1 else None; break
                side.append(got)
            if side[0] and side[0] == side[1] != W[1]: runs.append((sum(ln(WAYS[x][4]) for x in run), run, side[0]))
        ch = 0
        for L, run, X in sorted(runs, key=lambda q: q[0]):
            if L >= 250: break
            sp = WAYS[run[0]][1]
            if tuple(run) in done or any(WAYS[x][1] != sp for x in run): continue
            f0, f1 = WAYS[run[0]][4], WAYS[run[-1]][4]; k = road_key(WAYS[run[0]][0])
            near = {WAYS[x][1] for f in {id(f0): f0, id(f1): f1}.values() for p in ((f[0], f[1]), (f[-2], f[-1])) for x in at.get((p[0], p[1], k), ()) if x not in run}
            if near != {X}: continue                 # its neighbours were settled first and are different now
            vo = collections.Counter()
            if SZ:
                for x in run:
                    v = off_vote(SZ, WAYS[x][4], 14)
                    if v[0]: vo[v[0]] += v[2] * ln(WAYS[x][4])
            why = None
            if vo[sp] > vo[X]: n['the official list agrees with it'] += 1; done.add(tuple(run)); continue
            if vo[X] > 0.3 * L: why = 'official'
            elif G and any(s[4] == k and s[2] == sp for x in run for i in (0, len(WAYS[x][4]) - 2) for d, a, o, s in G.find(WAYS[x][4][i], WAYS[x][4][i + 1], 80)):
                n['a sign agrees with it'] += 1; done.add(tuple(run)); continue
            elif L < (120 if X < sp else 40): why = 'short'
            if not why: n['left'] += 1; done.add(tuple(run)); continue
            for x in run:
                W = WAYS[x]
                if W[2] == 'l':
                    c_, n_, f_, _s = B.lines[W[3]]; B.lines[W[3]] = (c_, n_, f_, X)
                else:
                    n_, p_, k_, _s = B.minor[W[3]]; B.minor[W[3]] = (n_, p_, k_, X)
                W[1] = X
            ch += 1; n['evened out (%s)' % why] += 1
            if len(speed_report) < 14000: speed_report.append('evened\t%s\t%s -> %s (%s, %.0f m)\t%.5f,%.5f' % (WAYS[run[0]][0], sp, X, why, L, f0[0], f0[1]))
        if not ch: break
    src_say('Limits, short stretches that differ from the road each side of them: ' + ', '.join('%s %d' % x for x in n.most_common()))
def speed_signs():
    t0, src = time.time(), os.environ.get('SIGNS_JSON')
    if src:
        with open(src, 'rb') as f: raw = f.read()
    else:
        raw = None
        for u in newest(net_json('https://opendata.transport.vic.gov.au/api/3/action/package_show?id=e9036e5f-5569-4dda-8a76-4a196a64edc6'), ('geojson', 'json'))[:2]:
            print('Speed signs:', u, flush=True)
            raw = net_get(u, tries=2, timeout=600)
            if raw: break
    if not raw:
        src_say('Speed signs: not to be had this month'); return
    fs = json.loads(raw).get('features') or []; del raw
    n, kinds, timed, samp = collections.Counter(), collections.Counter(), collections.Counter(), []
    S = []              # [lat, lon, limit, bearing as given, road key, when it went up, way, way's direction]
    for f in fs:
        p = low_keys(f.get('properties')); q = pt_of(f.get('geometry')) or pt_of([p.get('longitude'), p.get('latitude')])
        ty = str(p.get('sign_type') or '').strip(); kinds[ty] += 1
        if any(p.get(k) for k in ('variable_time_1_from', 'variable_time_1_days', 'variable_calendar_type')):
            timed['%s | %s | %s-%s | %s' % (ty[:34], p.get('variable_calendar_type'), p.get('variable_time_1_from'), p.get('variable_time_1_to'), str(p.get('variable_time_1_days'))[:40])] += 1
        if not q: n['no place'] += 1; continue
        if p.get('date_sign_removed'): n['taken down'] += 1; continue
        if not SIGN_OK.match(ty) or re.search(r'time|ahead|end|school', ty, re.I): n['another kind'] += 1; continue
        try:
            v = int(float(p.get('speed')))
        except (TypeError, ValueError):
            n['no limit on it'] += 1; continue
        if v % 10 or not 10 <= v <= 110: n['no limit on it'] += 1; continue
        try:
            brg_ = float(p.get('bearing')) % 360
        except (TypeError, ValueError):
            brg_ = None
        nm = road_key(' '.join(str(p.get(k) or '') for k in ('road_name', 'road_type')).strip())
        w = nm and seg_near(q[0], q[1], 35, nm) or None
        if not w:
            w = seg_near(q[0], q[1], 12)
            if not w: n['not beside a road'] += 1; continue
            n['another name for the road'] += 1
        S.append([w[1], w[2], v, brg_, road_key(WAYS[w[4]][0]), max(sign_day(p.get('date_sign_installed')), sign_day(p.get('date_moa_modifed')), sign_day(p.get('date_moa_modified'))), w[4], w[3]])
        if len(samp) < 3: samp.append(json.dumps(p)[:600])
    del fs
    src_say('Speed signs: %d in the file, %d used. ' % (sum(kinds.values()), len(S)) + ', '.join('%s %d' % x for x in n.most_common()))
    SRC_REPORT.append('  kinds: ' + '; '.join('%s %d' % x for x in kinds.most_common(25)))
    SRC_REPORT.append('  with times: ' + ' // '.join('%s: %d' % x for x in timed.most_common(25)))
    SRC_REPORT.extend('  sample: ' + s for s in samp)
    if len(S) < 200 and not src:
        src_say('Speed signs: too few made sense, so none are used'); return
    G = Near200()
    for s in S: G.add(s[0], s[1], s)
    # 1. The 'official is higher' stretches: believed only where a sign saying so went up after the road was last edited in OpenStreetMap
    #    (the lower limit there may be road works that somebody has seen)
    up = 0; why = collections.Counter()
    for key, osm, off, name, flat in HIGHER:
        k = road_key(name); got = {}
        for i in {0, (len(flat) // 4) * 2, len(flat) - 2}:
            for d, a, o, s in G.find(flat[i], flat[i + 1], 200):
                if s[4] == k: got[id(s)] = s
        if not got: why['no sign on it'] += 1; continue
        if any(s[2] == osm for s in got.values()): why['a sign agrees with the lower limit'] += 1; continue
        ed = (B.tl if key[0] == 'l' else B.tm)[key[1]]
        new = [s for s in got.values() if s[2] == off]
        if not new: why['signs say something else'] += 1; continue
        if not ed or max(s[5] for s in new) <= ed: why['sign is no newer than the map'] += 1; continue
        if key[0] == 'l':
            c_, n_, f_, _ = B.lines[key[1]]; B.lines[key[1]] = (c_, n_, f_, off)
        else:
            n_, p_, k_, _ = B.minor[key[1]]; B.minor[key[1]] = (n_, p_, k_, off)
        up += 1; speed_report.append('raised\t%s\t%s -> %s (a newer sign)\t%.5f,%.5f' % (name or '(no name)', osm, off, flat[0], flat[1]))
    for W in WAYS:
        W[1] = (B.lines[W[3]][3] if W[2] == 'l' else B.minor[W[3]][3]) or 0
    src_say('Limits: %d raised to the official one because of a newer sign. Left as they were: ' % up + ', '.join('%s %d' % x for x in why.most_common()))
    even_out(G)
    # 2. Where a road's limit changes: the sign there says exactly where
    ends = {}
    for w, W in enumerate(WAYS):
        if W[0] and W[1]:
            f = W[4]
            ends.setdefault((f[0], f[1]), []).append((w, 0)); ends.setdefault((f[-2], f[-1]), []).append((w, 1))
    chg = []            # [lat, lon, road, limit one side, a point that way, limit the other side, a point that way]
    for (la, lo), L in ends.items():
        for i in range(len(L)):
            for j in range(i):
                a, b = WAYS[L[i][0]], WAYS[L[j][0]]
                if a[1] != b[1] and a[1] and b[1] and road_key(a[0]) == road_key(b[0]):
                    chg.append((la, lo, road_key(a[0]), L[i], L[j]))
    def away(e):        # the direction from this end into the road
        f = WAYS[e[0]][4]
        return brg(f[0], f[1], f[2], f[3]) if e[1] == 0 else brg(f[-2], f[-1], f[-4], f[-3])
    # Which way round is 'bearing'? Tried both: a sign should show the limit of the road beyond it
    vote, cand = {0: [0, 0], 180: [0, 0]}, []
    for la, lo, k, e1, e2 in chg:
        d1, d2 = away(e1), away(e2)
        if abs(diff(d1, d2)) < 100: continue            # a side branch, not a road carrying on
        for d, a, o, s in G.find(la, lo, 250):
            if s[4] != k or s[3] is None: continue
            for into, lim, frm in ((d1, WAYS[e1[0]][1], WAYS[e2[0]][1]), (d2, WAYS[e2[0]][1], WAYS[e1[0]][1])):
                if s[2] != lim: continue
                cand.append((s, into, lim, frm, d))
                for off in (0, 180):
                    vote[off][0 if abs(diff(s[3] + off, into)) < 60 else 1] += 1
    sc = {o: v[0] / max(1, sum(v)) for o, v in vote.items()}
    best = max(sc, key=sc.get)
    src_say('Speed signs: %d places where a limit changes, %d signs near them. Bearing read as the way %s (%d%% fit, the other way %d%%)' % (len(chg), len({id(c[0]) for c in cand}), 'you drive' if best == 0 else 'the sign faces', round(sc[best] * 100), round(sc[180 - best] * 100)))
    if len(cand) < 100 or sc[best] < 0.55 or sc[best] < 1.5 * sc[180 - best]:
        src_say('Speed signs: which way they face isn\'t clear enough, so the exact change points aren\'t used this month'); return
    pick = {}
    for s, into, lim, frm, d in cand:
        if abs(diff(s[3] + best, into)) < 60 and (id(s) not in pick or d < pick[id(s)][1]):
            pick[id(s)] = (s, d, into)
    for s, d, into in pick.values():
        h = s[7] if abs(diff(s[7], into)) <= 90 else (s[7] + 180) % 360
        CSIGNS.append([round(s[0], 5), round(s[1], 5), s[2], int(round(h)) % 360, WAYS[s[6]][0]])
    src_say('Speed signs: %d kept where the limit changes, in %.0f s' % (len(CSIGNS), time.time() - t0))
try:
    t_ = time.time(); seg_build(); print('road pieces', len(WAYS), 'squares', len(SEG), 'in %.0f s' % (time.time() - t_), flush=True)
    speed_signs()
    if not EVEN: even_out(None)
except Exception as e:
    import traceback; traceback.print_exc()
    src_say('Speed signs failed (the rest is unaffected):', repr(e))
# ==== 1.51 signs end ====

cells = {}
def bucket(k):
    return cells.setdefault(k, {'m': [], 's': [], 'p': [], 'b': [], 'l': [], 'r': [], 'j': [], 'g': [], 't': [], 'c': [], 'x': [], 'u': [], 'k': [], 'v': []})

for cls, name, flat, sp in B.lines:
    seen = set()
    for i in range(0, len(flat), 2):
        seen.add(cell(flat[i], flat[i + 1]))
        if i >= 2:
            la0, lo0, la1, lo1 = flat[i - 2], flat[i - 1], flat[i], flat[i + 1]
            n = int(max(abs(la1 - la0), abs(lo1 - lo0)) * PER_DEG * 2) + 1
            for s_ in range(1, n):
                f = s_ / n
                seen.add(cell(la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f))
    for k in seen:
        bucket(k)['m'].append([cls, name, flat, sp] if sp else [cls, name, flat])

# ---- Roundabout centres (a roundabout drawn as two halves is merged into one) ----
def ring_up(parts):       # pieces that join end to end into a ring are one roundabout, however big: middle and size from the whole ring
    by, left, out = {}, list(range(len(parts))), []
    for i, (a, z, _) in enumerate(parts):
        by.setdefault(a, []).append(i); by.setdefault(z, []).append(i)
    used = set()
    for i in left:
        if i in used:
            continue
        grp, todo = [], [i]
        while todo:
            k = todo.pop()
            if k in used:
                continue
            used.add(k); grp.append(k)
            for e in parts[k][:2]:
                todo += [n for n in by[e] if n not in used]
        ends = collections.Counter(e for k in grp for e in parts[k][:2])
        if len(grp) > 1 and all(v > 1 for v in ends.values()):
            pp = [p for k in grp for p in parts[k][2]]
            la, lo = (min(p[0] for p in pp) + max(p[0] for p in pp)) / 2, (min(p[1] for p in pp) + max(p[1] for p in pp)) / 2
            out.append((la, lo, sum(hav(la, lo, p[0], p[1]) for p in pp) / len(pp)))
        else:
            for k in grp:
                pp = parts[k][2]
                out.append((sum(p[0] for p in pp) / len(pp), sum(p[1] for p in pp) / len(pp), 0))
    return out
B.rbs += ring_up(B.rbparts)
rb_done = []
for la, lo, rad in sorted(B.rbs, key=lambda q: -q[2]):
    if any(abs(la - a) < 0.0004 and abs(lo - o) < 0.0005 and hav(la, lo, a, o) < 35 for a, o in rb_done):
        continue
    rb_done.append((la, lo))
    bucket(cell(la, lo))['r'].append([round(la, 5), round(lo, 5), int(rad)] if rad > 24 else [round(la, 5), round(lo, 5)])
print('roundabouts', len(rb_done), flush=True)

# ---------------- Streets that go through, back streets and dead ends (for how strongly each is drawn) ----------------
class Net(osmium.SimpleHandler):
    """Every road as pieces between junctions."""
    def __init__(self):
        super().__init__()
        self.ways, self.use = [], collections.Counter()
    def way(self, w):
        t = w.tags
        hw = t.get('highway') or ''
        if hw not in CARRD and not hw.endswith('_link') and not (hw in LANES and lane_name(t)):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(pts) < 2:
            return
        ow = 1 if t.get('oneway') == 'yes' or t.get('junction') == 'roundabout' or hw == 'motorway' else -1 if t.get('oneway') == '-1' else 0
        self.ways.append((hw in MAJOR or hw.endswith('_link'), ow, pts, hw == 'motorway' or hw.endswith('_link')))
        for p in pts:
            self.use[p[0]] += 1
        self.use[pts[0][0]] += 1
        self.use[pts[-1][0]] += 1

ROADNX = {}                         # ordinary roads as a one-way-aware network: junction -> [(junction, metres)]
JN = set()                          # points where roads meet: never thinned out, so the app can tell that they do
def thin2(pts):
    keep = [pts[0]]
    for p_ in pts[1:-1]:
        if p_[0] in JN or hav(keep[-1][1], keep[-1][2], p_[1], p_[2]) >= 12:
            keep.append(p_)
    keep.append(pts[-1])
    return [v for p_ in keep for v in (round(p_[1], 5), round(p_[2], 5))]

def street_kinds():
    t0 = time.time()
    G = Net(); G.apply_file(SRC, locations=True)
    ed, nb, at = [], {}, {}          # ed: [a, b, metres, major, oneway, first ref, second ref]
    piece = {}                       # (ref, next ref) -> piece number, both ways round
    for major, ow, pts, fwy in G.ways:
        i0, L = 0, 0.0
        for i in range(1, len(pts)):
            L += hav(pts[i - 1][1], pts[i - 1][2], pts[i][1], pts[i][2])
            if i == len(pts) - 1 or G.use[pts[i][0]] > 1:
                a, b, k = pts[i0][0], pts[i][0], len(ed)
                ed.append((a, b, L, major, ow, fwy))
                nb.setdefault(a, []).append((b, k)); nb.setdefault(b, []).append((a, k))
                at[a], at[b] = pts[i0][1:], pts[i][1:]
                for j in range(i0 + 1, i + 1):
                    piece[(pts[j - 1][0], pts[j][0])] = k
                i0, L = i, 0.0
    G.ways = None
    JN.update(x for x, c in G.use.items() if c > 1)
    # no way out: beyond a bridge (a piece whose removal cuts the network) with only a small patch of ordinary streets behind it
    disc, low, up, order, n_ = {}, {}, {}, [], 0
    size, big = {}, {}
    for root in nb:
        if root in disc:
            continue
        disc[root] = low[root] = n_; n_ += 1; up[root] = None; order.append(root)
        st = [(root, iter(nb[root]))]
        while st:
            u, it = st[-1]
            for v, k in it:
                if k == up[u]:
                    continue
                if v in disc:
                    if disc[v] < low[u]: low[u] = disc[v]
                else:
                    disc[v] = low[v] = n_; n_ += 1; up[v] = k; order.append(v)
                    st.append((v, iter(nb[v])))
                    break
            else:
                st.pop()
                if st and low[u] < low[st[-1][0]]:
                    low[st[-1][0]] = low[u]
    kids, tot = {}, {}
    par = {v: (ed[k][0] if ed[k][1] == v else ed[k][1]) for v, k in up.items() if k is not None}
    own, maj = {}, {}
    for k, e in enumerate(ed):       # each piece counted at whichever end was reached later
        x = e[0] if disc[e[0]] > disc[e[1]] else e[1]
        own[x] = own.get(x, 0.0) + e[2]
        if e[3]: maj[x] = True
    for v in reversed(order):
        p = par.get(v)
        if p is not None:
            own[p] = own.get(p, 0.0) + own.get(v, 0.0)
            if maj.get(v): maj[p] = True
    dead, tops = set(), []
    for v in order:
        k = up[v]
        if k is None or low[v] != disc[v] or ed[k][3]:
            continue
        if own.get(v, 0.0) - 0.0 < 4000 and not maj.get(v):
            tops.append((v, k))
    for v, k in tops:
        if k in dead:
            continue
        todo, seen_ = [v], {v, par[v]}
        dead.add(k)
        while todo:
            x = todo.pop()
            for y, j in nb[x]:
                if j != k: dead.add(j)
                if y not in seen_:
                    seen_.add(y); todo.append(y)
    t1 = time.time()
    # useful ways through: from one bigger road to another without a silly detour
    fw = {}
    for k, (a, b, L, major, ow, fwy) in enumerate(ed):
        if ow >= 0: fw.setdefault(a, []).append((b, L, major, k))
        if ow <= 0: fw.setdefault(b, []).append((a, L, major, k))
        if not fwy:
            if ow >= 0: ROADNX.setdefault(a, []).append((b, L))
            if ow <= 0: ROADNX.setdefault(b, []).append((a, L))
    gate = {x for x, l in nb.items() if any(ed[k][3] for _, k in l) and any(not ed[k][3] for _, k in l)}
    thru = set()
    for g in gate:
        D, pv, H, hit = {g: 0.0}, {}, [(0.0, g)], []
        while H:
            c, u = heapq.heappop(H)
            if c > D[u]: continue
            if u != g and u in gate:
                if c > 70: hit.append((c, u))
                continue
            for v, L, major, k in fw.get(u, ()):
                if major or k in dead: continue
                w = c + L
                if w < 1300 and w < D.get(v, 1e9):
                    D[v] = w; pv[v] = (u, k); heapq.heappush(H, (w, v))
        if not hit: continue
        want, lim = {u: c for c, u in hit}, max(c for c, u in hit)
        M, H, far = {g: 0.0}, [(0.0, g)], {}
        while H and want:
            c, u = heapq.heappop(H)
            if c > M[u]: continue
            if u in want:
                if want.pop(u) > c * 1.12 + 30: far[u] = 1      # quicker to stay on the big roads
            if c > lim: break                                   # everything left is further by the big roads: a real short cut
            for v, L, major, k in fw.get(u, ()):
                if major and c + L < M.get(v, 1e9):
                    M[v] = c + L; heapq.heappush(H, (c + L, v))
        for c, u in hit:
            if u in far: continue
            while u != g:
                u, k = pv[u]; thru.add(k)
    print('streets: pieces', len(ed), 'dead ends', len(dead), 'ways through', len(thru), 'in %.0f + %.0f s' % (t1 - t0, time.time() - t1), flush=True)
    return piece, dead, thru

try:
    PIECE, DEADK, THRUK = street_kinds()
except Exception as e:
    print('Street kinds step failed (streets are all drawn the same):', repr(e), flush=True)
    PIECE, DEADK, THRUK = {}, set(), set()
def split_kinds(pts):
    """A street cut where it changes kind (a through street whose last block is a dead end): [(points, kind)]"""
    out = []
    for i in range(1, len(pts)):
        k = PIECE.get((pts[i - 1][0], pts[i][0]))
        v = 0 if k is None or k in THRUK else 2 if k in DEADK else 1
        if out and out[-1][1] == v:
            out[-1][0].append(pts[i])
        else:
            out.append(([pts[i - 1], pts[i]], v))
    return out
MINOR = []
for name, pts, tert, sp in B.minor:
    if not PIECE or tert == 1:
        MINOR.append((name, thin2(pts), tert, sp, 0))
    else:
        MINOR.extend((name, thin2(p), tert, sp, v) for p, v in split_kinds(pts))
B.minor = MINOR

for name, flat, tert, sp, kind in B.minor:
    seen = set()
    for i in range(0, len(flat), 2):
        seen.add(cell(flat[i], flat[i + 1]))
        if i >= 2:
            la0, lo0, la1, lo1 = flat[i - 2], flat[i - 1], flat[i], flat[i + 1]
            n = int(max(abs(la1 - la0), abs(lo1 - lo0)) * PER_DEG * 2) + 1
            for s_ in range(1, n):
                f = s_ / n
                seen.add(cell(la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f))
    for k in seen:
        bucket(k)['s'].append([name, flat, tert, sp, kind] if kind else [name, flat, tert, sp] if sp else ([name, flat, tert] if tert else [name, flat]))   # tert: 1 collector road, 2 laneway

for name, flat in B.priv:   # each one in the square it starts in, under its own letter: only the names on the map read it
    bucket(cell(flat[0], flat[1])).setdefault('n', []).append([name, flat])

for name, kind, flat in B.structs:
    seen = set()
    for i in range(0, len(flat), 2):
        seen.add(cell(flat[i], flat[i + 1]))
        if i >= 2:
            la0, lo0, la1, lo1 = flat[i - 2], flat[i - 1], flat[i], flat[i + 1]
            n = int(max(abs(la1 - la0), abs(lo1 - lo0)) * PER_DEG * 2) + 1
            for s_ in range(1, n):
                f = s_ / n
                seen.add(cell(la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f))
    for k in seen:
        bucket(k)['u'].append([name, kind, flat])
print('tunnels and bridges', len(B.structs), flush=True)

for flat in B.ramps:   # ramps and slip lanes: 'z' lists only exist in squares that have some
    seen = set()
    for i in range(0, len(flat), 2):
        seen.add(cell(flat[i], flat[i + 1]))
    for k in seen:
        bucket(k).setdefault('z', []).append(flat)
print('ramps', len(B.ramps), flush=True)

# ---- Suburb / town names (nearest centre is shown in the app; no internet needed) ----
TOWNS = []   # for the state view: [lat, lon, name, 0 city / 1 town / 2 village / 3 hamlet, population]
class Places(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
    def node(self, n):
        pl = n.tags.get('place')
        nm = n.tags.get('name')
        if pl in ('city', 'town', 'suburb', 'village', 'hamlet') and nm and n.location.valid():
            self.pts.append((n.location.lat, n.location.lon, nm))
            if pl != 'suburb':
                pop = re.sub(r'[^0-9]', '', (n.tags.get('population') or '').split('.')[0])
                TOWNS.append([round(n.location.lat, 4), round(n.location.lon, 4), nm, {'city': 0, 'town': 1, 'village': 2, 'hamlet': 3}[pl], int(pop) if pop else 0])
nplace = 0
if PLACES and os.path.exists(PLACES):
    PL = Places(); PL.apply_file(PLACES)
    for la, lo, nm in PL.pts:
        bucket(cell(la, lo))['p'].append([round(la, 4), round(lo, 4), nm])
        nplace += 1
print('places', nplace, flush=True)

# ---- Landmarks (named libraries, hospitals, stations, malls, attractions, fuel stops...): [lat, lon, name, kind] ----
LM_KIND = [('amenity', {'library': 'L', 'hospital': 'H', 'townhall': 'T', 'university': 'U', 'college': 'U', 'fire_station': 'F', 'fuel': 'P'}),
           ('tourism', {'attraction': 'A', 'museum': 'A', 'gallery': 'A', 'zoo': 'A', 'theme_park': 'A'}),
           ('shop', {'mall': 'M'}), ('leisure', {'stadium': 'S'}), ('railway', {'station': 'R'})]
class Landmarks(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
    def kind(self, t):
        nm = t.get('name')
        if not nm:
            return None
        for key, m in LM_KIND:
            k = m.get(t.get(key))
            if k:
                return nm, k
        return None
    def node(self, n):
        r = self.kind(n.tags)
        if r and n.location.valid():
            self.pts.append((n.location.lat, n.location.lon, r[0], r[1]))
    def way(self, w):   # buildings and sites drawn as areas: use the middle of their corners
        r = self.kind(w.tags)
        if not r:
            return
        try:
            pl = [(n.lat, n.lon) for n in w.nodes if n.location.valid()]
        except Exception:
            return
        if pl:
            self.pts.append((sum(p[0] for p in pl) / len(pl), sum(p[1] for p in pl) / len(pl), r[0], r[1]))
nlm = 0
if LMARKS and os.path.exists(LMARKS):
    LM = Landmarks(); LM.apply_file(LMARKS, locations=True)
    done_lm = []
    for la, lo, nm, kd in LM.pts:
        if any(n2 == nm and abs(la - a) < 0.0008 and abs(lo - o) < 0.001 and hav(la, lo, a, o) < 80 for a, o, n2 in done_lm):
            continue   # one entry per place, even when it's mapped as both a point and an area
        done_lm.append((la, lo, nm))
        bucket(cell(la, lo))['v'].append([round(la, 5), round(lo, 5), nm, kd])
        nlm += 1
print('landmarks', nlm, flush=True)

# ---- Speed bumps / humps / raised crossings (traffic_calming nodes): [lat, lon, kind] ----
class Bumps(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
        self.lcs = []
        self.sg = []
    def node(self, n):
        v = n.tags.get('traffic_calming')
        if v in ('bump', 'hump', 'table', 'cushion') and n.location.valid():
            self.pts.append((n.location.lat, n.location.lon, v))
        hv = n.tags.get('highway')
        if hv in ('stop', 'give_way') and n.location.valid():
            self.sg.append((n.location.lat, n.location.lon, 0 if hv == 'stop' else 1))
        if n.tags.get('railway') == 'level_crossing' and n.location.valid():
            self.lcs.append((n.location.lat, n.location.lon))
nbump = 0
if BUMPS and os.path.exists(BUMPS):
    BP = Bumps(); BP.apply_file(BUMPS)
    for la, lo, v in BP.pts:
        bucket(cell(la, lo))['b'].append([round(la, 5), round(lo, 5), v])
        nbump += 1
print('speed bumps', nbump, flush=True)
nlc = 0
if BUMPS and os.path.exists(BUMPS):
    done_lc = []
    for la, lo in BP.lcs:
        if any(abs(la - a) < 0.0004 and abs(lo - o) < 0.0005 and hav(la, lo, a, o) < 25 for a, o in done_lc):
            continue   # two crossing points of one dual carriageway become one symbol
        done_lc.append((la, lo))
        bucket(cell(la, lo))['l'].append([round(la, 5), round(lo, 5)])
        nlc += 1
print('level crossings', nlc, flush=True)
nsg = 0
if BUMPS and os.path.exists(BUMPS):
    done_sg = {}
    for la, lo, kd in BP.sg:
        key = (cell(la, lo), kd)
        lst = done_sg.setdefault(key, [])
        if any(abs(la - a) < 0.0002 and abs(lo - o) < 0.0003 and hav(la, lo, a, o) < 12 for a, o in lst):
            continue   # one sign per approach, not one per carriageway node
        lst.append((la, lo))
        bucket(cell(la, lo))['k'].append([round(la, 5), round(lo, 5), kd])
        nsg += 1
print('stop and give-way signs', nsg, flush=True)

njunc = 0
JIDX = {}   # (road a, road b) normalised -> junction positions
for ref, names in B.names.items():
    if len(names) > 1:
        la, lo = B.coords[ref]
        nn = sorted(set(norm_road(x) for x in names))
        for i1 in range(len(nn)):
            for i2 in range(i1 + 1, len(nn)):
                JIDX.setdefault((nn[i1], nn[i2]), []).append((la, lo))
        bucket(cell(la, lo))['j'].append([round(la, 5), round(lo, 5), sorted(names), sorted(A.major[ref])])
        njunc += 1

grid = {}
ngap = 0
for a, b, la, lo in B.short:
    ba, bb = B.bear.get(a), B.bear.get(b)
    if not ba or not bb:
        continue
    if not any(abs(diff(x, y)) > 135 for x in ba for y in bb):
        continue
    gk = (int(la / 0.0005), int(lo / 0.0005))
    dup = False
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for p in grid.get((gk[0] + dx, gk[1] + dy), ()):
                if hav(p[0], p[1], la, lo) < 40:
                    dup = True
    if dup:
        continue
    grid.setdefault(gk, []).append((la, lo))
    bucket(cell(la, lo))['g'].append([round(la, 5), round(lo, 5)])
    ngap += 1


# ---------------- Traffic cameras: OpenStreetMap + optional my_cameras.csv ----------------
NOT_CAMS = {'toll', 'maxweight', 'maxheight', 'maxlength', 'weight', 'parking', 'no_parking', 'access', 'bus_lane', 'hov', 'check', 'mindistance', 'permit'}
class Cam(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
        self.kinds = collections.Counter()
    def node(self, n):
        t = n.tags
        enf = t.get('enforcement')
        speed = t.get('highway') == 'speed_camera'
        if not (speed or (enf and enf != 'no')):
            return
        if not n.location.valid():
            return
        kind = 'speed_camera' if speed and not enf else enf
        self.kinds[kind] += 1
        # 1.26: only cameras that watch drivers' speed and red lights. Toll points, truck weigh points, parking and bus lane cameras aren't warned about.
        if not speed and any(w in NOT_CAMS for w in re.split(r'[;, ]+', enf)) and not re.search(r'speed|signal|light', enf):
            return
        label = t.get('name') or t.get('description') or ''
        self.pts.append((n.location.lat, n.location.lon, label[:80]))

ncam = 0
cam_report = []
try:
    cams = []
    if CAMERAS and os.path.exists(CAMERAS):
        C = Cam(); C.apply_file(CAMERAS)
        cams += C.pts
        cam_report.append('OpenStreetMap cameras read: %d' % len(C.pts))
        cam_report.append('Kinds in the map: ' + ', '.join('%s %d' % kv for kv in C.kinds.most_common()))
    else:
        cam_report.append('No OpenStreetMap camera file given')
    nuser = 0
    for fn in ('my_cameras.csv', 'cameras.csv'):
        if os.path.exists(fn):
            for line in open(fn, encoding='utf-8-sig'):
                parts = [x.strip() for x in line.strip().split(',', 2)]
                try:
                    la, lo = float(parts[0]), float(parts[1])
                except (ValueError, IndexError):
                    continue
                if 33 < abs(la) < 40 and 140 < lo < 151:
                    la = -abs(la)      # the minus sign is easily left off, and it went to the other side of the world without a word
                    cams.append((la, lo, parts[2][:80] if len(parts) > 2 else ''))
                    nuser += 1
    cam_report.append('Cameras from your own file: %d' % nuser)
    cgrid = {}
    for la, lo, label in cams:
        gk = (int(la / 0.0005), int(lo / 0.0005))
        if any(hav(p[0], p[1], la, lo) < 25 for dx in (-1, 0, 1) for dy in (-1, 0, 1) for p in cgrid.get((gk[0] + dx, gk[1] + dy), ())):
            continue
        cgrid.setdefault(gk, []).append((la, lo))
        bucket(cell(la, lo))['c'].append([round(la, 5), round(lo, 5), 'C', label])
        ALLCAMS.append([round(la, 5), round(lo, 5)])
        ncam += 1
    cam_report.append('Cameras saved (merged within 25 m): %d' % ncam)
except Exception as e:
    print('Camera step failed (road data is unaffected):', e, flush=True)
    cam_report.append('Camera step failed: %s' % e)

# ---------------- Suburbs: the real boundaries, as a grid of 50 m squares in each data square ----------------
# q: {n: [names], r: [one entry per row from the south: [name number, squares, name number, squares ...] or how many times the row before repeats]}
SG = 200                                   # squares along each side of a 0.1 degree data square
class Bounds(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.out = []
    def area(self, a):
        t = a.tags
        if t.get('boundary') != 'administrative' or t.get('admin_level') not in ('9', '10'):
            return
        nm = (t.get('name') or '').strip()
        if not nm:
            return
        try:
            rings = []
            for o in a.outer_rings():
                rings.append([(n.lat, n.lon) for n in o])
                for q in a.inner_rings(o):
                    rings.append([(n.lat, n.lon) for n in q])
        except Exception:
            return
        size = abs(sum(r_[i][1] * r_[i + 1][0] - r_[i + 1][1] * r_[i][0] for r_ in rings for i in range(len(r_) - 1)))
        self.out.append((size, nm, rings))

SUBROWS, SUBCEN = {}, {}                  # data square -> 200 rows of [(from, to, name)];  name -> a point inside
def suburb_grid():
    t0 = time.time()
    BO = Bounds(); BO.apply_file(BOUNDS, locations=True)
    step = 1.0 / PER_DEG / SG
    BO.out.sort(key=lambda q: -q[0])       # where two overlap, the smaller one is laid on top
    for size, nm, rings in BO.out:
        rows = {}
        for r_ in rings:
            for (la0, lo0), (la1, lo1) in zip(r_, r_[1:]):
                if la0 == la1:
                    continue
                if la0 > la1:
                    la0, lo0, la1, lo1 = la1, lo1, la0, lo0
                i0, i1 = int(math.ceil((la0 + 90) / step - 0.5)), int(math.ceil((la1 + 90) / step - 0.5))
                for i in range(i0, i1):    # rows whose middle this side crosses
                    y = (i + 0.5) * step - 90
                    rows.setdefault(i, []).append(lo0 + (lo1 - lo0) * (y - la0) / (la1 - la0))
        mid = sorted(rows)
        for i in mid:
            xs = sorted(rows[i])
            for a, b in zip(xs[::2], xs[1::2]):
                j0, j1 = int(math.ceil((a + 180) / step - 0.5)), int(math.ceil((b + 180) / step - 0.5))   # squares whose middle is inside
                while j0 < j1:
                    c = j0 // SG
                    e = min(j1, (c + 1) * SG)
                    SUBROWS.setdefault((c, i // SG), {}).setdefault(i % SG, []).append((j0 - c * SG, e - c * SG, nm))
                    j0 = e
        if mid:
            i = mid[len(mid) // 2]; xs = sorted(rows[i])
            SUBCEN.setdefault(nm, []).append(((i + 0.5) * step - 90, (xs[0] + xs[1]) / 2 if len(xs) > 1 else xs[0]))
    print('suburb boundaries', len(BO.out), 'in %.0f s' % (time.time() - t0), flush=True)
    return len(BO.out)

def suburb_at(la, lo):                     # '' where no boundary covers it
    k = cell(la, lo)
    rows = SUBROWS.get(k)
    if not rows:
        return ''
    i, j = int((la + 90) * PER_DEG * SG) % SG, int((lo + 180) * PER_DEG * SG) % SG
    nm = ''
    for a, b, v in rows.get(i, ()):
        if a <= j < b:
            nm = v
    return nm

NSUB = 0
if BOUNDS and os.path.exists(BOUNDS):
    try:
        NSUB = suburb_grid()
        if NSUB < 2000:                    # Victoria has nearly 3,000: something's wrong with the file, so leave the old way in place
            print('Too few suburb boundaries: the nearest name is used instead', flush=True)
            SUBROWS, SUBCEN, NSUB = {}, {}, 0
        for k, rows in SUBROWS.items():
            if k not in cells:
                continue
            names_, out, last = [], [], None
            for i in range(SG):
                line = [-1] * SG
                for a, b, v in rows.get(i, ()):
                    if v not in names_:
                        names_.append(v)
                    line[a:b] = [names_.index(v)] * (b - a)
                run = []
                for v in line:
                    if run and run[-2] == v:
                        run[-1] += 1
                    else:
                        run += [v, 1]
                if run == last:
                    if isinstance(out[-1], int): out[-1] += 1
                    else: out.append(1)
                else:
                    out.append(run); last = run
            if names_:
                cells[k]['q'] = {'n': names_, 'r': out}
    except Exception as e:
        print('Suburb boundary step failed (the nearest name is used instead):', repr(e), flush=True)
        SUBROWS, SUBCEN, NSUB = {}, {}, 0

# ---------------- Freeway exits and whether an on-ramp lets you re-enter ----------------
FW = {'motorway', 'trunk'}
LINKS = {'motorway_link', 'trunk_link'}
RAMPNM = re.compile(r'(?:\b(?:on|off|in|out)[ -]?ramp|\bramp of{0,2})$', re.I)   # some ramps are drawn as motorways: "Hoddle Street Offramp"
def is_link(t):
    hw = t.get('highway')
    return hw in LINKS or (hw in FW and bool(RAMPNM.search(t.get('name') or '')))
FWNAME = re.compile(r'freeway|fwy|ring road|tollway|motorway|expressway|greensborough bypass', re.I)   # trunk roads only count as freeways if named like one

def clean_dest(n):
    n = re.sub(r'[_\s]+', ' ', n or '').strip()
    n = re.sub(r'\bFwy\b', 'Freeway', n)
    m = re.match(r'^.+?\s+(?:in|out)\s*-\s*(.+?)(?:\s+(?:in|out))?\s+ramp(?:\s+off?)?$', n, re.I)
    if m:
        n = m.group(1)
    n = re.sub(r'[\s-]*\b(?:off|on)?[\s-]*ramp(?:\s+off?)?$', '', n, flags=re.I).strip()
    # 1.30: the other ways ramps get named: "Off ramp to Smith St", "Smith St (off ramp)", "Exit 12 Smith St", "Smith St off", "Smith St Exit"
    n = re.sub(r'\s*\((?:on|off|exit)?[\s-]*ramp\)$', '', n, flags=re.I)
    n = re.sub(r'^(?:on|off|exit)[\s-]*ramp\s+(?:to\s+)?', '', n, flags=re.I)
    n = re.sub(r'^exit\s+\d+[a-z]?\s*[-:]?\s*', '', n, flags=re.I)
    n = re.sub(r'(?<!drop)\s+(?:off|exit)$', '', n, flags=re.I).strip()
    if re.match(r'^(rest area|service centre|truck parking)', n, re.I):
        n = n[:1].upper() + n[1:].lower() if n.islower() else n
        n = re.sub(r'^rest area', 'Rest Area', re.sub(r'^service centre', 'Service Centre', n, flags=re.I), flags=re.I)
    return n
class LinkPass(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.links = []
    def way(self, w):
        t = w.tags
        if not is_link(t):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(pts) < 2:
            return
        if t.get('oneway') == '-1':
            pts.reverse()
        dest = clean_dest((t.get('destination') or t.get('destination:street') or t.get('name') or '').split(';')[0])
        self.links.append({'pts': pts, 'dest': dest})

class NodePass(osmium.SimpleHandler):
    """For the wanted nodes, which roads (and travel bearings) pass through them."""
    def __init__(self, wanted):
        super().__init__()
        self.wanted = wanted
        self.info = {}
    def way(self, w):
        t = w.tags
        hw = 'motorway_link' if is_link(t) else t.get('highway')
        if hw not in CARRD and hw not in LINKS:
            return
        if not any(n.ref in self.wanted for n in w.nodes):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        name = t.get('name') or ''
        rf = t.get('ref') or ''
        rev = t.get('oneway') == '-1'
        fwd_ok = hw == 'motorway' or (hw == 'trunk' and t.get('oneway') in ('yes', '-1') and bool(FWNAME.search(name)))
        for i, (ref, la, lo) in enumerate(pts):
            if ref not in self.wanted:
                continue
            if i < len(pts) - 1:
                b = brg(la, lo, pts[i + 1][1], pts[i + 1][2])
            else:
                b = brg(pts[i - 1][1], pts[i - 1][2], la, lo)
            if rev:
                b = (b + 180) % 360
            self.info.setdefault(ref, []).append((hw, name, b, fwd_ok, rf))

class FwyPass(osmium.SimpleHandler):
    """The freeways themselves, point to point the way the traffic runs: what's further along the one you've just left."""
    def __init__(self):
        super().__init__()
        self.nx = {}
        self.at = {}
    def way(self, w):
        t = w.tags
        hw = t.get('highway')
        if hw not in FW or is_link(t):
            return
        try:
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        ow = t.get('oneway')
        if ow == '-1':
            pts.reverse()
        for r_, la, lo in pts:
            self.at[r_] = (la, lo)
        for a, b in zip(pts, pts[1:]):
            self.nx.setdefault(a[0], []).append(b[0])
            if hw == 'trunk' and ow not in ('yes', '-1'):
                self.nx.setdefault(b[0], []).append(a[0])

nexit = 0
exit_report = []
try:
    LP = LinkPass(); LP.apply_file(SRC, locations=True)
    links = LP.links
    by_start, by_end = {}, {}
    for L in links:
        by_start.setdefault(L['pts'][0][0], []).append(L)
        by_end.setdefault(L['pts'][-1][0], []).append(L)
    wanted = set()
    for L in links:
        wanted.add(L['pts'][0][0]); wanted.add(L['pts'][-1][0])
    NP = NodePass(wanted); NP.apply_file(SRC, locations=True)
    def fw_at(ref):
        return [(n, b, rf) for hw, n, b, ok, rf in NP.info.get(ref, []) if hw in FW and ok and n]
    FP = FwyPass(); FP.apply_file(SRC, locations=True)
    def fwy_ahead(ref, limit=2500):   # every point of the freeway up to that far past here, whatever its name is by then
        dist_, todo = {ref: 0.0}, [ref]
        while todo:
            a = todo.pop()
            for b in FP.nx.get(a, ()):
                q = dist_[a] + hav(*FP.at[a], *FP.at[b])
                if q <= limit and q < dist_.get(b, 1e9):
                    dist_[b] = q
                    todo.append(b)
        return dist_
    def on_road(ref):
        return any(x[0] in CARRD and x[0] != 'motorway' and not x[3] for x in NP.info.get(ref, []))   # a highway like Sydney Rd is a cross road too
    def ramp_ends(L):     # every place an exit can bring you out
        out, seen, todo = [], set(), [L]
        while todo:
            c = todo.pop()
            if id(c) in seen or len(seen) > 40:
                continue
            seen.add(id(c))
            e = c['pts'][-1]
            nxt = [x for x in by_start.get(e[0], []) if x is not c]
            if on_road(e[0]) or not nxt:
                out.append(e)
            for p in c['pts'][1:]:
                todo += [x for x in by_start.get(p[0], []) if x is not c]
        return out
    def fw_reach(L, fname, fref):   # another freeway this exit can put you on, without going out onto a street first
        out, seen, todo = [], set(), [L]
        stay = {n for v in fwy_ahead(L['pts'][0][0]) for hw, n, b, ok, rf in NP.info.get(v, [])}   # where staying on takes you anyway
        while todo:
            c = todo.pop(0)
            if id(c) in seen or len(seen) > 40:
                continue
            seen.add(id(c))
            for p in c['pts'][1:]:
                I = NP.info.get(p[0], [])
                fw = [n for hw, n, b, ok, rf in I if hw == 'motorway' and n and not RC.match(n)]
                if fw:
                    out += [n for hw, n, b, ok, rf in I if hw == 'motorway' and n in fw and n != fname and n not in stay and not (fref and rf == fref)]
                    break
                todo += [x for x in by_start.get(p[0], []) if x is not c] if not on_road(p[0]) else []
        return out[0] if out else ''
    def ramp_starts(L):   # every place you can get onto an on-ramp from
        out, seen, todo = [], set(), [L]
        while todo:
            c = todo.pop()
            if id(c) in seen or len(seen) > 40:
                continue
            seen.add(id(c))
            u = c['pts'][0]
            if any(x[0] == 'motorway' or (x[0] == 'trunk' and x[3]) for x in NP.info.get(u[0], [])):
                continue                       # comes off a freeway: not an on-ramp
            prv = [x for x in by_end.get(u[0], []) if x is not c]
            if on_road(u[0]) or not prv:
                out.append(u)
            for p in c['pts'][:-1]:
                todo += [x for x in by_end.get(p[0], []) if x is not c]
        return out
    joins = {}   # freeway point an on-ramp joins at -> where that ramp can be entered
    for L in links:
        v = L['pts'][-1]
        if fw_at(v[0]) or any(x[0] == 'motorway' for x in NP.info.get(v[0], [])):
            joins.setdefault(v[0], []).extend(ramp_starts(L))
    # A way back on only counts if it's at this interchange: you get onto the on-ramp from the road the exit brought you out on. Before,
    # any on-ramp within 400 m counted, so CityLink's Racecourse Road exit (northbound) said re-entry OK when the only northbound
    # on-ramp is off Mount Alexander Road, one junction further on.
    def roads_at(ref):
        return {n for hw, n, b, ok, rf in NP.info.get(ref, []) if n and hw in CARRD and hw != 'motorway' and not RC.match(n)}
    def same_place(L, ends, u, near=350):
        E, U = set().union(*[roads_at(e[0]) for e in ends]) if ends else set(), roads_at(u[0])
        if not E or not U or E & U or any(hav(u[1], u[2], e[1], e[2]) <= 60 for e in ends):
            return True
        H, D = [(0.0, e[0]) for e in ends], {e[0]: 0.0 for e in ends}   # a different road: only if it's just round the corner
        heapq.heapify(H)
        while H:
            c, a = heapq.heappop(H)
            if a == u[0]:
                return True
            if c > D[a]:
                continue
            for v, m in ROADNX.get(a, ()):
                if c + m <= near and c + m < D.get(v, 1e9):
                    D[v] = c + m
                    heapq.heappush(H, (c + m, v))
        return False
    def reentry(L):
        """Metres from where this exit brings you out to an on-ramp that rejoins the same freeway further along. None if there isn't one."""
        ends, best = ramp_ends(L), None
        for v in fwy_ahead(L['pts'][0][0]):
            for u in joins.get(v, ()):
                for e in ends:
                    if abs(u[1] - e[1]) < 0.006 and abs(u[2] - e[2]) < 0.008:
                        q = hav(u[1], u[2], e[1], e[2])
                        if q <= 400 and (best is None or q < best) and same_place(L, ends, u):
                            best = q
        return best if best is not None else drive_back(L, ends)
    def drive_back(L, ends, limit=1300):
        want = {u[0] for v in fwy_ahead(L['pts'][0][0]) for u in joins.get(v, ()) if same_place(L, ends, u)}
        H, D = [(0.0, e[0]) for e in ends], {e[0]: 0.0 for e in ends}
        heapq.heapify(H)
        while H:
            c, u = heapq.heappop(H)
            if u in want:
                return c
            if c > D[u]:
                continue
            for v, m in ROADNX.get(u, ()):
                if c + m <= limit and c + m < D.get(v, 1e9):
                    D[v] = c + m
                    heapq.heappush(H, (c + m, v))
        return None
    def chain_end(L):
        cur, seen = L, 0
        while seen < 6:
            nxt = [x for x in by_start.get(cur['pts'][-1][0], []) if x is not cur]
            if not nxt or any(x[0] in CARRD for x in NP.info.get(cur['pts'][-1][0], [])):
                break
            cur = nxt[0]; seen += 1
        return cur
    def chain_start(L):
        cur, seen = L, 0
        while seen < 6:
            prv = [x for x in by_end.get(cur['pts'][0][0], []) if x is not cur]
            if not prv or any(x[0] in CARRD for x in NP.info.get(cur['pts'][0][0], [])):
                break
            cur = prv[0]; seen += 1
        return cur
    # on-ramps: ramp start (on a cross road) -> where it joins a freeway
    entries = []
    for L in links:
        v = L['pts'][-1]
        f = fw_at(v[0])
        if not f:
            continue
        first = chain_start(L)
        u = first['pts'][0]
        if any(x[0] == 'motorway' for x in NP.info.get(u[0], [])):
            continue                       # starts on a motorway: an exit running into another ramp, not an on-ramp
        entries.append((u[1], u[2], v[1], v[2], f[0][1], f[0][0], f[0][2], u[0]))
    done = {}
    for L in links:
        s = L['pts'][0]
        f = fw_at(s[0])
        if not f:
            continue
        fname, fb, fref = f[0]
        last = chain_end(L)
        t = last['pts'][-1]
        info = NP.info.get(t[0], [])
        cross, leads = '', False
        others = [(hw, n) for hw, n, b, ok, rf in info if hw in CARRD and n and n != fname and not RC.match(n)]
        fwo = [n for hw, n, b, ok, rf in info if hw == 'motorway' and n and n != fname and not (fref and rf == fref)]
        if fwo:
            cross, leads = fwo[0], True
        elif any((n == fname or (fref and rf == fref)) for hw, n, b, ok, rf in info if hw in FW and ok):
            continue                       # ramp that just rejoins the same freeway
        elif others:
            rank = {'motorway': 5, 'trunk': 4, 'primary': 3, 'secondary': 2, 'tertiary': 1}
            others.sort(key=lambda x: -rank.get(x[0], 0))
            cross = others[0][1]
        else:
            alt = [({'trunk': 4, 'primary': 3, 'secondary': 2, 'tertiary': 1}.get(hw, 0), n) for e in ramp_ends(L) for hw, n, b, ok, rf in NP.info.get(e[0], [])
                   if hw in CARRD and hw != 'motorway' and not ok and n and n != fname and not RC.match(n)]
            cross = max(alt)[1] if alt else next((q for q in (last['dest'], L['dest']) if q and q != fname), '')
        also = '' if leads else fw_reach(L, fname, fref)
        reent = -1
        if leads:
            reent = -2
        else:
            best, ends_ = None, ramp_ends(L)
            for ula, ulo, vla, vlo, vb, vn, vref, uid in entries:
                if vn != fname and not (fref and vref == fref):
                    continue
                if abs(ula - t[1]) > 0.006 or abs(ulo - t[2]) > 0.008:
                    continue
                du = hav(t[1], t[2], ula, ulo)
                if du > 400:
                    continue
                dv = hav(s[1], s[2], vla, vlo)
                if dv > 1500 or abs(diff(brg(s[1], s[2], vla, vlo), fb)) > 70 or abs(diff(vb, fb)) > 60:
                    continue
                if (best is None or du < best) and same_place(L, ends_, (uid, ula, ulo)):
                    best = du
            if best is None:
                best = reentry(L)   # the freeway has changed its name by then, or the ramps fork
            if best is not None:
                reent = int(round(best / 10.0) * 10)
            if also and also != cross:
                cross = also + ' / ' + cross if cross else also
                if reent == -1:
                    reent = -2
        key = (round(s[1], 4), round(s[2], 4))
        if key in done:                    # two ramps leave from the same spot (one each way): the better-known one is kept
            old = done[key]
            if (reent >= 0 and old[4] == -1) or (old[4] == -1 and reent == -2) or (cross and not old[3]):
                old[3], old[4] = cross or old[3], reent if reent != -1 else old[4]
            continue
        ent = [round(s[1], 5), round(s[2], 5), int(round(fb)), cross, reent, fname]
        done[key] = ent
        bucket(cell(s[1], s[2]))['x'].append(ent)
        nexit += 1
        exit_report.append('%s | exit to %s | %s' % (fname, cross or '?', 'leads to freeway' if reent == -2 else ('on-ramp %d m' % reent if reent >= 0 else 'NO RE-ENTRY')))
except Exception as e:
    print('Exit step failed (road data is unaffected):', e, flush=True)
    exit_report.append('Exit step failed: %s' % e)

# ---------------- Traffic lights: [lat, lon] at intersections, [lat, lon, 1] for pedestrian lights ----------------
# OpenStreetMap has one point per approach or per crossing leg, so points are merged. Pedestrian lights are recognised
# by their tags (highway=crossing or traffic_signals, with crossing=traffic_signals / crossing:signals=yes). The same
# tags are also used on the crossing legs of ordinary signalled intersections, so those are folded into the intersection.
class Sig(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.pts = []
    def node(self, n):
        t = n.tags
        main = t.get('highway') == 'traffic_signals'
        ped = (t.get('crossing') == 'traffic_signals' or t.get('crossing:signals') == 'yes'
               or t.get('traffic_signals') in ('pedestrian_crossing', 'pedestrian', 'crossing'))
        if (main or ped) and n.location.valid():
            self.pts.append((n.id, n.location.lat, n.location.lon, ped))

class SigRoads(osmium.SimpleHandler):
    """Names of the roads through each signal point."""
    def __init__(self, ids):
        super().__init__()
        self.names = {i: set() for i in ids}
    def way(self, w):
        if w.tags.get('highway') not in CARRD:
            return
        nm = w.tags.get('name')
        if nm:
            for n in w.nodes:
                if n.ref in self.names:
                    self.names[n.ref].add(norm_road(nm))

class Near:
    """Points on a coarse grid, to find the ones within r metres (r up to about 60)."""
    def __init__(self):
        self.g = {}
    def add(self, la, lo, v):
        self.g.setdefault((int(la / 0.0008), int(lo / 0.0008)), []).append((la, lo, v))
    def find(self, la, lo, r):
        a, b = int(la / 0.0008), int(lo / 0.0008)
        return [q for i in (-1, 0, 1) for k in (-1, 0, 1) for q in self.g.get((a + i, b + k), ()) if hav(q[0], q[1], la, lo) < r]

class SigPaths(osmium.SimpleHandler):
    """Which signal points have a footpath or a driveway through them."""
    def __init__(self, ids):
        super().__init__()
        self.ids, self.foot, self.drive = set(ids), set(), set()
    def way(self, w):
        hw = w.tags.get('highway')
        to = self.foot if hw in ('footway', 'cycleway', 'path', 'pedestrian') else self.drive if hw in ('service', 'track') else None
        if to is not None:
            for n in w.nodes:
                if n.ref in self.ids:
                    to.add(n.ref)

class NearLights(osmium.SimpleHandler):
    """Which lone lights have another road joining within 40 m, and the road points near them (to look for driveways at)."""
    def __init__(self, lone, names):
        super().__init__()
        self.lone, self.names, self.at, self.road, self.seen = lone, names, {}, set(), set()
    def way(self, w):
        hw = w.tags.get('highway') or ''
        if hw not in CARRD and not hw.endswith('_link') and hw not in LANES:
            return
        nm = norm_road(w.tags.get('name') or '')
        for n in w.nodes:
            try:
                la, lo = n.lat, n.lon
            except Exception:
                continue
            for q in self.lone.find(la, lo, 40):
                self.seen.add(q[2])
                self.at.setdefault(n.ref, set()).add(q[2])
                if nm not in self.names[q[2]] or hw.endswith('_link'):
                    self.road.add(q[2])

nsig = nped = 0
if SIGNALS:
    S = Sig(); S.apply_file(SIGNALS)
    R = SigRoads([p[0] for p in S.pts]); R.apply_file(SRC)
    if PATHS and os.path.exists(PATHS):
        SP = SigPaths([p[0] for p in S.pts]); SP.apply_file(PATHS)
        S.pts = [(i, la, lo, ped or (i in SP.foot and i not in SP.drive and len(R.names[i]) < 2)) for i, la, lo, ped in S.pts]
        print('signal points with a footpath through them', len(SP.foot), 'a driveway', len(SP.drive), flush=True)
        # Lights with no other road or driveway within 40 m can't be an intersection: they're pedestrian lights without the tag
        lone = Near()
        for i, la, lo, ped in S.pts:
            if not ped and len(R.names[i]) < 2:
                lone.add(la, lo, i)
        NL = NearLights(lone, R.names); NL.apply_file(SRC, locations=True)
        SP2 = SigPaths(NL.at.keys()); SP2.apply_file(PATHS)
        joined = set(NL.road)
        for ref in SP2.drive:
            joined.update(NL.at[ref])
        S.pts = [(i, la, lo, ped or (i in NL.seen and not any(q[2] in joined for q in lone.find(la, lo, 45)))) for i, la, lo, ped in S.pts]
        print('lights with nothing joining within 40 m (pedestrian)', sum(1 for i in NL.seen if i not in joined), flush=True)
    MJ = Near()
    for r_, ns in A.major.items():
        if r_ in B.coords and len({norm_road(x) for x in ns}) > 1:
            MJ.add(B.coords[r_][0], B.coords[r_][1], None)
    junction, legs = Near(), []
    for nid, la, lo, ped in S.pts:
        if ped and len(R.names[nid]) < 2:
            legs.append((nid, la, lo))          # a crossing on one road: decided below
            continue
        if junction.find(la, lo, 25):
            continue
        junction.add(la, lo, None)
        bucket(cell(la, lo))['t'].append([round(la, 5), round(lo, 5)])
        nsig += 1
    left, near = [q for q in legs if not junction.find(q[1], q[2], 45)], Near()   # the rest belong to those intersections
    for nid, la, lo in left:
        near.add(la, lo, nid)
    used = set()
    for nid, la, lo in left:
        if nid in used:
            continue
        group, todo = [], [(la, lo, nid)]       # everything linked by steps of up to 45 m: all legs of one crossing point
        used.add(nid)
        while todo:
            q = todo.pop()
            group.append(q)
            for x in near.find(q[0], q[1], 45):
                if x[2] not in used:
                    used.add(x[2])
                    todo.append(x)
        roads = set().union(*[R.names[q[2]] for q in group])
        cla, clo = sum(q[0] for q in group) / len(group), sum(q[1] for q in group) / len(group)
        if len(roads) >= 2 or MJ.find(cla, clo, 20):   # crossings on two different roads, or right where two main roads meet: an intersection mapped only by its legs
            bucket(cell(cla, clo))['t'].append([round(cla, 5), round(clo, 5)])
            nsig += 1
        else:
            bucket(cell(cla, clo))['t'].append([round(cla, 5), round(clo, 5), 1])
            nped += 1
print('intersection lights', nsig, 'pedestrian lights', nped, flush=True)

# ==== 1.50: official lists that fill gaps in OpenStreetMap ====
# Each is optional. If a list can't be fetched, the copy kept from the last build (data/official.json) is used, and without
# that the build is OpenStreetMap alone, exactly as before. What was added or changed is written to data/lights_report.txt.
#  - Victorian Traffic Signals (Transport Victoria open data, CC BY 4.0): every working set of lights, and whether it's at an
#    intersection or a pedestrian crossing.
#  - Manningham Traffic Calming Devices (Manningham City Council, CC BY 3.0 AU). No other Victorian council was found
#    publishing its speed bumps (December 2026).
#  - OpenStreetMap's own speed bumps that are drawn as a line or an area, or have two kinds in one tag: the download step
#    only keeps the simple points.
lights_report, OFFICIAL = [], {}
def off_get(u, tries=3, wait=15):
    import urllib.request
    for t_ in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': 'heading-roads-build'}), timeout=45) as r:
                return r.read()
        except Exception as e:
            print('  try %d failed: %s' % (t_ + 1, e), flush=True)
            if t_ + 1 < tries:
                time.sleep(wait)
    return None
def off_last(k):
    try:
        with open(os.path.join(OUT, 'official.json'), encoding='utf-8') as f:
            return json.load(f).get(k) or []
    except Exception:
        return []
def in_vic(la, lo):
    return -39.3 < la < -33.9 and 140.9 < lo < 150.1

def lights_list():   # [[kind, lat, lon, name, council], ...]
    import csv, io
    raw, src = None, os.environ.get('LIGHTS_CSV')
    if src:
        with open(src, 'rb') as f:
            raw = f.read()
    elif os.environ.get('NO_FETCH') != '1':
        urls = []
        d = off_get('https://opendata.transport.vic.gov.au/api/3/action/package_show?id=923af458-363d-469f-bc5e-84746a80b9a2')
        try:
            urls = [x['url'] for x in json.loads(d)['result']['resources'] if 'CSV' in (x.get('format') or '').upper()]
        except Exception:
            pass
        for u in urls + ['https://opendata.transport.vic.gov.au/dataset/923af458-363d-469f-bc5e-84746a80b9a2/resource/1036a318-8867-4dc6-bd84-fc3bcd6cbdb9/download/victorian_traffic_signals.csv']:
            raw = off_get(u)
            if raw:
                break
    out = []
    if raw:
        rows = csv.DictReader(io.StringIO(raw.decode('utf-8-sig', 'replace')))
        for r in rows:
            r = {str(k or '').strip().upper().replace(' ', '_'): str(v or '').strip() for k, v in r.items()}
            col = lambda *n: next((r[k] for q in n for k in r if k.startswith(q)), '')
            try:
                la, lo = float(col('LAT', 'Y')), float(col('LON', 'LNG', 'X'))
            except ValueError:
                continue
            t = col('TYPE', 'SITE_TYPE').upper()
            if in_vic(la, lo) and t:
                out.append([t, round(la, 6), round(lo, 6), col('SITE_NAME', 'NAME'), col('MUNICIPAL', 'COUNCIL')])
    need = 1 if src else 1500
    if len(out) >= need:
        return out, 'this month\'s list'
    if raw is not None:
        print('Official lights: only %d rows made sense, so that file isn\'t used' % len(out), flush=True)
    return off_last('lights'), 'the list kept from last time'

class Spots:
    """Things on a grid of about 200 m, to find the ones within r metres (up to 200)."""
    def __init__(self):
        self.g = {}
    def add(self, la, lo, v):
        self.g.setdefault((int(la // 0.002), int(lo // 0.0026)), []).append((la, lo, v))
    def find(self, la, lo, r):
        a, b = int(la // 0.002), int(lo // 0.0026)
        q = [(hav(p[0], p[1], la, lo), p[0], p[1], p[2]) for i in (-1, 0, 1) for k in (-1, 0, 1) for p in self.g.get((a + i, b + k), ())]
        return sorted((x for x in q if x[0] <= r), key=lambda x: x[0])

class RoadFinder:
    """The nearest point on a road that's in the app's data, from the road lines round about."""
    def near(self, la, lo, r, kinds='ms', word=None):
        best = None
        for k in {cell(la + a * 0.0006, lo + b * 0.0008) for a in (-1, 0, 1) for b in (-1, 0, 1)}:
            c = cells.get(k)
            if not c:
                continue
            kx, ky = 111320 * math.cos(math.radians(la)), 111320
            for t in kinds:
                for w in c.get(t, ()):
                    f = w[2] if t == 'm' else w[1]
                    if word and not re.sub(r'[^A-Z]', '', str(w[1] if t == 'm' else w[0]).upper()).startswith(word):
                        continue
                    for i in range(2, len(f), 2):
                        ax, ay, bx, by = (f[i - 1] - lo) * kx, (f[i - 2] - la) * ky, (f[i + 1] - lo) * kx, (f[i] - la) * ky
                        if min(ax, bx) > r or max(ax, bx) < -r or min(ay, by) > r or max(ay, by) < -r:
                            continue
                        dx, dy = bx - ax, by - ay
                        l2 = dx * dx + dy * dy
                        u = max(0, min(1, -(ax * dx + ay * dy) / l2)) if l2 else 0
                        d = math.hypot(ax + u * dx, ay + u * dy)
                        if d <= r and (best is None or d < best[0]):
                            best = (d, la + (ay + u * dy) / ky, lo + (ax + u * dx) / kx)
            # the point has to be on the road, so this is only as good as the road lines: within r metres or not at all
        return best

def add_lights():
    global nsig, nped
    L, src = lights_list()
    OFFICIAL['lights'] = L
    if not L:
        print('Official traffic lights: none to be had this month, so OpenStreetMap\'s stay as they are', flush=True)
        return
    ours, junc, RF = Spots(), Spots(), RoadFinder()
    for c in cells.values():
        for e in c['t']:
            ours.add(e[0], e[1], e)           # the entry itself, so its kind can be put right in place
        for j in c['j']:
            junc.add(j[0], j[1], [re.sub(r'[^A-Z]', '', str(x).upper()) for x in j[2]])
    isped = lambda e: len(e) > 2 and e[2] == 1
    INT = [q for q in L if q[0].startswith('INT')]
    POS = [q for q in L if q[0].startswith('POS') or q[0].startswith('PED')]
    IS, PS = Spots(), Spots()
    for q in INT:
        IS.add(q[1], q[2], q)
    for q in POS:
        PS.add(q[1], q[2], q)
    n = collections.Counter(); tag = {}
    def new(q, ped):
        la, lo = q[1], q[2]
        words = [x for x in (re.sub(r'[^A-Z]', '', w) for w in re.split(r'/| NR | BTW | AND |-| OF ', q[3].upper())) if len(x) > 2]   # 'MAIN NR PRYOR': it's on Main Road
        def on_road(r):
            p = words and RF.near(la, lo, r + 10, 'ms', words[0]) or None
            if not p:
                m_, s_ = RF.near(la, lo, r, 'm'), RF.near(la, lo, r, 's')
                p = s_ if s_ and (not m_ or s_[0] + 10 < m_[0]) else m_
            return p and p[1:]
        if ped:
            p = on_road(30)
        else:                                 # at the junction with those names, or the nearest one
            j = sorted(junc.find(la, lo, 60), key=lambda x: (-min(2, sum(any(z.startswith(w) for z in x[3]) for w in words)), x[0]))
            j = [x for x in j if x[0] < 45 or any(z.startswith(w) for z in x[3] for w in words)]
            p = (j[0][1], j[0][2]) if j else on_road(40)
        if not p:
            n['not near any road here'] += 1; lights_report.append('no road\t%s\t%s\t%.5f,%.5f' % (q[3], q[4], la, lo)); return
        if any(d < 12 for d, *_ in ours.find(p[0], p[1], 20)):
            n['already there'] += 1; return
        e = [round(p[0], 5), round(p[1], 5)] + ([1] if ped else [])
        bucket(cell(*p))['t'].append(e); ours.add(e[0], e[1], e); tag[id(e)] = 1
        k = 'pedestrian lights added' if ped else 'intersection lights added'
        n[k] += 1; lights_report.append('%s\t%s\t%s\t%.5f,%.5f' % (k[:-6] + ' ADDED', q[3], q[4], e[0], e[1]))
    def turn(e, ped, q):
        if ped:
            e[2:] = [1]
        else:
            del e[2:]
        k = 'made pedestrian' if ped else 'made intersection'
        n[k] += 1; lights_report.append('%s\t%s\t%s\t%.5f,%.5f' % (k, q[3], q[4], e[0], e[1]))
    taken = set()                             # our lights that an official intersection accounts for
    for q in INT:
        got = [x for x in ours.find(q[1], q[2], 90) if not isped(x[3])]
        if got and got[0][0] > 45 and all(IS.find(x[1], x[2], 90)[0][3] is not q for x in got):
            got = []; near_ = 1               # those belong to the next intersection along, which is on the list too
        else:
            near_ = 0
        if got:
            n['match'] += 1; taken.update(id(x[3]) for x in got if x[0] < 70); continue
        ped = [x for x in ours.find(q[1], q[2], 45) if isped(x[3]) and not PS.find(x[1], x[2], 40)]   # ours, but as pedestrian lights, and the state has none there
        if ped:
            for x in ped:
                turn(x[3], False, q); taken.add(id(x[3]))
        else:
            n['next to another set'] += near_; new(q, False)
    for q in POS:
        got = ours.find(q[1], q[2], 70)
        if any(isped(x[3]) for x in got):
            n['match'] += 1; continue
        lone = [x for x in got if x[0] < 60 and id(x[3]) not in taken and not IS.find(x[1], x[2], 60)]   # ours says intersection, and the state has no intersection lights there
        if lone:
            for x in lone[:1]:
                turn(x[3], True, q)
            for x in lone[1:]:                # one crossing of a wide road, mapped as two sets
                if hav(x[1], x[2], lone[0][1], lone[0][2]) < 30:
                    turn(x[3], True, q)
        elif got and got[0][0] < 30:
            n['part of an intersection'] += 1
        else:
            new(q, True)
    extra = sum(1 for c in cells.values() for e in c['t'] if id(e) not in tag and not IS.find(e[0], e[1], 120) and not PS.find(e[0], e[1], 120))
    nsig = sum(1 for c in cells.values() for e in c['t'] if not isped(e)); nped = sum(1 for c in cells.values() for e in c['t'] if isped(e))
    s = 'Official traffic lights (%s): %d intersections, %d pedestrian, %d other. ' % (src, len(INT), len(POS), len(L) - len(INT) - len(POS)) + ', '.join('%s %d' % (k, v) for k, v in n.most_common() if v) + '. Ours that the state doesn\'t list: %d (left alone)' % extra
    lights_report.insert(0, s); print(s, flush=True)
    print('intersection lights', nsig, 'pedestrian lights', nped, flush=True)

BUMP_YES = re.compile(r'\bhumps?\b|\bbumps?\b|speedhump|cushion|raised|flat[ -]?top|plateau|\bplatform|wombat|watts|speed table', re.I)
def bumps_osm():     # [[lat, lon, kind], ...] from the raw download
    raw = os.environ.get('RAWOSM', 'src.osm.pbf')
    if not os.path.exists(raw):
        return []
    import subprocess
    subprocess.run(['osmium', 'tags-filter', raw, 'nw/traffic_calming', '-o', 'tc.osm.pbf', '--overwrite'], check=True)
    KIND, seen, out = {'bump': 'bump', 'mini_bumps': 'bump', 'hump': 'hump', 'double_hump': 'hump', 'table': 'table', 'raised_crosswalk': 'table', 'cushion': 'cushion', 'dip': 'dip'}, collections.Counter(), []
    def kind(t):
        v = t.get('traffic_calming') or ''
        seen[v] += 1
        return next((KIND[x.strip()] for x in v.split(';') if x.strip() in KIND), None)
    class TC(osmium.SimpleHandler):
        def node(self, n_):
            k = kind(n_.tags) if 'traffic_calming' in n_.tags else None
            if k and n_.location.valid():
                out.append((n_.location.lat, n_.location.lon, k))
        def way(self, w):
            k = kind(w.tags) if 'traffic_calming' in w.tags else None
            if not k:
                return
            p = [(q.lat, q.lon) for q in w.nodes if q.location.valid()]
            if len(p) < 2:
                return
            if p[0] == p[-1] and len(p) > 3:
                m = (sum(x[0] for x in p[:-1]) / (len(p) - 1), sum(x[1] for x in p[:-1]) / (len(p) - 1))
            else:
                L_ = [0]
                for i in range(1, len(p)):
                    L_.append(L_[-1] + hav(*p[i - 1], *p[i]))
                if L_[-1] > 60:      # a whole street tagged as having humps: no telling where they are
                    seen['(whole street)'] += 1; return
                h, i = L_[-1] / 2, 1
                while i < len(p) - 1 and L_[i] < h:
                    i += 1
                f = (h - L_[i - 1]) / ((L_[i] - L_[i - 1]) or 1)
                m = (p[i - 1][0] + (p[i][0] - p[i - 1][0]) * f, p[i - 1][1] + (p[i][1] - p[i - 1][1]) * f)
            out.append((m[0], m[1], k))
    TC().apply_file('tc.osm.pbf', locations=True)
    os.remove('tc.osm.pbf')
    print('OpenStreetMap traffic calming, every kind:', ', '.join('%s %d' % x for x in seen.most_common(16)), flush=True)
    return out
def bumps_manningham():
    raw, src = None, os.environ.get('BUMPS_JSON')
    if src:
        with open(src, 'rb') as f:
            raw = f.read()
    elif os.environ.get('NO_FETCH') != '1':
        raw = off_get('https://data.gov.au/geoserver/manningham-traffic-calming-devices/wfs?request=GetFeature&typeName=ckan_9ab1b356_19e1_4954_85ca_6ee279dcdbe5&outputFormat=json', tries=2)
    out, what = [], collections.Counter()
    try:
        fs = json.loads(raw)['features'] if raw else []
    except Exception as e:
        print('Manningham: that wasn\'t the file expected:', repr(e)[:120], flush=True); fs = []
    if fs:
        # The field that says what each device is isn't documented, so it's the one whose words name a hump or a cushion most often
        cols = collections.Counter(k for f in fs for k, v in (f.get('properties') or {}).items() if isinstance(v, str) and BUMP_YES.search(v))
        key = cols.most_common(1)[0][0] if cols else None
        print('Manningham: %d devices, fields %s, kind read from %s' % (len(fs), ', '.join((fs[0].get('properties') or {}).keys())[:300], key), flush=True)
        for f in fs:
            v = str((f.get('properties') or {}).get(key) or '') if key else ''
            what[v[:40]] += 1
            if not BUMP_YES.search(v):
                continue
            g = f.get('geometry') or {}; pts = []
            def walk(c):
                if c and isinstance(c[0], (int, float)):
                    pts.append((c[1], c[0]) if c[0] > 90 else (c[0], c[1]))
                else:
                    for x in c or ():
                        walk(x)
            walk(g.get('coordinates') or [])
            pts = [p for p in pts if in_vic(*p)]
            if pts:
                out.append([round((min(p[0] for p in pts) + max(p[0] for p in pts)) / 2, 6), round((min(p[1] for p in pts) + max(p[1] for p in pts)) / 2, 6), 'cushion' if re.search('cushion', v, re.I) else 'table' if re.search('raised|flat|plateau|platform|wombat|table', v, re.I) else 'hump'])
        print('Manningham kinds:', '; '.join('%s %d' % x for x in what.most_common(25)), flush=True)
    return out or off_last('manningham')
def add_bumps():
    global nbump
    have, RF, n = Spots(), RoadFinder(), collections.Counter()
    for c in cells.values():
        for b in c['b']:
            have.add(b[0], b[1], None)
    def put(la, lo, k, gap, road, who):
        if cell(la, lo) not in cells:
            return
        if have.find(la, lo, gap):
            n[who + ' already there'] += 1; return
        if road:
            p = RF.near(la, lo, road, 'ms')
            if not p:
                n[who + ' not on a road'] += 1; return
            la, lo = p[1], p[2]
            if have.find(la, lo, gap):
                n[who + ' already there'] += 1; return
        bucket(cell(la, lo))['b'].append([round(la, 5), round(lo, 5), k]); have.add(la, lo, None); n[who + ' added'] += 1
    try:
        for la, lo, k in bumps_osm():
            put(la, lo, k, 9, 0, 'OpenStreetMap')
    except Exception as e:
        print('The rest of OpenStreetMap\'s bumps couldn\'t be read:', repr(e), flush=True)
    M = bumps_manningham(); OFFICIAL['manningham'] = M
    for la, lo, k in M:
        put(la, lo, k, 20, 25, 'Manningham')
    nbump = sum(len(c['b']) for c in cells.values())
    s = 'Speed bumps now %d: ' % nbump + ', '.join('%s %d' % x for x in n.most_common())
    lights_report.append(s); print(s, flush=True)
for f_ in (add_lights, add_bumps):
    try:
        f_()
    except Exception as e:
        import traceback; traceback.print_exc()
        print(f_.__name__, 'failed (the rest of the road data is unaffected):', repr(e), flush=True)

# ---------------- State view (data/wide.json): every main road and town in Victoria, simplified for the zoomed-out map ----------------
# r: [class, [lat, lon, steps...]] in 1/10000 degree; class 3 freeway, 2 and 1 highways, 0 other main roads, 4 minor through roads
# n: [name, length in km, line] for names along highways;  t: towns
def join_lines(pieces):
    """Joins pieces that meet end to end, carrying straight on where there's a choice."""
    ends, used, out = {}, [False] * len(pieces), []
    for i, p in enumerate(pieces):
        ends.setdefault(p[0], []).append(i)
        ends.setdefault(p[-1], []).append(i)
    def grow(line):
        while True:
            e, a = line[-1], brg(line[-2][0], line[-2][1], line[-1][0], line[-1][1])
            best = None
            for i in ends.get(e, ()):
                if used[i]:
                    continue
                p = pieces[i]
                rev = p[0] != e
                q = p[-2] if rev else p[1]
                d = abs(diff(brg(e[0], e[1], q[0], q[1]), a))
                if d < 60 and (best is None or d < best[0]):
                    best = (d, i, rev)
            if best is None:
                return
            used[best[1]] = True
            p = pieces[best[1]]
            line.extend(p[::-1][1:] if best[2] else p[1:])
    for i, p in enumerate(pieces):
        if used[i]:
            continue
        used[i] = True
        line = list(p)
        grow(line)
        line.reverse()
        grow(line)
        out.append(line)
    return out

def simplify(line, tol):
    """Drops points that sit within tol metres of a straight line between the ones kept."""
    ky = 111320.0
    kx = ky * math.cos(math.radians(line[0][0]))
    keep, stack = {0, len(line) - 1}, [(0, len(line) - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        ax, ay = line[i][1] * kx, line[i][0] * ky
        dx, dy = line[j][1] * kx - ax, line[j][0] * ky - ay
        l2, far, at = dx * dx + dy * dy, tol, -1
        for k in range(i + 1, j):
            px, py = line[k][1] * kx - ax, line[k][0] * ky - ay
            t = max(0.0, min(1.0, (px * dx + py * dy) / l2)) if l2 else 0.0
            d = math.hypot(px - t * dx, py - t * dy)
            if d > far:
                far, at = d, k
        if at >= 0:
            keep.add(at)
            stack += [(i, at), (at, j)]
    return [line[k] for k in sorted(keep)]

def pack(line):
    q = [(int(round(a * 1e4)), int(round(o * 1e4))) for a, o in line]
    out = [q[0][0], q[0][1]]
    for i in range(1, len(q)):
        if q[i] != q[i - 1]:
            out += [q[i][0] - q[i - 1][0], q[i][1] - q[i - 1][1]]
    return out

wide, wide_ok = {'r': [], 'n': [], 't': TOWNS}, False
try:
    by_class, by_name = {}, {}
    for cls, name, flat, sp in B.lines:
        pts = [(flat[i], flat[i + 1]) for i in range(0, len(flat), 2)]
        by_class.setdefault(cls, []).append(pts)
        if name and cls >= 1:
            by_name.setdefault(name, []).append(pts)
    for name, flat, tert, sp, kind in B.minor:
        if tert:
            by_class.setdefault(4, []).append([(flat[i], flat[i + 1]) for i in range(0, len(flat), 2)])
    def km(line):
        return sum(hav(line[i - 1][0], line[i - 1][1], line[i][0], line[i][1]) for i in range(1, len(line))) / 1000.0
    for cls, pieces in by_class.items():
        for line in join_lines(pieces):
            if km(line) < (0.4 if cls == 4 else 0.12):
                continue
            q = pack(simplify(line, 45))
            if len(q) >= 4:
                wide['r'].append([cls, q])
    for name, pieces in by_name.items():
        for line in join_lines(pieces):
            n = km(line)
            if n >= 12:
                q = pack(simplify(line, 160))
                if len(q) >= 4:
                    wide['n'].append([name, int(round(n)), q])
    wide_ok = True
except Exception as e:
    print('State view step failed (road data is unaffected):', e, flush=True)

# ---------------- Places for the search: shops, food, parks, schools... (data/places.json) and the outlines of the
# bigger ones (data/shapes.json, only opened when you pick one). Everything is searched on the phone.
PCAT = {
 'amenity': {'fast_food': 'Fast food', 'cafe': 'Cafe', 'restaurant': 'Restaurant', 'food_court': 'Food court', 'ice_cream': 'Ice cream', 'pub': 'Pub', 'bar': 'Bar', 'biergarten': 'Bar',
   'fuel': 'Petrol station', 'charging_station': 'EV charger', 'car_wash': 'Car wash', 'car_rental': 'Car hire', 'vehicle_inspection': 'Mechanic', 'pharmacy': 'Pharmacy', 'hospital': 'Hospital',
   'clinic': 'Medical centre', 'doctors': 'Medical centre', 'dentist': 'Dentist', 'veterinary': 'Vet', 'police': 'Police station', 'fire_station': 'Fire station', 'ambulance_station': 'Ambulance station',
   'courthouse': 'Court', 'townhall': 'Town hall', 'community_centre': 'Community centre', 'library': 'Library', 'school': 'School', 'kindergarten': 'Kindergarten', 'childcare': 'Childcare',
   'university': 'University', 'college': 'College', 'bank': 'Bank', 'atm': 'ATM', 'post_office': 'Post office', 'toilets': 'Toilets', 'place_of_worship': 'Church', 'cinema': 'Cinema', 'theatre': 'Theatre',
   'nightclub': 'Bar', 'marketplace': 'Market', 'bbq': 'BBQ', 'parking': 'Car park', 'recycling': 'Recycling', 'waste_transfer_station': 'Tip', 'social_facility': 'Community service',
   'prison': 'Prison', 'grave_yard': 'Cemetery', 'crematorium': 'Cemetery', 'arts_centre': 'Arts centre', 'boat_rental': 'Boat hire', 'animal_shelter': 'Animal shelter', 'events_venue': 'Venue'},
 'shop': {'supermarket': 'Supermarket', 'convenience': 'Convenience store', 'bakery': 'Bakery', 'butcher': 'Butcher', 'greengrocer': 'Fruit shop', 'chemist': 'Pharmacy', 'hardware': 'Hardware store',
   'doityourself': 'Hardware store', 'trade': 'Hardware store', 'mall': 'Shopping centre', 'department_store': 'Department store', 'variety_store': 'Discount store', 'clothes': 'Clothes shop', 'shoes': 'Shoe shop',
   'bicycle': 'Bike shop', 'motorcycle': 'Motorcycle shop', 'car': 'Car dealer', 'car_repair': 'Mechanic', 'car_parts': 'Car parts', 'tyres': 'Tyre shop', 'outdoor': 'Outdoor shop', 'fishing': 'Fishing shop',
   'sports': 'Sports shop', 'pet': 'Pet shop', 'alcohol': 'Bottle shop', 'wine': 'Bottle shop', 'beverages': 'Bottle shop', 'hairdresser': 'Hairdresser', 'beauty': 'Beauty salon', 'electronics': 'Electronics shop',
   'computer': 'Electronics shop', 'mobile_phone': 'Phone shop', 'florist': 'Florist', 'books': 'Book shop', 'newsagent': 'Newsagent', 'garden_centre': 'Plant nursery', 'furniture': 'Furniture shop',
   'optician': 'Optometrist', 'laundry': 'Laundromat', 'dry_cleaning': 'Dry cleaner', 'tattoo': 'Tattooist', 'video_games': 'Game shop', 'games': 'Game shop', 'toys': 'Toy shop', 'charity': 'Op shop', 'second_hand': 'Op shop',
   'deli': 'Deli', 'confectionery': 'Sweets', 'travel_agency': 'Travel agent', 'camera': 'Camera shop', 'photo': 'Camera shop', 'music': 'Music shop', 'musical_instrument': 'Music shop', 'jewelry': 'Jeweller', 'storage_rental': 'Storage'},
 'leisure': {'park': 'Park', 'playground': 'Playground', 'sports_centre': 'Sports centre', 'fitness_centre': 'Gym', 'swimming_pool': 'Swimming pool', 'water_park': 'Swimming pool', 'golf_course': 'Golf course', 'garden': 'Garden',
   'nature_reserve': 'Reserve', 'stadium': 'Stadium', 'dog_park': 'Dog park', 'pitch': 'Sports ground', 'marina': 'Marina', 'track': 'Sports ground', 'bowling_alley': 'Bowling', 'ice_rink': 'Ice rink', 'slipway': 'Boat ramp',
   'miniature_golf': 'Mini golf', 'amusement_arcade': 'Arcade', 'fishing': 'Fishing spot'},
 'tourism': {'attraction': 'Attraction', 'museum': 'Museum', 'gallery': 'Gallery', 'viewpoint': 'Lookout', 'camp_site': 'Camping', 'caravan_site': 'Caravan park', 'hotel': 'Hotel', 'motel': 'Motel', 'hostel': 'Hostel',
   'guest_house': 'Guest house', 'apartment': 'Apartments', 'picnic_site': 'Picnic area', 'zoo': 'Zoo', 'theme_park': 'Theme park', 'wine_cellar': 'Winery'},
 'railway': {'station': 'Train station'}, 'natural': {'beach': 'Beach', 'peak': 'Mountain', 'cave_entrance': 'Cave'}, 'waterway': {'waterfall': 'Waterfall'},
 'boundary': {'national_park': 'National park'}, 'landuse': {'recreation_ground': 'Sports ground', 'cemetery': 'Cemetery', 'winter_sports': 'Ski field'}, 'craft': {'winery': 'Winery', 'brewery': 'Brewery'},
 'healthcare': {'laboratory': 'Pathology', 'physiotherapist': 'Physio', 'psychotherapist': 'Counsellor', 'blood_donation': 'Blood donation'}, 'aeroway': {'aerodrome': 'Airport'}, 'office': {'government': 'Government office'},
}
# a sports pitch by the sport played on it, so "skate park" and "basketball court" can be found
SPORT = [('skateboard', 'Skate park'), ('skateboarding', 'Skate park'), ('australian_football', 'Footy oval'), ('soccer', 'Soccer pitch'), ('futsal', 'Futsal court'), ('basketball', 'Basketball court'),
         ('netball', 'Netball court'), ('tennis', 'Tennis court'), ('cricket_nets', 'Cricket nets'), ('cricket', 'Cricket ground'),
         ('bowls', 'Bowls club'), ('bmx', 'BMX track')]
COURTS = {'Skate park', 'BMX track', 'Footy oval', 'Soccer pitch', 'Futsal court', 'Basketball court', 'Cricket nets'}      # listed even without a name (not tennis: most unnamed ones are in back yards)
UNNAMED_OK = COURTS | {'Toilets', 'Playground', 'EV charger', 'BBQ', 'Dog park', 'ATM', 'Boat ramp', 'Picnic area'}      # worth finding even without a name
SHAPED = {'Park', 'Reserve', 'Garden', 'Golf course', 'Sports ground', 'Shopping centre', 'School', 'Hospital', 'University', 'College', 'National park', 'Cemetery', 'Zoo', 'Theme park', 'Stadium', 'Dog park', 'Airport', 'Racecourse', 'Sports centre'}

def pcat(t):
    for key in ('amenity', 'shop', 'tourism', 'leisure', 'railway', 'healthcare', 'craft', 'natural', 'waterway', 'boundary', 'landuse', 'aeroway', 'office'):
        v = t.get(key)
        if not v:
            continue
        c = PCAT[key].get(v)
        if c:
            return c
        if key == 'shop' and v not in ('vacant', 'no'):
            return 'Shop'
    return None

class Pois(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.out = []      # name, category, lat, lon, address, suburb, outline or None
    def take(self, t):
        c = pcat(t)
        if c and t.get('sport'):
            sp = t.get('sport').replace(' ', '').split(';')
            if 'horse_racing' in sp and t.get('name'):
                c = 'Racecourse'
            elif t.get('leisure') == 'pitch':
                c = next((v for k, v in SPORT if k in sp), c)
            elif t.get('leisure') == 'sports_centre' and len(sp) == 1:
                c = {'tennis': 'Tennis court', 'bowls': 'Bowls club', 'skateboard': 'Skate park', 'bmx': 'BMX track'}.get(sp[0], c)
        if not c or t.get('access') == 'private' and (c in COURTS or c in ('Swimming pool', 'Car park', 'Toilets', 'Playground', 'EV charger', 'Tennis court')) or t.get('disused') == 'yes':
            return None
        if c == 'Church':
            c = {'christian': 'Church', 'muslim': 'Mosque', 'jewish': 'Synagogue', 'buddhist': 'Temple', 'hindu': 'Temple', 'sikh': 'Temple'}.get(t.get('religion'), 'Place of worship')
        nm = (t.get('name') or t.get('brand') or t.get('operator') or '').strip()
        if t.get('leisure') and re.fullmatch(r'((court|pitch|oval|field|ground)s? *(no\.?)?|#)? *[0-9]+[a-z]?', nm, re.I):
            nm = ''        # "Court 3" is no use in a list
        if not nm and c not in UNNAMED_OK:
            return None
        st = (t.get('addr:street') or '').strip()
        ad = ((t.get('addr:housenumber') or '').strip() + ' ' + st).strip() if st else ''
        return nm[:70], c, ad[:60], (t.get('addr:suburb') or t.get('addr:city') or '').strip()
    def node(self, n):
        r = self.take(n.tags)
        if r and n.location.valid():
            self.out.append((r[0], r[1], n.location.lat, n.location.lon, r[2], r[3], None))
    def area(self, a):   # closed ways and multipolygons
        r = self.take(a.tags)
        if not r:
            return
        try:
            rings = [[(n.lat, n.lon) for n in o] for o in a.outer_rings()]
        except Exception:
            return
        rings = [q for q in rings if len(q) >= 4]
        if not rings:
            return
        big = max(rings, key=ring_area)
        la, lo = middle(big)
        self.out.append((r[0], r[1], la, lo, r[2], r[3], rings if r[1] in SHAPED and ring_area(big) > 1500 else None))

def ring_area(g):   # square metres
    k = math.cos(g[0][0] * math.pi / 180) * 111320
    return abs(sum((g[i - 1][1] - g[0][1]) * k * (g[i][0] - g[0][0]) * 111320 - (g[i][1] - g[0][1]) * k * (g[i - 1][0] - g[0][0]) * 111320 for i in range(1, len(g)))) / 2

def middle(g):   # centre of gravity of the outline
    x = y = s = 0.0
    a0, o0 = g[0]
    for i in range(1, len(g)):
        ax, ay, bx, by = g[i - 1][1] - o0, g[i - 1][0] - a0, g[i][1] - o0, g[i][0] - a0
        c = ax * by - bx * ay
        s += c; x += (ax + bx) * c; y += (ay + by) * c
    if abs(s) < 1e-14:
        return sum(q[0] for q in g) / len(g), sum(q[1] for q in g) / len(g)
    return a0 + y / (3 * s), o0 + x / (3 * s)

def thin(g, tol):   # drop points that hardly change the outline (tol in metres), keeping it closed
    k = math.cos(g[0][0] * math.pi / 180) * 111320
    P_ = [(q[1] * k, q[0] * 111320) for q in g]
    keep = {0, len(g) - 1, len(g) // 2}
    st = [(0, len(g) // 2), (len(g) // 2, len(g) - 1)]
    while st:
        a, c = st.pop()
        ax, ay = P_[a]; dx, dy = P_[c][0] - ax, P_[c][1] - ay; L = math.hypot(dx, dy)
        m, md = -1, tol
        for i in range(a + 1, c):
            d = abs((P_[i][0] - ax) * dy - (P_[i][1] - ay) * dx) / L if L > 0.1 else math.hypot(P_[i][0] - ax, P_[i][1] - ay)
            if d > md:
                m, md = i, d
        if m > 0:
            keep.add(m); st += [(a, m), (m, c)]
    return [g[i] for i in sorted(keep)]

places_out = shapes_out = None
if POIS and os.path.exists(POIS):
    try:
        t0 = time.time()
        PO = Pois(); PO.apply_file(POIS, locations=True)
        sub = [(la, lo, nm) for k in cells.values() for la, lo, nm in k['p']]
        subs, sgrid = [], {}
        for la, lo, nm in sub:
            subs.append([nm, int(round((la + 39.3) * 1e4)), int(round((lo - 140.9) * 1e4))])
            sgrid.setdefault((int(la * 10), int(lo * 10)), []).append((la, lo, len(subs) - 1))
        for nm, l_ in SUBCEN.items():           # suburbs with a boundary but no name-point of their own
            for la, lo in l_:
                if not any(q[2] < len(subs) and subs[q[2]][0] == nm for i in (-1, 0, 1) for j in (-1, 0, 1) for q in sgrid.get((int(la * 10) + i, int(lo * 10) + j), ())):
                    subs.append([nm, int(round((la + 39.3) * 1e4)), int(round((lo - 140.9) * 1e4))])
                    sgrid.setdefault((int(la * 10), int(lo * 10)), []).append((la, lo, len(subs) - 1))
        def suburb(la, lo, want):
            best, bd, near = -1, 1e9, []
            want = want or suburb_at(la, lo).lower()
            for r in (1, 3):
                for i in range(-r, r + 1):
                    for j in range(-r, r + 1):
                        near += sgrid.get((int(la * 10) + i, int(lo * 10) + j), [])
                if near:
                    break
            k = math.cos(la * math.pi / 180)
            for a, o, ix in near:
                d = (a - la) ** 2 + ((o - lo) * k) ** 2
                if want and subs[ix][0].lower() == want and d < 0.008:
                    return ix        # the address says which suburb it's in
                if d < bd:
                    best, bd = ix, d
            return best
        names, nidx, cats, cidx, addr, aidx, flat, shp, seen = [], {}, [], {}, [], {}, [], {}, {}
        def ix(L, D, v):
            if v not in D:
                D[v] = len(L); L.append(v)
            return D[v]
        # areas first, so a shop mapped as both a building and a point keeps its outline and appears once
        PO.out.sort(key=lambda q: (q[6] is None, q[0]))
        n = 0
        for nm, c, la, lo, ad, sb, rings in PO.out:
            k = (nm, c, int(la * 1000), int(lo * 1000))
            if any((nm, c, k[2] + i, k[3] + j) in seen and hav(la, lo, *seen[(nm, c, k[2] + i, k[3] + j)]) < (90 if nm or c in COURTS else 25) for i in (-1, 0, 1) for j in (-1, 0, 1)):
                continue
            seen[k] = (la, lo)
            flat += [ix(names, nidx, nm), ix(cats, cidx, c), int(round((la + 39.3) * 1e5)), int(round((lo - 140.9) * 1e5)), suburb(la, lo, sb.lower()), ix(addr, aidx, ad) if ad else -1]
            if rings:
                gs = []
                for g in sorted(rings, key=ring_area, reverse=True)[:4]:
                    A = ring_area(g)
                    if A < 1500:
                        continue
                    t = thin(g, 5 if A < 5e4 else 12 if A < 1e6 else 45 if A < 5e7 else 150)
                    out, pa, po = [], 0, 0
                    for q in t:
                        a, o = int(round((q[0] + 39.3) * 1e5)), int(round((q[1] - 140.9) * 1e5))
                        out += [a - pa, o - po]; pa, po = a, o
                    if len(out) >= 8:
                        gs.append(out)
                if gs:
                    shp[n] = gs
            n += 1
        places_out = json.dumps({'n': names, 'c': cats, 'a': addr, 's': subs, 'p': flat}, separators=(',', ':'), ensure_ascii=False)
        shapes_out = json.dumps(shp, separators=(',', ':'))
        print('search places', n, 'names', len(names), 'outlines', len(shp), 'MB %.1f + %.1f' % (len(places_out.encode()) / 1e6, len(shapes_out) / 1e6), 'in %.0f s' % (time.time() - t0), flush=True)
        print('  ' + ', '.join('%s %d' % kv for kv in collections.Counter(cats[flat[i + 1]] for i in range(0, len(flat), 6)).most_common(25)), flush=True)
    except Exception as e:
        print('Place search step failed (road data is unaffected):', repr(e), flush=True)

# ---------------- Named places that fill the map's blank spaces (app 1.41): industrial estates and business parks (4), terminal stations,
# treatment plants, quarries, depots (5) and big named buildings (6). [kind, name, [outlines]] in every square they touch ----------------
ZKEYS = ['wr/landuse=industrial,commercial,quarry,landfill,depot,port,military,railway', 'wr/power=substation,plant', 'wr/man_made=wastewater_plant,water_works,works', 'wr/amenity=prison', 'wr/building=industrial,warehouse,commercial,office,factory,manufacture']
ZJUNK = re.compile(r'(the )?(building|unit|shed|block|warehouse|factory|store|gate|dock|office|workshop|industrial( estate| area)?|business park|substation|car ?park|site|stage|lot|bay|garage|reception|admin\w*)s?[ .#-]*[0-9a-z]{0,3}|[0-9 ./&,-]+[a-z]?|[a-z][0-9]*', re.I)
def zone_kind(t):
    if t.get('disused') == 'yes' or t.get('abandoned') == 'yes' or t.get('shop') or t.get('amenity') in ('hospital', 'university', 'college', 'school', 'kindergarten', 'place_of_worship'):
        return None, 0
    if t.get('power') in ('substation', 'plant') or t.get('man_made') in ('wastewater_plant', 'water_works', 'works') or t.get('amenity') == 'prison' or t.get('landuse') in ('quarry', 'landfill', 'depot', 'port', 'military', 'railway'):
        return 5, 2500
    if t.get('landuse') in ('industrial', 'commercial'):
        return 4, 8000
    if t.get('building'):
        return 6, 2500
    return None, 0
def zenc(g):   # an outline as letters, about 1 m steps: small, and the same packing the app's shopping centres use
    r, pa, po = [], 0, 0
    for la, lo in g:
        a, o = int(round(la * 1e5)), int(round(lo * 1e5))
        for v in (a - pa, o - po):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 32:
                r.append(chr((32 | (v & 31)) + 63)); v >>= 5
            r.append(chr(v + 63))
        pa, po = a, o
    return ''.join(r)
class Zones(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.out = []; self.n = collections.Counter()
    def area(self, a):
        t = a.tags
        nm = re.sub(r'\s+', ' ', t.get('name') or '').strip()
        if not 3 <= len(nm) <= 60 or ZJUNK.fullmatch(nm):
            return
        k, least = zone_kind(t)
        if not k:
            return
        try:
            rings = [[(n.lat, n.lon) for n in o] for o in a.outer_rings()]
        except Exception:
            return
        rings = sorted(((ring_area(q), q) for q in rings if len(q) >= 4), key=lambda z: -z[0])
        if not rings or rings[0][0] < least or rings[0][0] > 6e7:
            return
        big = rings[0][0]
        gs = [thin(q, 2 if A < 3e4 else 4 if A < 1e6 else 12)[:-1] for A, q in rings[:5] if A > max(1000, big * 0.08)]
        gs = [q for q in gs if len(q) >= 3]
        if gs and all(-39.3 < la < -33.9 and 140.9 < lo < 150.1 for la, lo in gs[0]):
            self.out.append((big, k, nm, gs)); self.n[k] += 1
def add_zones():
    raw = os.environ.get('RAWOSM', 'src.osm.pbf')      # the Victoria download is still here when this runs
    if not os.path.exists(raw):
        print('Named estates: no Victoria download to read them from, so none this month', flush=True); return
    import subprocess
    t0 = time.time()
    subprocess.run(['osmium', 'tags-filter', raw] + ZKEYS + ['-o', 'zones.osm.pbf', '--overwrite'], check=True)
    Z = Zones(); Z.apply_file('zones.osm.pbf', locations=True)
    os.remove('zones.osm.pbf')
    seen = {}; kept = 0
    for A, k, nm, gs in sorted(Z.out, key=lambda z: -z[0]):       # the same name on a site and on the building in it: the site
        la, lo = middle(gs[0] + gs[0][:1])
        if any(hav(la, lo, *q) < 500 for q in seen.get(nm.lower(), ())):
            continue
        seen.setdefault(nm.lower(), []).append((la, lo)); kept += 1
        row = [k, nm, [zenc(q) for q in gs]]
        las = [p[0] for q in gs for p in q]; los = [p[1] for q in gs for p in q]
        (x0, y0), (x1, y1) = cell(min(las), min(los)), cell(max(las), max(los))
        for x in range(min(x0, x1), max(x0, x1) + 1):
            for y in range(min(y0, y1), max(y0, y1) + 1):
                if (x, y) in cells:
                    cells[(x, y)].setdefault('zn', []).append(row)
    print('Named estates and business parks %d, stations, plants and depots %d, big named buildings %d; %d kept, in %.0f s' % (Z.n[4], Z.n[5], Z.n[6], kept, time.time() - t0), flush=True)
try:
    add_zones()
except Exception as e:
    print('Named estates step failed (road data is unaffected):', repr(e), flush=True)

# ---------------- Car parks (app 1.43): the ways in and out, the lanes through them and the parking aisles ----------------
# A lane is kept only if it's in a car park, or on a way between one and a street. House driveways, back lanes, loading docks, staff-only
# lanes and anything past a locked gate or bollards are left out. In every square: pl = [flags, packed line] (1 one way, 2 a way in, out or
# through (the rest are aisles), 4 starts at a street, 8 ends at one) and pa = packed outlines of the car parks themselves.
LOT_SHUT = {'no', 'private', 'residents', 'resident', 'employees', 'staff', 'permit', 'delivery', 'emergency', 'military', 'agricultural', 'forestry', 'official', 'hov', 'psv', 'bus'}
LOT_EDGE = {'street_side', 'lane', 'on_kerb', 'half_on_kerb', 'on_street', 'layby', 'shoulder'}     # spaces along a street, not a car park
LOT_NAME = ['private', 'car park', 'carpark', 'parking', 'drive thr', 'drive-thr', 'drive in', 'gate ', 'deliver', 'loading', 'taxi', 'bus ', 'pick up', 'pickup',
            'drop-off', 'drop off', 'no access', 'staff', 'weighbridge', 'r.o.w', 'corporation lane', 'driveway', 'hardstand', 'terminal 1', 'truck stop']   # the app's own list (NOT_LANE)
LOT_ROADS = CARRD | {'motorway_link', 'trunk_link', 'primary_link', 'secondary_link', 'tertiary_link'}
def lot_access(t, keys=('motorcar', 'motor_vehicle', 'vehicle', 'access')):   # True: a member of the public can drive in
    for k in keys:
        v = t.get(k)
        if v:
            return v not in LOT_SHUT
    return True
def lot_drawn(t):      # a service road with a street's name: the app already draws it as a street
    n = (t.get('name') or '').lower()
    return bool(n) and not n[0].isdigit() and not any(q in n for q in LOT_NAME)
def lot_level(t):      # under the ground or a roof, or an upper deck's aisles: they'd be drawn over the building and over each other. Ramps up stay
    if t.get('tunnel') not in (None, 'no') or t.get('indoor') == 'yes' or t.get('covered') in ('yes', 'building_passage') or t.get('location') == 'underground':
        return True
    f = [[float(q) for q in re.findall(r'-?\d+(?:\.\d+)?', t.get(k) or '')] for k in ('layer', 'level')]
    if any(q and max(q) < 0 for q in f):
        return True
    return t.get('service') == 'parking_aisle' and (bool(f[1]) and min(f[1]) >= 1 or bool(f[0]) and min(f[0]) >= 2)
class LotAreas(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.open = []; self.shut = []; self.under = []      # [(outline, area)]
    def area(self, a):
        t = a.tags
        kind = t.get('parking') or 'surface'
        if t.get('amenity') != 'parking' or kind in LOT_EDGE:
            return
        try:
            rings = [[(n.lat, n.lon) for n in o] for o in a.outer_rings()]
        except Exception:
            return
        for q in rings:
            A = ring_area(q) if len(q) >= 4 else 0
            if A < 60:
                continue
            (self.shut if not lot_access(t) else self.under if kind in ('underground', 'multi-storey', 'rooftop', 'garage', 'garages') else self.open).append((q, A))
class LotLanes(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.stop = set(); self.door = set(); self.ways = []
    def node(self, n):
        t = n.tags
        b = t.get('barrier')
        if t.get('amenity') == 'parking_entrance' and lot_access(t):
            self.door.add(n.id)
        if b and (b in ('bollard', 'block', 'jersey_barrier', 'log', 'chain', 'debris', 'fence', 'wall') or b in ('gate', 'swing_gate', 'lift_gate', 'sliding_gate') and (not lot_access(t) or t.get('locked') == 'yes')):
            self.stop.add(n.id)
    def way(self, w):
        t = w.tags
        sv = t.get('service') or ''
        if t.get('highway') != 'service' or t.get('area') == 'yes' or lot_drawn(t) or not lot_access(t) or sv in ('drive-through', 'emergency_access', 'bus', 'busway', 'slipway', 'layby') or t.get('bus') == 'designated':
            return
        try:
            p = [(n.ref, n.lat, n.lon) for n in w.nodes]
        except Exception:
            return
        if len(p) < 2:
            return
        ow = t.get('oneway')
        if ow == '-1':
            p.reverse()
        self.ways.append((p, 1 if ow in ('yes', '1', 'true', '-1') or t.get('junction') == 'roundabout' else 0, sv == 'parking_aisle', lot_level(t), sv == 'alley'))
class LotStreets(osmium.SimpleHandler):      # which points of the lanes are on a street
    def __init__(self, want):
        super().__init__()
        self.want = want; self.hit = set()
    def way(self, w):
        t = w.tags; h = t.get('highway')
        if h in LOT_ROADS or h == 'service' and t.get('area') != 'yes' and lot_drawn(t):
            for n in w.nodes:
                if n.ref in self.want:
                    self.hit.add(n.ref)
class LotGrid:       # which car park a point is in
    S = 0.002
    def __init__(self, polys):
        self.g = {}
        for q, A in polys:
            la = [p[0] for p in q]; lo = [p[1] for p in q]
            r = (min(la), max(la), min(lo), max(lo), q)
            for i in range(int(r[0] // self.S), int(r[1] // self.S) + 1):
                for j in range(int(r[2] // self.S), int(r[3] // self.S) + 1):
                    self.g.setdefault((i, j), []).append(r)
    def has(self, la, lo):
        for a, b, c, d, q in self.g.get((int(la // self.S), int(lo // self.S)), ()):
            if a <= la <= b and c <= lo <= d:
                k = False
                for i in range(1, len(q)):
                    (y1, x1), (y2, x2) = q[i - 1], q[i]
                    if (y1 > la) != (y2 > la) and lo < (x2 - x1) * (la - y1) / (y2 - y1) + x1:
                        k = not k
                if k:
                    return True
        return False
    def share(self, pts):   # how much of a line is in one
        n = k = 0
        for i in range(1, len(pts)):
            (a, b), (c, d) = pts[i - 1], pts[i]
            m = max(1, int(hav(a, b, c, d) / 8))
            for j in range(m):
                f = (j + 0.5) / m; n += 1; k += self.has(a + (c - a) * f, b + (d - b) * f)
        return k / n if n else 0
def lot_lanes(ways, street, stop, door, opened, shut, under):
    """-> [(flags, [(lat, lon)...])]"""
    import heapq
    G, X, U = LotGrid(opened), LotGrid(shut), LotGrid(under)
    use = collections.Counter(q[0] for w in ways for q in w[0]); E = []; ends = {}
    for wi, (p, ow, aisle, hid, alley) in enumerate(ways):      # one piece between each pair of junctions
        s = 0
        for i in range(1, len(p)):
            r = p[i][0]
            if i == len(p) - 1 or use[r] > 1 or r in street or r in stop or r in door:
                q = [(a, b) for _, a, b in p[s:i + 1]]
                L = sum(hav(*q[k - 1], *q[k]) for k in range(1, len(q)))
                if L > 0.3 and X.share(q) < 0.5:
                    k = []
                    for ref, side in ((p[s][0], 0), (r, 1)):
                        k.append(('s', ref, len(E), side) if ref in street else ('x', ref, len(E), side) if ref in stop else ref)   # a street or a barrier isn't a way through to the next lane
                    lot = aisle or not hid and G.share(q) >= 0.5
                    E.append([k[0], k[1], q, L, ow, lot, hid, alley, aisle])
                s = i
    def door_at(k, e, side):
        if type(k) is tuple:
            return k[0] == 's'
        return k in door or U.has(*e[2][-1 if side else 0]) and not U.has(*e[2][0 if side else -1])     # goes in under a building
    alive = [not e[7] for e in E]          # back lanes only where there's no other way in
    def adj():
        N = {}
        for i, e in enumerate(E):
            if alive[i]:
                N.setdefault(e[0], []).append(i); N.setdefault(e[1], []).append(i)
        return N
    def ends_ok(k, i):
        e = E[i]; return door_at(k, e, 1 if k == e[1] else 0)
    def prune():      # dead ends that don't reach a car park or a street
        N = adj(); q = [k for k, v in N.items() if len(v) == 1]
        while q:
            k = q.pop(); v = [i for i in N.get(k, ()) if alive[i]]
            if len(v) != 1 or E[v[0]][5] or E[v[0]][0] == E[v[0]][1] or ends_ok(k, v[0]):
                continue
            alive[v[0]] = False; e = E[v[0]]; o = e[1] if e[0] == k else e[0]
            if sum(alive[i] for i in N[o]) == 1:
                q.append(o)
    def parts():
        N = adj(); seen = {}; C = []
        for k0 in N:
            if k0 in seen:
                continue
            seen[k0] = len(C); st = [k0]; es = set()
            while st:
                k = st.pop()
                for i in N[k]:
                    es.add(i)
                    for o in E[i][:2]:
                        if o not in seen:
                            seen[o] = len(C); st.append(o)
            C.append(es)
        return N, seen, C
    prune(); N, seen, C = parts()
    # a car park with no way to a street: try the back lanes too
    lone = set()
    for es in C:
        if any(E[i][5] for i in es) and not any(type(k) is tuple and k[0] == 's' for i in es for k in E[i][:2]):
            for i in es:
                lone.update(E[i][:2])
    byn = {}
    for i, e in enumerate(E):
        if e[7]:
            byn.setdefault(e[0], []).append(i); byn.setdefault(e[1], []).append(i)
    st = list(lone); got = set(lone)
    while st:
        for i in byn.get(st.pop(), ()):
            if not alive[i]:
                alive[i] = True
                for o in E[i][:2]:
                    if o not in got:
                        got.add(o); st.append(o)
    prune(); N, seen, C = parts()
    size = []
    for es in C:
        lot = sum(E[i][3] for i in es if E[i][5]); dr = any(k in door or U.has(*E[i][2][-1 if s else 0]) for i in es for s, k in enumerate(E[i][:2]) if type(k) is not tuple)
        if lot < 25 and not dr:
            for i in es:
                alive[i] = False
        size.append(min(700, 130 + 0.1 * lot))
    N = adj()
    src = {k for i, e in enumerate(E) if alive[i] and e[5] for k in e[:2]} | {k for k in N if type(k) is not tuple and (k in door or any(ends_ok(k, i) for i in N[k]))}
    def reach(way):   # nearest car park to every point: way 0 either direction, 1 driving out of it, -1 driving in
        D = {k: 0 for k in src if k in N}; P = {}; h = [(0, n, k) for n, k in enumerate(D)]; c = len(h); heapq.heapify(h)
        while h:
            d, _, k = heapq.heappop(h)
            if d > D[k]:
                continue
            for i in N[k]:
                e = E[i]
                if not alive[i] or e[4] and (way == 1 and e[0] != k or way == -1 and e[1] != k):
                    continue
                o = e[1] if e[0] == k else e[0]
                if d + e[3] < D.get(o, 9e9):
                    D[o] = d + e[3]; P[o] = (i, k); c += 1; heapq.heappush(h, (D[o], c, o))
        return D, P
    D, _ = reach(0); must = set()
    for w in (1, -1):                       # the shortest way in and the shortest way out always stay, however long
        W, P = reach(w); best = {}
        for k in W:
            if type(k) is tuple and k[0] == 's' and W[k] < best.get(seen[k], (9e9,))[0]:
                best[seen[k]] = (W[k], k)
        for _, k in best.values():
            while k in P:
                i, k = P[k]; must.add(i)
    for i, e in enumerate(E):
        if alive[i] and not e[5] and i not in must and min(D.get(e[0], 9e9), D.get(e[1], 9e9)) > size[seen[e[0]]]:
            alive[i] = False
    prune()
    N = adj()                                # loops that go nowhere (a turning circle at the end of a lane) hang on by one lane
    term = lambda k: any(E[i][5] or ends_ok(k, i) for i in N[k])
    T = {k: term(k) for k in N}; num = {}; low = {}; cnt = {}
    for r in N:
        if r in num or not T[r]:
            continue
        num[r] = low[r] = len(num); cnt[r] = 1; st = [(r, -1, iter(N[r]))]
        while st:
            k, via, it = st[-1]
            for i in it:
                if i == via:
                    continue
                o = E[i][1] if E[i][0] == k else E[i][0]
                if o in num:
                    low[k] = min(low[k], num[o])
                else:
                    num[o] = low[o] = len(num); cnt[o] = int(T[o]); st.append((o, i, iter(N[o]))); break
            else:
                st.pop()
                if st:
                    u = st[-1][0]; low[u] = min(low[u], low[k]); cnt[u] += cnt[k]
                    if low[k] > num[u] and cnt[k] == 0:
                        alive[via] = False; q = [k]; done = {k, u}
                        while q:
                            z = q.pop()
                            for i in N[z]:
                                alive[i] = False if i != via else alive[i]
                                for o in E[i][:2]:
                                    if o not in done:
                                        done.add(o); q.append(o)
    # what's left, joined into long lines
    show = [i for i, e in enumerate(E) if alive[i] and not e[6]]
    N = {}
    for i in show:
        N.setdefault(E[i][0], []).append(i); N.setdefault(E[i][1], []).append(i)
    typ = lambda e: (e[4], e[8]); used = set(); out = []
    def nxt(k, i):   # the one lane that carries on from here
        v = N[k]
        if type(k) is tuple or len(v) != 2 or v[0] == v[1]:
            return None
        o = v[0] if v[1] == i else v[1]
        if o in used or typ(E[o]) != typ(E[i]) or E[i][4] and (E[i][1] == k) == (E[o][1] == k):
            return None
        return o
    for i in show:
        if i in used:
            continue
        used.add(i); e = E[i]; pts = list(e[2]); a, b = e[0], e[1]
        for front in (0, 1):
            j = i
            while True:
                k = a if front else b; o = nxt(k, j)
                if o is None:
                    break
                used.add(o); f = E[o]; q = f[2]
                if front:
                    if f[1] == k: pts = q[:-1] + pts; a = f[0]
                    else: pts = q[::-1][:-1] + pts; a = f[1]
                else:
                    if f[0] == k: pts = pts + q[1:]; b = f[1]
                    else: pts = pts + q[::-1][1:]; b = f[0]
                j = o
        fl = (1 if e[4] else 0) | (0 if e[8] else 2) | (4 if type(a) is tuple and a[0] == 's' else 0) | (8 if type(b) is tuple and b[0] == 's' else 0)
        out.append((fl, pts))
    return out
def lot_thin(p, tol):   # drop points that hardly bend the line (tol in metres)
    if len(p) < 3:
        return p
    keep = [False] * len(p); keep[0] = keep[-1] = True; st = [(0, len(p) - 1)]; c = math.cos(math.radians(p[0][0]))
    while st:
        a, b = st.pop(); (y1, x1), (y2, x2) = p[a], p[b]; dx, dy = (x2 - x1) * c, y2 - y1; L = dx * dx + dy * dy; m, k = 0, 0
        for i in range(a + 1, b):
            px, py = (p[i][1] - x1) * c, p[i][0] - y1; t = max(0, min(1, (px * dx + py * dy) / L)) if L else 0
            d = math.hypot(px - t * dx, py - t * dy) * 111320
            if d > m:
                m, k = d, i
        if m > tol:
            keep[k] = True; st += [(a, k), (k, b)]
    return [q for q, z in zip(p, keep) if z]
def add_lots():
    raw = os.environ.get('RAWOSM', 'src.osm.pbf')
    if not os.path.exists(raw):
        print('Car parks: no Victoria download to read them from, so none this month', flush=True); return
    import subprocess
    t0 = time.time()
    flt = lambda out, keys, *opt: subprocess.run(['osmium', 'tags-filter'] + list(opt) + [raw] + keys + ['-o', out, '--overwrite'], check=True)
    flt('lots.osm.pbf', ['wr/amenity=parking']); flt('svc.osm.pbf', ['w/highway=service']); flt('sts.osm.pbf', ['w/highway=service,' + ','.join(sorted(LOT_ROADS))], '-R')
    A = LotAreas(); A.apply_file('lots.osm.pbf', locations=True)
    W = LotLanes(); W.apply_file('svc.osm.pbf', locations=True)
    S = LotStreets({q[0] for w in W.ways for q in w[0]}); S.apply_file('sts.osm.pbf')
    for f in ('lots.osm.pbf', 'svc.osm.pbf', 'sts.osm.pbf'):
        os.remove(f)
    rows = lot_lanes(W.ways, S.hit, W.stop, W.door, A.open, A.shut, A.under)
    size = 0; nl = na = 0; km = [0, 0]
    for fl, p in rows:
        km[1 if fl & 2 else 0] += sum(hav(*p[i - 1], *p[i]) for i in range(1, len(p))) / 1000
        c = cell(*p[len(p) // 2])
        if c in cells:
            s = zenc(lot_thin(p, 0.8)); cells[c].setdefault('pl', []).append([fl, s]); size += len(s) + 7; nl += 1
    for q, a in A.open:
        c = cell(*q[0])
        if a >= 350 and c in cells:
            g = lot_thin(q, 1.2)[:-1]
            if len(g) >= 3:
                s = zenc(g); cells[c].setdefault('pa', []).append(s); size += len(s) + 3; na += 1
    print('Car parks: %d drawn, %d lanes (%.0f km of ways in, out and through, %.0f km of aisles), %.1f MB, in %.0f s' % (na, nl, km[1], km[0], size / 1e6, time.time() - t0), flush=True)
try:
    add_lots()
except Exception as e:
    print('Car parks step failed (road data is unaffected):', repr(e), flush=True)
    old = 0
    for (x, y), c in cells.items():          # last month's stay on the map
        c.pop('pl', None); c.pop('pa', None)
        try:
            with open(os.path.join(OUT, 'c', '%d_%d.json' % (x, y)), encoding='utf-8') as f:
                d = json.load(f)
            c.update({k: d[k] for k in ('pl', 'pa') if k in d}); old += 'pl' in d
        except Exception:
            pass
    print('last month\'s car parks kept in', old, 'squares', flush=True)

# ==== 1.51: gates, level crossings, roundabouts, bump signs, emergency markers, house numbers, and what only AR uses (lanes, hills, low bridges) ====
KEPT = {}               # last month's copies, read before the data folder is cleared
def old_json(name):
    try:
        with open(os.path.join(OUT, name), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None
_off = old_json('official.json') or {}
def on_road(la, lo, r, name=None):
    q = name and seg_near(la, lo, r, name) or None
    return q or seg_near(la, lo, r)

def put_signs():        # where the limit changes, in the square each is in
    if not CSIGNS and _off.get('zs'):
        for z in _off['zs']:          # the ones that still match the road beside them
            skip = set()
            for _ in range(5):
                q = seg_near(z[0], z[1], 60, road_key(z[4]), skip)
                if not q: break
                if WAYS[q[4]][1] == z[2]: CSIGNS.append(z); break
                skip.add(q[4])
        src_say('Speed signs: %d of last time\'s %d kept' % (len(CSIGNS), len(_off['zs'])))
    OFFICIAL['zs'] = CSIGNS
    for s in CSIGNS:
        k = cell(s[0], s[1])
        if k in cells: cells[k].setdefault('zs', []).append(s)

# ---- Gates, level crossings and roundabouts: Vicmap Transport (CC BY 4.0), and OpenStreetMap's gates ----
class Rails(osmium.SimpleHandler):   # railway lines in use, not on a bridge or in a tunnel
    def __init__(self):
        super().__init__(); self.g = {}; self.n = 0
    def way(self, w):
        t = w.tags
        if t.get('railway') not in ('rail', 'light_rail') or way_extra(t, '')[0] or (t.get('layer') or '0') not in ('0', ''):
            return
        p = [(n.lat, n.lon) for n in w.nodes if n.location.valid()]; self.n += 1
        for i in range(1, len(p)):
            n = int(max(abs(p[i][0] - p[i - 1][0]) / SG_LA, abs(p[i][1] - p[i - 1][1]) / SG_LO)) + 1
            for k in {(int((p[i - 1][0] + (p[i][0] - p[i - 1][0]) * s / n) // SG_LA), int((p[i - 1][1] + (p[i][1] - p[i - 1][1]) * s / n) // SG_LO)) for s in range(n + 1)}:
                self.g.setdefault(k, []).append((p[i - 1], p[i]))
    def near(self, la, lo, r):
        kx = 111320 * math.cos(math.radians(la)); cy, cx = int(la // SG_LA), int(lo // SG_LO)
        for y in (cy - 1, cy, cy + 1):
            for x in (cx - 1, cx, cx + 1):
                for a, b in self.g.get((y, x), ()):
                    ax, ay, dx, dy = (a[1] - lo) * kx, (a[0] - la) * 111320, (b[1] - a[1]) * kx, (b[0] - a[0]) * 111320
                    l2 = dx * dx + dy * dy; u = max(0, min(1, -(ax * dx + ay * dy) / l2)) if l2 else 0
                    if math.hypot(ax + u * dx, ay + u * dy) <= r: return True
        return False
    def over(self, la, lo, r=45):
        """Does a road here go across the rails? Both sides of the line have to have road that comes right up to it."""
        kx = 111320 * math.cos(math.radians(la)); cy, cx = int(la // SG_LA), int(lo // SG_LO)
        R = [((a[1] - lo) * kx, (a[0] - la) * 111320, (b[1] - lo) * kx, (b[0] - la) * 111320) for y in (cy - 1, cy, cy + 1) for x in (cx - 1, cx, cx + 1) for a, b in self.g.get((y, x), ())]
        R = [q for q in R if min(abs(q[0]), abs(q[2])) < 400 and (q[0], q[1]) != (q[2], q[3])]
        if not R: return False
        def off(q):
            dx, dy = q[2] - q[0], q[3] - q[1]; u = max(0, min(1, -(q[0] * dx + q[1] * dy) / (dx * dx + dy * dy))); return math.hypot(q[0] + u * dx, q[1] + u * dy)
        q = min(R, key=off); rx, ry = q[2] - q[0], q[3] - q[1]      # every rail is looked at the same way round as the nearest one, however it was drawn
        skip, by = set(), {}
        for _ in range(12):
            w = seg_near(la, lo, r, None, skip)
            if not w: break
            skip.add(w[4]); f = WAYS[w[4]][4]; S = by.setdefault(0, [[99, 0], [99, 0]])     # all the roads here together: many change their name at the railway
            for i in range(2, len(f) - 1, 2):
                ax, ay, bx, by_ = (f[i - 1] - lo) * kx, (f[i - 2] - la) * 111320, (f[i + 1] - lo) * kx, (f[i] - la) * 111320; m = max(1, int(math.hypot(bx - ax, by_ - ay)))
                if m > 3000: continue
                for s in range(m + 1):
                    x, y = ax + (bx - ax) * s / m, ay + (by_ - ay) * s / m
                    if math.hypot(x, y) > r: continue
                    best = None
                    for x0, y0, x1, y1 in R:
                        dx, dy = x1 - x0, y1 - y0; u = max(0, min(1, ((x - x0) * dx + (y - y0) * dy) / (dx * dx + dy * dy))); d = math.hypot(x0 + u * dx - x, y0 + u * dy - y)
                        if best is None or d < best[0]:
                            if dx * rx + dy * ry < 0: dx, dy = -dx, -dy
                            best = (d, 0 if dx * (y - y0) - dy * (x - x0) > 0 else 1)
                    if best: S[best[1]][0] = min(S[best[1]][0], best[0]); S[best[1]][1] = max(S[best[1]][1], best[0])
        return any(S[0][0] <= 1.6 and S[1][0] <= 1.6 and S[0][1] >= 7 and S[1][1] >= 7 for S in by.values())
class GateNodes(osmium.SimpleHandler):
    def __init__(self):
        super().__init__(); self.g, self.mini = [], []
    def node(self, n):
        if not n.location.valid(): return
        b = n.tags.get('barrier')
        if b in ('gate', 'lift_gate', 'swing_gate', 'sliding_gate', 'bollard', 'block', 'jersey_barrier') and n.tags.get('access') not in ('yes', 'permissive', 'public'):
            self.g.append((n.location.lat, n.location.lon, 0 if 'gate' in b else 1))
        if n.tags.get('highway') == 'mini_roundabout':
            self.mini.append((n.location.lat, n.location.lon))
def raw_filter(out, keys):
    raw = os.environ.get('RAWOSM', 'src.osm.pbf')
    if not os.path.exists(raw):
        return False
    import subprocess
    subprocess.run(['osmium', 'tags-filter', raw] + keys + ['-o', out, '--overwrite'], check=True)
    return True
def add_infra():
    t0, n = time.time(), collections.Counter()
    GN, RL = GateNodes(), Rails()
    if raw_filter('gates.osm.pbf', ['n/barrier', 'n/highway=mini_roundabout', 'w/railway=rail,light_rail']):
        GN.apply_file('gates.osm.pbf'); RL.apply_file('gates.osm.pbf', locations=True); os.remove('gates.osm.pbf')
    G, have = [], Near200()
    def gate(la, lo, kind, r, who):
        q = seg_near(la, lo, r)
        if not q: n[who + ' not on a road here'] += 1; return
        if have.find(q[1], q[2], 14): n[who + ' already there'] += 1; return
        have.add(q[1], q[2], 1); G.append([round(q[1], 5), round(q[2], 5), int(round(q[3])) % 180, kind]); n[who + ' added'] += 1
    for la, lo, k in GN.g: gate(la, lo, k, 1.5, 'OSM gates')
    fs = None
    if os.environ.get('INFRA_JSON'):
        with open(os.environ['INFRA_JSON']) as f: fs = json.load(f)['features']
    else:
        L = WFS.layer('tr_road_infrastructure')
        one = L and (WFS.get(L, 1) or [None])[0]
        if one:
            low = {k.lower(): k for k in one.get('properties') or {}}
            ty = next((low[k] for k in ('feature_type_code', 'ftype_code', 'feature_type') if k in low), None)
            srt = next((low[x] for x in ('ufi', 'pfi', 'objectid', 'id') if x in low), None)
            print('Vicmap road infrastructure: fields', ', '.join(low), flush=True)
            if ty: fs = WFS.pages(L, srt, "%s IN ('gate','level_crossing','roundabout')" % ty)
    kinds = collections.Counter()
    if fs:
        code = lambda f: next((c for c, t in enumerate(('gate', 'crossing', 'roundabout')) if t in str(next((v for k, v in low_keys(f.get('properties')).items() if k in ('feature_type_code', 'ftype_code', 'feature_type')), '')).lower()), None)
        OFFICIAL['infra'] = [[code(f)] + [round(x, 5) for x in pt_of(f.get('geometry'))] for f in fs if code(f) is not None and pt_of(f.get('geometry'))]
    elif _off.get('infra'):
        OFFICIAL['infra'] = _off['infra']; src_say('Vicmap road infrastructure: last time\'s %d are used' % len(_off['infra']))
        fs = [{'geometry': {'type': 'Point', 'coordinates': [x[2], x[1]]}, 'properties': {'feature_type_code': ('gate', 'level_crossing', 'roundabout')[x[0]]}} for x in _off['infra']]
    if fs:
        lcs, rbs, lts = Near200(), Near200(), Near200()
        for c in cells.values():
            for x in c['l']: lcs.add(x[0], x[1], 1)
            for x in c['r']: rbs.add(x[0], x[1], 1)
            for x in c['t']: lts.add(x[0], x[1], 1)
        minis = Near200()
        for la, lo in GN.mini: minis.add(la, lo, 1)
        nlc_, nrb = [], []
        for f in fs:
            p = low_keys(f.get('properties')); ty = str(p.get('feature_type_code') or p.get('ftype_code') or p.get('feature_type') or '').lower(); q = pt_of(f.get('geometry')); kinds[ty] += 1
            if not q: continue
            if 'gate' in ty: gate(q[0], q[1], 0, 12, 'Vicmap gates')
            elif 'crossing' in ty:
                if lcs.find(q[0], q[1], 60): n['crossings already there'] += 1; continue
                w = seg_near(q[0], q[1], 20); e = w and extra_of(WAYS[w[4]][4])
                if not w or (e and e[0]): n['crossings not on a road at ground level'] += 1; continue
                if not RL.near(w[1], w[2], 12): n['crossings with no railway there now'] += 1; continue   # gone, or a tram's
                if not RL.over(w[1], w[2]): n['crossings on foot, the road stops at the railway'] += 1; continue
                lcs.add(w[1], w[2], 1); nlc_.append([round(w[1], 5), round(w[2], 5)])
            elif 'roundabout' in ty:
                if rbs.find(q[0], q[1], 50): n['roundabouts already there'] += 1; continue
                if minis.find(q[0], q[1], 40): n['mini-roundabouts, left off'] += 1; continue
                if lts.find(q[0], q[1], 60): n['roundabouts now lights'] += 1; continue
                w = seg_near(q[0], q[1], 18); w2 = w and seg_near(q[0], q[1], 18, None, {w[4]})
                if not w2: n['roundabouts not at a junction'] += 1; continue
                rbs.add(q[0], q[1], 1); nrb.append([round(q[0], 5), round(q[1], 5)])
        # far more than expected means it's been read wrongly: count them, add none
        for what, L_, cap, key in (('level crossings', nlc_, 250, 'l'), ('roundabouts', nrb, 1500, 'r')):
            if len(L_) > cap:
                src_say('Vicmap would add %d %s: too many to be right, so none are' % (len(L_), what)); continue
            for x in L_:
                if cell(x[0], x[1]) in cells: cells[cell(x[0], x[1])][key].append(x); n[what + ' added'] += 1
            for x in L_[:40]: SRC_REPORT.append('  %s added at %.5f,%.5f' % (what[:-1], x[0], x[1]))
    else:
        src_say('Vicmap road infrastructure: not to be had this month')
    ng = 0
    for g in G:
        k = cell(g[0], g[1])
        if k in cells: cells[k].setdefault('gt', []).append(g); ng += 1
    src_say('Gates on roads: %d. ' % ng + ', '.join('%s %d' % x for x in n.most_common()) + '. Vicmap had: ' + ', '.join('%s %d' % x for x in kinds.most_common()) + '. %.0f s' % (time.time() - t0))

# ---- Speed hump signs: seen in Mapillary's street photos (CC BY-SA 4.0), and any mapped in OpenStreetMap ----
def mvt_points(d, want):
    """The points of a vector map tile: [(x 0-1, y 0-1, fields)]. Just enough of the format for signs."""
    def rd(b):          # one message: field number -> values
        i, out = 0, []
        def vi():
            nonlocal i
            r = s = 0
            while True:
                c = b[i]; i += 1; r |= (c & 127) << s; s += 7
                if c < 128: return r
        while i < len(b):
            t = vi(); w = t & 7
            if w == 0: v = vi()
            elif w == 2: l = vi(); v = b[i:i + l]; i += l
            elif w == 1: v = b[i:i + 8]; i += 8
            elif w == 5: v = b[i:i + 4]; i += 4
            else: return out
            out.append((t >> 3, v))
        return out
    def ints(b):
        i, o = 0, []
        while i < len(b):
            r = s = 0
            while True:
                c = b[i]; i += 1; r |= (c & 127) << s; s += 7
                if c < 128: break
            o.append(r)
        return o
    out = []
    for fn, lay in rd(d):
        if fn != 3: continue
        keys, vals, feats, ext = [], [], [], 4096
        for k, v in rd(lay):
            if k == 3: keys.append(v.decode('utf-8', 'replace'))
            elif k == 4:
                x = rd(v); vals.append(x and (x[0][1].decode('utf-8', 'replace') if isinstance(x[0][1], bytes) and x[0][0] == 1 else x[0][1]))
            elif k == 2: feats.append(v)
            elif k == 5: ext = v
        for f in feats:
            tg = geo = None; ty = 0
            for k, v in rd(f):
                if k == 2: tg = ints(v)
                elif k == 4: geo = ints(v)
                elif k == 3: ty = v
            if ty != 1 or not geo or not tg: continue
            p = {keys[tg[i]]: vals[tg[i + 1]] for i in range(0, len(tg) - 1, 2) if tg[i] < len(keys) and tg[i + 1] < len(vals)}
            if not want(p): continue
            z = lambda v: (v >> 1) ^ -(v & 1)
            if len(geo) >= 3: out.append((z(geo[1]) / ext, z(geo[2]) / ext, p))
    return out
HUMP = re.compile(r'bump|hump', re.I)
def hump_signs():
    """[[lat, lon], ...] of road hump signs in Mapillary, or None if they couldn't be had."""
    tok = (os.environ.get('MAPILLARY_TOKEN') or '').strip()
    if not tok:
        src_say('Bump signs in street photos: no MAPILLARY_TOKEN set, so ' + ('last time\'s are used' if _off.get('humps') else 'none'))
        return None
    from concurrent.futures import ThreadPoolExecutor
    cnt = collections.Counter()
    for W in WAYS:
        f = W[4]
        for i in range(0, len(f), 2):
            n = 16384; cnt[(int((f[i + 1] + 180) / 360 * n), int((1 - math.asinh(math.tan(math.radians(f[i]))) / math.pi) / 2 * n))] += 1
    T = [t for t, _ in cnt.most_common(46000)]      # 50,000 a day are allowed
    t0, lim, out, st, vals = time.time(), int(os.environ.get('PHOTO_LIMIT_S') or 2400), [], collections.Counter(), collections.Counter()
    def one(t):
        if st['fail'] > 60 and st['fail'] > st['ok'] or time.time() - t0 > lim:
            st['skipped'] += 1; return
        d = net_get('https://tiles.mapillary.com/maps/vtp/mly_map_feature_traffic_sign/2/14/%d/%d?access_token=%s' % (t[0], t[1], tok), tries=3, wait=4, timeout=30, quiet=True, none404=True)
        if d is None: st['fail'] += 1; return
        st['ok'] += 1
        try:
            for x, y, p in mvt_points(d, lambda p: HUMP.search(str(p.get('value') or ''))):
                n = 16384; lo = (t[0] + x) / n * 360 - 180; la = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (t[1] + y) / n))))
                vals[p.get('value')] += 1; out.append((round(la, 5), round(lo, 5)))
        except Exception:
            st['unreadable'] += 1
    with ThreadPoolExecutor(16) as ex: list(ex.map(one, T))
    src_say('Bump signs in street photos: %d in %d map pieces (%s), %.0f s. %s' % (len(out), len(T), ', '.join('%s %d' % x for x in st.items()), time.time() - t0, ', '.join('%s %d' % x for x in vals.most_common(8))) + (' (%s)' % NET_WHY[0] if st['fail'] else ''))
    if st['ok'] > 0.97 * len(T): return [list(p) for p in sorted(set(out))]
    old = [tuple(p) for p in _off.get('humps') or []]            # not all of it could be read: what there is, with last time's
    return [list(p) for p in sorted(set(out) | set(old))] if st['ok'] else None
def mga(e, n, zone=55):    # a survey map position (metres east and north) as latitude and longitude
    a, f, k0 = 6378137.0, 1 / 298.257222101, 0.9996; e2 = f * (2 - f); ep = e2 / (1 - e2); e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
    m = (n - 1e7) / k0; mu = m / (a * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    p = mu + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu) + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu) + (151 * e1 ** 3 / 96) * math.sin(6 * mu)
    c, t = ep * math.cos(p) ** 2, math.tan(p) ** 2; nn = a / math.sqrt(1 - e2 * math.sin(p) ** 2); r = a * (1 - e2) / (1 - e2 * math.sin(p) ** 2) ** 1.5; d = (e - 5e5) / (nn * k0)
    la = p - nn * math.tan(p) / r * (d ** 2 / 2 - (5 + 3 * t + 10 * c - 4 * c ** 2 - 9 * ep) * d ** 4 / 24)
    lo = (d - (1 + 2 * t + c) * d ** 3 / 6 + (5 - 2 * c + 28 * t) * d ** 5 / 120) / math.cos(p)
    return math.degrees(la), zone * 6 - 183 + math.degrees(lo)
def any_place(v):       # a place out of whatever a list holds: two numbers in degrees or in survey metres, wherever they stand in the text
    N = [float(x) for x in re.findall(r'-?\d+\.?\d*', str(v))][:4000]; P = []
    for i in range(len(N) - 1):
        a, b = N[i], N[i + 1]
        if -39.3 < a < -33.9 and 140.9 < b < 150.1: P.append((a, b))
        elif -39.3 < b < -33.9 and 140.9 < a < 150.1: P.append((b, a))
        elif 2e5 < a < 8e5 and 5.6e6 < b < 6.3e6:
            q = mga(a, b)
            if -39.3 < q[0] < -33.9 and 140.9 < q[1] < 150.1: P.append(q)
    return ((min(p[0] for p in P) + max(p[0] for p in P)) / 2, (min(p[1] for p in P) + max(p[1] for p in P)) / 2) if P else None
def add_manningham():
    """Manningham council's humps. The address used before gave nothing on the first real run, so the other copies of the list are tried too."""
    if _off_m := OFFICIAL.get('manningham'):
        src_say('Manningham humps: %d, read earlier' % len(_off_m)); return
    import csv, io
    pk = net_json('https://data.gov.au/data/api/3/action/package_show?id=9ab1b356-19e1-4954-85ca-6ee279dcdbe5', tries=2, wait=5)
    R = [(str(x.get('format') or '').lower().strip('.'), x.get('url') or '') for x in ((pk or {}).get('result') or {}).get('resources') or []]
    if not R: src_say('Manningham humps: the list of files is not to be had (%s)' % NET_WHY[0])
    T = [u for f, u in R if 'csv' in f] + [u for f, u in R if 'json' in f and u] + ['https://data.gov.au/geoserver/manningham-traffic-calming-devices/wfs?service=WFS&version=1.0.0&request=GetFeature&typeName=ckan_9ab1b356_19e1_4954_85ca_6ee279dcdbe5&outputFormat=application%2Fjson']
    out = []
    for u in T:
        d = net_get(u, tries=2, wait=5, timeout=120)
        if not d: src_say('  Manningham: %s: %s' % (u[:110], NET_WHY[0] or 'empty')); continue
        d = d.decode('utf-8-sig', 'replace')
        try:
            rows = [(f.get('properties') or {}, f.get('geometry')) for f in json.loads(d)['features']] if d.lstrip()[:1] == '{' else [(r, None) for r in csv.DictReader(io.StringIO(d))]
        except Exception as e:
            src_say('  Manningham: %s: not a list (%s): %s' % (u[:110], str(e)[:60], d[:160].replace('\n', ' '))); continue
        if not rows: src_say('  Manningham: %s: nothing in it' % u[:110]); continue
        SRC_REPORT.append('  Manningham sample: ' + json.dumps(rows[0], default=str)[:700])
        cols = collections.Counter(k for p, _ in rows for k, v in p.items() if isinstance(v, str) and len(v) < 90 and BUMP_YES.search(v))
        key = cols.most_common(1)[0][0] if cols else None; kinds = collections.Counter(str(p.get(key))[:40] for p, _ in rows) if key else {}
        SRC_REPORT.append('  Manningham kinds, from %s: ' % key + '; '.join('%s %d' % x for x in collections.Counter(kinds).most_common(20)))
        if not key: continue
        for p, g in rows:
            v = str(p.get(key) or '')
            if not BUMP_YES.search(v): continue
            low = low_keys(p); q = any_place(json.dumps(g['coordinates'])) if g and g.get('coordinates') else None
            if not q:
                xy = [next((low[k] for k in low if re.fullmatch(w, k.strip())), None) for w in (r'(x|lon|long|longitude|easting|x_?coord.*|mga_?e.*|point_x)', r'(y|lat|latitude|northing|y_?coord.*|mga_?n.*|point_y)')]
                q = any_place('%s %s' % tuple(xy)) if all(xy) else next((z for z in (any_place(low[k]) for k in low if re.search(r'geom|shape|wkt|point|line|coord|location', k)) if z), None)
            if q: out.append([round(q[0], 6), round(q[1], 6), 'cushion' if re.search('cushion', v, re.I) else 'hump'])
        if out: break
    n = collections.Counter(); have = Near200()
    if out: OFFICIAL['manningham'] = out
    for c in cells.values():
        for b in c['b']: have.add(b[0], b[1], 1)
    for la, lo, k in out:
        q = seg_near(la, lo, 25)
        if not q: n['not on a road'] += 1; continue
        if have.find(q[1], q[2], 20): n['already there'] += 1; continue
        if cell(q[1], q[2]) in cells: have.add(q[1], q[2], 1); cells[cell(q[1], q[2])]['b'].append([round(q[1], 5), round(q[2], 5), k]); n['added'] += 1
    src_say('Manningham humps: %d in the list. ' % len(out) + ', '.join('%s %d' % x for x in n.most_common()))
class HumpTags(osmium.SimpleHandler):
    def __init__(self):
        super().__init__(); self.p = []
    def node(self, n):
        t = n.tags
        if n.location.valid() and (HUMP.search(t.get('hazard') or '') or re.search(r'W5-10\b|hump|bump', t.get('traffic_sign') or '', re.I)):
            self.p.append((n.location.lat, n.location.lon))
def add_humps():
    global nbump
    # The photos hardly change from week to week and take 25 minutes to read: a list under 20 days old is used again
    was = _off.get('humps_at') or (old_json('meta.json') or {}).get('version') or 0; H = None
    if _off.get('humps') and time.time() - was < 20 * 86400:
        H = _off['humps']; OFFICIAL['humps_at'] = was; src_say('Bump signs in street photos: last time\'s %d used again, %.0f days old' % (len(H), (time.time() - was) / 86400))
    else:
        H = hump_signs(); OFFICIAL['humps_at'] = int(time.time()) if H is not None else was
    if H is None: H = _off.get('humps') or []
    OFFICIAL['humps'] = H
    HT = HumpTags()
    if raw_filter('hz.osm.pbf', ['n/hazard', 'n/traffic_sign']):
        HT.apply_file('hz.osm.pbf'); os.remove('hz.osm.pbf')
    have, n = Near200(), collections.Counter()
    rk = lambda q: road_key(WAYS[q[4]][0]) or 'way %d' % q[4]
    for c in cells.values():
        for b in c['b']:
            q = seg_near(b[0], b[1], 9); have.add(b[0], b[1], rk(q) if q else 1)
    def there(la, lo, road): return any(d <= 32 or o == road for d, a, b_, o in have.find(la, lo, 65))
    for who, L in (('photos', H), ('OpenStreetMap signs', HT.p)):
        P = [seg_near(la, lo, 18) for la, lo in L]
        n[who + ' not beside a road'] += sum(1 for q in P if not q)
        # signs on the same road within 65 m of each other are the two sides of one hump: it's between them
        G = {}
        for q in P:
            if q: G.setdefault(rk(q), []).append(q)
        P, n0 = [], 0
        for road, Q in G.items():
            Q.sort(key=lambda q: (q[1], q[2])); left = set(range(len(Q)))
            while left:
                i = min(left); left.discard(i); D = sorted((hav(Q[i][1], Q[i][2], Q[j][1], Q[j][2]), j) for j in left)
                mates = [j for d, j in D if d <= 65]; g = [Q[i]] + [Q[j] for j in mates]; left -= set(mates)
                if len(g) > 1:
                    n0 += len(g) - 1; m = seg_near((min(q[1] for q in g) + max(q[1] for q in g)) / 2, (min(q[2] for q in g) + max(q[2] for q in g)) / 2, 25, None if road.startswith('way ') else road); P.append(m or Q[i])
                else: P.append(Q[i])
        n[who + ', two signs for one hump'] += n0
        for q in P:
            if not q: continue
            W = WAYS[q[4]]
            if W[2] == 'l' and B.lines[W[3]][0] >= 1 or W[1] > 60: n[who + ' on a main road, left out'] += 1; continue   # there it's a warning of something else
            if there(q[1], q[2], rk(q)): n[who + ' already there'] += 1; continue      # the hump itself is mapped
            k = cell(q[1], q[2])
            if k in cells: have.add(q[1], q[2], rk(q)); cells[k]['b'].append([round(q[1], 5), round(q[2], 5), 'sign']); n[who + ' added'] += 1
    nbump = sum(len(c['b']) for c in cells.values())
    src_say('Speed bumps now %d. From signs: ' % nbump + ', '.join('%s %d' % x for x in n.most_common()))

# ---- Emergency markers: Triple Zero Victoria (CC BY 4.0) ----
SMALL = {'of', 'to', 'the', 'and', 'at', 'on', 'in', 'from', 'for', 'if', 'or', 'by', 'then', 'with', 'via', 'near', 'nr', 'into', 'off', 'is', 'are', 'no'}
MK_WORD = {'RD': 'Rd', 'ST': 'St', 'TRK': 'Track', 'TRL': 'Trail', 'I/S': 'intersection', 'M': 'm', 'KM': 'km', 'PDE': 'Pde', 'AVE': 'Ave', 'HWY': 'Hwy', 'CFA': 'CFA', 'SES': 'SES', 'MAS': 'MAS', 'MFB': 'MFB', 'FRV': 'FRV', '4WD': '4WD', '2WD': '2WD', 'AWD': 'AWD', 'DSE': 'DSE', 'DELWP': 'DELWP', 'DEECA': 'DEECA', 'VIC': 'Vic', 'NP': 'NP'}
def mk_text(s):         # 'TRAVEL WEST 50M ON PORTER STREET' -> 'Travel west 50 m on Porter Street'
    s = re.sub(r'(\d)\s*(KM|M|METRES|METERS)\b', lambda m: m.group(1) + ('\u00a0km' if m.group(2) == 'KM' else '\u00a0m'), re.sub(r'\s+', ' ', s).strip(' .'))
    if not s: return ''
    w = s.split(' '); out = []; road = re.compile(r'^(RD|ROAD|ST|STREET|AVE|AVENUE|DR|DRIVE|TRK|TRACK|TRL|TRAIL|HWY|HIGHWAY|FWY|FREEWAY|LANE|LN|PDE|PARADE|CT|COURT|PL|PLACE|CRES|CRESCENT|WAY|BRIDGE|PARK|RESERVE|CREEK|RIVER|OVAL|BEACH|GROUND|GULLY|DAM|LAKE|POINT|VIEW|WALK|CAMPGROUND|CARPARK|TCE|TERRACE|GR|GROVE|CL|CLOSE|BVD|BOULEVARD|CCT|CIRCUIT)\W*$')
    PLAIN = {'TRAVEL', 'WEST', 'EAST', 'NORTH', 'SOUTH', 'NORTH-WEST', 'NORTH-EAST', 'SOUTH-WEST', 'SOUTH-EAST', 'LOCKED', 'GATE', 'GATES', 'ACCESS', 'CONTACT', 'VEHICLE', 'VEHICLES', 'JUNCTION', 'ENTRANCE', 'DOWNHILL', 'UPHILL', 'KEY', 'KEYS', 'LIMITED', 'WET', 'ONLY', 'FOOT', 'FOOTPATH', 'THROUGH', 'ALONG', 'SIDE', 'OPPOSITE', 'TOP', 'BOTTOM', 'BASE', 'END', 'START', 'ADJACENT', 'NEXT', 'CAR', 'BOLLARD', 'BOLLARDS', 'CHAINS', 'CHAIN', 'PADLOCK', 'REQUIRED', 'AVAILABLE', 'HELD', 'AFTER', 'HRS', 'HOURS', 'MUST', 'DISPATCH', 'SAME', 'CODE', 'ASSISTANCE', 'SEALED', 'UNSEALED', 'STEEP', 'NARROW', 'TURN', 'LEFT', 'RIGHT', 'CROSS', 'UNDER', 'OVER', 'LINE', 'RAILWAY', 'RAIL', 'CLOSED', 'SEASONALLY', 'WINTER', 'SUMMER'}
    for i, x in enumerate(w):
        core = re.sub(r'\W+$', '', x); tail = x[len(core):]
        if core in MK_WORD: y = MK_WORD[core]
        elif re.search(r'\d', core): y = core
        elif core.lower() in SMALL: y = core.lower()
        elif core in PLAIN and not (i + 1 < len(w) and road.match(w[i + 1]) and core not in ('CAR', 'LOCKED', 'RAILWAY', 'RAIL', 'SEALED', 'UNSEALED', 'STEEP', 'WALKING')): y = core.lower()
        else: y = '-'.join(z.capitalize() for z in core.split('-'))
        out.append(y + tail)
    t = ' '.join(out)
    return t[0].upper() + t[1:]
MARKERS = None
def add_markers():
    global MARKERS
    import csv, io
    raw, src, urls = None, os.environ.get('MARKERS_CSV'), []
    if src:
        with open(src, 'rb') as f: raw = f.read()
    else:
        urls = newest(net_json('https://data.gov.au/data/api/3/action/package_show?id=77ec8fb6-ccee-4937-a266-9706899d78f9'), ('csv',))[:2]
        for u in urls + ['https://raw.githubusercontent.com/huwr/Marker/HEAD/Marker.csv']:   # the last one is a 2025 copy, for a month the state's can't be had
            raw = net_get(u, tries=2)
            if raw and raw.count(b'\n') > 1000: print('Emergency markers:', u, flush=True); break
            raw = None
    rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig', 'replace')))) if raw else []
    out, seen, odd = [], set(), 0
    for r in rows:
        r = {str(k or '').strip().upper(): str(v or '').strip() for k, v in r.items()}
        g = lambda *n: next((r[k] for q in n for k in r if k.startswith(q)), '')
        code = re.sub(r'\s', '', g('MARKER_ID', 'MARKER', 'ID')).upper(); q = pt_of([g('LON', 'X') or None, g('LAT', 'Y') or None])
        if not re.match(r'^[A-Z]{2,4}\d{1,4}[A-Z]?$', code) or not q or code in seen: odd += 1; continue
        seen.add(code)
        road = lambda a: mk_text(' '.join(x for x in (r.get(a + '_ROAD_NAME', ''), r.get(a + '_ROAD_TYPE', ''), r.get(a + '_ROAD_SUFFIX', '')) if x))
        steps = [x.strip() for x in re.split(r'=+>', g('DIRTEXT', 'DIR', 'ACCESS'))]
        steps = [mk_text(x) for x in steps if x and not re.match(r'EMERG|GDA|LAT\b|LAT:', x)]
        i_s = ' and '.join(x for x in (road('A'), road('B')) if x)
        if not i_s:
            m = re.search(r'NEAREST I/S (.+?)(=>|$)', g('DIRTEXT', 'DIR', 'ACCESS')); i_s = mk_text(m.group(1).replace('&', 'and')) if m else ''
        out.append([code, round(q[0], 5), round(q[1], 5), mk_text(g('ENVIRONMENT')), mk_text(g('LOCALITY', 'SUBURB')), i_s, '|'.join(steps)])
    if len(out) < (1 if src else 2500):
        MARKERS = old_json('c/em.json')
        src_say('Emergency markers: ' + ('last month\'s %d kept' % len(MARKERS['v']) if MARKERS else 'not to be had')); return
    MARKERS = {'v': sorted(out)}
    src_say('Emergency markers: %d (%d rows left out)' % (len(out), odd))
    SRC_REPORT.append('  e.g. ' + json.dumps(out[len(out) // 2], ensure_ascii=False))

# ---- House numbers: Vicmap Address (CC BY 4.0). One file a square, c/h/<square>.json: street -> its numbers and where they are ----
def num_enc(v):
    v = ~(v << 1) if v < 0 else v << 1
    r = ''
    while v >= 32:
        r += chr((32 | (v & 31)) + 63); v >>= 5
    return (r + chr(v + 63)).replace('\\', '#')
SUFX = {'N': 'North', 'S': 'South', 'E': 'East', 'W': 'West', 'NE': 'North East', 'NW': 'North West', 'SE': 'South East', 'SW': 'South West', 'EX': 'Extension', 'CN': 'Central', 'UP': 'Upper', 'LR': 'Lower', 'ML': 'Mall', 'OP': 'Overpass', 'IN': 'Inner', 'OT': 'Outer', 'DE': 'Deviation'}
def num_file(key, rows, names):
    """rows: [(number, letter, second number, road, lat, lon, suburb)] -> {street: [packed, exceptions...]}"""
    la0, lo0 = key[1] / PER_DEG - 90, key[0] / PER_DEG - 180
    by = {}
    for r in rows:
        k = road_key(r[3]); by.setdefault(names.get(k) or names.get(k.replace(' ', '')) or r[3], []).append(r)
    out, n = {}, 0
    for nm, L in by.items():
        L.sort(key=lambda r: (r[6], r[0] % 2, r[0], r[1], -(r[2] or 0), r[4]))   # a range (12-16) before the flats in it
        s, ex, pn, pa, po, i, last = [], [], 0, 0, 0, 0, {}
        for num, let, num2, _, la, lo, _ in L:
            q = last.get((num, let))
            if q and hav(q[0], q[1], la, lo) < 70: continue          # flats at one number, or its other half
            last[(num, let)] = (la, lo)
            a, o = int(round((la - la0) / 2e-5)), int(round((lo - lo0) / 2e-5))
            s.append(num_enc(num - pn) + num_enc(a - pa) + num_enc(o - po)); pn, pa, po = num, a, o
            if let: ex += [i, let]
            if num2 and num < num2 < num + 400: ex += [i, num2]
            i += 1
        out[nm] = [''.join(s)] + ex; n += i
    return out, n
HN = {}                 # square -> text of its file
def add_numbers():
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time(); od = os.path.join(OUT, 'c', 'h')
    try:
        for f in os.listdir(od):
            with open(os.path.join(od, f), encoding='utf-8') as g: HN[f[:-5]] = g.read()
    except OSError:
        pass
    ages = _off.get('hn') or {}
    now = int(time.time() // 86400); OFFICIAL['hn'] = ages
    L = WFS.layer('address')
    dense = sorted(cells, key=lambda k: -len(cells[k]['s']))
    if not L or not dense:
        src_say('House numbers: the state\'s server can\'t be had, so ' + ('last month\'s %d squares are kept' % len(HN) if HN else 'none this month')); return
    one = (WFS.get(L, 1) or [{}])[0]; low = {k.lower(): k for k in one.get('properties') or {}}
    gk = one.get('geometry_name') or 'geom'
    F = {a: next((low[x] for x in b if x in low), None) for a, b in {'n': ('house_number_1', 'house_num_1', 'hse_num1', 'house_number'), 'l': ('house_suffix_1', 'hse_suf1'), 'n2': ('house_number_2', 'house_num_2', 'hse_num2'),
         'r': ('road_name',), 't': ('road_type',), 'x': ('road_suffix', 'rd_suf'), 'c': ('locality_name', 'locality'), 'e': ('num_road_address', 'num_rd_add', 'ezi_address', 'ezi_add')}.items()}
    srt = next((low[x] for x in ('pfi', 'ufi', 'objectid', 'id') if x in low), None)
    if not F['n'] or not F['r']:
        src_say('House numbers: the fields aren\'t the ones expected (%s), so none are used' % ', '.join(low)); return
    props = ','.join([x for x in (F['n'], F['l'], F['n2'], F['r'], F['t'], F['x'], F['c']) if x] + [gk])
    def box(k, how):
        x0, y0 = k[0] / PER_DEG - 180, k[1] / PER_DEG - 90; x1, y1 = x0 + 1 / PER_DEG, y0 + 1 / PER_DEG
        s = lambda *v: ','.join('%.6f' % q for q in v)
        return {'cql': 'BBOX(%s,%s)' % (gk, s(x0, y0, x1, y1))} if how == 0 else {'cql': "BBOX(%s,%s,'EPSG:4326')" % (gk, s(x0, y0, x1, y1))} if how == 1 else {'bbox': s(y0, x0, y1, x1) + ',urn:ogc:def:crs:EPSG::4326'} if how == 2 else {'bbox': s(x0, y0, x1, y1) + ',EPSG:4326'}
    def inside(f, k):
        q = pt_of(f.get('geometry')); return q and k[0] / PER_DEG - 180.001 <= q[1] <= k[0] / PER_DEG - 179.899 and k[1] / PER_DEG - 90.001 <= q[0] <= k[1] / PER_DEG - 89.899
    how = pr = None
    for pr in (props, None):                    # which way of asking for one square it understands
        for h in range(4):
            f = WFS.get(L, 50, 0, None, props=pr, tries=1, **box(dense[0], h))
            if f and len(f) == 50 and all(inside(x, dense[0]) for x in f) and str((f[0].get('properties') or {}).get(F['r']) or ''):
                how = h; break
        if how is not None: break
    if how is None:
        src_say('House numbers: the server didn\'t give one square at a time, so ' + ('last month\'s are kept' if HN else 'none this month')); return
    size, st, tot = 5000, collections.Counter(), [0]
    lim = int(os.environ.get('NUMBERS_LIMIT_S') or (4500 if len(HN) < 0.9 * len(dense) else 1500))
    ks = lambda k: '%d_%d' % k
    order = sorted(dense, key=lambda k: (ages.get(ks(k), 0) if ks(k) in HN else 0))        # the ones never had first, busiest first, then the oldest
    order = [k for k in order if ks(k) not in HN or now - ages.get(ks(k), 0) > 20]
    def one_sq(k):
        if time.time() - t0 > lim or st['failed'] > 25 and st['failed'] > st['done']:
            st['left for next time'] += 1; return
        rows, n = [], 0
        while True:
            f = WFS.get(L, size, n, srt, props=pr, tries=3, **box(k, how))
            if f is None: st['failed'] += 1; return
            for x in f:
                p = x.get('properties') or {}; q = pt_of(x.get('geometry'))
                try:
                    num = int(float(p.get(F['n']) or 0))
                except (TypeError, ValueError):
                    num = 0
                rd = str(p.get(F['r']) or '').strip()
                if not q or not 0 < num < 100000 or not rd or cell(*q) != k: continue
                sx = str(p.get(F['x']) or '').strip().upper() if F['x'] else ''
                nm = ' '.join(z for z in (rd, str(p.get(F['t']) or '').strip() if F['t'] else '', SUFX.get(sx, sx)) if z)
                nm = re.sub(r"(^|[\s\-'(])([a-z])", lambda m: m.group(1) + m.group(2).upper(), nm.lower()).replace("'S ", "'s ")
                try:
                    n2 = int(float(p.get(F['n2']) or 0)) if F['n2'] else 0
                except (TypeError, ValueError):
                    n2 = 0
                rows.append((num, str(p.get(F['l']) or '').strip().upper()[:2] if F['l'] else '', n2, nm, q[0], q[1], str(p.get(F['c']) or '') if F['c'] else ''))
            n += len(f)
            if len(f) < size: break
        nm = {}
        for dx in (0, -1, 1):
            for dy in (0, -1, 1):
                c = cells.get((k[0] + dx, k[1] + dy)) or {}
                for w in c.get('s', ()): nm.setdefault(road_key(w[0]), w[0]); nm.setdefault(road_key(w[0]).replace(' ', ''), w[0])
                for w in c.get('m', ()):
                    if w[1]: nm.setdefault(road_key(w[1]), w[1]); nm.setdefault(road_key(w[1]).replace(' ', ''), w[1])
        o, c = num_file(k, rows, nm); tot[0] += c
        known = set(nm.values()); st['numbers on roads the map knows'] += sum(1 for r in rows if (nm.get(road_key(r[3])) or nm.get(road_key(r[3]).replace(' ', ''))) in known); st['addresses read'] += len(rows)
        if len(rows) < 0.5 * HN.get(ks(k), '').count('"') and ks(k) in HN: st['kept: far fewer than last time'] += 1; return
        HN[ks(k)] = json.dumps(o, separators=(',', ':'), ensure_ascii=False); ages[ks(k)] = now; st['done'] += 1
    with ThreadPoolExecutor(4) as ex: list(ex.map(one_sq, order))
    src_say('House numbers: %d squares asked for in %.0f s (way %d%s). ' % (len(order), time.time() - t0, how, '' if pr else ', whole records') + ', '.join('%s %d' % x for x in st.most_common()) + '. %d numbers written. In all %d squares, %.1f MB' % (tot[0], len(HN), sum(len(v) for v in HN.values()) / 1e6))

# ---- Only for the AR view: c/a/<square>.json, matched to the square's roads by their order (e: a check that the two belong together) ----
LOWB = []               # [lat, lon, height in tenths of a metre, the road's direction]
def add_bridges():
    rows, src = None, os.environ.get('BRIDGES_JSON')
    if src:
        with open(src) as f: rows = [(x.get('attributes') or x.get('properties') or {}, x.get('geometry')) for x in json.load(f)['features']]
    else:
        rows = arc_all('https://services2.arcgis.com/18ajPSI0b3ppsmMt/ArcGIS/rest/services/Height_Clearances/FeatureServer/0')
    if not rows:
        LOWB.extend(_off.get('bridges') or []); OFFICIAL['bridges'] = LOWB
        src_say('Low bridges: not to be had, %d kept from last time' % len(LOWB)); return
    n = collections.Counter(); have = Near200()
    for p, g in rows:
        p = low_keys(p)
        try:
            h = float(p.get('hv_min') if p.get('hv_min') is not None else p.get('clearanceheightm'))
        except (TypeError, ValueError):
            n['no height'] += 1; continue
        q = pt_of([p.get('longitude'), p.get('latitude')]) or pt_of(g)
        if not q: n['no place'] += 1; continue
        if not 1.5 <= h <= 4.6: n['higher than 4.6 m'] += 1; continue
        nm = road_key(p.get('road_name') or p.get('roadunder') or ''); w = nm and seg_near(q[0], q[1], 45, nm) or seg_near(q[0], q[1], 28)
        if not w: n['not on a road here'] += 1; SRC_REPORT.append('  low bridge not placed: %s %.1f m %.5f,%.5f' % (p.get('road_name'), h, q[0], q[1])); continue
        if have.find(w[1], w[2], 12): n['twice'] += 1; continue
        have.add(w[1], w[2], 1); LOWB.append([round(w[1], 5), round(w[2], 5), int(round(h * 10)), int(round(w[3])) % 180])
    OFFICIAL['bridges'] = LOWB
    src_say('Low bridges: %d of %d placed. ' % (len(LOWB), len(rows)) + ', '.join('%s %d' % x for x in n.most_common()))
LANEG = [{}]            # the official lane counts as lines on a grid
LANEK = {0: 0, 1: 0}    # what to divide them by, for a two-way road and a one-way one (0: not used)
def lane_list():
    rows, src = None, os.environ.get('LANES_JSON')
    if src:
        with open(src) as f: rows = [(x.get('attributes') or {}, x.get('geometry')) for x in json.load(f)['features']]
    else:
        rows = arc_ids('https://services2.arcgis.com/18ajPSI0b3ppsmMt/arcgis/rest/services/Road_Width_and_Number_of_Lanes/FeatureServer/0', 1500)
        for u in () if rows else ('https://opendata.arcgis.com/api/v3/datasets/24ccad5c745e4addabfcfb32c400ee83_0/downloads/data?format=geojson&spatialRefId=4326', 'https://opendata.arcgis.com/datasets/24ccad5c745e4addabfcfb32c400ee83_0.geojson'):
            d = net_json(u, tries=4, wait=30, timeout=300); fs = (d or {}).get('features')
            if not fs: src_say('  Lane counts: %s: %s' % (u[:90], NET_WHY[0] or str(d)[:120])); continue
            def esri(g): return {'paths': [g['coordinates']] if g['type'] == 'LineString' else g['coordinates']} if g and g.get('coordinates') and 'Line' in g['type'] else None
            rows = [(f.get('properties') or {}, esri(f.get('geometry'))) for f in fs]; break
    if not rows:
        src_say('Lane counts: the state\'s list is not to be had, so only OpenStreetMap\'s are used'); return
    # which field is the lane count: a name with LANE in it, whose values are small whole numbers
    sc = collections.Counter()
    for p, _ in rows[:4000]:
        for k, v in p.items():
            if re.search(r'lane', k, re.I) and not re.search(r'width|wid|name|type', k, re.I):
                try:
                    if 1 <= float(v) <= 12 and float(v) == int(float(v)): sc[k] += 1
                except (TypeError, ValueError):
                    pass
    SRC_REPORT.append('  lane list fields: ' + json.dumps(rows[len(rows) // 2][0])[:900])
    if not sc:
        src_say('Lane counts: no lane field in ' + ', '.join(rows[0][0])[:400]); return
    key, nl = sc.most_common(1)[0][0], 0
    with open('lanes.tsv', 'w') as f:
        for p, g in rows:
            try:
                v = int(float(p.get(key)))
            except (TypeError, ValueError):
                continue
            if not 1 <= v <= 14: continue
            for ln in ((g or {}).get('paths') or []):
                fl = _off_fix(ln)
                if fl: f.write('%d\t%s\n' % (v, ','.join('%.5f' % x for x in fl))); nl += 1
    LANEG[0] = off_load('lanes.tsv'); os.remove('lanes.tsv')
    # does it count one side of a divided road or both? Checked against the roads whose lanes OpenStreetMap knows
    T = {0: collections.Counter(), 1: collections.Counter()}
    for W in WAYS:
        e = extra_of(W[4]) if len(W[4]) >= 4 else None
        if e and e[1] and sum(T[e[2]].values()) < 6000:
            v, sh, cov, _ = off_vote(LANEG[0], W[4], 14)
            if v and sh >= 0.7 and cov >= 0.5: T[e[2]]['same' if v == e[1] else 'double' if v == 2 * e[1] else 'more' if v > e[1] else 'fewer'] += 1
    for ow in (0, 1):
        c = T[ow]; n = sum(c.values())
        LANEK[ow] = 1 if n < 40 else 1 if c['same'] >= 0.45 * n and c['same'] >= c['double'] else 2 if ow and c['double'] >= 0.45 * n else 0
    src_say('Lane counts: %d stretches, from the field %s. Against OpenStreetMap, two-way: %s. One-way: %s. Used as is / halved / not at all: two-way %d, one-way %d' % (nl, key, dict(T[0]), dict(T[1]), LANEK[0], LANEK[1]))
def lanes_of(flat, cls, name, ow):
    """How many lanes a road has (both ways together, if it's two-way), or 0."""
    e = extra_of(flat)
    if e and e[1]: return e[1], e[2]
    ow = e[2] if e else ow
    if LANEG[0] and cls and LANEK[ow]:
        v, sh, cov, _ = off_vote(LANEG[0], flat, 14)
        if v and sh >= 0.6 and cov >= 0.4:
            v = v // LANEK[ow]
            return (v if v >= 1 else 0), ow
    return 0, ow
class OneWays(osmium.SimpleHandler):   # which lines are one way: not kept with them otherwise
    def __init__(self):
        super().__init__(); self.g = {}
    def way(self, w):
        t = w.tags
        if way_extra(t, t.get('highway'))[2] and t.get('highway') in CARRD:
            try:
                p = [(round(n.lat, 5), round(n.lon, 5)) for n in w.nodes]
            except Exception:
                return
            for i in range(1, len(p)): self.g[p[i - 1]] = 1
HSTEP = 50              # a height every 50 m along each road
def height_enc(h):      # half-metre steps; None -> ''
    v = [int(round(x * 2)) for x in h]
    a = max(0, min(8099, v[0] + 200)); s = [a // 90, a % 90]; cur = a - 200
    for x in v[1:]:
        d = max(-44, min(44, x - cur)); cur += d; s.append(d + 45)
    return ''.join(chr(c + 35 if c + 35 < 92 else c + 36) for c in s)
def road_heights(flats, level):
    """The height of the ground every 50 m along each line, smoothed. level: lines on a bridge or in a tunnel, straight between their ends."""
    if os.environ.get('NO_HILLS') == '1': return None
    try:
        import numpy as np
    except ImportError:
        import subprocess
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'numpy'] + (['--break-system-packages'] if sys.version_info >= (3, 11) else []), check=False)
        try:
            import numpy as np
        except ImportError:
            src_say('Hills: numpy couldn\'t be installed, so none this month'); return None
    import gzip
    cnt, LA, LO = [], [], []
    for f in flats:
        P = [0.0]
        for i in range(2, len(f) - 1, 2): P.append(P[-1] + math.hypot((f[i] - f[i - 2]) * 111320, (f[i + 1] - f[i - 1]) * 111320 * math.cos(math.radians(f[i]))))
        n = max(1, int(math.ceil(P[-1] / HSTEP))); j = 1; cnt.append(n + 1)
        for s in range(n + 1):
            u = min(P[-1], s * HSTEP) if s < n else P[-1]
            while j < len(P) - 1 and P[j] < u: j += 1
            t = (u - P[j - 1]) / ((P[j] - P[j - 1]) or 1)
            LA.append(f[2 * j - 2] + (f[2 * j] - f[2 * j - 2]) * t); LO.append(f[2 * j - 1] + (f[2 * j + 1] - f[2 * j - 1]) * t)
    LA, LO = np.array(LA), np.array(LO); H = np.full(len(LA), np.nan)
    ty, tx = np.floor(LA).astype(int), np.floor(LO).astype(int); got = miss = 0
    for y, x in sorted(set(zip(ty.tolist(), tx.tolist()))):
        nm = '%s%02d%s%03d' % ('S' if y < 0 else 'N', abs(y), 'E' if x >= 0 else 'W', abs(x))
        d = net_get('https://s3.amazonaws.com/elevation-tiles-prod/skadi/%s/%s.hgt.gz' % (nm[:3], nm), timeout=300)
        try:
            d = gzip.decompress(d) if d and d[:2] == b'\x1f\x8b' else d
            N = int(round(math.sqrt(len(d) / 2))) if d else 0
            if N not in (3601, 1201): raise ValueError('size')
            g = np.frombuffer(d, dtype='>i2').reshape(N, N).astype(np.float32)
        except Exception:
            miss += 1; continue
        got += 1; g = np.where((g < -60) | (g > 2200), np.nan, g); bad = np.isnan(g); g = np.where(bad, 0, g)
        # smoothed over about 60 m, so a tree or a roof beside the road doesn't become a hump in it
        k = np.array([1, 4, 6, 4, 1], np.float32) if N == 3601 else np.array([1, 2, 1], np.float32); k /= k.sum(); r = len(k) // 2
        for ax in (0, 1):
            p = np.pad(g, [(r, r) if a == ax else (0, 0) for a in (0, 1)], mode='edge')
            g = sum(k[i] * np.take(p, np.arange(N) + i, axis=ax) for i in range(len(k)))
        m = np.where((ty == y) & (tx == x))[0]
        v = (y + 1 - LA[m]) * (N - 1); u = (LO[m] - x) * (N - 1); iy = np.clip(v.astype(int), 0, N - 2); ix = np.clip(u.astype(int), 0, N - 2); fy, fx = v - iy, u - ix
        H[m] = g[iy, ix] * (1 - fy) * (1 - fx) + g[iy, ix + 1] * (1 - fy) * fx + g[iy + 1, ix] * fy * (1 - fx) + g[iy + 1, ix + 1] * fy * fx
        del g
    src_say('Hills: %d map squares read, %d missing. %d heights along %d roads' % (got, miss, len(H), len(flats)))
    if not got: return None
    out, a = [], 0
    for i, n in enumerate(cnt):
        h = H[a:a + n]; a += n
        if np.isnan(h).any(): out.append(''); continue
        if i in level: h = h[0] + (h[-1] - h[0]) * np.linspace(0, 1, n)
        out.append(height_enc(h.tolist()))
    return out
AR = {}                 # square -> text of its file
def geo_sum(d):         # a check number for a square's road lines
    import zlib
    return zlib.crc32(json.dumps([[w[2] for w in d['m']], [w[1] for w in d['s']]], separators=(',', ':')).encode())
def add_ar():
    t0 = time.time(); flats, idx = [], {}
    OW = OneWays(); OW.apply_file(SRC, locations=True)
    info = {}
    for k, d in cells.items():
        for t, L in (('m', d['m']), ('s', d['s'])):
            for w in L:
                f = w[2] if t == 'm' else w[1]
                if id(f) not in idx:
                    idx[id(f)] = len(flats); flats.append(f)
                    cls = 1 if t == 'm' or len(w) > 2 and w[2] == 1 else 0
                    info[id(f)] = (cls, w[1] if t == 'm' else w[0], 1 if (f[0], f[1]) in OW.g else 0)
    level = {i for i, f in enumerate(flats) if (extra_of(f) or (0,))[0]}
    H = road_heights(flats, level)
    ln, n, km = [0] * len(flats), collections.Counter(), 0
    for i, f in enumerate(flats):
        c, nm, ow = info[id(f)]; v, ow = lanes_of(f, c, nm, ow); ln[i] = v * 2 + ow; n['with lanes' if v else 'without'] += c
    # what couldn't be had this month: last month's, for every road that's still drawn the same
    gone = not LANEG[0]; miss = [i for i in range(len(flats)) if not H or not H[i]]
    if gone or miss:
        old, had = {}, collections.Counter(); H = H or [''] * len(flats)
        try:
            names = os.listdir(os.path.join(OUT, 'c', 'a'))
        except OSError:
            names = []
        for f in names:
            a, d = old_json('c/a/' + f), old_json('c/' + f)
            if not a or not d or a.get('e') != d.get('e'): continue
            for t, L in (('m', d['m']), ('s', d['s'])):
                h, l = a.get(t + 'h') or [], a.get(t + 'l') or []
                for i, w in enumerate(L):
                    g = w[2] if t == 'm' else w[1]; old[(g[0], g[1], g[-2], g[-1], len(g))] = (h[i] if i < len(h) else '', l[i] if i < len(l) else 0)
        for i, g in enumerate(flats):
            q = old.get((g[0], g[1], g[-2], g[-1], len(g)))
            if not q: continue
            if not H[i] and q[0]: H[i] = q[0]; had['heights'] += 1
            if gone and ln[i] < 2 and q[1] > 1: ln[i] = q[1]; had['lane counts'] += 1
        if had: src_say('AR, kept from last time: ' + ', '.join('%d roads\' %s' % (x[1], x[0]) for x in had.items()))
        if not any(H): H = None
    src_say('AR: %d roads, %d on bridges or in tunnels. Main roads and collectors with a lane count %d, without %d' % (len(flats), len(level), n['with lanes'], n['without']))
    size = 0; by = {}
    for b in LOWB: by.setdefault(cell(b[0], b[1]), []).append(b)
    for k, d in cells.items():
        d['e'] = geo_sum(d); o = {'e': d['e']}
        for t, L in (('m', d['m']), ('s', d['s'])):
            I = [idx[id(w[2] if t == 'm' else w[1])] for w in L]
            if H: o[t + 'h'] = [H[i] for i in I]
            v = [ln[i] for i in I]
            while v and v[-1] <= 1 and v[-1] == 0: v.pop()
            o[t + 'l'] = v
        if k in by: o['br'] = by[k]
        AR['%d_%d' % k] = s = json.dumps(o, separators=(',', ':')); size += len(s)
    src_say('AR files: %.1f MB in %.0f s' % (size / 1e6, time.time() - t0))
for f_ in (put_signs, add_infra, add_manningham, add_humps, add_markers, add_bridges, lane_list, add_ar, add_numbers):
    t_ = time.time()
    try:
        f_()
    except Exception as e:
        import traceback; traceback.print_exc()
        src_say(f_.__name__, 'failed (the rest is unaffected):', repr(e))
    print('  %s: %.0f s' % (f_.__name__, time.time() - t_), flush=True)
# ==== 1.51 end ====

# ---------------- Safety check: never replace good data with a half-empty build ----------------
COUNTS = {'cells': len(cells), 'main roads': sum(len(c['m']) for c in cells.values()), 'streets': sum(len(c['s']) for c in cells.values()),
          'lights': sum(len(c['t']) for c in cells.values()), 'roundabouts': sum(len(c['r']) for c in cells.values()), 'cameras': sum(len(c['c']) for c in cells.values()),
          'suburbs': sum(len(c['p']) for c in cells.values())}
COUNTS.update({'suburb squares': sum(1 for c in cells.values() if 'q' in c), 'exits': nexit, 'ramps': len(B.ramps), 'junctions': njunc, 'pedestrian lights': nped})
if places_out:
    COUNTS['search places'] = n
def old_counts():
    try:
        with open(os.path.join(OUT, 'meta.json')) as f:
            m = json.load(f)
        if m.get('counts'):
            return m['counts']
        c = {k: 0 for k in ('cells', 'main roads', 'streets', 'lights', 'roundabouts', 'cameras', 'suburbs')}    # data from before 1.16: count it
        c['cells'] = len(m['cells'])
        for k in m['cells']:
            with open(os.path.join(OUT, 'c', k + '.json'), encoding='utf-8') as f:
                d = json.load(f)
            for nm, key in (('main roads', 'm'), ('streets', 's'), ('lights', 't'), ('roundabouts', 'r'), ('cameras', 'c'), ('suburbs', 'p')):
                c[nm] += len(d.get(key, []))
        return c
    except Exception:
        return {}
OLD = old_counts()
print('counts now ', COUNTS, flush=True)
print('counts last', OLD, flush=True)
short_ = ['%s %d -> %d' % (k, OLD[k], COUNTS.get(k, 0)) for k in OLD if OLD[k] >= 50 and COUNTS.get(k, 0) < (0.5 if k == 'cameras' else 0.7 if k in ('search places', 'pedestrian lights') else 0.88) * OLD[k]]
if short_ and os.environ.get('FORCE_DATA') != '1':
    print('STOPPED: the new data is missing too much, so last month\'s data stays: ' + '; '.join(short_), flush=True)
    sys.exit(1)

try:                    # last month's state view, in case this month's went wrong: a half-empty one used to go out over it
    with open(os.path.join(OUT, 'wide.json'), encoding='utf-8') as f:
        OLDW = json.load(f)
except Exception:
    OLDW = None
if OLDW and (not wide_ok or len(wide['r']) < 0.7 * len(OLDW['r']) or len(wide['n']) < 0.7 * len(OLDW['n'])) and os.environ.get('FORCE_DATA') != '1':
    print('State view: this month\'s is incomplete (roads %d, last month %d), so last month\'s stays' % (len(wide['r']), len(OLDW['r'])), flush=True)
    wide = OLDW
shutil.rmtree(OUT, ignore_errors=True)
os.makedirs(os.path.join(OUT, 'c'))
keys = []
total = 0
for (ix, iy), d in cells.items():
    key = '%d_%d' % (ix, iy)
    s = json.dumps(d, separators=(',', ':'), ensure_ascii=False)
    with open(os.path.join(OUT, 'c', key + '.json'), 'w', encoding='utf-8') as f:
        f.write(s)
    total += len(s.encode('utf-8'))
    keys.append(key)
for sub_, D_ in (('a', AR), ('h', HN)):      # 1.51: AR's file for each square, and its house numbers
    if D_:
        os.makedirs(os.path.join(OUT, 'c', sub_))
        for k_, t_ in D_.items():
            with open(os.path.join(OUT, 'c', sub_, k_ + '.json'), 'w', encoding='utf-8') as f:
                f.write(t_)
if MARKERS:
    with open(os.path.join(OUT, 'c', 'em.json'), 'w', encoding='utf-8') as f:
        json.dump(MARKERS, f, separators=(',', ':'), ensure_ascii=False)
import time
with open(os.path.join(OUT, 'cameras_report.txt'), 'w', encoding='utf-8') as f:
    f.write('\n'.join(cam_report))
with open(os.path.join(OUT, 'exits_report.txt'), 'w', encoding='utf-8') as f:
    f.write('\n'.join(exit_report))
for nm_, rep_ in (('speed_report.txt', speed_report), ('names_report.txt', name_report), ('lights_report.txt', lights_report), ('sources_report.txt', SRC_REPORT)):
    if rep_:
        with open(os.path.join(OUT, nm_), 'w', encoding='utf-8') as f:
            f.write('\n'.join(rep_))
if any(OFFICIAL.values()):      # kept so that a month when a list can't be fetched still has it
    with open(os.path.join(OUT, 'official.json'), 'w', encoding='utf-8') as f:
        json.dump(OFFICIAL, f, separators=(',', ':'), ensure_ascii=False)
with open(os.path.join(OUT, 'cams.json'), 'w') as f:
    json.dump(ALLCAMS, f, separators=(',', ':'))
ws = json.dumps(wide, separators=(',', ':'), ensure_ascii=False)
with open(os.path.join(OUT, 'wide.json'), 'w', encoding='utf-8') as f:
    f.write(ws)
print('state view: roads', len(wide['r']), 'road names', len(wide['n']), 'towns', len(wide['t']), 'MB %.2f' % (len(ws.encode('utf-8')) / 1e6), flush=True)
for nm_, txt_ in (('places.json', places_out), ('shapes.json', shapes_out)):
    if txt_:
        with open(os.path.join(OUT, nm_), 'w', encoding='utf-8') as f:
            f.write(txt_)
meta = {'version': int(time.time()), 'cells': sorted(keys), 'counts': COUNTS}
if places_out:
    meta['places'] = 1
if AR:
    meta['ar'] = 1
if HN:
    meta['num'] = 1
if MARKERS:
    meta['em'] = 1
with open(os.path.join(OUT, 'meta.json'), 'w') as f:
    json.dump(meta, f, separators=(',', ':'))
print('cells', len(keys), 'junctions', njunc, 'gaps', ngap, 'traffic lights', nsig, 'cameras', ncam, 'exits', nexit, 'MB raw %.1f' % (total / 1e6), flush=True)
