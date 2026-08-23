"""
Enterprise SKU Enrichment Pipeline Orchestrator.

Executes the complete catalog intelligence pipeline:
  1. Ingestion & Cleansing (ingest.py)
  2. Multi-Category Taxonomy Classification (classify.py)
  3. Hybrid Attribute Extraction & Source Validation (enrich.py)
  4. Multi-Channel Description Building (describe.py)
  5. Official 252-Column Unilog Schema CSV Assembly & Export

Includes:
  - Per-SKU structured trace logging (debug/pipeline_trace.jsonl)
  - Pre-export validation checks
  - Dynamic execution metrics
  - Taxonomy failure reporting
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import logging
import os
import sys
import time
from typing import Optional

from models import CleanRow, Classification, Attribute, EnrichedRow, ATTRIBUTE_LABELS
from ingest import load_and_clean as load_clean_rows
from classify import classify
from enrich import enrich
from describe import build_all
from brands import resolve_brand

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Headers and Column Schema
# ---------------------------------------------------------------------------
HEADERS_PATH = os.path.join(os.path.dirname(__file__), "..", "sample_data", "real_output_headers.json")
MAX_REF_URLS = 5


def load_real_headers() -> list:
    """Load the authoritative 252-column header list, in exact order."""
    path = HEADERS_PATH
    if not os.path.exists(path):
        path = os.path.join("sample_data", "real_output_headers.json")
    with open(path, encoding="utf-8") as f:
        headers = json.load(f)
    if not isinstance(headers, list):
        raise ValueError(f"{HEADERS_PATH} must contain a JSON array of column names")
    return headers


def _resolve_part_manuf(row: "CleanRow") -> str:
    """TODO: CONFIRM WITH TEAM — reconstruct the combined Part_Manuf display string."""
    if row.manufacturer_name and row.manufacturer_code:
        return f"{row.manufacturer_name} ({row.manufacturer_code})"
    return row.manufacturer_name or row.manufacturer_code or ""


def _resolve_brand_name(row: "CleanRow") -> str:
    """Resolve brand name using shared brand resolution logic in brands.py."""
    return resolve_brand(
        row.e1_brand, row.unilog_brand, row.dib_brand,
        row.manufacturer_name, row.part_desc,
    )


def _resolve_trade_name(row: "CleanRow") -> str:
    """Resolve trade name — same logic as brand name, same source of truth."""
    return resolve_brand(
        row.e1_brand, row.unilog_brand, row.dib_brand,
        row.manufacturer_name, row.part_desc,
    )


def _classification_found(classification) -> bool:
    """
    Adapter for the two Classification shapes floating around the team:
      - models.py contract: has a `found: bool` field
      - actual classify.py:  has a `state: "FOUND" | "UNKNOWN"` field instead
    Works with either without needing classify.py to change.
    """
    if hasattr(classification, "found"):
        return bool(classification.found)
    if hasattr(classification, "state"):
        return classification.state == "FOUND"
    return False


def _resolve_mfr_url(enriched) -> Optional[str]:
    """
    Adapter for the two EnrichedRow shapes floating around the team:
      - models.py contract: field is `mfr_url`
      - actual enrich.py:    field is `source_url` instead
    """
    if hasattr(enriched, "mfr_url"):
        return enriched.mfr_url
    return getattr(enriched, "source_url", None)


def _resolve_ref_urls(enriched) -> list:
    """
    Resolves reference URLs. If MFR URL exists and ref_urls is empty,
    populates Ref URL 1 with MFR URL to preserve supporting evidence.
    """
    ref_urls = list(getattr(enriched, "ref_urls", []))
    mfr_url = _resolve_mfr_url(enriched)
    if mfr_url:
        if not ref_urls:
            ref_urls = [mfr_url]
        elif mfr_url not in ref_urls:
            ref_urls.insert(0, mfr_url)
    return ref_urls


# ---------------------------------------------------------------------------
# Pre-export validation
# ---------------------------------------------------------------------------

def _validate_output_row(row: CleanRow, enriched: EnrichedRow, classification: Classification, out: dict) -> list[str]:
    """
    Runs pre-export validation checks on a single output row.
    Returns a list of warning strings (empty = valid).
    """
    warnings: list[str] = []

    # 1. Source consistency: VERIFIED attrs should have source_url
    for attr in enriched.attributes:
        if attr.status == "VERIFIED" and attr.extraction_method != "deterministic_part_desc":
            if not attr.source_url:
                warnings.append(f"VERIFIED attr '{attr.label}' has no source_url")

    # 2. URL mapping: if enriched has sources but output has no URLs
    mfr_url = _resolve_mfr_url(enriched)
    has_source_internally = mfr_url is not None
    has_url_in_output = bool(out.get("MFR URL")) or any(out.get(f"Ref URL {i}") for i in range(1, 6))
    if has_source_internally and not has_url_in_output:
        warnings.append(f"SOURCE_URL_MAPPING_FAILURE: enriched has mfr_url={mfr_url} but all output URL fields are empty")

    # 3. Taxonomy consistency
    has_dept = bool(out.get("Dept"))
    has_class = bool(out.get("Class"))
    has_fine = bool(out.get("Fine"))
    has_classpath = bool(out.get("Classpath"))
    if has_dept and not has_class:
        warnings.append("TAXONOMY_INCOMPLETE: Dept present but Class missing")
    if has_class and not has_fine:
        warnings.append("TAXONOMY_INCOMPLETE: Class present but Fine missing")
    if has_fine and not has_classpath:
        warnings.append("TAXONOMY_INCOMPLETE: Fine present but Classpath missing")

    # 4. Attribute consistency
    seen_labels: set[str] = set()
    for attr in enriched.attributes:
        if attr.is_exportable and attr.value is not None:
            if attr.label in seen_labels:
                warnings.append(f"DUPLICATE_ATTR: '{attr.label}' appears multiple times")
            seen_labels.add(attr.label)

    return warnings


# ---------------------------------------------------------------------------
# Taxonomy failure categorization
# ---------------------------------------------------------------------------

def _categorize_taxonomy_failure(row: CleanRow) -> str:
    """Categorize why a row failed taxonomy classification."""
    desc = row.part_desc or ""
    if len(desc.strip()) < 10:
        return "LOW_INFORMATION"
    if not row.manufacturer_name:
        return "NO_MANUFACTURER"
    # If it has a reasonable description but no match, it's probably an unsupported category
    return "NO_TAXONOMY_MATCH"


# ---------------------------------------------------------------------------
# Output row builder
# ---------------------------------------------------------------------------

def build_output_row(row: "CleanRow", headers: list, allow_live_search: bool = False) -> dict:
    out = {h: "" for h in headers}

    classification = classify(row)
    enriched = enrich(row, allow_live_search=allow_live_search)
    resolved_brand = _resolve_brand_name(row)
    descs = build_all(enriched, resolved_brand)

    # --- Always-populated identity/description columns ---
    always = {
        "Mfg_Part_Num": row.mfg_part_num,
        "Part_Desc": row.part_desc,
        "E1_Brand": row.e1_brand or "",
        "Unilog_Brand": row.unilog_brand or "",
        "DIB_Brand": row.dib_brand or "",
        "Part_Manuf": _resolve_part_manuf(row),
        "MANUFACTURER_NAME": row.manufacturer_name or "",
        "MANUFACTURER_PART_NUMBER": row.mfg_part_num,
        "BRAND_NAME": _resolve_brand_name(row),
        "TRADE_NAME": _resolve_trade_name(row),
        "INVOICE_DESC": descs.get("INVOICE_DESC") or descs.get("invoice_desc", ""),
        "MOBILE_DESC": descs.get("MOBILE_DESC") or descs.get("mobile_desc", ""),
        "SHORT_DESC": descs.get("SHORT_DESC") or descs.get("short_desc", ""),
        "LONG_DESC1": descs.get("LONG_DESC1") or descs.get("long_desc1", ""),
        "RETAIL_DESC": descs.get("RETAIL_DESC") or descs.get("retail_desc", ""),
    }
    for col, val in always.items():
        if col in out:
            out[col] = val if val is not None else ""

    # --- Marketing Description & Features ---
    if getattr(enriched, "marketing_description", None):
        if "MARKETING_DESCRIPTION" in out:
            out["MARKETING_DESCRIPTION"] = enriched.marketing_description

    for i, feat in enumerate(getattr(enriched, "item_features", [])[:20], start=1):
        col = f"ITEM_FEATURES_{i}"
        if col in out:
            out[col] = feat

    # --- Classification columns, only if found ---
    if _classification_found(classification):
        for col, val in {
            "Dept": classification.dept,
            "Class": classification.cls,
            "Fine": classification.fine,
            "Classpath": classification.classpath,
        }.items():
            if col in out:
                out[col] = val or ""

    # --- Product Codes (UPC / EAN / GTIN) ---
    if getattr(enriched, "upc", None) and "UPC" in out:
        out["UPC"] = enriched.upc
    if getattr(enriched, "gtin", None) and "GTIN" in out:
        out["GTIN"] = enriched.gtin
    if getattr(enriched, "ean", None) and "EAN" in out:
        out["EAN"] = enriched.ean

    # --- MFR URL ---
    mfr_url = _resolve_mfr_url(enriched)
    if mfr_url is not None and "MFR URL" in out:
        out["MFR URL"] = mfr_url

    # --- Ref URLs (up to 5) ---
    for i, url in enumerate(_resolve_ref_urls(enriched)[:MAX_REF_URLS], start=1):
        col = f"Ref URL {i}"
        if col in out:
            out[col] = url

    # --- Attributes: sequential slots, no gaps, export ONLY if is_exportable is True ---
    slot = 1
    for attr in enriched.attributes:
        if not getattr(attr, "is_exportable", False) or attr.value is None:
            continue
        label_col = f"ATTRIBUTE_LABEL {slot}"
        value_col = f"ATTRIBUTE_VALUE {slot}"
        uom_col = f"ATTRIBUTE_UOM {slot}"
        if label_col in out:
            out[label_col] = attr.label
        if value_col in out:
            out[value_col] = attr.value
        if uom_col in out:
            out[uom_col] = attr.uom if attr.uom is not None else ""
        slot += 1

    assert all(isinstance(v, str) for v in out.values()), "All output values must be strings"
    return out


# ---------------------------------------------------------------------------
# Pipeline runner with full traceability
# ---------------------------------------------------------------------------

def run(input_path: str, output_path: str, limit: Optional[int] = None) -> dict:
    headers = load_real_headers()
    rows = load_clean_rows(input_path)

    if limit is not None:
        rows = rows[:limit]

    # Ensure debug directory exists
    debug_dir = os.path.join(os.path.dirname(output_path) or ".", "debug")
    os.makedirs(debug_dir, exist_ok=True)
    trace_path = os.path.join(debug_dir, "pipeline_trace.jsonl")
    taxonomy_failure_path = os.path.join(debug_dir, "taxonomy_failure_report.csv")

    # Dynamic execution metrics tracking — calculated from actual run only
    metrics = {
        "total_processed": 0,
        "taxonomy_classified": 0,
        "taxonomy_unclassified": 0,
        "retrieval_attempted": 0,
        "cache_hits": 0,
        "cache_misses": 0,
        "live_search_attempted": 0,
        "live_search_success": 0,
        "live_search_failed": 0,
        "candidates_found": 0,
        "source_verified": 0,
        "source_possible_review": 0,
        "source_rejected": 0,
        "no_source": 0,
        "skus_with_verified_source": 0,
        "mfr_urls_populated": 0,
        "ref_urls_populated": 0,
        "attributes_exported_total": 0,
        "attributes_from_input": 0,
        "attributes_from_verified_source": 0,
        "attributes_review_required": 0,
        "validation_warnings": 0,
    }

    taxonomy_failures: list[dict] = []
    start_time = time.time()

    # --- Phase 1 (sequential): taxonomy classification — pure CPU, no I/O ---
    classifications = [classify(r) for r in rows]
    for c in classifications:
        if _classification_found(c):
            metrics["taxonomy_classified"] += 1
        else:
            metrics["taxonomy_unclassified"] += 1

    # --- Phase 2 (parallel): enrichment — network-bound, thread pool ---
    # Workers bounded by PIPELINE_WORKERS to stay under free-tier API rate limits.
    def _timed_enrich(r: "CleanRow") -> tuple["EnrichedRow", float]:
        t0 = time.time()
        e = enrich(r)
        return e, round((time.time() - t0) * 1000, 1)

    workers = max(1, int(os.environ.get("PIPELINE_WORKERS", "4")))
    if workers > 1 and len(rows) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(rows))) as pool:
            enriched_results = list(pool.map(_timed_enrich, rows))
    else:
        enriched_results = [_timed_enrich(r) for r in rows]
    enriched_rows = [e for e, _ms in enriched_results]
    enrich_ms = {id(e): ms for e, ms in enriched_results}

    try:
        with open(output_path, "w", newline="", encoding="utf-8") as f, \
             open(trace_path, "w", encoding="utf-8") as trace_file:

            writer = csv.DictWriter(f, fieldnames=headers, extrasaction="raise")
            writer.writeheader()

            for row_idx, row in enumerate(rows):
                metrics["total_processed"] += 1
                sku_start = time.time()
                c = classifications[row_idx]
                enriched = enriched_rows[row_idx]
                classified = _classification_found(c)
                if not classified:
                    reason = _categorize_taxonomy_failure(row)
                    taxonomy_failures.append({
                        "MPN": row.mfg_part_num,
                        "Manufacturer": row.manufacturer_name or "",
                        "Part_Desc": row.part_desc,
                        "failure_reason": reason,
                    })

                metrics["retrieval_attempted"] += 1
                if enriched.source_status == "VERIFIED":
                    metrics["source_verified"] += 1
                    metrics["skus_with_verified_source"] += 1
                elif enriched.source_status == "POSSIBLE":
                    metrics["source_possible_review"] += 1
                else:
                    metrics["no_source"] += 1

                # Track attribute metrics
                verified_attrs = 0
                input_attrs = 0
                review_attrs = 0
                for a in enriched.attributes:
                    if a.is_exportable and a.value is not None:
                        metrics["attributes_exported_total"] += 1
                        if a.status == "EXTRACTED_FROM_INPUT":
                            metrics["attributes_from_input"] += 1
                            input_attrs += 1
                        elif a.status == "VERIFIED":
                            metrics["attributes_from_verified_source"] += 1
                            verified_attrs += 1
                    if a.status == "REVIEW_REQUIRED":
                        metrics["attributes_review_required"] += 1
                        review_attrs += 1

                # --- Build output row ---
                out_row = build_output_row(row, headers)

                # Track URL population
                if out_row.get("MFR URL"):
                    metrics["mfr_urls_populated"] += 1
                for i in range(1, 6):
                    if out_row.get(f"Ref URL {i}"):
                        metrics["ref_urls_populated"] += 1

                # --- Validate ---
                warnings = _validate_output_row(row, enriched, c, out_row)
                metrics["validation_warnings"] += len(warnings)

                # --- Write trace record ---
                trace_record = {
                    "row_index": row_idx,
                    "sku_id": row.mfg_part_num,
                    "manufacturer": row.manufacturer_name,
                    "mpn": row.mfg_part_num,
                    "part_desc": row.part_desc[:100],
                    "classified": classified,
                    "classification": c.classpath if classified else "",
                    "taxonomy_failure_reason": _categorize_taxonomy_failure(row) if not classified else None,
                    "source_status": enriched.source_status,
                    "source_identity_score": enriched.source_identity_score,
                    "mfr_url": _resolve_mfr_url(enriched),   # use adapter — enrich.py may set source_url instead of mfr_url
                    "ref_url_count": len(enriched.ref_urls),
                    "attributes_extracted": input_attrs + verified_attrs,
                    "attributes_from_input": input_attrs,
                    "attributes_verified": verified_attrs,
                    "attributes_review_required": review_attrs,
                    "validation_warnings": warnings,
                    "elapsed_ms": enrich_ms.get(id(enriched), round((time.time() - sku_start) * 1000, 1)),
                }
                trace_file.write(json.dumps(trace_record) + "\n")

                writer.writerow(out_row)

        # --- Write taxonomy failure report ---
        if taxonomy_failures:
            with open(taxonomy_failure_path, "w", newline="", encoding="utf-8") as tf:
                tw = csv.DictWriter(tf, fieldnames=["MPN", "Manufacturer", "Part_Desc", "failure_reason"])
                tw.writeheader()
                tw.writerows(taxonomy_failures)

        elapsed = time.time() - start_time
        total = metrics["total_processed"]

        # Import retrieval stats if available
        try:
            from retrieve import get_retrieval_stats
            ret_stats = get_retrieval_stats()
        except ImportError:
            ret_stats = {}

        print("\n" + "=" * 72)
        print("⚡ SKU ENRICHMENT PIPELINE — EXECUTION REPORT")
        print("=" * 72)
        print(f"Total Rows Processed:           {total}")
        print(f"Elapsed Time:                   {elapsed:.1f}s ({elapsed/total*1000:.1f}ms/SKU)" if total else "")
        print()
        print("── TAXONOMY ──")
        print(f"  Fully Taxonomized:            {metrics['taxonomy_classified']}/{total} ({100*metrics['taxonomy_classified']/total:.1f}%)" if total else "")
        print(f"  Not Taxonomized:              {metrics['taxonomy_unclassified']}/{total}")
        print()
        print("── SOURCE RETRIEVAL ──")
        print(f"  Retrieval Attempted:          {metrics['retrieval_attempted']}")
        if ret_stats:
            cov = ret_stats.get("coverage_metrics", {})
            print(f"  Cache Attempts / Success:     {cov.get('cache_attempts', 0)} / {cov.get('cache_successes', 0)}")
            print(f"  MFR Domain Attempts / Success:{cov.get('mfr_domain_attempts', 0)} / {cov.get('mfr_domain_successes', 0)}")
            print(f"  Search Attempts / Success:    {cov.get('search_provider_attempts', 0)} / {cov.get('search_provider_successes', 0)}")
            print(f"  Network Offline (final):      {ret_stats.get('network_offline', '?')}")
            print(f"  Circuit Breaker Fails:        {ret_stats.get('consecutive_fails', '?')}/{ret_stats.get('circuit_breaker_threshold', '?')}")
            print(f"  Total Search API Calls:       {ret_stats.get('total_search_attempts', '?')}")
            print(f"  Curated Cache Entries:        {ret_stats.get('curated_entries', '?')}")
        print(f"  Verified Sources:             {metrics['source_verified']}/{total}")
        print(f"  Possible (Review Queue):      {metrics['source_possible_review']}/{total}")
        print(f"  No Source:                    {metrics['no_source']}/{total}")
        print(f"  MFR URLs Populated:           {metrics['mfr_urls_populated']}")
        print(f"  Reference URLs Populated:     {metrics['ref_urls_populated']}")
        print()
        print("── ATTRIBUTES ──")
        print(f"  Total Exported:               {metrics['attributes_exported_total']}")
        print(f"  From Input (Deterministic):   {metrics['attributes_from_input']}")
        print(f"  From Verified Sources:        {metrics['attributes_from_verified_source']}")
        print(f"  Review Required (NOT exported):{metrics['attributes_review_required']}")
        print(f"  Avg Exported/SKU:             {metrics['attributes_exported_total']/total:.2f}" if total else "")
        print()
        print("── VALIDATION ──")
        print(f"  Validation Warnings:          {metrics['validation_warnings']}")
        print()
        print("── OUTPUT ──")
        print(f"  CSV:                          {output_path}")
        print(f"  Trace Log:                    {trace_path}")
        if taxonomy_failures:
            print(f"  Taxonomy Failures:            {taxonomy_failure_path} ({len(taxonomy_failures)} rows)")
        print("=" * 72 + "\n")

        return metrics

    except Exception as e:
        print(f"Failed to write output CSV: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--input", default="sample_data/input_slice.csv")
    parser.add_argument("--output", default="output_demo.csv")
    args = parser.parse_args()
    run(args.input, args.output, args.limit)

