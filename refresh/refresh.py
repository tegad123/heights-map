#!/usr/bin/env python3
"""Actives refresh pipeline for the CQ Houston market maps.

Services all 7 markets via --market (default: heights). Heights keeps its
changelog at changes/ and staging at staging/ (pre-generalization layout);
every other market uses changes/<market>/ and staging/<market>/.

Stage (a) scope: diff a dated pair of HAR actives CSVs against the current
DATA actives, respecting OUT_OF_ZONE and the current reconcile state, and
emit changes/changes_YYYY-MM-DD.json + changes/index.json.

Usage:
  python3 refresh/refresh.py diff --date 2026-08-10 single.csv split.csv
      [--html index.html] [--write]
  python3 refresh/refresh.py pull-edits [--html index.html] [--apply]

pull-edits fetches the browser-side offMarketEdits overlay (manual
disposition/note corrections made in the Off Market table) from the shared
edits store. Dry run stages a proposal; --apply folds disposition rulings
into changes/ (the changelog stays the single source of truth — the overlay
is an inbox, not a second writer). Overlay notes are applied by `csv` from
the staged snapshot; they never enter the changelog.

Without --write it prints the classification and touches nothing.
HUMAN-INVOKED ONLY — never run from cron (CLAUDE.md hard rule).
"""
import argparse, csv, hashlib, io, json, os, re, subprocess, sys
from datetime import date
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from norm import key

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0,ROOT)

# Per-market file layout. Heights predates the generalization and keeps the
# root-level changes/ + staging/ dirs (no history churn); other markets nest.
MARKETS = {
    'heights':      {'html': 'index.html',        'csv': 'heights_off_market.csv',      'sub': None},
    'montrose':     {'html': 'montrose.html',     'csv': 'montrose_off_market.csv',     'sub': 'montrose'},
    'springbranch': {'html': 'springbranch.html', 'csv': 'springbranch_off_market.csv', 'sub': 'springbranch'},
    'springvalley': {'html': 'springvalley.html', 'csv': 'springvalley_off_market.csv', 'sub': 'springvalley'},
    'timbergrove':  {'html': 'timbergrove.html',  'csv': 'timbergrove_off_market.csv',  'sub': 'timbergrove'},
    'westu':        {'html': 'westu.html',        'csv': 'westu_off_market.csv',        'sub': 'westu'},
    'riveroaks':    {'html': 'riveroaks.html',    'csv': 'riveroaks_off_market.csv',    'sub': 'riveroaks'},
    'gardenoaksoakforest': {'html': 'gardenoaksoakforest.html', 'csv': 'gardenoaksoakforest_off_market.csv', 'sub': 'gardenoaksoakforest'},
    'ricemilitary': {'html': 'ricemilitary.html', 'csv': 'ricemilitary_off_market.csv', 'sub': 'ricemilitary'},
}

# Resolved per-run by set_market(); heights defaults keep every pre-existing
# invocation byte-identical.
CHANGES_DIR = os.path.join(ROOT, 'changes')
STAGING_DIR = os.path.join(ROOT, 'staging')
CSV_NAME = 'heights_off_market.csv'
DEFAULT_HTML = os.path.join(ROOT, 'index.html')


def set_market(name):
    global CHANGES_DIR, STAGING_DIR, CSV_NAME, DEFAULT_HTML
    mk = MARKETS[name]
    sub = mk['sub']
    CHANGES_DIR = os.path.join(ROOT, 'changes', sub) if sub else os.path.join(ROOT, 'changes')
    STAGING_DIR = os.path.join(ROOT, 'staging', sub) if sub else os.path.join(ROOT, 'staging')
    CSV_NAME = mk['csv']
    DEFAULT_HTML = os.path.join(ROOT, mk['html'])


# ---------- index.html extraction ----------

def load_html(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def extract_data(src):
    # some market files carry a trailing // comment after the DATA literal
    m = re.search(r'let DATA = (\[.*?\]);[ \t]*(?://[^\n]*)?\n', src, re.S)
    if not m:
        raise SystemExit('FATAL: DATA block not found')
    return json.loads(m.group(1))


def extract_out_of_zone(src):
    m = re.search(r'const OUT_OF_ZONE=/(.*?)/i;', src)
    if not m:
        raise SystemExit('FATAL: OUT_OF_ZONE regex not found')
    return re.compile(m.group(1), re.I)


def extract_reconcile(src):
    """Read reconcile state from the RECONCILE marker block, or fall back to
    the legacy OFFMKT_727/RELIST_727 constants."""
    m = re.search(r'const RECONCILE=(\{.*?\});', src)
    if m:
        rec = json.loads(m.group(1))
        # pending (under contract) ids are still off the market — if one
        # reappears in an export that is a relist, so fold them into off here
        off = dict(rec.get('off', {}))
        off.update(rec.get('pending', {}))
        return off, rec.get('relist', {})
    off, rel = {}, {}
    m = re.search(r'const OFFMKT_727=(\{.*?\});', src)
    if m:
        off = {k: {'t': v, 'd': '2026-07-27'} for k, v in json.loads(m.group(1)).items()}
    m = re.search(r'const RELIST_727=(\{.*?\});', src)
    if m:
        rel = {k: {'t': v, 'd': '2026-07-28'} for k, v in json.loads(m.group(1)).items()}
    return off, rel


# ---------- HAR CSV parsing ----------

def parse_har(path):
    """Parse a HAR actives export. Accepts the address-led headerless
    template or the headered variant with an Address column. Anything else
    (e.g. the stats view, which has no Address) is a hard error."""
    with open(path, encoding='utf-8-sig', newline='') as f:
        rows = [r for r in csv.reader(f) if any(c.strip() for c in r)]
    if not rows:
        raise SystemExit(f'FATAL: {path} is empty')
    first = rows[0]
    out = []
    if re.match(r'^\d', (first[0] or '').strip()):
        # address-led, no header row
        for r in rows:
            out.append({'Address': r[0].strip(), '_row': r})
    else:
        hdr = [c.strip() for c in first]
        if 'Address' not in hdr:
            raise SystemExit(f'FATAL: {path} has a header row but no Address '
                             'column — this looks like the stats-view export, which will not parse')
        for r in rows[1:]:
            rec = dict(zip(hdr, r))
            if rec.get('Address', '').strip():
                rec['_row'] = r
                out.append(rec)
    if not out:
        raise SystemExit(f'FATAL: {path} parsed to zero listings')
    return out


def _matched_alt(pattern, a):
    """Which top-level alternative of the OUT_OF_ZONE regex matched (split on
    '|' only at paren depth 0, so grouped alternations stay intact)."""
    alts, depth, cur = [], 0, ''
    for ch in pattern:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if ch == '|' and depth == 0:
            alts.append(cur); cur = ''
        else:
            cur += ch
    alts.append(cur)
    for alt in alts:
        if re.search(alt, a, re.I):
            return alt
    return pattern


# ---------- diff ----------

def run_diff(date, csv_paths, html_path):
    src = load_html(html_path)
    data = extract_data(src)
    ooz = extract_out_of_zone(src)
    off, rel = extract_reconcile(src)

    actives = [d for d in data if d.get('kind') == 'active']
    by_key = {}
    for d in actives:
        by_key.setdefault(key(d['a']), d)

    export, excluded = [], []
    for prod, path in csv_paths:
        for rec in parse_har(path):
            a = rec['Address']
            if ooz.search(a):
                excluded.append({'a': a, 'rule': _matched_alt(ooz.pattern, a)})
                continue
            rec['_prod'] = prod
            export.append(rec)

    exp_keys = {}
    for rec in export:
        exp_keys.setdefault(key(rec['Address']), rec)

    # pass 1: exact key matches
    hits = {k: by_key[k] for k in exp_keys if k in by_key}
    # pass 2: unit-fallback — pair leftover export rows and DATA records that
    # share number+street but differ in unit letter, ONLY when unambiguous
    # (exactly one candidate on each side). Handles "845-A West 23rd" vs
    # "845 West 23rd Street" without conflating true unit twins.
    rem_exp = {k: r for k, r in exp_keys.items() if k not in hits}
    rem_data = {k: d for k, d in by_key.items() if k not in hits}
    def nc(k):
        n, u, c = k.split('|'); return n + '|' + c
    exp_g, dat_g = {}, {}
    for k in rem_exp: exp_g.setdefault(nc(k), []).append(k)
    for k in rem_data: dat_g.setdefault(nc(k), []).append(k)
    for g, eks in exp_g.items():
        dks = dat_g.get(g, [])
        if len(eks) == 1 and len(dks) == 1:
            eu, du = eks[0].split('|')[1], dks[0].split('|')[1]
            if eu and du and eu != du:
                continue    # two different explicit unit letters: never pair
            hits[eks[0]] = by_key[dks[0]]
            rem_data.pop(dks[0], None)

    matched, new, relisted = [], [], []
    matched_ids = set()
    for k, rec in exp_keys.items():
        d = hits.get(k)
        if d is None:
            new.append(rec)
            continue
        matched_ids.add(d['id'])
        if d['id'] in off:
            relisted.append({'id': d['id'], 'a': d['a'], 'ty': d.get('ty'),
                             'offSince': off[d['id']]['d']})
        else:
            matched.append(d['id'])

    dropped = []
    for k, d in by_key.items():
        if d['id'] in matched_ids:
            continue
        if d['id'] in off:      # already off-market; no new event
            continue
        is_split = d.get('ty') == 'active_split' or d.get('prod') == 'Split Lot'
        dropped.append({'id': d['id'], 'a': d['a'],
                        'ty': 'split' if is_split else 'single',
                        'disposition': 'unconfirmed'})

    return {
        'date': date,
        'sources': [os.path.basename(p) for _, p in csv_paths],
        'counts': {'matched': len(matched), 'dropped': len(dropped),
                   'new': len(new), 'relisted': len(relisted),
                   'excluded': len(excluded)},
        'matchedIds': sorted(matched),
        'dropped': sorted(dropped, key=lambda x: x['id']),
        'relisted': sorted(relisted, key=lambda x: x['id']),
        'new': [{'a': r['Address'], 'prod': r['_prod'], 'staged': True,
                 'mergeCandidate': None} for r in new],
        'excluded': excluded,
        'dispositionUpdates': {},
    }


# ---------- changelog io ----------

def write_changelog(chg):
    os.makedirs(CHANGES_DIR, exist_ok=True)
    fn = f"changes_{chg['date']}.json"
    with open(os.path.join(CHANGES_DIR, fn), 'w', encoding='utf-8') as f:
        json.dump(chg, f, ensure_ascii=False, indent=1)
        f.write('\n')
    rebuild_index()
    return fn


def rebuild_index():
    files = sorted(f for f in os.listdir(CHANGES_DIR)
                   if re.fullmatch(r'changes_\d{4}-\d{2}-\d{2}\.json', f))
    idx = {'files': [], 'updated': None}
    for f in files:
        with open(os.path.join(CHANGES_DIR, f), encoding='utf-8') as fh:
            c = json.load(fh)
        idx['files'].append({'file': f, 'date': c['date'], 'counts': c['counts']})
        idx['updated'] = c['date']
    with open(os.path.join(CHANGES_DIR, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
        f.write('\n')


# ---------- reconcile generation (stage b) ----------

MARK_BEGIN = '/* RECONCILE:BEGIN — machine-generated by refresh/refresh.py. Do not hand-edit. */'
MARK_END = '/* RECONCILE:END */'


def fold_reconcile():
    """Latest-state-per-id buckets for the RECONCILE block. Business rule:
    off_market applies to sold/terminated/unconfirmed only — ids whose newest
    disposition is 'under contract' go in the pending bucket instead."""
    off, rel, pend, _, _ = fold_events()
    for a, b in (('off', 'relist'), ('off', 'pending'), ('relist', 'pending')):
        overlap = set({'off': off, 'relist': rel, 'pending': pend}[a]) & \
                  set({'off': off, 'relist': rel, 'pending': pend}[b])
        if overlap:
            raise SystemExit(f'FATAL: {a}/{b} overlap after fold: {overlap}')
    return off, rel, pend


def validate_spliced(src):
    """Full re-parse of a candidate index.html. Raises on any failure."""
    if src.count(MARK_BEGIN) != 1 or src.count(MARK_END) != 1:
        raise SystemExit('FATAL: RECONCILE markers not present exactly once')
    if src.index(MARK_BEGIN) > src.index(MARK_END):
        raise SystemExit('FATAL: RECONCILE markers out of order')
    json.loads(re.search(r'let DATA = (\[.*?\]);[ \t]*(?://[^\n]*)?\n', src, re.S).group(1))
    json.loads(re.search(r'SEED_POINTS=(\{.*?\});\nif\(Object', src, re.S).group(1))
    json.loads(re.search(r'const LIFE=(\{.*?\});\n', src, re.S).group(1))
    rec = json.loads(re.search(r'const RECONCILE=(\{.*?\});', src, re.S).group(1))
    assert set(rec) == {'off', 'relist', 'pending'}, 'RECONCILE keys wrong'
    for a in ('off', 'relist', 'pending'):
        for b in ('off', 'relist', 'pending'):
            if a < b:
                assert not set(rec[a]) & set(rec[b]), f'RECONCILE {a}/{b} overlap'
    if src.count('applyReconcile(state.points)') < 2:
        raise SystemExit('FATAL: applyReconcile not referenced at both call sites')
    return rec


def cmd_generate(html_path, skip_pull=False):
    if not skip_pull:
        r = os.system('git -C "%s" pull --ff-only -q' % ROOT)
        if r != 0:
            raise SystemExit('FATAL: git pull --ff-only failed — resolve divergence first')
    src = load_html(html_path)
    off, rel, pend = fold_reconcile()
    block = (MARK_BEGIN + '\nconst RECONCILE=' +
             json.dumps({'off': off, 'relist': rel, 'pending': pend},
                        ensure_ascii=False, separators=(',', ':')) + ';\n' + MARK_END)
    i, j = src.find(MARK_BEGIN), src.find(MARK_END)
    if i == -1 or j == -1:
        raise SystemExit('FATAL: RECONCILE markers missing — one-time migration must exist first')
    candidate = src[:i] + block + src[j + len(MARK_END):]
    rec = validate_spliced(candidate)
    with open(html_path, 'w', encoding='utf-8') as f:
        f.write(candidate)
    print(f"spliced RECONCILE: {len(rec['off'])} off, {len(rec['relist'])} relist, "
          f"{len(rec['pending'])} pending — validated")


# ---------- stage (c): generated off-market CSV + LIFE sync ----------

CSV_HDR = ['id', 'address', 'lot_type', 'last_list_price', 'builder', 'agent',
           'lot_sqft', 'building_sqft', 'mls_number', 'date_off_market',
           'disposition', 'lat', 'lng', 'notes']


def fold_events(changes=None):
    """Full fold: off/relist/pending state plus newest-wins dispositions and
    drop dates. 'under contract' ids move from off to pending (they are not
    Off Market until they resolve to sold or terminated)."""
    idx_path = os.path.join(CHANGES_DIR, 'index.json')
    if changes is None and not os.path.exists(idx_path):
        # a market with no changelog yet (pre-first-refresh port) folds to empty
        print(f'note: {os.path.relpath(idx_path, ROOT)} absent — empty reconcile state')
        return {}, {}, {}, {}, {}
    if changes is None:
        with open(idx_path, encoding='utf-8') as f:
            idx=json.load(f)
        changes=[]
        for entry in idx['files']:
            with open(os.path.join(CHANGES_DIR,entry['file']),encoding='utf-8') as f:
                changes.append(json.load(f))
    off, rel, disp, ddate = {}, {}, {}, {}
    for c in changes:
        for d in c.get('dropped', []):
            off[d['id']] = {'t': d['ty'], 'd': c['date']}
            rel.pop(d['id'], None)
            ddate[d['id']] = c['date']
            disp[d['id']] = (d.get('disposition') or 'unconfirmed', c['date'])
        for r in c.get('relisted', []):
            t = 'split' if 'split' in str(r.get('ty')) else 'single'
            rel[r['id']] = {'t': t, 'd': c['date']}
            off.pop(r['id'], None)
        for k, v in c.get('dispositionUpdates', {}).items():
            disp[k] = (v, c['date'])
        # Archived duplicate identities retain history but must not create a second
        # reconciliation/CSV row for the canonical property.
        for archived in c.get('archived_duplicates', []):
            old_id = archived['record']['id']
            if old_id == archived['canonical']:
                raise ValueError('Duplicate archive cannot retire its canonical id')
            for bucket in (off, rel, disp, ddate):
                bucket.pop(old_id, None)
    pend = {i: off.pop(i) for i in [i for i in off
            if disp.get(i, ('', ''))[0] == 'under contract']}
    return off, rel, pend, disp, ddate


def cmd_csv(html_path, folded=None, write=True):
    src = load_html(html_path)
    data = {d['id']: d for d in extract_data(src)}
    sp = json.loads(re.search(r'SEED_POINTS=(\{.*?\});\nif\(Object', src, re.S).group(1))
    off, rel, pend, disp, ddate = (
        fold_events() if folded is None else folded)
    # manual note corrections from the Off Market table (pull-edits snapshot):
    # an overlay note, when present, outranks seed/carried notes — it is the
    # newest explicit human statement about the row
    om = load_overlay_snapshot()
    # carry enrichment fields + row order from the previous CSV
    prev, order = {}, []
    path = os.path.join(ROOT, CSV_NAME)
    if os.path.exists(path):
        with open(path, encoding='utf-8', newline='') as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            prev[r['id']] = r
            order.append(r['id'])
    ordered = [i for i in order if i in off] + sorted(i for i in off if i not in order)
    out = []
    for i in ordered:
        d, p = data.get(i, {}), prev.get(i, {})
        if CSV_NAME=='heights_off_market.csv' and p.get('disposition')=='unconfirmed':
            out.append(dict(p))
            continue
        out.append({
            'id': i,
            'address': p.get('address') or d.get('a', ''),
            'lot_type': p.get('lot_type') or ('Split Lot' if off[i]['t'] == 'split' else 'Single Lot'),
            'last_list_price': d.get('v') or p.get('last_list_price', ''),
            'builder': p.get('builder') or d.get('llc', ''),
            'agent': p.get('agent') or (d.get('c') or [{}])[0].get('n', ''),
            'lot_sqft': p.get('lot_sqft', ''),
            'building_sqft': p.get('building_sqft', ''),
            'mls_number': p.get('mls_number', ''),
            'date_off_market': ddate.get(i) or p.get('date_off_market', ''),
            'disposition': disp.get(i, ('unconfirmed', ''))[0],
            'lat': p.get('lat') or d.get('lat', ''),
            'lng': p.get('lng') or d.get('lng', ''),
            'notes': ((om.get(i) or {}).get('note')
                      if (om.get(i) or {}).get('note') is not None
                      else ((sp.get(i) or {}).get('notes') or p.get('notes', ''))),
        })
    buffer=io.StringIO(newline='')
    w=csv.DictWriter(buffer,fieldnames=CSV_HDR,lineterminator='\n')
    w.writeheader()
    w.writerows(out)
    text=buffer.getvalue()
    if write:
        Path(path).write_text(text)
        print(f'wrote {CSV_NAME}: {len(out)} rows')
    return text


LIFE_NOTES = {
    'unconfirmed': 'Lifecycle: Off market as of {d} — was active MLS listing',
    'sold': 'Lifecycle: Sold as of {d} — was active MLS listing',
    'under contract': 'Lifecycle: Under contract as of {d} — was active MLS listing',
    'terminated': 'Lifecycle: Listing terminated as of {d} — was active MLS listing',
}


def cmd_life_sync(html_path):
    """Rewrite LIFE entries for changelog-event ids from dispositions.
    Owns s + note only; ty/fin (and every non-event entry) preserved."""
    src = load_html(html_path)
    m = re.search(r'const LIFE=(\{.*?\});\n', src, re.S)
    raw = m.group(1)
    life = json.loads(raw)
    assert json.dumps(life, ensure_ascii=False, separators=(',', ':')) == raw, \
        'LIFE does not round-trip — aborting'
    off, rel, pend, disp, ddate = fold_events()
    changed = 0
    for i in list(off) + list(rel) + list(pend):
        e = life.get(i)
        if e is None:
            continue
        if i in rel:
            want_s, want_note = 'ready', 'Lifecycle: Ready for market — active MLS listing'
        else:
            dsp, ddt = disp.get(i, ('unconfirmed', ddate.get(i, '')))
            date = ddt if dsp != 'unconfirmed' else ddate.get(i, ddt)
            want_s, want_note = 'sold', LIFE_NOTES[dsp].format(d=date)
        if e.get('s') != want_s or e.get('note') != want_note:
            e['s'], e['note'] = want_s, want_note
            changed += 1
    new_raw = json.dumps(life, ensure_ascii=False, separators=(',', ':'))
    candidate = src.replace('const LIFE=' + raw, 'const LIFE=' + new_raw)
    validate_spliced(candidate)
    if changed:
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write(candidate)
    print(f'life-sync: {changed} entries changed')


# ---------- pull-edits: fold browser off-market corrections into the changelog ----------

SNAPSHOT_NAME = 'remote_edits_snapshot.json'


def _extract_remote_url(src):
    m = re.search(r"const REMOTE_EDITS_URL='([^']*)'", src)
    return m.group(1) if m else ''


def load_overlay_snapshot():
    """offMarketEdits from the last pull-edits run, or {} if never pulled."""
    path = os.path.join(STAGING_DIR, SNAPSHOT_NAME)
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as f:
        return json.load(f).get('offMarketEdits', {})


def cmd_pull_edits(html_path, apply_=False):
    """Fetch offMarketEdits from the shared edits store. The changelog stays
    canonical: overlay dispositions newer than the newest changelog ruling are
    folded into changes/ (with --apply); stale or unknown entries are skipped.
    Overlay notes are snapshotted for cmd_csv and never enter the changelog."""
    from datetime import date as _date
    today = str(_date.today())
    src = load_html(html_path)
    url = _extract_remote_url(src)
    if not url:
        raise SystemExit('FATAL: REMOTE_EDITS_URL is empty in %s — nothing to pull'
                         % os.path.basename(html_path))
    import urllib.request
    raw = urllib.request.urlopen(url, timeout=60).read().decode('utf-8')
    try:
        blob = json.loads(raw)
    except ValueError:
        raise SystemExit('FATAL: remote edits store returned non-JSON')
    om = blob.get('offMarketEdits') or {}
    if not isinstance(om, dict):
        raise SystemExit('FATAL: offMarketEdits is not an object')
    os.makedirs(STAGING_DIR, exist_ok=True)
    with open(os.path.join(STAGING_DIR, SNAPSHOT_NAME), 'w', encoding='utf-8') as f:
        json.dump({'fetched': today, 'offMarketEdits': om}, f, ensure_ascii=False, indent=1)
        f.write('\n')
    off, rel, pend, disp, ddate = fold_events()
    known = set(off) | set(pend)
    proposed = {}
    for i in sorted(om):
        e = om[i] if isinstance(om[i], dict) else {}
        dv = e.get('disposition')
        if not dv:
            continue
        if dv not in LIFE_NOTES:
            print(f'  SKIP  {i}: unknown disposition {dv!r}')
            continue
        if i not in known:
            print(f'  SKIP  {i}: not an off-market/pending id in the changelog')
            continue
        cur, curdate = disp.get(i, ('', ''))
        if dv == cur:
            continue
        odate = str(e.get('updated') or '')[:10]
        if odate and curdate and odate < curdate:
            print(f'  STALE {i}: overlay {dv} ({odate}) older than changelog {cur} ({curdate})')
            continue
        proposed[i] = dv
        print(f'  {i:38s} {cur or "-"} -> {dv} (edited {odate or "?"})')
    n_notes = sum(1 for e in om.values() if isinstance(e, dict) and e.get('note') is not None)
    print(f'pull-edits: {len(om)} overlay entries, {len(proposed)} disposition updates, '
          f'{n_notes} notes (notes apply at csv regen)')
    if not apply_:
        prop = os.path.join(STAGING_DIR, f'pull_edits_proposed_{today}.json')
        with open(prop, 'w', encoding='utf-8') as f:
            json.dump({'date': today, 'dispositionUpdates': proposed},
                      f, ensure_ascii=False, indent=1)
            f.write('\n')
        print(f'(dry run) proposal -> staging/pull_edits_proposed_{today}.json '
              '— rerun with --apply to fold into changes/')
        return
    if not proposed:
        print('nothing to apply')
        return
    r = os.system('git -C "%s" pull --ff-only -q' % ROOT)
    if r != 0:
        raise SystemExit('FATAL: git pull --ff-only failed — resolve divergence first')
    fn = os.path.join(CHANGES_DIR, f'changes_{today}.json')
    if os.path.exists(fn):
        with open(fn, encoding='utf-8') as f:
            chg = json.load(f)
        chg.setdefault('dispositionUpdates', {}).update(proposed)
    else:
        chg = {'date': today, 'sources': ['pull-edits'],
               'counts': {'matched': 0, 'dropped': 0, 'new': 0,
                          'relisted': 0, 'excluded': 0},
               'matchedIds': [], 'dropped': [], 'relisted': [], 'new': [],
               'excluded': [], 'dispositionUpdates': proposed}
    with open(fn, 'w', encoding='utf-8') as f:
        json.dump(chg, f, ensure_ascii=False, indent=1)
        f.write('\n')
    rebuild_index()
    print(f'applied {len(proposed)} disposition updates -> changes/{os.path.basename(fn)}; '
          'run generate + csv + life-sync next')


# ---------- stage (d): staging of new listings ----------


def slug_id(addr):
    return 'act_' + re.sub(r'[^a-z0-9]+', '-', str(addr).lower().split(',')[0]).strip('-')


def geocode_batch(addrs):
    """Census batch geocode. Returns {input_addr: (lat, lng, quality)} with
    quality Exact/Non_Exact/FAILED. Local-only per CLAUDE.md."""
    import io, urllib.request, uuid
    lines = []
    for n, a in enumerate(addrs, 1):
        street = str(a).split(',')[0].replace('"', '')
        street = re.sub(r'\bunit\s*#?\s*[a-z0-9]+\b', '', street, flags=re.I).strip()
        lines.append(f'{n},{street},Houston,TX,')
    body = '\n'.join(lines).encode()
    boundary = uuid.uuid4().hex
    parts = []
    for name, val, fn in (('benchmark', b'Public_AR_Current', None),
                          ('addressFile', body, 'batch.csv')):
        h = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
        h += f'; filename="{fn}"\r\nContent-Type: text/csv' if fn else ''
        parts.append(h.encode() + b'\r\n\r\n' + (val if isinstance(val, bytes) else val) + b'\r\n')
    payload = b''.join(parts) + f'--{boundary}--\r\n'.encode()
    req = urllib.request.Request(
        'https://geocoding.geo.census.gov/geocoder/locations/addressbatch',
        data=payload, headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    rows = list(csv.reader(io.StringIO(urllib.request.urlopen(req, timeout=120).read().decode())))
    out = {}
    for r in rows:
        idx = int(r[0]) - 1
        if len(r) >= 6 and r[2] == 'Match':
            lng, lat = r[5].split(',')
            out[addrs[idx]] = (round(float(lat), 7), round(float(lng), 7), r[3])
        else:
            out[addrs[idx]] = (None, None, 'FAILED')
    return out


def fmt_price(v):
    try:
        return '${:,.0f}'.format(float(str(v).replace('$', '').replace(',', '')))
    except ValueError:
        return str(v)


def stage_new(chg, csv_paths, html_path):
    """Build staging/proposed_<date>.json for the diff's new listings."""
    from datetime import date as _date, timedelta
    src = load_html(html_path)
    data = extract_data(src)
    all_by_key = {}
    for d in data:
        all_by_key.setdefault(key(d['a']), d['id'])
    rows = {}
    for prod, path in csv_paths:
        for rec in parse_har(path):
            rec['_prod'] = prod
            rows[key(rec['Address'])] = rec
    def har_coord(rec):
        try:
            lat = float(str(rec.get('Latitude') or '').strip())
            lng = float(str(rec.get('Longitude') or '').strip())
        except ValueError:
            return None
        if -90 <= lat <= 90 and -180 <= lng <= 180 and lat and lng:
            return round(lat, 7), round(lng, 7)
        return None
    missing = [e['a'] for e in chg['new'] if har_coord(rows.get(key(e['a']), {})) is None]
    if missing:
        raise SystemExit('FATAL: new listing has no HAR coordinates (census geocoding is not used): ' + ', '.join(missing))
    y, m, dd = map(int, chg['date'].split('-'))
    staged = []
    for e in chg['new']:
        rec = rows.get(key(e['a']), {})
        lat, lng = har_coord(rec)
        q = 'HAR'
        pid = slug_id(e['a'])
        prod = rec.get('_prod', e.get('prod', ''))
        subdiv = (rec.get('Subdivision') or '').strip()
        f_val = f'{prod}, {subdiv}' if subdiv and subdiv.upper() != 'NA' else prod
        sd = ''
        if rec.get('DOM', '').isdigit():
            sd = str(_date(y, m, dd) - timedelta(days=int(rec['DOM'])))
        # Agent and owner names are not staged. The public repo does not store them.
        builder = rec.get('Builder Name', '')
        ty = 'active_split' if prod == 'Split Lot' else 'active_single'
        drec = {'id': pid, 'a': e['a'], 'llc': builder,
                'v': fmt_price(rec.get('List Price') or rec.get('Original List Price', '')),
                'sd': sd, 'lot': rec.get('Building SqFt', ''), 'kind': 'active',
                'bb': '', 'prod': prod, 'f': f_val, 'u': '', 'lat': lat, 'lng': lng,
                'c': [], 'ty': ty}
        note = f'Active inventory — {prod}.'
        if builder:
            note += f' Builder: {builder}.'
        if q == 'Non_Exact':
            note += ' (location approximate).'
        staged.append({'id': pid, 'a': e['a'], 'geocode': q,
                       'mergeCandidate': all_by_key.get(key(e['a'])),
                       'data': drec,
                       'seed': {'notes': note, 'tags': [ty]}})
    os.makedirs(STAGING_DIR, exist_ok=True)
    fn = os.path.join(STAGING_DIR, f"proposed_{chg['date']}.json")
    with open(fn, 'w', encoding='utf-8') as f:
        json.dump(staged, f, ensure_ascii=False, indent=1)
        f.write('\n')
    print(f'staged {len(staged)} new listings -> staging/proposed_{chg["date"]}.json')
    for s in staged:
        flag = f" MERGE-CANDIDATE:{s['mergeCandidate']}" if s['mergeCandidate'] else ''
        print(f"  {s['id']:38s} geocode={s['geocode']}{flag}")


# ---------- cli ----------


def csv_record_bytes(text):
    lines=text.splitlines(keepends=True)
    reader=csv.DictReader(io.StringIO(text))
    if reader.fieldnames!=CSV_HDR:
        raise ValueError('Unexpected off-market CSV header')
    start=reader.line_num
    result={}
    for row in reader:
        if row['id'] in result:
            raise ValueError('Duplicate off-market CSV id')
        result[row['id']]=(row,''.join(lines[start:reader.line_num]).encode())
        start=reader.line_num
    return result


def cmd_dispositions(args,html_path):
    from combined_market_ingest import load_many
    from market_address import address_key
    from market_linkage import resolve
    from deed_ingest import span
    from market_status_ingest import csvtxt

    if args.market!='heights' or Path(html_path).resolve()!=Path(ROOT,'index.html'):
        raise ValueError('This disposition refresh is Heights only')
    date.fromisoformat(args.date)
    if args.apply:
        subprocess.run(
            ['git','-C',ROOT,'pull','--ff-only','-q'],
            check=True,stdout=sys.stderr)

    html=Path(html_path).read_text()
    index_path=Path(CHANGES_DIR,'index.json')
    index=json.loads(index_path.read_text())
    if any(e['date']>args.date for e in index['files']):
        raise ValueError('Later changelog exists; refusing historical overwrite')
    filename=f'changes_{args.date}.json'
    event_path=Path(CHANGES_DIR,filename)
    if event_path.exists():
        prior=json.loads(event_path.read_text())
        if prior.get('kind')!='pending_disposition_refresh':
            raise ValueError('Run-date changelog belongs to another operation')

    # Always compare against the pre-run history, including on pass two.
    earlier=[
        json.loads(Path(CHANGES_DIR,e['file']).read_text())
        for e in index['files'] if e['date']<args.date]
    baseline=fold_events(earlier)
    pending=baseline[2]
    data={r['id']:r for r in extract_data(html)}
    targets={}
    for rid in pending:
        if rid not in data:
            raise ValueError('Pending identity absent from DATA: '+rid)
        key_=address_key(data[rid]['a'])
        if key_ in targets:
            raise ValueError('Ambiguous pending address: '+key_)
        targets[key_]=rid

    incoming,excluded,profile=load_many(args.input,html,args.date)
    groups={}
    for rec in incoming:
        if not rec['exclusion'] and rec['address_key'] in targets:
            groups.setdefault(targets[rec['address_key']],[]).append(rec)

    chg=dict(
        date=args.date,kind='pending_disposition_refresh',
        sources=[str(Path(p)) for p in args.input],
        source_hashes={
            str(Path(p)):hashlib.sha256(Path(p).read_bytes()).hexdigest()
            for p in args.input},
        matchedIds=[],dropped=[],relisted=[],new=[],excluded=[],
        dispositionUpdates={})
    transitions=[];holds=[];chosen={}
    for rid in sorted(pending):
        if rid not in groups:
            holds.append(dict(id=rid,address=data[rid]['a'],reason='NO_SOURCE_EVIDENCE'))
            continue
        result=resolve(groups[rid])
        if result['ordering_issue']:
            raise ValueError('Unresolved listing order: '+data[rid]['a'])
        current=result['current']
        chosen[rid]=current['mls']
        status=current['status']
        if status=='pending':
            chg['matchedIds'].append(rid)
            holds.append(dict(id=rid,address=data[rid]['a'],reason='STILL_PENDING'))
        elif status=='active':
            chg['relisted'].append(dict(
                id=rid,a=data[rid]['a'],ty=pending[rid]['t'],
                mls=current['mls']))
            transitions.append(dict(id=rid,address=data[rid]['a'],
                                    before='pending',after='active'))
        elif status in ('sold','terminated'):
            chg['dropped'].append(dict(
                id=rid,a=data[rid]['a'],ty=pending[rid]['t'],
                disposition=status,mls=current['mls'],
                close_date=current['close_date']))
            transitions.append(dict(id=rid,address=data[rid]['a'],
                                    before='pending',after=status))
        else:
            raise ValueError('Unsupported disposition: '+status)

    audit=[]
    for rec in incoming:
        rid=targets.get(rec['address_key'])
        decision=rec['exclusion']
        if not decision:
            decision=(
                'OUTSIDE_PENDING_REFRESH_SCOPE' if rid is None else
                'SELECTED_CURRENT_STATUS' if chosen.get(rid)==rec['mls'] else
                'RETAINED_LISTING_HISTORY')
        audit.append(dict(
            FILE=rec['source_file'],SHA256=rec['source_sha256'],
            ROW=rec['source_row'],MLS=rec['mls'],ADDRESS=rec['address'],
            REASON=decision,RAW_JSON=json.dumps(rec['raw'],sort_keys=True)))
    chg['excluded']=excluded
    chg['counts']=dict(
        matched=len(chg['matchedIds']),dropped=len(chg['dropped']),
        relisted=len(chg['relisted']),new=0,excluded=len(excluded))
    folded=fold_events(earlier+[chg])
    off,rel,pend=folded[:3]
    rec=dict(off=off,relist=rel,pending=pend)
    block=(
        MARK_BEGIN+'\nconst RECONCILE='+
        json.dumps(rec,ensure_ascii=False,separators=(',',':'))+
        ';\n'+MARK_END)
    if html.count(MARK_BEGIN)!=1 or html.count(MARK_END)!=1:
        raise ValueError('RECONCILE markers missing or ambiguous')
    a=html.index(MARK_BEGIN);b=html.index(MARK_END)+len(MARK_END)
    candidate=html[:a]+block+html[b:]

    # Clear pending only for authoritative off/relist state.
    a=candidate.index('function applyReconcile(pts){')
    b=candidate.index('applyReconcile(state.points);',a)
    function=candidate[a:b]
    for old,new in [
        ("t!=='active_single'&&t!=='active_split'",
         "t!=='active_single'&&t!=='active_split'&&t!=='pending'"),
        ("t!=='off_market_single'&&t!=='off_market_split'",
         "t!=='off_market_single'&&t!=='off_market_split'&&t!=='pending'")]:
        # Only the first off-market filter is the relist branch.
        if new not in function:
            if old not in function:
                raise ValueError('Reconcile tag-filter anchor missing')
            function=function.replace(old,new,1)
    candidate=candidate[:a]+function+candidate[b:]
    validate_spliced(candidate)
    a,b,_=span(html,'DATA');c,d,_=span(candidate,'DATA')
    if html[a:b].encode()!=candidate[c:d].encode():
        raise ValueError('DATA bytes changed')

    csv_path=Path(ROOT,CSV_NAME)
    old_csv=csv_record_bytes(csv_path.read_text())
    csv_text=cmd_csv(html_path,folded=folded,write=False)
    new_csv=csv_record_bytes(csv_text)
    protected={
        rid:raw for rid,(row,raw) in old_csv.items()
        if row['disposition']=='unconfirmed'}
    for rid,raw in protected.items():
        if rid not in new_csv or new_csv[rid][1]!=raw:
            raise ValueError('Unconfirmed CSV row changed: '+rid)
    if set(pend)&set(new_csv):
        raise ValueError('Pending record present in off-market CSV')

    entries=[e for e in index['files'] if e['file']!=filename]
    entries.append(dict(file=filename,date=args.date,counts=chg['counts']))
    entries.sort(key=lambda e:(e['date'],e['file']))
    encode_json=lambda value:json.dumps(value,ensure_ascii=False,indent=1)+'\n'
    outputs={
        event_path:encode_json(chg),
        index_path:encode_json(dict(files=entries,updated=entries[-1]['date'])),
        Path(html_path):candidate,
        csv_path:csv_text,
        Path(ROOT,f'pulls/dispositions_{args.date}.csv'):csvtxt(
            audit,['FILE','SHA256','ROW','MLS','ADDRESS','REASON','RAW_JSON'])}
    changed=[
        str(p.relative_to(ROOT)) for p,text in outputs.items()
        if not p.exists() or p.read_bytes()!=text.encode()]
    report=dict(
        profile=profile,transitions=transitions,holds=holds,
        preserved_unconfirmed=len(protected),ledger_rows=len(audit),
        changed_files=changed)
    if args.apply:
        for path,text in outputs.items():
            if str(path.relative_to(ROOT)) in changed:
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes(text.encode())
    print(json.dumps(report,indent=2))


def _in_zone_sold_keys(sold_csv, html_path):
    """Address keys of sold rows that sit inside the Heights guards.

    Lot size does not matter: a small-lot closing still confirms the listing sold.
    """
    from deed_ingest import in_boundary
    src = load_html(html_path)
    zone = extract_out_of_zone(src)
    with open(os.path.join(ROOT, 'heights_boundary.geojson'), encoding='utf-8') as f:
        geo = json.load(f)
    confirmed = set()
    for rec in parse_har(sold_csv):
        address = rec.get('Address') or ''
        if zone.search(address):
            continue
        try:
            lat = float(str(rec.get('Latitude') or '').strip())
            lng = float(str(rec.get('Longitude') or '').strip())
        except ValueError:
            continue
        if lng > -95.370 or not in_boundary(geo, lng, lat):
            continue
        confirmed.add(key(address))
    return confirmed


def confirm_sold_dispositions(chg, sold_csv, html_path):
    """Absence is not a sale. A drop becomes sold only when this export says so.

    Pending ids are not in `dropped`. A pending id whose address closed inside
    Heights moves to dropped with disposition sold. A relisted id is left alone.
    """
    src = load_html(html_path)
    data = {d['id']: d for d in extract_data(src)}
    confirmed = _in_zone_sold_keys(sold_csv, html_path)
    n = 0
    for dropped in chg['dropped']:
        if dropped.get('disposition') not in (None, 'unconfirmed'):
            continue
        pin = data.get(dropped['id'])
        if pin and key(pin['a']) in confirmed:
            dropped['disposition'] = 'sold'
            n += 1
    relisted = {row['id'] for row in chg['relisted']}
    m = re.search(r'const RECONCILE=(\{.*?\});', src)
    pending = json.loads(m.group(1)).get('pending', {}) if m else {}
    moved = 0
    for pid, rec in pending.items():
        if pid in relisted:
            continue
        pin = data.get(pid)
        if pin and key(pin['a']) in confirmed:
            chg['dropped'].append({'id': pid, 'a': pin['a'],
                                   'ty': rec.get('t') or 'single',
                                   'disposition': 'sold'})
            moved += 1
    if moved:
        chg['counts']['dropped'] = len(chg['dropped'])
    return n, moved


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--market', default='heights', choices=sorted(MARKETS),
                        help='which market to service (default: heights)')
    common.add_argument('--html', default=None,
                        help="override the market's html file (default: per --market)")
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    dispositions=sub.add_parser('dispositions',parents=[common])
    dispositions.add_argument('--date',required=True)
    dispositions.add_argument('--input',nargs='+',required=True)
    dispositions.add_argument('--apply',action='store_true')
    d = sub.add_parser('diff', parents=[common], help='diff HAR exports against DATA actives')
    d.add_argument('--date', required=True)
    d.add_argument('single_csv')
    d.add_argument('split_csv')
    d.add_argument('--write', action='store_true', help='write the changelog (default: dry run)')
    d.add_argument('--confirm-sold', default=None,
                   help='sold export; a dropped or pending id is disposition sold only when this file confirms the address')
    g = sub.add_parser('generate', parents=[common],
                       help="splice RECONCILE block into the market's html from the changelog")
    g.add_argument('--skip-pull', action='store_true', help='skip git pull --ff-only (tests only)')
    sub.add_parser('csv', parents=[common],
                   help="regenerate the market's off_market csv from changelog + DATA")
    sub.add_parser('life-sync', parents=[common],
                   help='sync LIFE s/note from changelog dispositions')
    p = sub.add_parser('pull-edits', parents=[common],
                       help='fetch off-market table corrections from the '
                       'shared edits store; --apply folds dispositions into changes/')
    p.add_argument('--apply', action='store_true',
                   help='fold proposed disposition updates into changes/ (default: dry run)')
    args = ap.parse_args()
    set_market(args.market)
    html = args.html or DEFAULT_HTML
    if args.cmd=='dispositions':
        cmd_dispositions(args,html)
        return

    if args.cmd == 'generate':
        cmd_generate(html, skip_pull=args.skip_pull)
        return
    if args.cmd == 'csv':
        cmd_csv(html)
        return
    if args.cmd == 'life-sync':
        cmd_life_sync(html)
        return
    if args.cmd == 'pull-edits':
        cmd_pull_edits(html, apply_=args.apply)
        return

    if args.cmd == 'diff':
        chg = run_diff(args.date, [('Single Lot', args.single_csv),
                                   ('Split Lot', args.split_csv)], html)
        if args.confirm_sold:
            n, moved = confirm_sold_dispositions(chg, args.confirm_sold, html)
            print(f'sold export confirmed {n} drop(s) and {moved} pending id(s); other absences stay unconfirmed')
        print(json.dumps(chg['counts']))
        for sec in ('dropped', 'relisted', 'new', 'excluded'):
            for e in chg[sec]:
                print(f"  {sec[:4].upper()}  {e.get('id', '-'):34s} {e.get('a', '')}")
        if args.write:
            fn = write_changelog(chg)
            print(f'wrote changes/{fn} + index.json')
            if chg['new']:
                stage_new(chg, [('Single Lot', args.single_csv),
                                ('Split Lot', args.split_csv)], html)
        else:
            print('(dry run — nothing written)')


if __name__ == '__main__':
    main()
