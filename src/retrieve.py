"""
Stage 3 — Source Discovery, Identity Validation, Domain Resolution & Authority Ranking

Architecture:
  1. Curated manifest cache (fast-path, <1ms)
  2. Direct Manufacturer Domain Discovery (manufacturer_domains.json + URL generation + site search)
  3. Pluggable Search Providers (DDG Lite, DDG HTML, Extensible Search API)
  4. Multi-signal identity validation (MPN 0.60, Brand/Mfr 0.25, Title similarity 0.15)
  5. Source authority ranking (Manufacturer site > PDF/datasheet > Distributor > Commercial)
  6. Strict quarantine for ambiguous sources (0.60-0.84 -> POSSIBLE / Review Queue only)

NEVER raises — returns structured source dictionary or None.
"""

from __future__ import annotations

import abc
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
MANUF_DOMAINS_PATH = os.path.join(os.path.dirname(__file__), "..", "sample_data", "manufacturer_domains.json")

BLOCKED_DOMAINS = frozenset({
    # Marketplaces / search engines — never a valid source
    "amazon.",
    "ebay.",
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

# Authorized industrial distributors — blocked as primary mfr_url but
# allowed as distributor-tier sources (ref_urls) when no mfr page is found.
DISTRIBUTOR_DOMAINS = frozenset({
    "grainger.",
    "homedepot.",
    "lowes.",
    "fastenal.",
    "digikey.",
    "mouser.",
    "newark.",
    "mcmaster.",
    "zoro.",
    "rshughes.",
    "hisco.",
    "ferguson.",
    "taytools.",
    "rockler.",
    "webstaurantstore.",
    "globalindustrial.",
    "wesco.",
    "anixter.",
})

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"

# ---------------------------------------------------------------------------
# Content-quality gate
#
# A page can carry a perfect MPN + brand in its <title> yet contain zero
# usable spec data (SPA shells, redirect stubs, cookie walls). Such "stub"
# pages must never be auto-VERIFIED, or junk gets cached and downstream LLM/
# regex extraction runs against nothing.
#
# A source passes the gate when EITHER:
#   - it has at least _MIN_VERIFIED_TEXT_CHARS chars of readable text, OR
#   - it contains at least _MIN_SPEC_TOKEN_HITS distinct spec-like tokens
#     (a genuinely terse but real spec table can be short while still being
#     dense with usable data).
# Failing the gate caps identity status at POSSIBLE -> HITL review queue.
# ---------------------------------------------------------------------------

_MIN_VERIFIED_TEXT_CHARS = 200
_MIN_SPEC_TOKEN_HITS = 3

_SPEC_TOKEN_RE = re.compile(
    r"\b(?:diameter|thickness|arbor|rpm|max\s+rpm|voltage|volts|wattage|watts|"
    r"lumens?|lm|kelvin|color\s+temperature|cct|pack(?:\s+qty| quantity)?|"
    r"amperage|amps|material|grit|dimensions|weight|length|width|height|size|"
    r"rated\s+life|life\s+hours|hours)\b",
    re.IGNORECASE,
)


def has_usable_spec_content(source_text: str | None) -> bool:
    """True when page text is substantial enough to justify VERIFIED status."""
    if not source_text:
        return False
    if len(source_text.strip()) >= _MIN_VERIFIED_TEXT_CHARS:
        return True
    return len(set(_SPEC_TOKEN_RE.findall(source_text))) >= _MIN_SPEC_TOKEN_HITS

# Load curated manifest once at module import
_MANIFEST: dict[str, dict] = {}
try:
    if os.path.exists(MANIFEST_PATH):
        with open(MANIFEST_PATH, encoding="utf-8") as f:
            _MANIFEST = json.load(f)
except Exception as e:
    logger.warning("Could not load curated sources manifest from %s: %s", MANIFEST_PATH, e)

# Load manufacturer domains once at module import
_MANUFACTURER_DOMAINS: dict[str, dict] = {}
try:
    if os.path.exists(MANUF_DOMAINS_PATH):
        with open(MANUF_DOMAINS_PATH, encoding="utf-8") as f:
            data = json.load(f)
            _MANUFACTURER_DOMAINS = data.get("mappings", {})
except Exception as e:
    logger.warning("Could not load manufacturer domains from %s: %s", MANUF_DOMAINS_PATH, e)

# In-memory retrieval cache & metrics
_RETRIEVAL_CACHE: dict[str, dict | None] = {}
_CONSECUTIVE_NETWORK_FAILS = 0
_NETWORK_OFFLINE = False
_TOTAL_SEARCH_ATTEMPTS = 0
_SKUS_SINCE_LAST_PROBE = 0
_CIRCUIT_BREAKER_THRESHOLD = 10          # raised: needs 10 total fails to trip
_CIRCUIT_BREAKER_PROBE_INTERVAL = 20
# Per-provider consecutive failure counters — one bad provider doesn't kill others
_PROVIDER_FAILS: dict[str, int] = {}
_PROVIDER_DISABLED: dict[str, bool] = {}
_PROVIDER_CIRCUIT_THRESHOLD = 4          # disable individual provider after 4 consecutive fails

# Granular Retrieval Coverage Metrics
_RETRIEVAL_METRICS = {
    "cache_attempts": 0,
    "cache_successes": 0,
    "mfr_domain_attempts": 0,
    "mfr_domain_successes": 0,
    "search_provider_attempts": 0,
    "search_provider_successes": 0,
}


def normalize_mpn(raw: str) -> str:
    """Normalize an MPN for consistent cache keys, identity matching, and search."""
    if not raw:
        return ""
    return re.sub(r"[^a-zA-Z0-9]", "", raw).lower()


def normalize_token(text: str) -> str:
    """Strip all punctuation and whitespace, lowercase for exact token comparison."""
    if not text:
        return ""
    return re.sub(r"[^a-zA-Z0-9]", "", text).lower()


# ---------------------------------------------------------------------------
# Manufacturer Domain Resolution & URL Generation
# ---------------------------------------------------------------------------

def resolve_manufacturer_domain(manufacturer_name: str | None) -> dict | None:
    """
    Resolves a raw manufacturer name to its canonical entry in manufacturer_domains.json.
    Handles common aliases and spelling variants.
    """
    if not manufacturer_name:
        return None
    clean = manufacturer_name.strip().lower()

    # Direct match
    if clean in _MANUFACTURER_DOMAINS:
        return _MANUFACTURER_DOMAINS[clean]

    # Clean corporate noise
    simplified = re.sub(r"\b(inc|llc|corp|co|company|prod|products|lighting|accessory|solutions)\b", "", clean).strip()
    if simplified in _MANUFACTURER_DOMAINS:
        return _MANUFACTURER_DOMAINS[simplified]

    # Prefix / Substring match
    for k, v in _MANUFACTURER_DOMAINS.items():
        if k in clean or clean in k:
            return v

    return None


def generate_manufacturer_candidate_urls(mfg_part_num: str, manufacturer_name: str | None) -> list[str]:
    """
    Generates direct candidate manufacturer URLs using configured URL templates.
    Returns product-page URLs first, then search-page URLs as fallback,
    so the fetch loop has a better chance of finding live content.
    """
    mfr_info = resolve_manufacturer_domain(manufacturer_name)
    if not mfr_info:
        return []

    templates = mfr_info.get("url_templates", [])
    clean_mpn = mfg_part_num.strip()
    encoded_mpn = urllib.parse.quote(clean_mpn)

    product_urls: list[str] = []
    search_urls: list[str] = []

    for tmpl in templates:
        url = tmpl.format(mpn=encoded_mpn)
        # Heuristic: search-page URLs contain "search" or "?q=" or "?s=" or "Ntt="
        if any(k in url for k in ("search", "?q=", "?s=", "Ntt=", "Search")):
            if url not in search_urls:
                search_urls.append(url)
        else:
            if url not in product_urls:
                product_urls.append(url)

    # Product pages first, search pages as fallback
    return product_urls + search_urls


# ---------------------------------------------------------------------------
# Authority and Identity Scoring
# ---------------------------------------------------------------------------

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

    # Check manufacturer domain resolution
    mfr_info = resolve_manufacturer_domain(manufacturer_name)
    if mfr_info and mfr_info.get("primary_domain") in domain:
        return 1, 1.00

    # Common industrial supply / distributor domains
    if any(d in domain for d in ["taytools", "rshughes", "mcmaster", "digikey", "mouser", "newark", "hisco", "rockler", "ferguson", "zoro"]):
        return 3, 0.80

    return 4, 0.60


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
    """
    if not source_text or not mfg_part_num:
        return 0.0, "REJECTED", {"mpn_score": 0, "brand_score": 0, "desc_score": 0, "mpn_location": "none"}

    clean_source_text = source_text.lower()
    norm_source_compact = normalize_token(source_text)
    norm_mpn = normalize_mpn(mfg_part_num)

    score = 0.0
    signals: dict = {"mpn_score": 0.0, "brand_score": 0.0, "desc_score": 0.0, "mpn_location": "none"}

    # 1. MPN Match (0.60) — check URL, page text
    mpn_found = False

    if norm_mpn and source_url:
        norm_url = normalize_token(source_url)
        if norm_mpn in norm_url:
            mpn_found = True
            signals["mpn_location"] = "url"

    if not mpn_found and norm_mpn and norm_mpn in norm_source_compact:
        mpn_found = True
        signals["mpn_location"] = "body_normalized"

    if not mpn_found and mfg_part_num.lower() in clean_source_text:
        mpn_found = True
        signals["mpn_location"] = "body_raw"

    if mpn_found:
        score += 0.60
        signals["mpn_score"] = 0.60
    else:
        if len(mfg_part_num) >= 6 and mfg_part_num[:6].lower() in clean_source_text:
            score += 0.30
            signals["mpn_score"] = 0.30
            signals["mpn_location"] = "body_partial"

    # 2. Manufacturer / Brand Match (0.25)
    mfr_info = resolve_manufacturer_domain(manufacturer_name)
    matched_brand = False
    if mfr_info:
        dom = mfr_info.get("primary_domain", "")
        c_name = mfr_info.get("canonical_name", "").lower()
        if (dom and dom in source_url.lower()) or (c_name and c_name in clean_source_text):
            matched_brand = True

    if not matched_brand and manufacturer_name:
        manuf_tokens = [t for t in re.split(r"[^a-zA-Z0-9]", manufacturer_name.lower()) if len(t) > 2 and t not in ("inc", "llc", "corp", "co", "company", "lighting", "prod")]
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

    # Content-quality gate: a title-only stub page can hit 0.85+ on MPN+brand
    # alone while carrying zero extractable specs. Cap at POSSIBLE so it lands
    # in the HITL review queue instead of being cached as a trusted source.
    if status == "VERIFIED" and not has_usable_spec_content(source_text):
        signals["content_gate"] = "thin_or_stub_page"
        logger.info(
            "Identity gate: %s scored %.2f but source text is thin (%d chars, "
            "%d spec tokens) — demoted VERIFIED -> POSSIBLE",
            mfg_part_num, score, len(source_text.strip()),
            len(set(_SPEC_TOKEN_RE.findall(source_text))),
        )
        status = "POSSIBLE"

    return score, status, signals


def is_allowed_source_url(url: str) -> bool:
    """
    Checks whether URL domain is not an excluded marketplace, search engine,
    or known distributor. Distributors are handled separately via is_distributor_url()
    and may only appear as ref_urls, never as primary mfr_url.
    """
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        domain = urlparse(url).netloc.lower()
        if not domain:
            return False
        for blocked in BLOCKED_DOMAINS:
            if blocked in domain:
                return False
        # Also block distributor domains from the primary allowed set
        for dist in DISTRIBUTOR_DOMAINS:
            if dist in domain:
                return False
        return True
    except Exception:
        return False


def is_distributor_url(url: str) -> bool:
    """Returns True if the URL is an authorized distributor (not a manufacturer site)."""
    if not url:
        return False
    try:
        domain = urlparse(url).netloc.lower()
        return any(d in domain for d in DISTRIBUTOR_DOMAINS)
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


def _fetch_page_text(url: str, timeout: int = 5) -> str | None:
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
            # Accept HTML, XML, JSON and plain text; skip binary assets
            if not any(t in content_type for t in ("text", "html", "xml", "json")):
                return None
            raw = resp.read(512_000).decode("utf-8", errors="ignore")  # cap at 500KB
            text = _clean_html_text(raw)
            return text if len(text) > 50 else None
    except Exception as e:
        logger.debug("Failed to fetch %s: %s", url, e)
        return None


# ---------------------------------------------------------------------------
# Search Provider Abstraction
# ---------------------------------------------------------------------------

class SearchProvider(abc.ABC):
    @abc.abstractmethod
    def search(self, query: str, max_results: int = 3) -> list[str]:
        pass


class DuckDuckGoLiteProvider(SearchProvider):
    def search(self, query: str, max_results: int = 3) -> list[str]:
        urls = []
        data = urllib.parse.urlencode({"q": query}).encode("utf-8")
        req = urllib.request.Request(
            "https://lite.duckduckgo.com/lite/",
            data=data,
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            found = re.findall(r'<a[^>]+class=[\'"]result-link[\'"][^>]+href=[\'"]([^\'"]+)[\'"]', html)
            if not found:
                found = re.findall(r'<a[^>]+href=[\'\"](https?://[^\'\"]+|//duckduckgo\.com/l/\?[^\'\"]+|/l/\?[^\'\"]+)[\'"]', html)
            for raw in found:
                target = _unwrap_ddg_url(raw)
                if target and is_allowed_source_url(target) and target not in urls:
                    urls.append(target)
                if len(urls) >= max_results:
                    break
        return urls


class DuckDuckGoHTMLProvider(SearchProvider):
    def search(self, query: str, max_results: int = 3) -> list[str]:
        urls = []
        url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            found = re.findall(r'<a[^>]+class=[\'"]result__url[\'"][^>]+href=[\'"]([^\'"]+)[\'"]', html)
            for raw in found:
                target = _unwrap_ddg_url(raw)
                if target and is_allowed_source_url(target) and target not in urls:
                    urls.append(target)
                if len(urls) >= max_results:
                    break
        return urls


class SerpApiProvider(SearchProvider):
    """
    Optional paid search provider using SerpAPI (https://serpapi.com).
    Activated when SERPAPI_KEY environment variable is set.
    Also supports Google Custom Search Engine via GOOGLE_CSE_KEY + GOOGLE_CSE_CX.
    """

    def __init__(self) -> None:
        self._serpapi_key = os.environ.get("SERPAPI_KEY", "")
        self._google_key = os.environ.get("GOOGLE_CSE_KEY", "")
        self._google_cx = os.environ.get("GOOGLE_CSE_CX", "")

    @property
    def available(self) -> bool:
        return bool(self._serpapi_key or (self._google_key and self._google_cx))

    def search(self, query: str, max_results: int = 3) -> list[str]:
        if self._serpapi_key:
            return self._serpapi_search(query, max_results)
        if self._google_key and self._google_cx:
            return self._google_cse_search(query, max_results)
        return []

    def _serpapi_search(self, query: str, max_results: int) -> list[str]:
        params = urllib.parse.urlencode({
            "q": query,
            "api_key": self._serpapi_key,
            "engine": "google",
            "num": max_results + 2,
            "gl": "us",
            "hl": "en",
        })
        url = f"https://serpapi.com/search.json?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        urls = []
        for result in data.get("organic_results", []):
            link = result.get("link", "")
            if link and is_allowed_source_url(link) and link not in urls:
                urls.append(link)
            if len(urls) >= max_results:
                break
        return urls

    def _google_cse_search(self, query: str, max_results: int) -> list[str]:
        params = urllib.parse.urlencode({
            "q": query,
            "key": self._google_key,
            "cx": self._google_cx,
            "num": min(max_results + 2, 10),
        })
        url = f"https://www.googleapis.com/customsearch/v1?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        urls = []
        for item in data.get("items", []):
            link = item.get("link", "")
            if link and is_allowed_source_url(link) and link not in urls:
                urls.append(link)
            if len(urls) >= max_results:
                break
        return urls


_serpapi_provider = SerpApiProvider()

_SEARCH_PROVIDERS: list[SearchProvider] = [
    p for p in [
        DuckDuckGoLiteProvider(),
        DuckDuckGoHTMLProvider(),
        _serpapi_provider if _serpapi_provider.available else None,
    ]
    if p is not None
]


def _unwrap_ddg_url(raw_url: str) -> str | None:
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


def _search_multi_provider_resilient(query: str, max_results: int = 3) -> tuple[list[str], str]:
    """
    Tries each search provider in order with individual circuit breakers.

    Per-provider circuit breaker:
      - Each provider tracks its own consecutive failure count.
      - A provider is temporarily disabled after _PROVIDER_CIRCUIT_THRESHOLD consecutive fails.
      - A disabled provider is re-tried every _CIRCUIT_BREAKER_PROBE_INTERVAL SKUs.

    Global circuit breaker:
      - Trips only when ALL providers have failed _CIRCUIT_BREAKER_THRESHOLD combined times.
      - Much harder to trip than before (threshold raised to 10).
    """
    global _CONSECUTIVE_NETWORK_FAILS, _NETWORK_OFFLINE, _TOTAL_SEARCH_ATTEMPTS, _SKUS_SINCE_LAST_PROBE

    if _NETWORK_OFFLINE:
        _SKUS_SINCE_LAST_PROBE += 1
        if _SKUS_SINCE_LAST_PROBE < _CIRCUIT_BREAKER_PROBE_INTERVAL:
            return [], "circuit_breaker_active"
        logger.info("Global circuit breaker probe: attempting search after %d SKUs", _SKUS_SINCE_LAST_PROBE)
        _SKUS_SINCE_LAST_PROBE = 0
        _NETWORK_OFFLINE = False  # allow probe

    _TOTAL_SEARCH_ATTEMPTS += 1
    this_round_failed = 0

    for provider in _SEARCH_PROVIDERS:
        provider_name = provider.__class__.__name__

        # Per-provider circuit breaker check
        if _PROVIDER_DISABLED.get(provider_name, False):
            _SKUS_SINCE_LAST_PROBE += 1
            if _PROVIDER_FAILS.get(provider_name, 0) > 0 and _SKUS_SINCE_LAST_PROBE % _CIRCUIT_BREAKER_PROBE_INTERVAL == 0:
                logger.info("Re-enabling provider %s for probe after %d SKUs", provider_name, _CIRCUIT_BREAKER_PROBE_INTERVAL)
                _PROVIDER_DISABLED[provider_name] = False
            else:
                logger.debug("Skipping disabled provider: %s", provider_name)
                this_round_failed += 1
                continue

        try:
            urls = provider.search(query, max_results=max_results)
            if urls:
                # Success: reset this provider's fail counter
                _PROVIDER_FAILS[provider_name] = 0
                _PROVIDER_DISABLED[provider_name] = False
                _CONSECUTIVE_NETWORK_FAILS = 0
                _NETWORK_OFFLINE = False
                return urls, provider_name
        except Exception as e:
            logger.debug("Provider %s failed for query '%s': %s", provider_name, query, e)

        # Provider failed this attempt
        _PROVIDER_FAILS[provider_name] = _PROVIDER_FAILS.get(provider_name, 0) + 1
        if _PROVIDER_FAILS[provider_name] >= _PROVIDER_CIRCUIT_THRESHOLD:
            _PROVIDER_DISABLED[provider_name] = True
            logger.warning(
                "Provider %s circuit tripped after %d consecutive failures — disabling until probe.",
                provider_name, _PROVIDER_FAILS[provider_name],
            )
        this_round_failed += 1

    # All providers failed this round
    _CONSECUTIVE_NETWORK_FAILS += 1
    if _CONSECUTIVE_NETWORK_FAILS >= _CIRCUIT_BREAKER_THRESHOLD:
        _NETWORK_OFFLINE = True
        _SKUS_SINCE_LAST_PROBE = 0
        logger.warning(
            "Global circuit breaker TRIPPED after %d consecutive all-provider failures.",
            _CONSECUTIVE_NETWORK_FAILS,
        )

    return [], "failed_all_providers"


# ---------------------------------------------------------------------------
# Main Retrieval Pipeline Orchestration
# ---------------------------------------------------------------------------

def retrieve(
    mfg_part_num: str,
    manufacturer_name: str | None = None,
    part_desc: str | None = None,
    allow_live_search: bool = True,
) -> dict | None:
    """
    Hierarchical Retrieval Pipeline:
      1. CACHE (Local Curated Manifest)
      2. KNOWN MANUFACTURER DOMAIN DISCOVERY (URL templates / direct endpoints)
      3. SEARCH PROVIDER 1 (DuckDuckGo Lite)
      4. SEARCH PROVIDER 2 (DuckDuckGo HTML Fallback)
      5. NO_SOURCE
    """
    global _RETRIEVAL_METRICS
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
        "discovery_stage": "none",
        "mfr_domain_checked": False,
        "mfr_domain_hit": False,
        "search_attempted": False,
        "search_provider": "none",
        "candidate_count": 0,
        "candidates": [],
        "network_offline": _NETWORK_OFFLINE,
        "error": None,
    }

    # -------------------------------------------------------------------------
    # STAGE 1: Curated Local Manifest Cache (Instant <1ms)
    # -------------------------------------------------------------------------
    _RETRIEVAL_METRICS["cache_attempts"] += 1
    manifest_entry = _MANIFEST.get(clean_part) or _MANIFEST.get(norm_part)
    if manifest_entry:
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

                    if id_status in ("VERIFIED", "POSSIBLE"):
                        _RETRIEVAL_METRICS["cache_successes"] += 1
                        trace["discovery_stage"] = "curated_cache"
                        cand = {
                            "url": source_url,
                            "domain": urlparse(source_url).netloc,
                            "identity_score": id_score,
                            "identity_status": id_status,
                            "identity_signals": id_signals,
                            "authority_tier": tier,
                            "authority_weight": auth_weight,
                            "final_score": final_score,
                            "accepted": True,
                            "source": "curated_cache",
                        }
                        trace["candidates"].append(cand)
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
                except Exception as e:
                    trace["error"] = f"cache read error: {e}"

    # -------------------------------------------------------------------------
    # STAGE 2: Direct Manufacturer Domain Discovery
    # -------------------------------------------------------------------------
    if allow_live_search:
        _RETRIEVAL_METRICS["mfr_domain_attempts"] += 1
        trace["mfr_domain_checked"] = True
        generated_urls = generate_manufacturer_candidate_urls(clean_part, manufacturer_name)

        mfr_candidates: list[dict] = []
        for url in generated_urls:
            text = _fetch_page_text(url, timeout=3)
            if not text:
                continue

            id_score, id_status, id_signals = validate_source_identity(clean_part, manufacturer_name, part_desc, text, url)
            tier, auth_weight = compute_source_authority_weight(url, manufacturer_name)
            final_score = round(id_score * auth_weight, 3)

            cand = {
                "source_url": url,
                "source_text": text,
                "identity_score": id_score,
                "identity_status": id_status,
                "identity_signals": id_signals,
                "authority_tier": tier,
                "authority_weight": auth_weight,
                "final_score": final_score,
                "tier_name": "direct_mfr_domain",
            }
            trace["candidates"].append({
                "url": url,
                "domain": urlparse(url).netloc,
                "identity_score": id_score,
                "identity_status": id_status,
                "identity_signals": id_signals,
                "authority_tier": tier,
                "authority_weight": auth_weight,
                "final_score": final_score,
                "accepted": id_status in ("VERIFIED", "POSSIBLE"),
                "source": "direct_mfr_domain",
            })
            if id_status in ("VERIFIED", "POSSIBLE"):
                mfr_candidates.append(cand)

        if mfr_candidates:
            _RETRIEVAL_METRICS["mfr_domain_successes"] += 1
            trace["mfr_domain_hit"] = True
            trace["discovery_stage"] = "direct_mfr_domain"
            mfr_candidates.sort(key=lambda c: c["final_score"], reverse=True)
            top_source = mfr_candidates[0]
            top_source["ref_urls"] = [c["source_url"] for c in mfr_candidates[1:]]
            top_source["trace"] = trace
            _RETRIEVAL_CACHE[cache_key] = top_source
            return top_source

    # -------------------------------------------------------------------------
    # STAGE 3 & 4: General Search Providers (DDG Lite / DDG HTML / SerpAPI)
    # -------------------------------------------------------------------------
    if allow_live_search:
        _RETRIEVAL_METRICS["search_provider_attempts"] += 1
        trace["search_attempted"] = True
        manuf = (manufacturer_name or "").strip()
        query = f"{manuf} {clean_part} specifications".strip()
        # Widen search to 5 results — gives more chances to find non-distributor pages
        candidate_urls, provider_used = _search_multi_provider_resilient(query, max_results=5)
        trace["search_provider"] = provider_used

        search_candidates: list[dict] = []
        distributor_candidates: list[dict] = []   # Fix 3: fallback distributor pool

        for url in candidate_urls:
            # Fix 3: allow distributor URLs through for identity check (but not as mfr_url)
            url_allowed = is_allowed_source_url(url)
            url_is_dist = not url_allowed and is_distributor_url(url)
            if not url_allowed and not url_is_dist:
                continue

            text = _fetch_page_text(url, timeout=5)
            if not text:
                continue

            id_score, id_status, id_signals = validate_source_identity(clean_part, manufacturer_name, part_desc, text, url)
            tier, auth_weight = compute_source_authority_weight(url, manufacturer_name)
            # Distributors are capped at tier 3 weight regardless of score
            if url_is_dist:
                tier = max(tier, 3)
                auth_weight = min(auth_weight, 0.80)
            final_score = round(id_score * auth_weight, 3)

            cand = {
                "source_url": url,
                "source_text": text,
                "identity_score": id_score,
                "identity_status": id_status,
                "identity_signals": id_signals,
                "authority_tier": tier,
                "authority_weight": auth_weight,
                "final_score": final_score,
                "tier_name": "distributor" if url_is_dist else "search_engine",
            }
            trace["candidates"].append({
                "url": url,
                "domain": urlparse(url).netloc,
                "identity_score": id_score,
                "identity_status": id_status,
                "identity_signals": id_signals,
                "authority_tier": tier,
                "authority_weight": auth_weight,
                "final_score": final_score,
                "accepted": id_status in ("VERIFIED", "POSSIBLE"),
                "source": "distributor" if url_is_dist else "search_engine",
            })

            if id_status in ("VERIFIED", "POSSIBLE"):
                if url_is_dist:
                    distributor_candidates.append(cand)
                else:
                    search_candidates.append(cand)

        if search_candidates:
            _RETRIEVAL_METRICS["search_provider_successes"] += 1
            trace["discovery_stage"] = "search_engine"
            search_candidates.sort(key=lambda c: c["final_score"], reverse=True)
            top_source = search_candidates[0]
            # Include distributor URLs as additional ref_urls
            dist_ref_urls = [c["source_url"] for c in distributor_candidates]
            top_source["ref_urls"] = [c["source_url"] for c in search_candidates[1:]] + dist_ref_urls
            top_source["trace"] = trace
            _RETRIEVAL_CACHE[cache_key] = top_source
            return top_source

        # Fix 3: No mfr source found — fall back to best distributor source
        # Distributor sources are still useful for ref_urls and attribute extraction.
        if distributor_candidates:
            _RETRIEVAL_METRICS["search_provider_successes"] += 1
            trace["discovery_stage"] = "distributor_fallback"
            distributor_candidates.sort(key=lambda c: c["final_score"], reverse=True)
            top_source = distributor_candidates[0]
            top_source["ref_urls"] = [c["source_url"] for c in distributor_candidates[1:]]
            top_source["trace"] = trace
            _RETRIEVAL_CACHE[cache_key] = top_source
            return top_source

    # -------------------------------------------------------------------------
    # STAGE 5: NO_SOURCE
    # -------------------------------------------------------------------------
    trace["discovery_stage"] = "no_source"
    _RETRIEVAL_CACHE[cache_key] = None
    return None


def get_retrieval_stats() -> dict:
    """Returns current retrieval coverage and discovery metrics."""
    return {
        "network_offline": _NETWORK_OFFLINE,
        "consecutive_fails": _CONSECUTIVE_NETWORK_FAILS,
        "total_search_attempts": _TOTAL_SEARCH_ATTEMPTS,
        "circuit_breaker_threshold": _CIRCUIT_BREAKER_THRESHOLD,
        "cache_entries": len(_RETRIEVAL_CACHE),
        "curated_entries": len(_MANIFEST),
        "provider_fails": dict(_PROVIDER_FAILS),
        "provider_disabled": dict(_PROVIDER_DISABLED),
        "active_providers": [p.__class__.__name__ for p in _SEARCH_PROVIDERS if not _PROVIDER_DISABLED.get(p.__class__.__name__, False)],
        "coverage_metrics": dict(_RETRIEVAL_METRICS),
    }


if __name__ == "__main__":
    test_cases = [
        ("565374", "Phillips Lighting", "565374 75W Led A19 Med 27k 4pk"),
        ("586875", "Phillips Lighting", "586875 60W Led A19 Med 27k 4pk"),
        ("45297BK", "Kichler Lighting", "45297BK Kichler Wall Lt"),
        ("65-1222", "Satco Prod Inc", "65-1222 1' Led Lt Multi CCT"),
        ("DCB518ASTS06G", "Freud Inc", 'DCB518ASTS06G Diablo 1/2"x18" - Sanding Belt 6pc'),
        ("UNKNOWN_PART_XYZ", "None", "Nonexistent item 1234"),
    ]
    for part, manuf, desc in test_cases:
        res = retrieve(part, manuf, desc)
        if res:
            print(f"[{res['identity_status']}] {part} -> {res['source_url']} (Score: {res['final_score']}, Tier {res['authority_tier']}, Stage: {res['trace']['discovery_stage']})")
        else:
            print(f"[NO_SOURCE] {part} -> None")
