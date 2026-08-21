#!/usr/bin/env python3
"""
SKU Enrichment Pipeline — Audit & Controlled Test Runner

Usage:
    # Run controlled 10-SKU test only
    python scripts/audit_pipeline.py --test-only

    # Run full dataset with metrics
    python scripts/audit_pipeline.py --full

    # Run both
    python scripts/audit_pipeline.py
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

# Load environment
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
except ImportError:
    pass

from ingest import load_and_clean
from classify import classify
from enrich import enrich
from retrieve import retrieve, get_retrieval_stats, _MANIFEST, normalize_mpn


def audit_cache():
    """Audit the curated source cache."""
    print("\n" + "=" * 60)
    print("CACHE AUDIT")
    print("=" * 60)
    print(f"Curated manifest entries: {len(_MANIFEST)}")

    valid_urls = 0
    invalid_urls = 0
    entries_with_text = 0
    entries_without_text = 0

    curated_dir = os.path.join(os.path.dirname(__file__), "..", "sample_data", "curated_sources")
    for mpn, entry in _MANIFEST.items():
        url = entry.get("source_url", "")
        file_path = os.path.join(curated_dir, entry.get("source_file", ""))

        if url.startswith("http"):
            valid_urls += 1
        else:
            invalid_urls += 1
            print(f"  INVALID URL: {mpn} -> {url}")

        if os.path.exists(file_path):
            text = open(file_path).read()
            if len(text) > 50:
                entries_with_text += 1
            else:
                entries_without_text += 1
                print(f"  EMPTY TEXT: {mpn} -> {file_path} ({len(text)} chars)")
        else:
            entries_without_text += 1
            print(f"  MISSING FILE: {mpn} -> {file_path}")

    # Check normalization consistency
    print(f"\nCache key normalization check:")
    for mpn in _MANIFEST:
        norm = normalize_mpn(mpn)
        print(f"  Raw: {mpn:20s} -> Normalized: {norm}")

    print(f"\nSummary:")
    print(f"  Total entries:       {len(_MANIFEST)}")
    print(f"  Valid URLs:          {valid_urls}")
    print(f"  Invalid URLs:        {invalid_urls}")
    print(f"  Entries with text:   {entries_with_text}")
    print(f"  Entries without text:{entries_without_text}")


def trace_sku(row, label: str = ""):
    """Run full pipeline trace for a single SKU."""
    mpn = row.mfg_part_num
    mfr = row.manufacturer_name
    desc = row.part_desc

    print(f"\n{'─' * 60}")
    print(f"SKU: {mpn} | Manufacturer: {mfr}")
    print(f"Desc: {desc}")
    if label:
        print(f"Category: {label}")
    print(f"{'─' * 60}")

    # 1. Classification
    c = classify(row)
    print(f"\n[CLASSIFY] found={c.found} | {c.classpath or 'NO MATCH'}")

    # 2. Retrieval
    start = time.time()
    source = retrieve(mpn, mfr, desc)
    elapsed = time.time() - start

    if source:
        trace = source.get("trace", {})
        print(f"\n[RETRIEVE] {elapsed:.2f}s")
        print(f"  Cache status:    {trace.get('cache_status', '?')}")
        print(f"  Curated hit:     {trace.get('curated_hit', False)}")
        print(f"  Search attempted:{trace.get('search_attempted', False)}")
        print(f"  Search success:  {trace.get('search_success', False)}")
        print(f"  Network offline: {trace.get('network_offline', False)}")
        print(f"  Candidates:      {trace.get('candidate_count', 0)}")

        for i, cand in enumerate(trace.get("candidates", [])):
            status_icon = "✓" if cand.get("accepted") else "✗"
            print(f"\n  Candidate {i+1} [{status_icon}]:")
            print(f"    URL:            {cand.get('url', '?')[:80]}")
            print(f"    Domain:         {cand.get('domain', '?')}")
            print(f"    Identity Score: {cand.get('identity_score', 0):.3f}")
            print(f"    Identity Status:{cand.get('identity_status', '?')}")
            if cand.get("identity_signals"):
                signals = cand["identity_signals"]
                print(f"    Signals:        MPN={signals.get('mpn_score',0):.2f} ({signals.get('mpn_location','?')}), Brand={signals.get('brand_score',0):.2f}, Desc={signals.get('desc_score',0):.3f}")
            print(f"    Authority Tier: {cand.get('authority_tier', '?')}")
            if cand.get("reject_reason"):
                print(f"    Reject Reason:  {cand['reject_reason']}")

        print(f"\n  RESULT: [{source['identity_status']}] score={source['identity_score']:.3f} tier={source['authority_tier']}")
        print(f"  URL: {source['source_url'][:80]}")
    else:
        print(f"\n[RETRIEVE] {elapsed:.2f}s -> NO_SOURCE")
        stats = get_retrieval_stats()
        print(f"  Network offline: {stats['network_offline']}")
        print(f"  Consecutive fails: {stats['consecutive_fails']}/{stats['circuit_breaker_threshold']}")

    # 3. Enrichment
    enriched = enrich(row)
    print(f"\n[ENRICH] source_status={enriched.source_status} | mfr_url={'Yes' if enriched.mfr_url else 'No'} | ref_urls={len(enriched.ref_urls)}")

    exportable = [a for a in enriched.attributes if a.is_exportable and a.value is not None]
    blank = [a for a in enriched.attributes if not a.is_exportable or a.value is None]

    print(f"\n  Exportable attributes ({len(exportable)}):")
    for a in exportable:
        print(f"    [{a.status:20s}] {a.label}: {a.value} {a.uom or ''} (method={a.extraction_method})")

    print(f"\n  Blank/non-exportable ({len(blank)}):")
    for a in blank:
        print(f"    [{a.status:20s}] {a.label}: {a.evidence_note}")

    return {
        "mpn": mpn,
        "manufacturer": mfr,
        "classified": c.found,
        "source_status": enriched.source_status,
        "mfr_url": enriched.mfr_url,
        "exportable_attrs": len(exportable),
    }


def run_controlled_test():
    """Run 5 easy + 5 hard SKUs with full trace."""
    rows = load_and_clean(os.path.join(os.path.dirname(__file__), "..", "sample_data", "input_slice.csv"))
    rows_by_mpn = {r.mfg_part_num: r for r in rows}

    print("\n" + "=" * 60)
    print("CONTROLLED TEST — 10 SKU SAMPLE")
    print("=" * 60)

    # 5 Easy SKUs — known manufacturers with good product info
    easy_mpns = ["565374", "586875"]  # Curated cache entries
    # Add 3 more from known-good manufacturers
    for r in rows:
        if r.manufacturer_name == "Phillips Lighting" and r.mfg_part_num not in easy_mpns:
            easy_mpns.append(r.mfg_part_num)
            if len(easy_mpns) >= 5:
                break

    # 5 Hard SKUs — diverse manufacturers, ambiguous descriptions
    hard_mpns: list[str] = []
    seen_mfrs: set[str] = set()
    for r in rows:
        mfr = r.manufacturer_name or ""
        if mfr not in seen_mfrs and r.mfg_part_num not in easy_mpns:
            hard_mpns.append(r.mfg_part_num)
            seen_mfrs.add(mfr)
            if len(hard_mpns) >= 5:
                break

    results = []

    print("\n>>> EASY SKUs (expected to have strong manufacturer info)")
    for mpn in easy_mpns:
        if mpn in rows_by_mpn:
            r = trace_sku(rows_by_mpn[mpn], "EASY")
            results.append(r)

    print("\n>>> HARD SKUs (diverse/ambiguous)")
    for mpn in hard_mpns:
        if mpn in rows_by_mpn:
            r = trace_sku(rows_by_mpn[mpn], "HARD")
            results.append(r)

    # Summary table
    print("\n" + "=" * 60)
    print("CONTROLLED TEST SUMMARY")
    print("=" * 60)
    print(f"{'MPN':<20s} {'Classified':>10s} {'Source':>12s} {'URL':>5s} {'Attrs':>6s}")
    print("-" * 60)
    for r in results:
        print(f"{r['mpn']:<20s} {'Yes' if r['classified'] else 'No':>10s} {r['source_status']:>12s} {'Yes' if r['mfr_url'] else 'No':>5s} {r['exportable_attrs']:>6d}")

    verified_count = sum(1 for r in results if r["source_status"] == "VERIFIED")
    print(f"\nVerified sources: {verified_count}/{len(results)}")


def run_full_pipeline():
    """Run the full dataset pipeline."""
    from pipeline import run as pipeline_run

    print("\n" + "=" * 60)
    print("FULL PIPELINE RUN")
    print("=" * 60)

    input_path = os.path.join(os.path.dirname(__file__), "..", "sample_data", "input_slice.csv")
    output_path = os.path.join(os.path.dirname(__file__), "..", "output_demo.csv")

    metrics = pipeline_run(input_path, output_path)
    return metrics


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="SKU Pipeline Audit & Test Runner")
    parser.add_argument("--test-only", action="store_true", help="Run controlled 10-SKU test only")
    parser.add_argument("--full", action="store_true", help="Run full dataset only")
    parser.add_argument("--cache-audit", action="store_true", help="Run cache audit only")
    args = parser.parse_args()

    if args.cache_audit:
        audit_cache()
    elif args.test_only:
        audit_cache()
        run_controlled_test()
    elif args.full:
        run_full_pipeline()
    else:
        # Run everything
        audit_cache()
        run_controlled_test()
        print("\n\n" + "=" * 60)
        print("Proceeding to full pipeline run...")
        print("=" * 60)
        run_full_pipeline()

