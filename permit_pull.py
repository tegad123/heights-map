#!/usr/bin/env python3
"""
permit_pull.py — automated Houston eGov sold-permits pull, scoped by zip.
=====================================================================
Companion to scrape_inspections.py: same Playwright approach, different
city portal. Drives the WebFOCUS 'soldpermits' app that the hand-pulled
per-zip CSVs came from:
    https://cohtora.houstontx.gov/approot/soldpermits/online_permit.htm

RECON FACTS (probed 2026-07-31 on the mini)
  - Form: SELTD radio (ZC = search by Zip Code), SRH = search term,
    BDT/EDT = Date From/To (DEFAULT EMPTY — no date window), edit4/edit5 =
    valuation min/max, PTYPE = discipline select (Structural covers
    building permits). No auth, no captcha; anti-tamper hidden fields are
    irrelevant when driving the real UI.
  - DATE WINDOW (probed 2026-08-10): BDT/EDT (#edit2/#edit3) WORK but accept
    YYYYMMDD ONLY. MM/DD/YYYY (and other formats) return the misleading
    "This selection is under Maintenance" wedge — that is a date-format
    rejection, not actual maintenance. A 30-day window cuts 77008 from
    ~35k records to ~1k and the pull from minutes to seconds. Use --from/--to.
  - Results open in a popup as a WebFOCUS ACTIVE REPORT. OBSOLETE (pre
    2026-08-05): the entire result set used to ship client-side and
    ibiApiReportObj.getColumnValues worked. The portal update switched to
    server-side chunked loading — see EXTRACTION REWRITE below.
  - Output columns match the historical hand-pulled CSVs byte-for-byte:
    PROJECT_NO, PERMIT_DESC, OWNER_OCCUPANT, Address, PROJECT_DESC,
    CURRENT_VALUATION, PERMIT_TYPE.

USAGE (on the mini, same venv as the inspections scraper)
  source ~/insp-venv/bin/activate
  python3 permit_pull.py --zip 77018 --out permits_77018.csv
  python3 permit_pull.py --zip 77092 --ptype Structural --show
=====================================================================
"""
import argparse
import csv
import html as htmllib
import json
import math
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None  # pull needs it; --ingest --from-csv does not

URL = 'https://cohtora.houstontx.gov/approot/soldpermits/online_permit.htm'
HDR = ['PROJECT_NO', 'PERMIT_DESC', 'OWNER_OCCUPANT', 'Address',
       'PROJECT_DESC', 'CURRENT_VALUATION', 'PERMIT_TYPE']

# EXTRACTION REWRITE (2026-08-10): the 08-05 portal update broke
# ibiApiReportObj.getColumnValues — it now returns only the first ~1k-row
# server chunk, duplicated 4x, regardless of paging (setLinesPerPage /
# setCurrentPage don't refresh it). The report now lazy-loads rows from a
# session-scoped WebFOCUS cache via POST IBIF_ex=c1che AR_CFUNC=GETDATA
# with AR_CSTART/AR_CEND row offsets. We fetch that endpoint from inside
# the popup (same session cookies) and parse its payload:
#   ARstrings=[...]  -> deduplicated string pool
#   T_cont[NumOfTable]=[[ [poolIdx,poolIdx,flag] x7, ...meta ], ...] -> rows
# Response self-reports "NUMBER OF RECORDS IN TABLE=" in a trailing comment.
import ast

C1CHE_BODY = ('IBIF_webapp=/ibi_apps&IBIC_server=EDASERVE&IBIWF_msgviewer=OFF'
              '&IBIAPP_app=soldpermits&&IBIF_ex=c1che&AR_COUNTCOL=F07'
              '&AR_COLS=F01%20F02%20F03%20F04%20F05%20F06%20F07%20&AR_SCOL=F07'
              '&AR_CSTART={start}&AR_CFUNC=GETDATA&IBIF_wfdescribe=OFF'
              '&AR_WCOND=&AR_SORDER=&AR_CACHEMAS=REPS_PAID_PERMITS_MV'
              '&AR_CACHEMODE=0&AR_CACHEFMT=BINARY&AR_CACHESTR=c1cheS'
              '&AR_CACHEFEX=c1che&AR_HAVEHIGH=NO&AR_HACHEFEX=c1cheh'
              '&AR_CEND={end}&AR_RAND=12345')

FETCH_JS = """async (body) => {
  const r = await fetch('/ibi_apps/WFServlet.ibfs', {method: 'POST',
    headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body});
  return await r.text();
}"""


def _scan_array(text, start):
    """Return end index (inclusive) of the bracketed array starting at text[start]=='['.
    Skips over single-quoted JS strings."""
    depth = 0; j = start
    while True:
        c = text[j]
        if c == '[':
            depth += 1
        elif c == ']':
            depth -= 1
            if depth == 0:
                return j
        elif c == "'":
            j += 1
            while not (text[j] == "'" and text[j - 1] != '\\'):
                j += 1
        j += 1


def parse_c1che(text):
    """Parse one c1che GETDATA response -> list of 7-value rows."""
    if 'ARstrings=' not in text:
        snippet = re.sub(r'<[^>]+>', ' ', text[:300])
        sys.exit(f'FATAL: c1che response has no ARstrings — {snippet.strip()[:200]}')
    i = text.index('ARstrings=') + len('ARstrings=')
    pool = ast.literal_eval(text[i:_scan_array(text, i) + 1].replace('\\/', '/'))
    k = text.index('T_cont[NumOfTable]=') + len('T_cont[NumOfTable]=')
    raw_rows = json.loads(text[k:_scan_array(text, k) + 1])
    out = []
    for r in raw_rows:
        out.append([pool[c[0]] if isinstance(c, list) else c for c in r[:7]])
    return out


def clean(v):
    s = htmllib.unescape(re.sub(r'<[^>]+>', '', str(v if v is not None else '')))
    return s.replace('\xa0', ' ').strip()


def pull(zip5, ptype, headless, date_from='', date_to=''):
    with sync_playwright() as p:
        b = p.chromium.launch(headless=headless)
        ctx = b.new_context(ignore_https_errors=True)
        pg = ctx.new_page()
        pg.goto(URL, wait_until='networkidle', timeout=60000)
        pg.wait_for_timeout(1500)
        # ADDITION 2: discipline is ALWAYS set explicitly (page default is
        # Electrical) and asserted after selection — a silent default change
        # must not be able to corrupt a pull.
        # ORDER MATTERS (portal change seen 2026-08-05): checking SELTD_ZC now
        # sets #PTYPE display:none, so select the discipline while it is still
        # visible; the selection persists through the radio change (verified).
        pg.select_option('#PTYPE', label=ptype)
        pg.check('#SELTD_ZC')
        pg.fill('#SRH', str(zip5))
        # Date window: YYYYMMDD ONLY (any other format -> "under Maintenance" wedge)
        for fld, val in (('#edit2', date_from), ('#edit3', date_to)):
            if val:
                assert re.fullmatch(r'\d{8}', val), f'date {val!r} must be YYYYMMDD'
                pg.fill(fld, val)
        selected = pg.eval_on_selector('#PTYPE', 'el => el.selectedOptions[0].text.trim()')
        print(f'PTYPE selected: {selected!r}')
        assert selected == ptype, f'PTYPE mismatch: wanted {ptype!r}, got {selected!r}'
        with ctx.expect_page(timeout=90000) as pop_info:
            pg.click('#form1Submit')
        pop = pop_info.value
        pop.wait_for_load_state('domcontentloaded', timeout=180000)
        try:
            pop.wait_for_load_state('networkidle', timeout=180000)
        except Exception:
            pass
        pop.wait_for_timeout(6000)

        m = re.search(r'([\d,]+) of ([\d,]+) records',
                      pop.evaluate("() => document.body.innerText.slice(0,400)"))
        declared = int(m.group(2).replace(',', '')) if m else None
        n_api = pop.evaluate("() => window.ibiApiReportObj ? window.ibiApiReportObj.getNumOfRecords(0) : null")
        print(f'report declares {declared} records; getNumOfRecords(0) = {n_api}')
        total = n_api if n_api is not None else declared
        if not total:
            body0 = pop.evaluate("() => document.body.innerText.slice(0,300)")
            sys.exit(f'FATAL: no record count — popup says: {body0[:200]!r}')

        # chunked fetch via c1che GETDATA (see EXTRACTION REWRITE note above)
        STEP = 2000
        rows = []
        start = 1
        while len(rows) < total:
            body = C1CHE_BODY.format(start=start, end=start + STEP - 1)
            batch = parse_c1che(pop.evaluate(FETCH_JS, body))
            if not batch:
                sys.exit(f'FATAL: empty c1che batch at AR_CSTART={start} with '
                         f'{len(rows)}/{total} rows collected — refusing truncated pull')
            rows.extend(batch)
            print(f'  c1che rows {start}-{start + len(batch) - 1} fetched')
            start += len(batch)
        b.close()
    rows = [[clean(c) for c in row] for row in rows]
    rows = [r for r in rows if r and r[0] != 'PROJECT_NO']
    # ADDITION 4 (kept): hard assert — a short pull that looks clean is the
    # failure mode to avoid. No silent truncation.
    if len(rows) != total:
        sys.exit(f'FATAL: assembled {len(rows)} rows vs declared {total}')
    return rows, total


# ---------------------------------------------------------------------------
# INGEST STAGE (added 2026-08-10) — makes this script self-sufficient:
# filter -> dedupe (proj + normalized address) -> HCAD geocode (unit-aware)
# -> zone guards (OUT_OF_ZONE regex from index.html + lng > -95.370 east
# boundary, CLAUDE.md) -> validated surgical splice into index.html DATA.
# Dry-run by default; --apply writes. Refuses on any validation failure.
# ---------------------------------------------------------------------------

# Market-scoped globals. Defaults = Heights; a multi-market wrapper
# (weekly_ingest_driver.py / market_config.py) overrides these per market and
# re-runs _load_boundary_ring(). LNG_EAST_MAX=None disables the east check.
LNG_EAST_MAX = -95.370   # east of I-45 North Fwy corridor = out of zone (CLAUDE.md, 723ccad)
BOUNDARY_GEOJSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'heights_boundary.geojson')
COORD_BOX = (29.70, 29.90, -95.50, -95.30)   # (lat_min, lat_max, lng_min, lng_max) sanity net
PERMITS_JSON_NAME = 'heights_permits.json'   # inspection-cron scrape list, per market

# DROPPED-ROWS LEDGER (2026-09-01): every CSV row that ingest() excludes — for ANY reason,
# including the counted-only skips (not_sfres / old_proj / dup_* / OUT_OF_ZONE regex) — is
# appended to LAST_DROPPED as (proj, street, reason, detail) and written by
# write_dropped_ledger(). A guard that eats rows silently is the false-green pattern:
# 224 Allston / 713 E 8th 1/2 (both large SFs under construction) were absent from the
# map with no record of which layer dropped them.
LAST_DROPPED = []


def write_dropped_ledger(path, market, dropped):
    """Append dropped rows to a CSV ledger (header written once). Returns the path."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    new_file = not os.path.exists(path)
    with open(path, 'a', newline='') as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(['MARKET', 'PROJECT_NO', 'ADDRESS', 'REASON', 'DETAIL'])
        for proj, street, reason, detail in dropped:
            w.writerow([market, proj, street, reason, str(detail or '')])
    return path


def _load_boundary_ring():
    """Load boundary as a list of rings (Polygon or MultiPolygon features)."""
    try:
        g = json.load(open(BOUNDARY_GEOJSON))
        rings = []
        for f in g['features']:
            geom = f['geometry']
            if geom['type'] == 'Polygon':
                rings.append(geom['coordinates'][0])
            elif geom['type'] == 'MultiPolygon':
                rings.extend(poly[0] for poly in geom['coordinates'])
        if not rings:
            raise ValueError('no Polygon/MultiPolygon features')
        return rings
    except Exception as e:
        print(f'WARN: boundary polygon unavailable ({e}) — polygon zone check disabled')
        return None


_BOUNDARY_RING = _load_boundary_ring()


def in_zone_poly(lng, lat):
    """Ray-cast point-in-polygon; in zone if inside ANY boundary ring."""
    if _BOUNDARY_RING is None:
        return True
    for ring in _BOUNDARY_RING:
        inside = False
        j = len(ring) - 1
        for i in range(len(ring)):
            xi, yi = ring[i]
            xj, yj = ring[j]
            if (yi > lat) != (yj > lat) and lng < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
        if inside:
            return True
    return False
HCAD_URL = 'https://arcweb.hcad.org/server/rest/services/public/public_query/MapServer/0'
# arcweb.hcad.org serves an incomplete SSL chain; public read-only data
_HCAD_CTX = ssl._create_unverified_context()


def extract_data(html):
    """Locate the DATA array; return (start, end_exclusive, parsed_rows)."""
    m = re.search(r'\bDATA\s*=\s*\[', html)
    if not m:
        sys.exit('FATAL: DATA array not found in index.html')
    start = m.end() - 1
    depth = 0; i = start; in_str = False; esc = False
    while True:
        c = html[i]
        if in_str:
            if esc: esc = False
            elif c == '\\': esc = True
            elif c == '"': in_str = False
        else:
            if c == '"': in_str = True
            elif c == '[': depth += 1
            elif c == ']':
                depth -= 1
                if depth == 0: break
        i += 1
    return start, i + 1, json.loads(html[start:i + 1])


def out_of_zone_re(html):
    """Single source of truth: lift the OUT_OF_ZONE regex from index.html."""
    m = re.search(r'const OUT_OF_ZONE=/(.+?)/i;', html)
    if not m:
        sys.exit('FATAL: OUT_OF_ZONE regex not found in index.html')
    return re.compile(m.group(1), re.I)


def norm_addr(a):
    a = a.upper()
    a = re.sub(r',?\s*HOUSTON.*$', '', a)
    a = re.sub(r'\s+77\d{3}\s*$', '', a)
    a = re.sub(r'[.,]', '', a)
    a = re.sub(r'\bSTREET\b', 'ST', a)
    a = re.sub(r'\b(AVENUE|AVE\.?)\b', 'AVE', a)
    a = re.sub(r'\b(DRIVE)\b', 'DR', a)
    a = re.sub(r'\b(BOULEVARD|BLVD\.?)\b', 'BLVD', a)
    a = re.sub(r'\b(LANE)\b', 'LN', a)
    a = re.sub(r'\b(ROAD)\b', 'RD', a)
    a = re.sub(r'\b(COURT)\b', 'CT', a)
    a = re.sub(r'\b(PLACE)\b', 'PL', a)
    a = re.sub(r'\b(UNIT|APT|#)\s*', '', a)
    return re.sub(r'\s+', ' ', a).strip()


def title_addr(street):
    out = []
    for w in street.split():
        if re.fullmatch(r'[NSEW]', w) or re.fullmatch(r'[A-F]', w):
            out.append(w)
        elif re.fullmatch(r'\d+(ST|ND|RD|TH)', w):
            out.append(w[:-2] + w[-2:].lower())
        else:
            out.append(w.capitalize())
    return ' '.join(out)


def _hcad_query(where):
    features, offset = [], 0
    while True:
        qs = urllib.parse.urlencode({'f': 'json', 'where': where,
                                     'outFields': 'address,legal_lines,HCAD_NUM',
                                     'returnGeometry': 'true', 'outSR': '4326',
                                     'resultOffset': offset, 'resultRecordCount': 1000})
        req = urllib.request.Request(
            HCAD_URL + '/query?' + qs,
            headers={'User-Agent': 'HeightsMap-permit-ingest/1.0'})
        with urllib.request.urlopen(req, timeout=30, context=_HCAD_CTX) as response:
            payload = json.load(response)
        if 'error' in payload or 'features' not in payload:
            raise RuntimeError(f'HCAD query failed: {payload}')
        batch = payload['features']
        features.extend(batch)
        if not payload.get('exceededTransferLimit'):
            return features
        if not batch:
            raise RuntimeError('HCAD pagination returned an empty truncated page')
        offset += len(batch)


def _centroid(rings):
    # Translate before the shoelace products: tiny parcels at lon=-95/lat=30
    # otherwise lose significant digits when nearly equal products cancel.
    ring = max(rings, key=len)
    origin_x, origin_y = ring[0]
    local = [(x - origin_x, y - origin_y) for x, y in ring]
    if local[-1] != local[0]:
        local.append(local[0])
    crosses, xs, ys = [], [], []
    for (x0, y0), (x1, y1) in zip(local, local[1:]):
        cross = x0 * y1 - x1 * y0
        crosses.append(cross)
        xs.append((x0 + x1) * cross)
        ys.append((y0 + y1) * cross)
    twice_area = math.fsum(crosses)
    if abs(twice_area) < 1e-12:
        return (origin_y + math.fsum(y for x, y in local) / len(local),
                origin_x + math.fsum(x for x, y in local) / len(local))
    return (origin_y + math.fsum(ys) / (3 * twice_area),
            origin_x + math.fsum(xs) / (3 * twice_area))


_HCAD_SUFFIXES = {
    'STREET': 'ST', 'AVENUE': 'AVE', 'DRIVE': 'DR', 'BOULEVARD': 'BLVD',
    'LANE': 'LN', 'ROAD': 'RD', 'COURT': 'CT', 'PLACE': 'PL',
    'TERRACE': 'TER', 'TRAIL': 'TRL', 'CIRCLE': 'CIR', 'PARKWAY': 'PKWY',
}
_HCAD_SUFFIX_RE = r'(?:ST|AVE|DR|BLVD|LN|RD|CT|PL|WAY|TER|TRL|CIR|PKWY)'


def hcad_address(address):
    """Normalize spelling/format only; preserve fractions, direction and unit."""
    address = address.upper().replace('\u2019', "'").replace('\u2018', "'")
    address = address.replace('\u00bd', ' 1/2').replace('(PVT)', ' ').replace('.', '')
    address = re.sub(r'\s+', ' ', address).strip()
    address = re.sub(r'\s+77\d{3}$', '', address)
    # The export truncates some ZIPs to 77/7700. Only remove after a road
    # suffix, never from a road name/number such as FM 77.
    address = re.sub(r'(' + _HCAD_SUFFIX_RE + r')\s+(?:77|7700)$', r'\1', address)
    address = re.sub(r'\b(?:UNIT|APT)\s*#?\s*([A-Z])$', r'# \1', address)
    for word, short in _HCAD_SUFFIXES.items():
        address = re.sub(r'\b' + word + r'(?=\s*(?:#?\s*[A-Z])?$)', short, address)
    directions = {'NORTH': 'N', 'SOUTH': 'S', 'EAST': 'E', 'WEST': 'W'}
    address = re.sub(r'^(\d+\s+)(NORTH|SOUTH|EAST|WEST)\b',
                     lambda m: m[1] + directions[m[2]], address)
    return re.sub(r'\s+', ' ', address).strip()


def _norm_ret(address):
    return re.sub(r'\s+', ' ', hcad_address(address).replace('#', ' ')).strip()


def _hcad_variants(address):
    clean = _norm_ret(address)
    variants = {clean}
    # Explicitly preserve the same unit while trying HCAD's prefix placement.
    # In "1034 E W 17TH ST", E is the requested unit and W stays directional.
    match = re.fullmatch(r'(\d+(?:\s+1/2)?)\s+(.+\b' + _HCAD_SUFFIX_RE + r')\s+([A-Z])', clean)
    if match:
        number, street, unit = match.groups()
        variants.update({f'{number} {street} # {unit}',
                         f'{number} {unit} {street}', f'{number}{unit} {street}'})
    return variants


def hcad_geocode(street_upper):
    """Return only a unique parcel agreeing on full normalized address/unit."""
    clean = hcad_address(street_upper)
    variants = _hcad_variants(clean)
    accepted = {_norm_ret(value) for value in variants}
    esc = lambda value: value.replace("'", "''")
    where = 'address IN (' + ','.join("'" + esc(value) + "'" for value in sorted(variants)) + ')'
    feats = _hcad_query(where)
    time.sleep(0.25)
    if not feats:
        number = re.match(r'^\d+', clean)
        if not number:
            return {'status': 'FAIL'}
        # Fetch spelling variants for this house number, then require exact
        # normalized identity. Never drop a unit or swap E/W to force a hit.
        prefix = number.group()
        clauses = [f"address LIKE '{prefix} %'"]
        unit = re.search(r'\s([A-Z])$', _norm_ret(clean))
        if unit:
            clauses.append(f"address LIKE '{prefix}{unit[1]} %'")
        feats = _hcad_query(' OR '.join(clauses))
        time.sleep(0.25)
    exact = [f for f in feats if _norm_ret(f['attributes']['address']) in accepted]
    if not exact:
        return {'status': 'FAIL'}
    # Multiple parcel accounts at one address require a merge/parcel decision,
    # not whichever feature the service happens to return first.
    parcels = {}
    for feature in exact:
        identity = feature['attributes'].get('HCAD_NUM') or json.dumps(feature.get('geometry'), sort_keys=True)
        parcels.setdefault(identity, feature)
    if len(parcels) != 1:
        return {'status': 'AMBIG', 'matched': sorted(parcels)}
    feature = next(iter(parcels.values()))
    lat, lng = _centroid(feature['geometry']['rings'])
    from product_classification import parcel_evidence
    return {'status': 'OK', 'parcel': parcel_evidence(feature),
            'matched': feature['attributes']['address'].strip(),
            'legal': feature['attributes'].get('legal_lines') or '',
            'lat': round(lat, 7), 'lng': round(lng, 7)}


def ingest(csv_paths, html_path, min_proj_year, apply_changes):
    html = open(html_path).read()
    start, end, data = extract_data(html)
    ooz = out_of_zone_re(html)
    projs = {p['proj'] for r in data if r.get('permits') for p in r['permits']}
    norms = {norm_addr(r['a']) for r in data if 'a' in r}
    ids = {r.get('id') for r in data}

    cands, skipped = [], {'dup_proj': 0, 'dup_addr': 0, 'not_sfres': 0, 'old_proj': 0, 'ooz_addr': 0}
    dropped = []                      # (proj, street, reason, detail) — see LAST_DROPPED
    LAST_DROPPED.clear()
    seen = set()
    for cp in csv_paths:
        source_zip = re.search(r'(?:permits|backfill)_(7\d{4})(?:_|\.)', os.path.basename(cp))
        for row in csv.DictReader(open(cp)):
            proj = row['PROJECT_NO'].strip()
            addr_raw = row['Address'].strip()
            if row['PERMIT_DESC'].strip() != 'Building Pmt' or 'S.F. RES' not in row['PROJECT_DESC'].upper():
                skipped['not_sfres'] += 1
                dropped.append((proj, addr_raw, 'NOT_SFRES', f"{row['PERMIT_DESC'].strip()} / {row['PROJECT_DESC'].strip()[:60]}")); continue
            # Only qualifying building rows claim a project. A fee/trade row
            # earlier in the export must not suppress its Building Pmt.
            if not proj or proj in seen:
                dropped.append((proj, addr_raw, 'DUP_INPUT_PROJ' if proj else 'MISSING_PROJ', 'qualifying project repeated in input' if proj else 'missing project number'))
                continue
            seen.add(proj)
            if int(proj[:2]) < min_proj_year:
                skipped['old_proj'] += 1
                dropped.append((proj, addr_raw, 'OLD_PROJ', f'proj year {proj[:2]} < {min_proj_year}')); continue
            zm = re.search(r'(7\d{4})\s*$', addr_raw)
            zipc = zm.group(1) if zm else (source_zip.group(1) if source_zip else '')
            street = hcad_address(re.sub(r'\s*7\d{4}\s*$', '', addr_raw))
            if proj in projs:
                skipped['dup_proj'] += 1
                dropped.append((proj, street, 'DUP_PROJ', 'project already in DATA')); continue
            if norm_addr(street) in norms:
                skipped['dup_addr'] += 1
                dropped.append((proj, street, 'DUP_ADDR', f'normalized {norm_addr(street)!r} already in DATA')); continue
            street_disp = re.sub(r'\s+', ' ', street.replace('(PVT)', ' ')).strip()
            a_disp = f"{title_addr(street_disp)}, Houston, TX {zipc}"
            if ooz.search(a_disp) or ooz.search(street):
                skipped['ooz_addr'] += 1
                dropped.append((proj, street, 'OOZ_REGEX', 'matches OUT_OF_ZONE street list')); continue
            cands.append({'proj': proj, 'street': street, 'zip': zipc, 'a': a_disp,
                          'owner': row['OWNER_OCCUPANT'].lstrip('*').strip(),
                          'desc': row['PROJECT_DESC'].strip(),
                          'val': re.sub(r'[^0-9]', '', row['CURRENT_VALUATION']) or '0',
                          'ptype': row['PERMIT_TYPE'].strip()})
    print(f'candidates after filter+dedupe: {len(cands)}  skipped: {skipped}')

    rows, flagged, product_parcels = [], [], {}
    for c in cands:
        g = hcad_geocode(c['street'])
        if g['status'] != 'OK':
            flagged.append((c['proj'], c['street'], g['status'], g.get('matched')))
            dropped.append((c['proj'], c['street'], 'GEOCODE_' + g['status'], g.get('matched')))
            print(f"  GEOCODE-{g['status']}: {c['proj']} {c['street']} {g.get('matched') or ''}")
            continue
        if LNG_EAST_MAX is not None and g['lng'] > LNG_EAST_MAX:
            skipped['ooz_addr'] += 1
            dropped.append((c['proj'], c['street'], 'OOZ_EAST', f"lng {g['lng']} > {LNG_EAST_MAX}"))
            print(f"  OOZ-EAST (lng {g['lng']}): {c['proj']} {c['street']}")
            continue
        if not in_zone_poly(g['lng'], g['lat']):
            skipped['ooz_poly'] = skipped.get('ooz_poly', 0) + 1
            dropped.append((c['proj'], c['street'], 'OOZ_POLY', f"{g['lat']},{g['lng']} outside boundary"))
            print(f"  OOZ-POLY ({g['lat']},{g['lng']}): {c['proj']} {c['street']}")
            continue
        if not (COORD_BOX[0] < g['lat'] < COORD_BOX[1] and COORD_BOX[2] < g['lng'] < COORD_BOX[3]):
            flagged.append((c['proj'], c['street'], 'COORD_RANGE', (g['lat'], g['lng'])))
            dropped.append((c['proj'], c['street'], 'COORD_RANGE', f"{g['lat']},{g['lng']}"))
            continue
        rid = 'pmt_' + re.sub(r'-+', '-', re.sub(r'[^a-z0-9]+', '-',
                    (c['street'] + ' ' + c['zip']).lower())).strip('-')
        if rid in ids:
            flagged.append((c['proj'], c['street'], 'ID_COLLISION', rid))
            dropped.append((c['proj'], c['street'], 'ID_COLLISION', rid)); continue
        ids.add(rid)
        product_parcels[rid] = g.get('parcel') or {'legal': g.get('legal', ''),
                                                  'source': 'geocoder without parcel geometry'}
        rows.append({"id": rid, "a": c['a'], "llc": c['owner'], "kind": "permit",
                     "lat": g['lat'], "lng": g['lng'],
                     "permits": [{"owner": c['owner'], "desc": c['desc'], "val": c['val'],
                                  "ptype": c['ptype'], "proj": c['proj'],
                                  "permitDesc": "Building Pmt"}]})
    # Classify after collection so sibling/master rows share the same context.
    # Existing DATA is context only: this path never rewrites existing labels.
    from product_classification import classify, context_signals, record_fields
    signals = context_signals(data + rows)
    decisions = []
    for r in rows:
        parcel = product_parcels[r['id']]
        decision = classify(legal=parcel.get('legal', ''), parcel=parcel,
                            observed_split_override=os.path.basename(html_path) == 'index.html',
                            **signals[r['id']])
        r.update(record_fields(decision))
        decisions.append({'id': r['id'], 'address': r['a'], **decision})
        print(f"  PRODUCT {r['id']}: {decision['product']} / {decision['confidence']} "
              f"/ {decision['reason_code']} / {decision['reason']}")
    # This is a decision ledger, separate from dropped input rows. Unknown
    # permits are inserted, not silently excluded or counted as dropped.
    if apply_changes and decisions:
        from datetime import date
        ledger_dir = os.path.join(os.path.dirname(os.path.abspath(html_path)), 'pulls')
        os.makedirs(ledger_dir, exist_ok=True)
        market = os.path.basename(html_path).replace('.html', '')
        ledger = os.path.join(ledger_dir, f'product_{market}_{date.today().isoformat()}.jsonl')
        with open(ledger, 'a') as f:
            for decision in decisions:
                f.write(json.dumps(decision, sort_keys=True) + '\n')
        print(f'product decision ledger: {len(decisions)} rows -> {ledger}')
    LAST_DROPPED.extend(dropped)
    print(f'insertable: {len(rows)}  geocode-flagged: {len(flagged)}  dropped (all reasons): {len(dropped)}')
    for r in rows:
        print('  +', r['id'], r['a'], r['lat'], r['lng'])
    if not apply_changes:
        print('DRY RUN — no write. Re-run with --apply to splice.')
        return rows, flagged
    if not rows:
        print('nothing to insert.')
        return rows, flagged

    styled = ',\n'.join(json.dumps(r, separators=(', ', ': ')) for r in rows)
    # generic anchor: insert immediately before DATA's closing bracket
    close = end - 1
    assert html[close] == ']'
    prefix = html[:close]
    body = prefix.rstrip()
    ws = prefix[len(body):]          # preserve any whitespace before ']'
    if body.endswith('['):
        new_html = body + '\n' + styled + ws + html[close:]
    else:
        assert body.endswith('}'), 'DATA does not end with an object'
        new_html = body + ',\n' + styled + ws + html[close:]
    _, _, arr = extract_data(new_html)
    assert len(arr) == len(data) + len(rows), f'{len(arr)} != {len(data)}+{len(rows)}'
    new_ids = {r['id'] for r in rows}
    assert new_ids <= {r.get('id') for r in arr}
    assert {r.get('id') for r in data} <= {r.get('id') for r in arr}, 'existing row lost'
    open(html_path, 'w').write(new_html)
    assert open(html_path).read() == new_html
    print(f'SPLICED {len(rows)} rows into {html_path}; DATA now {len(arr)} rows. '
          f'Review + commit manually (auto-push deploys on commit).')
    # Keep the Mon/Thu inspection cron's scrape list in sync. Without this,
    # newly ingested permits never reach scrape_inspections.py (root cause of
    # the 2026-08-12 backfill: 25 of 29 inspection-less projects were absent
    # from heights_permits.json because only DATA was updated on ingest).
    plist_path = os.path.join(os.path.dirname(os.path.abspath(html_path)), PERMITS_JSON_NAME)
    try:
        plist = json.load(open(plist_path))
    except Exception:
        plist = []
    known = {str(p.get('proj')) for p in plist}
    added = 0
    for r in rows:
        pj = str(r['permits'][0]['proj'])
        if pj not in known:
            plist.append({'proj': pj, 'address': r['a']})
            known.add(pj)
            added += 1
    if added:
        json.dump(plist, open(plist_path, 'w'), indent=1)
        print(f'scrape list: +{added} projects -> {plist_path} (inspection cron picks them up next run)')
    return rows, flagged


def main():
    ap = argparse.ArgumentParser(description='Pull Houston sold permits -> CSV; optional ingest into index.html DATA')
    ap.add_argument('--zip', help='single zip to pull (pull mode)')
    ap.add_argument('--ptype', default='Structural',
                    help='PTYPE discipline (default Structural = building permits)')
    ap.add_argument('--out', default='')
    ap.add_argument('--show', action='store_true')
    ap.add_argument('--from', dest='date_from', default='',
                    help='BDT date window start, YYYYMMDD (server-side filter)')
    ap.add_argument('--to', dest='date_to', default='',
                    help='EDT date window end, YYYYMMDD')
    ap.add_argument('--ingest', action='store_true',
                    help='ingest CSVs into index.html DATA (dry-run unless --apply)')
    ap.add_argument('--from-csv', action='append', default=[],
                    help='CSV(s) to ingest (repeatable); skips the Playwright pull')
    ap.add_argument('--html', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'index.html'))
    ap.add_argument('--min-proj-year', type=int, default=25,
                    help='ignore PROJECT_NO years before this (2-digit, default 25)')
    ap.add_argument('--apply', action='store_true', help='actually splice (default dry-run)')
    args = ap.parse_args()

    if args.ingest:
        if not args.from_csv:
            sys.exit('--ingest needs --from-csv (run pull mode per zip first)')
        ingest(args.from_csv, args.html, args.min_proj_year, args.apply)
        if LAST_DROPPED:
            from datetime import date as _date
            led = os.path.join(os.path.dirname(os.path.abspath(args.html)), 'pulls',
                               f'dropped_{_date.today().isoformat()}.csv')
            mk = os.path.basename(args.html).replace('.html', '')
            write_dropped_ledger(led, 'heights' if mk == 'index' else mk, LAST_DROPPED)
            print(f'dropped-rows ledger: {len(LAST_DROPPED)} row(s) -> {led}')
        return

    if not args.zip:
        sys.exit('--zip required in pull mode')
    if sync_playwright is None:
        sys.exit('Playwright not installed — run inside ~/insp-venv (see scrape_inspections.py).')
    out = args.out or f'permits_{args.zip}.csv'
    rows, declared = pull(args.zip, args.ptype, headless=not args.show,
                          date_from=args.date_from, date_to=args.date_to)
    with open(out, 'w', newline='') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(HDR)
        w.writerows(rows)
    print(f'wrote {len(rows)} rows -> {out} (report declared {declared})')


if __name__ == '__main__':
    main()
