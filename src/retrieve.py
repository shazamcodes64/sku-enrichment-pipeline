"""
Stage 3 — Source Discovery, Identity Validation & Authority Ranking

Architecture:
  1. Curated manifest cache (fast-path)
  2. Resilient live web search with exponential backoff and retry
  3. Multi-signal identity validation (MPN 0.60, Brand/Mfr 0.25, Title similarity 0.15)
  4. Source authority ranking (Manufacturer site > PDF/datasheet > Distributor > Commercial)
  5. Strict quarantine for ambiguous sources (0.60-0.84 -> POSSIBLE / Review Queue only)

NEVER raises — returns structured source dictionary or None.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from urllib.parse import unquote, urlparse
import urllib.request
import urllib.parse
import urllib.error

sys.path.insert(0, os.path.dirname(__file__))

logger = logging.getLogger(__name__)

CURATED_DIR = os.path.join(os.path.dirname(__file__), "..", "sample_data", "curated_sources")
MANIFEST_PATH = os.path.join(CURATED_DIR, "manifest.json")

BLOCKED_DOMAINS = frozenset({
    "amazon.",
    "ebay.",
    "homedepot.",
    "grainger.",
    "lowes.",
    "walmart.",
    "tractorsupply.",
    "aliexpress.",
    "alibaba.",
    "target.",
    "duckduckgo.",
    "google.",
    "bing.",
    "yahoo.",
    "yandex.",
    "baidu.",
    "ask.com",
})

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"

# Load curated manifest once at module import
_MANIFEST: dict[str, dict] = {}
try:
    if os.path.exists(MANIFEST_PATH):
        with open(MANIFEST_PATH, encoding="utf-8") as f:
            _MANIFEST = json.load(f)
except Exception as e:
    logger.warning("Could not load curated sources manifest from %s: %s", MANIFEST_PATH, e)

# In-memory retrieval cache & circuit breaker
_RETRIEVAL_CACHE: dict[str, dict | None] = {}
_CONSECUTIVE_NETWORK_FAILS = 0
_NETWORK_OFFLINE = False
_TOTAL_SEARCH_ATTEMPTS = 0        # counts every DDG call
_SKUS_SINCE_LAST_PROBE = 0        # counts SKUs since circuit breaker tripped
_CIRCUIT_BREAKER_THRESHOLD = 5    # trips after this many consecutive failures
_CIRCUIT_BREAKER_PROBE_INTERVAL = 20  # attempt one probe every N SKUs after tripping

# ---------------------------------------------------------------------------
# Shared MPN normalization — single source of truth
# ---------------------------------------------------------------------------

def normalize_mpn(raw: str) -> str:
    """
    Normalize an MPN for consistent cache keys, identity matching, and search.
    Strips all non-alphanumeric characters and lowercases.
    Used everywhere: cache lookup, cache storage, search queries, identity validation.
    """
    if not raw:
        return ""
    return re.sub(r"[^a-zA-Z0-9]", "", raw).lower()


def normalize_token(text: str) -> str:
    """Strip all punctuation and whitespace, lowercase for exact token comparison."""
    if not text:
        return ""
    return re.sub(r"[^a-zA-Z0-9]", "", text).lower()


# ---------------------------------------------------------------------------
# Fuzzy manufacturer matching helpers
# ---------------------------------------------------------------------------

_MANUFACTURER_ALIASES: dict[str, list[str]] = {
    "phillips": ["philips"],
    "philips": ["phillips"],
    "satco": ["satco"],
    "kichler": ["kichler"],
    "hunter": ["hunter"],
    "cooper": ["cooper"],
    "feit": ["feit"],
    "milwaukee": ["milwaukee"],
    "freud": ["freud", "diablo"],
    "diablo": ["diablo", "freud"],
    "lithonia": ["lithonia"],
}


def _fuzzy_manufacturer_tokens(manufacturer_name: str | None) -> list[str]:
    """
    Returns a list of manufacturer name tokens including common aliases/misspellings.
    Filters out generic corporate suffixes.
    """
    if not manufacturer_name:
        return []
    clean = manufacturer_name.lower()
    stop_words = {"inc", "llc", "corp", "co", "company", "lighting", "prod", "products", "electric", "fan", "accessory"}
    tokens = [t for t in re.split(r"[^a-zA-Z0-9]", clean) if len(t) > 2 and t not in stop_words]

    all_tokens = list(tokens)
    for t in tokens:
        if t in _MANUFACTURER_ALIASES:
            for alias in _MANUFACTURER_ALIASES[t]:
                if alias not in all_tokens:
                    all_tokens.append(alias)
    return all_tokens


def compute_source_authority_weight(url: str, manufacturer_name: str | None = None) -> tuple[int, float]:
    """
    Returns (tier, weight) for the source URL.
      Tier 1 (1.00): Official manufacturer product page
      Tier 2 (0.95): Official manufacturer PDF/datasheet
      Tier 3 (0.80): Authorized distributor / industrial supplier
      Tier 4 (0.60): Other commercial source
    """
    if not url:
        return 4, 0.60
    url_lower = url.lower()
    parsed = urlparse(url_lower)
    domain = parsed.netloc

    # Tier 2: Direct PDF / datasheet
    if url_lower.endswith(".pdf") or "datasheet" in url_lower or "spec-sheet" in url_lower:
        return 2, 0.95

    # Check manufacturer domain match — uses fuzzy tokens with aliases
    manuf_tokens = _fuzzy_manufacturer_tokens(manufacturer_name)
    if manuf_tokens:
        for t in manuf_tokens:
            if t in domain:
                return 1, 1.00

    # Common industrial supply / distributor domains
    if any(d in domain for d in ["taytools", "rshughes", "mcmaster", "digikey", "mouser", "newark", "hisco", "rockler"]):
        return 3, 0.80

    return 4, 0.60


# ---------------------------------------------------------------------------
# Multi-signal Identity Validation
# ---------------------------------------------------------------------------

def validate_source_identity(
    mfg_part_num: str,
    manufacturer_name: str | None,
    part_desc: str | None,
    source_text: str,
    source_url: str = "",
) -> tuple[float, str, dict]:
    """
    Multi-signal identity scoring:
      - Exact normalized MPN match:        +0.60
      - Manufacturer / Brand match:        +0.25
      - Title / Description similarity:    +0.15
      ------------------------------------------
      Total:                                1.00

    Thresholds:
      Score >= 0.85 -> VERIFIED (Eligible for automatic attribute extraction)
      Score 0.60 - 0.84 -> POSSIBLE (Review Queue only, not auto-exported)
      Score < 0.60 -> REJECTED (Discarded)

    Returns (score, status, signal_breakdown).
    """
    if not source_text or not mfg_part_num:
        return 0.0, "REJECTED", {"mpn_score": 0, "brand_score": 0, "desc_score": 0, "mpn_location": "none"}

    clean_source_text = source_text.lower()
    norm_source_compact = normalize_token(source_text)
    norm_mpn = normalize_mpn(mfg_part_num)

    score = 0.0
    signals: dict = {"mpn_score": 0.0, "brand_score": 0.0, "desc_score": 0.0, "mpn_location": "none"}

    # 1. MPN Match (0.60) — check URL, page title, and body text
    mpn_found = False

    # Check URL path for MPN
    if norm_mpn and source_url:
        norm_url = normalize_token(source_url)
        if norm_mpn in norm_url:
            mpn_found = True
            signals["mpn_location"] = "url"

    # Check body text for normalized MPN
    if not mpn_found and norm_mpn and norm_mpn in norm_source_compact:
        mpn_found = True
        signals["mpn_location"] = "body_normalized"

    # Check body text for raw MPN (exact case-insensitive)
    if not mpn_found and mfg_part_num.lower() in clean_source_text:
        mpn_found = True
        signals["mpn_location"] = "body_raw"

    if mpn_found:
        score += 0.60
        signals["mpn_score"] = 0.60
    else:
        # Partial: check if raw MPN fragments appear
        if len(mfg_part_num) >= 6 and mfg_part_num[:6].lower() in clean_source_text:
            score += 0.30
            signals["mpn_score"] = 0.30
            signals["mpn_location"] = "body_partial"

    # 2. Manufacturer / Brand Match (0.25)
    manuf_tokens = _fuzzy_manufacturer_tokens(manufacturer_name)
    if manuf_tokens:
        matched_brand = False
        for t in manuf_tokens:
            if t in clean_source_text or (source_url and t in source_url.lower()):
                matched_brand = True
                break
        if matched_brand:
            score += 0.25
            signals["brand_score"] = 0.25

    # 3. Title / Description Similarity (0.15)
    if part_desc:
        desc_tokens = [t for t in re.split(r"[^a-zA-Z0-9]", part_desc.lower()) if len(t) >= 2 and t not in ("the", "and", "for", "with")]
        if desc_tokens:
            matches = sum(1 for t in desc_tokens if t in clean_source_text)
            overlap_ratio = matches / len(desc_tokens)
            desc_score = round(0.15 * min(1.0, overlap_ratio * 1.2), 3)
            score += desc_score
            signals["desc_score"] = desc_score

    score = round(min(1.0, score), 3)

    if score >= 0.85:
        status = "VERIFIED"
    elif score >= 0.60:
        status = "POSSIBLE"
    else:
        status = "REJECTED"

    return score, status, signals


def _unwrap_ddg_url(raw_url: str) -> str | None:
    """Unwraps DuckDuckGo redirect link to destination URL."""
    if not raw_url:
        return None
    url = raw_url.strip()
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/l/?"):
        url = "https://duckduckgo.com" + url

    try:
        parsed = urlparse(url)
        if "duckduckgo.com" in parsed.netloc and "uddg" in parsed.query:
            qs = urllib.parse.parse_qs(parsed.query)
            target = qs.get("uddg", [None])[0]
            if target:
                return unquote(target)
        if url.startswith(("http://", "https://")):
            return unquote(url)
    except Exception:
        pass
    return None


def is_allowed_source_url(url: str) -> bool:
    """Checks whether URL domain is not an excluded marketplace or search engine."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        domain = urlparse(url).netloc.lower()
        if not domain:
            return False
        for blocked in BLOCKED_DOMAINS:
            if blocked in domain:
                return False
        return True
    except Exception:
        return False


def _clean_html_text(html: str) -> str:
    """Strips scripts, styles, and HTML tags to extract clean text."""
    clean = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = clean.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
    clean = re.sub(r"[ \t]+", " ", clean)
    clean = re.sub(r"\n\s*\n+", "\n\n", clean)
    return clean.strip()


def _fetch_page_text(url: str, timeout: int = 3) -> str | None:
    """Fetches URL and returns readable extracted text."""
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "").lower()
            if "text" not in content_type and "html" not in content_type and "json" not in content_type:
                return None
            raw = resp.read().decode("utf-8", errors="ignore")
            text = _clean_html_text(raw)
            return text if len(text) > 50 else None
    except Exception as e:
        logger.debug("Failed to fetch %s: %s", url, e)
        return None


def _search_ddg_resilient(query: str, max_results: int = 3) -> list[str]:
    """
    Queries DuckDuckGo Lite with 3s timeout and 1 retry.
    Circuit breaker trips after 5 consecutive failures and probes every 20 SKUs.
    """
    global _CONSECUTIVE_NETWORK_FAILS, _NETWORK_OFFLINE, _TOTAL_SEARCH_ATTEMPTS, _SKUS_SINCE_LAST_PROBE

    if _NETWORK_OFFLINE:
        _SKUS_SINCE_LAST_PROBE += 1
        # Periodic probe: try one request every N SKUs to see if network is back
        if _SKUS_SINCE_LAST_PROBE < _CIRCUIT_BREAKER_PROBE_INTERVAL:
            return []
        logger.info("Circuit breaker probe: attempting DDG search after %d SKUs", _SKUS_SINCE_LAST_PROBE)
        _SKUS_SINCE_LAST_PROBE = 0

    urls: list[str] = []
    last_error = None
    max_retries = 1

    for attempt in range(1 + max_retries):
        _TOTAL_SEARCH_ATTEMPTS += 1
        try:
            data = urllib.parse.urlencode({"q": query}).encode("utf-8")
            req = urllib.request.Request(
                "https://lite.duckduckgo.com/lite/",
                data=data,
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
                found = re.findall(r'<a[^>]+class=[\'"]result-link[\'"][^>]+href=[\'"]([^\'"]+)[\'"]', html)
                if not found:
                    found = re.findall(r'<a[^>]+href=[\'\"](https?://[^\'\"]+|//duckduckgo\.com/l/\?[^\'\"]+|/l/\?[^\'\"]+)[\'"]', html)

                for raw in found:
                    target_url = _unwrap_ddg_url(raw)
                    if target_url and is_allowed_source_url(target_url) and target_url not in urls:
                        urls.append(target_url)
                    if len(urls) >= max_results:
                        break

            # Success — reset circuit breaker
            _CONSECUTIVE_NETWORK_FAILS = 0
            if _NETWORK_OFFLINE:
                _NETWORK_OFFLINE = False
                logger.info("Circuit breaker reset: network is back online")
            return urls

        except Exception as e:
            last_error = e
            if attempt < max_retries:
                time.sleep(0.5 * (attempt + 1))  # backoff: 0.5s, 1.0s
                continue

    # All retries exhausted
    _CONSECUTIVE_NETWORK_FAILS += 1
    if _CONSECUTIVE_NETWORK_FAILS >= _CIRCUIT_BREAKER_THRESHOLD:
        _NETWORK_OFFLINE = True
        _SKUS_SINCE_LAST_PROBE = 0
        logger.warning(
            "Circuit breaker TRIPPED after %d consecutive failures. "
            "Will probe every %d SKUs. Last error: %s",
            _CONSECUTIVE_NETWORK_FAILS, _CIRCUIT_BREAKER_PROBE_INTERVAL, last_error
        )
    else:
        logger.debug("Live search failed (attempt %d/%d) for query '%s': %s",
                     _CONSECUTIVE_NETWORK_FAILS, _CIRCUIT_BREAKER_THRESHOLD, query, last_error)
    return []


# ---------------------------------------------------------------------------
# Main retrieval function
# ---------------------------------------------------------------------------

def retrieve(
    mfg_part_num: str,
    manufacturer_name: str | None = None,
    part_desc: str | None = None,
    allow_live_search: bool = True,
) -> dict | None:
    """
    Full retrieval pipeline:
      1. Check in-memory cache.
      2. Check curated manifest (fast-path, <1ms).
      3. Live web search with 3s timeout + retry (if enabled and network available).
      4. Identity validation + authority scoring.
      5. Returns structured source dict or None.

    The returned dict includes a 'trace' key with detailed per-stage diagnostics.
    """
    clean_part = (mfg_part_num or "").strip()
    if not clean_part:
        return None

    norm_part = normalize_mpn(clean_part)
    cache_key = f"{norm_part}::{normalize_token(manufacturer_name or '')}"

    if cache_key in _RETRIEVAL_CACHE:
        cached = _RETRIEVAL_CACHE[cache_key]
        if cached is not None:
            cached["trace"]["cache_status"] = "HIT"
        return cached

    trace: dict = {
        "mpn": clean_part,
        "manufacturer": manufacturer_name,
        "cache_status": "MISS",
        "curated_checked": False,
        "curated_hit": False,
        "search_attempted": False,
        "search_provider": "none",
        "search_success": False,
        "candidate_count": 0,
        "candidates": [],
        "network_offline": _NETWORK_OFFLINE,
        "error": None,
    }

    # Tier 1: Curated local manifest cache (Instant <1ms)
    trace["curated_checked"] = True
    # Check both raw key and normalized key
    manifest_entry = _MANIFEST.get(clean_part) or _MANIFEST.get(norm_part)
    if manifest_entry:
        trace["curated_hit"] = True
        source_file = manifest_entry.get("source_file")
        source_url = manifest_entry.get("source_url")
        if source_file and source_url and is_allowed_source_url(source_url):
            file_path = os.path.join(CURATED_DIR, source_file)
            if os.path.exists(file_path):
                try:
                    with open(file_path, encoding="utf-8") as f:
                        text = f.read()
                    id_score, id_status, id_signals = validate_source_identity(clean_part, manufacturer_name, part_desc, text, source_url)
                    tier, auth_weight = compute_source_authority_weight(source_url, manufacturer_name)
                    final_score = round(id_score * auth_weight, 3)

                    trace["candidates"].append({
                        "url": source_url,
                        "domain": urlparse(source_url).netloc,
                        "identity_score": id_score,
                        "identity_status": id_status,
                        "identity_signals": id_signals,
                        "authority_tier": tier,
                        "authority_weight": auth_weight,
                        "final_score": final_score,
                        "accepted": id_status in ("VERIFIED", "POSSIBLE"),
                        "source": "curated_cache",
                    })
                    trace["candidate_count"] = 1

                    res = {
                        "source_url": source_url,
                        "source_text": text,
                        "identity_score": id_score,
                        "identity_status": id_status,
                        "identity_signals": id_signals,
                        "authority_tier": tier,
                        "authority_weight": auth_weight,
                        "final_score": final_score,
                        "tier_name": "curated_cache",
                        "trace": trace,
                    }
                    _RETRIEVAL_CACHE[cache_key] = res
                    return res
                except (OSError, IOError) as e:
                    trace["error"] = f"curated read error: {e}"
                    logger.warning("Could not read curated source file %s: %s", file_path, e)

    # Tier 2: Resilient live search fallback (only if enabled)
    if allow_live_search:
        trace["search_attempted"] = True
        trace["search_provider"] = "duckduckgo_lite"
        trace["network_offline"] = _NETWORK_OFFLINE

        try:
            manuf = (manufacturer_name or "").strip()
            query = f"{manuf} {clean_part} specifications".strip()
            candidate_urls = _search_ddg_resilient(query, max_results=3)

            if candidate_urls:
                trace["search_success"] = True

            all_candidates: list[dict] = []
            for url in candidate_urls:
                text = _fetch_page_text(url, timeout=3)
                if not text:
                    trace["candidates"].append({
                        "url": url,
                        "domain": urlparse(url).netloc,
                        "identity_score": 0,
                        "identity_status": "REJECTED",
                        "authority_tier": 4,
                        "accepted": False,
                        "reject_reason": "page_fetch_failed",
                        "source": "live_search",
                    })
                    continue

                id_score, id_status, id_signals = validate_source_identity(clean_part, manufacturer_name, part_desc, text, url)
                tier, auth_weight = compute_source_authority_weight(url, manufacturer_name)
                final_score = round(id_score * auth_weight, 3)

                cand_trace = {
                    "url": url,
                    "domain": urlparse(url).netloc,
                    "identity_score": id_score,
                    "identity_status": id_status,
                    "identity_signals": id_signals,
                    "authority_tier": tier,
                    "authority_weight": auth_weight,
                    "final_score": final_score,
                    "accepted": id_status in ("VERIFIED", "POSSIBLE"),
                    "source": "live_search",
                }
                trace["candidates"].append(cand_trace)

                cand = {
                    "source_url": url,
                    "source_text": text,
                    "identity_score": id_score,
                    "identity_status": id_status,
                    "identity_signals": id_signals,
                    "authority_tier": tier,
                    "authority_weight": auth_weight,
                    "final_score": final_score,
                    "tier_name": "live_search",
                }
                all_candidates.append(cand)

            trace["candidate_count"] = len(trace["candidates"])

            if all_candidates:
                all_candidates.sort(key=lambda c: c["final_score"], reverse=True)
                top_source = all_candidates[0]

                # Collect additional verified/possible sources as ref_urls
                ref_urls = []
                for c in all_candidates[1:]:
                    if c["identity_status"] in ("VERIFIED", "POSSIBLE"):
                        ref_urls.append(c["source_url"])

                top_source["ref_urls"] = ref_urls
                top_source["trace"] = trace
                _RETRIEVAL_CACHE[cache_key] = top_source
                return top_source

        except Exception as e:
            trace["error"] = str(e)
            logger.debug("Live retrieval failed for %s (%s): %s", clean_part, manufacturer_name, e)

    trace["cache_status"] = "MISS"
    _RETRIEVAL_CACHE[cache_key] = None
    return None


def get_retrieval_stats() -> dict:
    """Returns current circuit breaker and retrieval statistics."""
    return {
        "network_offline": _NETWORK_OFFLINE,
        "consecutive_fails": _CONSECUTIVE_NETWORK_FAILS,
        "total_search_attempts": _TOTAL_SEARCH_ATTEMPTS,
        "circuit_breaker_threshold": _CIRCUIT_BREAKER_THRESHOLD,
        "cache_entries": len(_RETRIEVAL_CACHE),
        "curated_entries": len(_MANIFEST),
    }


if __name__ == "__main__":
    test_cases = [
        ("565374", "Phillips Lighting", "565374 75W Led A19 Med 27k 4pk"),
        ("586875", "Phillips Lighting", "586875 60W Led A19 Med 27k 4pk"),
        ("DCB518ASTS06G", "Freud Inc", 'DCB518ASTS06G Diablo 1/2"x18" - Sanding Belt 6pc'),
        ("UNKNOWN_PART_XYZ", "None", "Nonexistent item 1234"),
    ]
    for part, manuf, desc in test_cases:
        res = retrieve(part, manuf, desc)
        if res:
            print(f"[{res['identity_status']}] {part} -> {res['source_url']} (Score: {res['final_score']}, Tier {res['authority_tier']})")
        else:
            print(f"[NO_SOURCE] {part} -> None")

