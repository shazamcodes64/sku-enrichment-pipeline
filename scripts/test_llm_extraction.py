"""
Quick end-to-end LLM extraction test.
Tests Philips LED (cached) + Milwaukee cut-off disc (newly cached).
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

env_path = os.path.join(os.path.dirname(__file__), '..', '.env')
with open(env_path) as f:
    for raw in f:
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

print(f"Model: {os.environ.get('LLM_MODEL')}")

from ingest import load_and_clean
from enrich import enrich, _MODEL, _API_URL

print(f"API: {_API_URL}  model: {_MODEL}\n")

rows = {r.mfg_part_num: r for r in load_and_clean(
    os.path.join(os.path.dirname(__file__), '..', 'docs',
                 'Unihack_ Sample Dataset - Input (1).csv')
)}

# Test 3 rows spanning different categories
for mpn in ['565374', '49-94-0013', 'DCB518ASTS06G']:
    r = rows.get(mpn)
    if not r:
        print(f"Row {mpn} not found\n"); continue

    print(f"{'─'*60}")
    print(f"MPN:  {mpn}")
    print(f"Desc: {r.part_desc}")
    enriched = enrich(r, allow_live_search=False)
    print(f"Status: {enriched.source_status}  URL: {enriched.mfr_url}")
    found = [a for a in enriched.attributes if a.value]
    blank = [a for a in enriched.attributes if not a.value]
    for a in found:
        print(f"  ✓ {a.label:<25} {a.value} {a.uom or '':<4}  [{a.status}]  ev: {(a.evidence_text or '')[:50]}")
    if blank:
        print(f"  — {len(blank)} attributes blank (no source)")
    print()
