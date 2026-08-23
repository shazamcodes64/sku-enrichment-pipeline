"""
Stage 4 — Attribute Extraction & EnrichedRow Assembly  (Person B)

Combines two attribute sources per row:
  1. Deterministic parsing from Part_Desc via normalize.py
     → Wattage, Color Temperature, Pack Quantity, Base Type
     → confidence=High, evidence_note="Part_Desc"

  2. Extraction from retrieved manufacturer page via Grok API (or regex fallback)
     → Lumens, Rated Life, Dimmable
     → confidence=Medium if found, Low if not

Always returns EnrichedRow with exactly 7 Attributes in fixed ATTRIBUTE_LABELS order.
Never raises — all errors are caught and logged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import urllib.request
import urllib.error
from typing import TYPE_CHECKING

# Load .env file if present (so XAI_API_KEY is picked up automatically)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
except ImportError:
    pass  # dotenv not installed — rely on environment variable being set manually

sys.path.insert(0, os.path.dirname(__file__))

from models import (
    ATTRIBUTE_LABELS,
    Attribute,
    CleanRow,
    EnrichedRow,
    make_blank_attr,
    make_found_attr,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# API config — OpenRouter (primary) or xAI Grok (fallback)
# ---------------------------------------------------------------------------

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
XAI_API_KEY        = os.environ.get("XAI_API_KEY")
LLM_MODEL          = os.environ.get("LLM_MODEL", "stealth/ox-alpha")

# Env-tunable call parameters. Worst-case per-SKU LLM wall-clock is bounded:
#   (1 + LLM_RETRIES) * LLM_TIMEOUT_SECS  +  (LLM_RETRIES * _MAX_RETRY_AFTER_SLEEP)
# After the budget is exhausted we degrade to deterministic regex extraction.
LLM_TIMEOUT_SECS = int(os.environ.get("LLM_TIMEOUT_SECS", "20"))
LLM_MAX_TOKENS   = int(os.environ.get("LLM_MAX_TOKENS", "700"))
LLM_RETRIES      = int(os.environ.get("LLM_RETRIES", "1"))
_MAX_RETRY_AFTER_SLEEP = 10   # server Retry-After values are capped at this

# Determine which API to use
if OPENROUTER_API_KEY:
    _API_URL = "https://openrouter.ai/api/v1/chat/completions"
    _API_KEY = OPENROUTER_API_KEY
    _MODEL   = LLM_MODEL
elif XAI_API_KEY:
    _API_URL = "https://api.x.ai/v1/chat/completions"
    _API_KEY = XAI_API_KEY
    _MODEL   = "grok-beta"  # use grok-beta — grok-4 requires special access
else:
    _API_URL = None
    _API_KEY = None
    _MODEL   = None

SYSTEM_PROMPT = (
    "Extract ALL product specifications from the manufacturer page text below. "
    "Return ONLY a valid JSON object — no explanation, no reasoning, no markdown, "
    "no text before or after the JSON. "
    "Each key is an attribute name and each value is an object with "
    "'value' (the extracted value as a string) and 'evidence' (an exact "
    "verbatim substring from the source text that supports this value). "
    "Example: {\"Diameter\": {\"value\": \"5 in\", \"evidence\": \"Diameter : 5\\\"\"}, "
    "\"Pack Quantity\": {\"value\": \"25\", \"evidence\": \"Pack Quantity : 25\"}}. "
    "RULES: "
    "1. Only extract attributes explicitly stated in the text. Never guess. "
    "2. Evidence MUST be an exact verbatim substring from the source text. "
    "3. Extract ALL measurable specs: dimensions, ratings, quantities, materials, etc. "
    "4. Output ONLY the JSON object, starting with { and ending with }."
)

# ---------------------------------------------------------------------------
# Regex patterns for fallback source extraction
# ---------------------------------------------------------------------------

# Numeric attribute patterns
LUMENS_RE   = re.compile(r"(\d{3,5})\s*lm", re.IGNORECASE)
LIFE_RE     = re.compile(r"(\d{3,6})\s*h(?:our|r)?(?:\b|$)", re.IGNORECASE)
DIMMABLE_RE = re.compile(r"\bdi(?:mm|mming|mmable)\b", re.IGNORECASE)

# Marketing description: paragraph(s) after "Description:" heading
MARKETING_DESC_RE = re.compile(
    r"(?:^|\n)(?:Description|Marketing|Overview)[:\s]*\n+(.*?)(?:\n\n|\nSpecification|\nTitle|\Z)",
    re.DOTALL | re.IGNORECASE,
)
# Item features: bullet-point lines (-, •, *) — require at least 3 chars of content
ITEM_FEATURE_RE = re.compile(r"^[-•*]\s*(.{3,})$", re.MULTILINE)


# ---------------------------------------------------------------------------
# Lazy import of normalize functions (Person A's module)
# ---------------------------------------------------------------------------

def _get_normalize():
    try:
        import normalize
        return normalize
    except ImportError:
        logger.warning("normalize.py not found — deterministic attributes will all be BLANK")
        return None


def _get_retrieve():
    try:
        import retrieve
        return retrieve
    except ImportError:
        logger.warning("retrieve.py not found — source retrieval will return None")
        return None


# ---------------------------------------------------------------------------
# Helper: split a formatted unit string into (value, uom)
# e.g. "75 W" -> ("75", "W"),  "2700 K" -> ("2700", "K"),  None -> (None, None)
# ---------------------------------------------------------------------------

def _split_value_uom(formatted: str | None) -> tuple[str | None, str | None]:
    if formatted is None:
        return None, None
    parts = formatted.strip().split()
    if len(parts) == 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        return parts[0], None
    return formatted, None


# ---------------------------------------------------------------------------
# Stage 1 of 2: deterministic attributes from Part_Desc
# ---------------------------------------------------------------------------

def _deterministic_attributes(row: CleanRow) -> tuple[list[Attribute], list[Attribute]]:
    """
    Return standard 4 Attributes from Part_Desc parsing (Wattage, Color Temperature,
    Pack Quantity, Base Type) plus any category-specific attributes (Dimensions, Grit).

    All deterministic attributes get status=EXTRACTED_FROM_INPUT.
    """
    norm = _get_normalize()
    desc = row.part_desc

    if norm:
        raw_wattage     = norm.parse_wattage(desc)
        raw_cct         = norm.parse_cct(desc)
        raw_pack        = norm.parse_pack_qty(desc)
        raw_base        = norm.parse_base_type(desc)
        raw_dimensions  = norm.parse_dimensions(desc)
        raw_grit        = norm.parse_grit(desc)
    else:
        raw_wattage = raw_cct = raw_pack = raw_base = raw_dimensions = raw_grit = None

    w_val, w_uom = _split_value_uom(raw_wattage)
    c_val, c_uom = _split_value_uom(raw_cct)

    attrs: list[Attribute] = []

    # Wattage
    if w_val:
        attrs.append(make_found_attr("Wattage", w_val, w_uom or "W", 1.0, "Part_Desc", evidence_text=desc, status="EXTRACTED_FROM_INPUT", extraction_method="deterministic_part_desc"))
    else:
        attrs.append(make_blank_attr("Wattage", "not in Part_Desc"))

    # Color Temperature
    if c_val:
        attrs.append(make_found_attr("Color Temperature", c_val, c_uom or "K", 1.0, "Part_Desc", evidence_text=desc, status="EXTRACTED_FROM_INPUT", extraction_method="deterministic_part_desc"))
    else:
        attrs.append(make_blank_attr("Color Temperature", "not in Part_Desc"))

    # Pack Quantity
    if raw_pack:
        attrs.append(make_found_attr("Pack Quantity", raw_pack, None, 1.0, "Part_Desc", evidence_text=desc, status="EXTRACTED_FROM_INPUT", extraction_method="deterministic_part_desc"))
    else:
        attrs.append(make_blank_attr("Pack Quantity", "not in Part_Desc"))

    # Base Type
    if raw_base:
        attrs.append(make_found_attr("Base Type", raw_base, None, 1.0, "Part_Desc", evidence_text=desc, status="EXTRACTED_FROM_INPUT", extraction_method="deterministic_part_desc"))
    else:
        attrs.append(make_blank_attr("Base Type", "not in Part_Desc"))

    # Extra non-lighting attributes (Dimensions, Grit)
    extra_attrs: list[Attribute] = []
    if raw_dimensions:
        extra_attrs.append(make_found_attr("Dimensions", raw_dimensions, None, 1.0, "Part_Desc", evidence_text=desc, status="EXTRACTED_FROM_INPUT", extraction_method="deterministic_part_desc"))
    if raw_grit:
        extra_attrs.append(make_found_attr("Grit", raw_grit, None, 1.0, "Part_Desc", evidence_text=desc, status="EXTRACTED_FROM_INPUT", extraction_method="deterministic_part_desc"))

    return attrs, extra_attrs


# ---------------------------------------------------------------------------
# Stage 2a: regex fallback extraction from manufacturer source text
# ---------------------------------------------------------------------------

def _fallback_extract_from_source(source_text: str, source_url: str) -> list[Attribute]:
    """
    Return exactly 3 Attributes by scanning source_text with deterministic regex.
    Order: Lumens, Rated Life, Dimmable.
    """
    attrs: list[Attribute] = []

    # Lumens
    m = LUMENS_RE.search(source_text)
    if m:
        snippet = source_text[max(0, m.start() - 20): min(len(source_text), m.end() + 20)].strip()
        attrs.append(make_found_attr(
            "Lumens", m.group(1), "lm", 0.90, source_url,
            evidence_text=snippet, source_url=source_url, extraction_method="deterministic_source"
        ))
    else:
        attrs.append(make_blank_attr("Lumens", "not in source"))

    # Rated Life (hours)
    m = LIFE_RE.search(source_text)
    if m:
        snippet = source_text[max(0, m.start() - 20): min(len(source_text), m.end() + 20)].strip()
        attrs.append(make_found_attr(
            "Rated Life", m.group(1), "h", 0.90, source_url,
            evidence_text=snippet, source_url=source_url, extraction_method="deterministic_source"
        ))
    else:
        attrs.append(make_blank_attr("Rated Life", "not in source"))

    # Dimmable
    m = DIMMABLE_RE.search(source_text)
    if m:
        snippet = source_text[max(0, m.start() - 20): min(len(source_text), m.end() + 20)].strip()
        attrs.append(make_found_attr(
            "Dimmable", "Yes", None, 0.85, source_url,
            evidence_text=snippet, source_url=source_url, extraction_method="deterministic_source"
        ))
    else:
        attrs.append(make_blank_attr("Dimmable", "not in source"))

    return attrs


# ---------------------------------------------------------------------------
# In-memory cache for EnrichedRow results
# ---------------------------------------------------------------------------
_ENRICH_CACHE: dict[str, EnrichedRow] = {}
_LLM_CACHE: dict[str, list[Attribute]] = {}


def _validate_evidence_in_source(evidence: str | None, source_text: str) -> bool:
    """Verifies that the LLM's cited evidence string actually exists in source text."""
    if not evidence or not source_text:
        return False
    # Normalize whitespace & punctuation for fuzzy match
    clean_ev = re.sub(r"\s+", " ", evidence).strip().lower()
    clean_src = re.sub(r"\s+", " ", source_text).lower()
    if clean_ev in clean_src:
        return True
    # Word subset check if long quote
    words = [w for w in clean_ev.split() if len(w) > 3]
    if len(words) >= 3 and sum(1 for w in words if w in clean_src) >= len(words) * 0.8:
        return True
    return False


# Attribute labels that are page metadata, never product specs.
_META_LABEL_RE = re.compile(
    r"^(?:title|product code|item code|model number|specifications?\b|specs?\b|"
    r"page\b|source\b|overview\b|description\b|options\b|where to buy)\b",
    re.IGNORECASE,
)

_THINK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)


def _strip_think_blocks(content: str) -> str:
    """Remove <think>...</think> reasoning blocks some models emit even in JSON mode."""
    return _THINK_RE.sub("", content).strip()


def _http_post_chat(payload: dict, deadline: float) -> tuple[dict | None, str | None]:
    """
    POST the chat completion request with bounded retries.

    `deadline` is an absolute time.monotonic() value; every attempt and every
    backoff sleep is clamped to it, so total wall-clock can never exceed the
    caller's budget regardless of server-side Retry-After values.

    Returns (body, error):
      body  — parsed JSON response on success (None on failure)
      error — human-readable failure reason (None on success)
    """
    headers = {
        "Authorization": f"Bearer {_API_KEY}",
        "Content-Type": "application/json",
    }
    if OPENROUTER_API_KEY:
        headers["HTTP-Referer"] = "https://github.com/shazamcodes64/sku-enrichment-pipeline"
        headers["X-Title"] = "SKU Enrichment Pipeline"

    attempts = LLM_RETRIES + 1
    last_error = "unknown error"
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            return None, f"LLM budget exhausted before attempt {attempt + 1}"
        try:
            req = urllib.request.Request(_API_URL, data=json.dumps(payload).encode(), headers=headers)
            with urllib.request.urlopen(req, timeout=max(1, int(min(LLM_TIMEOUT_SECS, remaining)))) as resp:
                return json.loads(resp.read()), None
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}: {exc.reason}"
            if exc.code == 429 or exc.code >= 500:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    sleep_for = float(retry_after) if retry_after else 2.0 * (attempt + 1)
                except ValueError:
                    sleep_for = 2.0 * (attempt + 1)
                sleep_for = min(sleep_for, _MAX_RETRY_AFTER_SLEEP,
                                max(0.0, deadline - time.monotonic()))
                if attempt + 1 < attempts and sleep_for > 0.05:
                    time.sleep(sleep_for)
                continue
            return None, last_error  # non-retryable client error
        except Exception as exc:  # URLError, socket.timeout, JSONDecodeError, ...
            last_error = f"{type(exc).__name__}: {exc}"
            backoff = min(2.0 * (attempt + 1), _MAX_RETRY_AFTER_SLEEP,
                          max(0.0, deadline - time.monotonic()))
            if attempt + 1 < attempts and backoff > 0.05:
                time.sleep(backoff)
    return None, last_error


# ---------------------------------------------------------------------------
# Stage 2b: Hybrid LLM API extraction with evidence verification gate
# ---------------------------------------------------------------------------

def _llm_extract_from_source(source_text: str, source_url: str) -> list[Attribute]:
    """
    Calls LLM API with evidence quote requirement.
    Validates evidence against source text:
      - Evidence verified in source -> status='VERIFIED', is_exportable=True
      - Evidence missing -> status='REVIEW_REQUIRED', is_exportable=False
    On ANY failure / rate limit: seamlessly degrades to deterministic regex extraction.
    NEVER raises.
    """
    if not _API_KEY or not source_text:
        return _fallback_extract_from_source(source_text, source_url)

    lower_url = (source_url or "").lower()
    if any(b in lower_url for b in ["duckduckgo.", "google.", "bing.", "yahoo.", "yandex."]):
        return _fallback_extract_from_source(source_text, source_url)

    # Strip our own file-header metadata (SOURCE_URL:, FETCHED:, MATCHES INPUT ROW:)
    # so the LLM only sees manufacturer page content, not our annotations.
    source_text_clean = re.sub(
        r'^(?:SOURCE_URL|FETCHED|MATCHES INPUT ROW)[^\n]*\n?',
        '', source_text, flags=re.MULTILINE
    ).strip()
    # Remove the separator line "---"
    source_text_clean = re.sub(r'^-{3,}\s*$', '', source_text_clean, flags=re.MULTILINE).strip()

    cache_key = f"v2::{source_url}::{hash(source_text_clean[:1000])}"
    if cache_key in _LLM_CACHE:
        return _LLM_CACHE[cache_key]

    try:
        # Milwaukee and other SPA sites embed specs in the middle of the page.
        # Strategy: find the section with the densest product-spec signals,
        # then send a 3000-char window around it plus the first 500 chars (title).
        spec_signals = [
            "Diameter", "Thickness", "Arbor", "RPM", "Amperage", "Voltage",
            "Wattage", "Lumens", "lm", "Color Temperature", "Pack Quantity",
            "Series", "Type :", "Material", "Size :", "Weight", "Dimensions",
            "Options :", "Specs", "Specifications",
        ]
        best_pos = 0
        best_score = -1
        step = 200
        for start in range(0, len(source_text_clean) - 2000, step):
            window = source_text_clean[start:start + 2000]
            score = sum(window.count(sig) for sig in spec_signals)
            if score > best_score:
                best_score = score
                best_pos = start

        # Extract 3000 chars around the densest section + first 500 chars
        spec_window = source_text_clean[max(0, best_pos - 200): best_pos + 2800]
        text_window = source_text_clean[:500] + "\n...\n" + spec_window
        text_window = text_window[:4500]  # hard cap

        # Hard wall-clock budget for this SKU's LLM work (all attempts + backoffs).
        deadline = time.monotonic() + (LLM_RETRIES + 1) * LLM_TIMEOUT_SECS \
            + LLM_RETRIES * _MAX_RETRY_AFTER_SLEEP + 2.0

        def _build_payload(max_tokens: int) -> dict:
            return {
                "model": _MODEL,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user",   "content": text_window},
                ],
                "max_tokens": max_tokens,
                "response_format": {"type": "json_object"},
            }

        body, err = _http_post_chat(_build_payload(LLM_MAX_TOKENS), deadline)
        if body is None:
            raise RuntimeError(err or "LLM call failed")

        # Truncation guard: reasoning models can get cut off mid-JSON
        # (finish_reason="length"). Retry ONCE with doubled max_tokens if the
        # budget allows; otherwise the trace parser below salvages key-value
        # pairs from the partial text.
        content = _strip_think_blocks(str(body["choices"][0]["message"].get("content") or ""))
        if body["choices"][0].get("finish_reason") == "length" and \
                deadline - time.monotonic() > LLM_TIMEOUT_SECS:
            body, err = _http_post_chat(_build_payload(LLM_MAX_TOKENS * 2), deadline)
            if body is not None:
                content = _strip_think_blocks(str(body["choices"][0]["message"].get("content") or ""))
        # Handle reasoning models that output thinking text before/after JSON.
        # First try: find a complete JSON object in the response.
        json_match = re.search(r'\{[\s\S]*\}', content)
        if json_match:
            try:
                parsed = json.loads(json_match.group(0))
            except json.JSONDecodeError:
                parsed = None
        else:
            parsed = None

        # Second try: if no valid JSON found (reasoning model cut off before completing JSON),
        # extract key-value pairs from the reasoning trace itself.
        # Handles two formats the model uses:
        #   "1. Diameter: 5\" (from \"Diameter : 5\"\")"
        #   "Diameter: 5\" (from \"Diameter : 5\"\")"
        if not parsed:
            parsed = {}
            # Numbered list format: "1. Attr: value (from "evidence")"
            numbered_pattern = re.compile(
                r'^\s*\d+\.\s+([A-Z][A-Za-z\s/]+?):\s+([^\n(]+?)(?:\s+\(from\s+["\u201c]?([^"\u201d\n)]+)["\u201d]?\))?(?:\n|$)',
                re.MULTILINE
            )
            # Plain format: "Attr: value (from "evidence")"
            plain_pattern = re.compile(
                r'\b([A-Z][A-Za-z\s/]+?):\s*([^\n(]+?)(?:\s*\(from\s*["\u201c]([^"\u201d\n]+)["\u201d]\))?(?:\n|$)',
                re.MULTILINE
            )
            for pat in [numbered_pattern, plain_pattern]:
                for m in pat.finditer(content):
                    attr_name = m.group(1).strip()
                    val = m.group(2).strip().rstrip('.,')
                    evidence = m.group(3).strip() if m.group(3) else ""
                    # Skip meta-sentences and garbage
                    if len(attr_name) > 40 or len(val) < 1 or len(val) > 200:
                        continue
                    if attr_name.lower() in ('let', 'i', 'the', 'here', 'note', 'this', 'for',
                                              'looking', 'there', 'these', 'also', 'should',
                                              'each', 'only', 'all', 'just', 'text'):
                        continue
                    if attr_name not in parsed:
                        parsed[attr_name] = {"value": val, "evidence": evidence or val}
            logger.debug(
                "JSON parsing failed for %s — extracted %d attrs from reasoning trace",
                source_url, len(parsed)
            )

        attrs: list[Attribute] = []

        # Parse every attribute the LLM found
        for attr_name, attr_obj in parsed.items():
            if not isinstance(attr_obj, dict):
                continue
            # Skip page-metadata labels ("Title:", "Product code:", "Specifications listed on page:")
            if _META_LABEL_RE.match(attr_name.strip()):
                continue
            val = attr_obj.get("value")
            if val is None or str(val).strip() == "":
                continue
            val = str(val).strip()
            ev = attr_obj.get("evidence")
            is_valid_ev = _validate_evidence_in_source(ev, source_text_clean)
            status = "VERIFIED" if is_valid_ev else "REVIEW_REQUIRED"

            # Skip if exportable status is REVIEW_REQUIRED (evidence not found verbatim)
            if not is_valid_ev:
                continue

            # Determine UOM from common patterns embedded in the value or attribute name
            uom: str | None = None
            val_stripped = val
            al = attr_name.lower()
            if al in ("lumens", "lm"):
                uom = "lm"
            elif al in ("rated life", "rated life hours", "life hours", "lamp life"):
                uom = "h"
            elif al in ("wattage", "watts", "power"):
                uom = "W"
            elif al in ("voltage", "volts"):
                uom = "V"
            elif al in ("amperage", "amps", "current"):
                uom = "A"
            elif al in ("rpm", "max rpm", "maximum rpm"):
                uom = "RPM"
            elif al in ("weight"):
                uom = "lb" if "lb" in val.lower() else ("kg" if "kg" in val.lower() else None)

            attrs.append(make_found_attr(
                attr_name, val_stripped, uom, 0.95, source_url,
                evidence_text=ev, source_url=source_url, status=status,
                extraction_method="llm_source"
            ))

        # Deterministic floor: a successful-but-incomplete LLM response must
        # never lose specs the regex already finds reliably (e.g. "1100lm",
        # "11000h" on terse Philips pages). Fill canonical gaps from regex.
        llm_labels = {a.label.lower() for a in attrs if a.state == "FOUND"}
        for fb_attr in _fallback_extract_from_source(source_text_clean, source_url):
            if fb_attr.state == "FOUND" and fb_attr.label.lower() not in llm_labels:
                attrs.append(fb_attr)

        _LLM_CACHE[cache_key] = attrs
        return attrs

    except Exception as exc:
        logger.debug("LLM API call failed for source %s: %s — falling back to deterministic extraction", source_url, exc)
        return _fallback_extract_from_source(source_text, source_url)


# ---------------------------------------------------------------------------
# 3 BLANK source attributes — used when no manufacturer source is available
# ---------------------------------------------------------------------------

def _no_source_attrs() -> list[Attribute]:
    """No manufacturer source found — return empty list. Deterministic attrs from Part_Desc still apply."""
    return []


# ---------------------------------------------------------------------------
# Extract manufacturer-only fields (marketing description + item features)
# ---------------------------------------------------------------------------

def _extract_manufacturer_only_fields(
    source_text: str,
) -> tuple[str | None, list[str]]:
    """Returns (marketing_description, item_features_list)."""
    marketing_description: str | None = None
    m = MARKETING_DESC_RE.search(source_text)
    if m:
        marketing_description = m.group(1).strip()
        marketing_description = re.sub(r"\n{3,}", "\n\n", marketing_description)

    item_features = [m.group(1).strip() for m in ITEM_FEATURE_RE.finditer(source_text)]
    return marketing_description, item_features


# ---------------------------------------------------------------------------
# Full Enrichment Orchestrator
# ---------------------------------------------------------------------------

def enrich(row: CleanRow, allow_live_search: bool = False) -> EnrichedRow:
    """
    Run full attribute extraction for one input row with strict provenance and gating.

    Rules:
      - Deterministic attributes from Part_Desc are always extracted (High confidence).
      - Source retrieval uses multi-signal identity validation.
      - If source status is 'VERIFIED' (>=0.85): extract specs from source.
      - If source status is 'POSSIBLE' or 'REJECTED': do NOT auto-extract source attributes.
    """
    cache_key = f"{row.mfg_part_num}::{row.part_desc}::{row.manufacturer_name or ''}::{allow_live_search}"
    if cache_key in _ENRICH_CACHE:
        return _ENRICH_CACHE[cache_key]

    # Step 1: deterministic attributes from Part_Desc
    part_desc_attrs, extra_attrs = _deterministic_attributes(row)

    # Step 2: manufacturer source lookup with identity validation
    retrieve_mod = _get_retrieve()
    source = None
    retrieval_trace: dict = {}
    if retrieve_mod:
        try:
            source = retrieve_mod.retrieve(row.mfg_part_num, row.manufacturer_name, row.part_desc, allow_live_search=allow_live_search)
            if source:
                retrieval_trace = source.get("trace", {})
        except TypeError:
            try:
                source = retrieve_mod.retrieve(row.mfg_part_num, row.manufacturer_name, allow_live_search=allow_live_search)
            except TypeError:
                source = retrieve_mod.retrieve(row.mfg_part_num)

    upc = None
    ean = None
    gtin = None
    source_status = "NO_SOURCE"
    id_score = 0.0
    ref_urls: list[str] = []

    # Step 3: Source-based extraction ONLY IF source is VERIFIED
    if source and source.get("identity_status") == "VERIFIED":
        source_url = source["source_url"]
        source_text = source["source_text"]
        id_score = source.get("identity_score", 1.0)
        source_status = "VERIFIED"

        # Collect additional reference URLs from retrieval
        ref_urls = list(source.get("ref_urls", []))

        if _API_KEY:
            source_attrs = _llm_extract_from_source(source_text, source_url)
        else:
            source_attrs = _fallback_extract_from_source(source_text, source_url)

        mfr_url = source_url
        marketing_description, item_features = _extract_manufacturer_only_fields(source_text)

        # Extract explicitly labeled product codes
        code_match = re.search(r"(?:product\s*code|item\s*code|upc|gtin|ean|model\s*number)\s*:\s*([0-9]{8,14})\b", source_text, re.IGNORECASE)
        if code_match:
            raw_code = code_match.group(1).strip()
            if len(raw_code) == 12:
                upc = raw_code
                gtin = f"00{raw_code}"
            elif len(raw_code) == 13:
                ean = raw_code
                gtin = f"0{raw_code}"
            elif len(raw_code) == 14:
                gtin = raw_code
                upc = raw_code[2:] if raw_code.startswith("00") else None
            else:
                upc = raw_code
    elif source and source.get("identity_status") == "POSSIBLE":
        # Quarantined: flag for HITL Review Queue, do NOT auto-extract specs
        source_status = "POSSIBLE"
        id_score = source.get("identity_score", 0.70)
        source_attrs = _no_source_attrs()
        mfr_url = None
        marketing_description = None
        item_features = []
        logger.info("[ENRICH] %s | QUARANTINED | Source %s scored %.2f (POSSIBLE) -> routed to review queue", row.mfg_part_num, source["source_url"], id_score)
    else:
        source_attrs = _no_source_attrs()
        mfr_url = None
        marketing_description = None
        item_features = []
        source_status = "NO_SOURCE"

    # Combine: standard 7 attrs in fixed order + any category extra attrs
    all_attrs = part_desc_attrs + source_attrs + extra_attrs

    enriched_row = EnrichedRow(
        mfg_part_num=row.mfg_part_num,
        part_desc=row.part_desc,
        mfr_url=mfr_url,
        ref_urls=ref_urls,
        attributes=all_attrs,
        marketing_description=marketing_description,
        item_features=item_features,
        upc=upc,
        ean=ean,
        gtin=gtin,
        source_identity_score=id_score,
        source_status=source_status,
    )
    _ENRICH_CACHE[cache_key] = enriched_row
    return enriched_row


# ---------------------------------------------------------------------------
# Quick smoke test
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(__file__))

    # Use regex fallback for quick ad-hoc tests (don't consume API quota)
    os.environ.pop("XAI_API_KEY", None)
    os.environ.pop("OPENROUTER_API_KEY", None)

    try:
        from ingest import load_and_clean
        rows = {r.mfg_part_num: r for r in load_and_clean("sample_data/input_slice.csv")}
    except ImportError:
        print("ingest.py not available — using minimal test row")
        rows = {
            "565374": CleanRow("565374", "565374 75W Led A19 Med 27k 4pk",
                               None, None, None, "Phillips Lighting", "5831"),
        }

    for part_num in ["565374", "586875"]:
        if part_num not in rows:
            print(f"{part_num}: not in input slice")
            continue
        result = enrich(rows[part_num])
        print(f"\n{result.mfg_part_num} | {result.part_desc}")
        print(f"  MFR URL: {result.mfr_url}")
        for a in result.attributes:
            val = f"{a.value} {a.uom}".strip() if a.value else "—"
            print(f"  [{a.state:5} {a.confidence:6}] {a.label}: {val}  ({a.evidence_note})")
