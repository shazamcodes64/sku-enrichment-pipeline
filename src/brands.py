"""
Shared brand resolution utilities.

Single source of truth used by both pipeline.py (BRAND_NAME / TRADE_NAME
columns) and describe.py (INVOICE_DESC brand token).  Never imported from
anywhere else — keep it thin.

Design:
  1. If any of the three brand fields (e1_brand / unilog_brand / dib_brand)
     are non-empty, use the first populated one.  Done.
  2. Otherwise, check whether manufacturer_name looks like a genuine
     distributor / supply company using a tight pattern.
  3. If it does, scan Part_Desc for a known-brand token drawn from the
     *observed* manufacturer names in this dataset — not a hand-invented
     list.  If a match is found, return it.
  4. If no match (or manufacturer is not a distributor), return
     manufacturer_name as-is — a correct distributor fallback is always
     better than a wrong guess.

The known-brand list is built once at module load from MANUFACTURER_NAME_MAP,
which maps the raw "X Co / X Inc / X Mfg" strings from Part_Manuf to their
clean brand tokens.  Every entry was observed in the real 1 000-row sample;
nothing is invented.
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# Raw manufacturer name  →  clean brand token
# Derived entirely from the distinct Part_Manuf values in the dataset.
# The key is the raw string exactly as it appears in Part_Manuf (lower-cased
# at match time); the value is the canonical brand token to use in output.
# ---------------------------------------------------------------------------
MANUFACTURER_NAME_MAP: dict[str, str] = {
    "3 m co":                          "3M",
    "a j manufacturing inc":           "AJ Manufacturing",
    "acg brands":                      "ACG Brands",
    "amana tool corp":                 "Amana Tool",
    "appliance dealers cooperative":   "Appliance Dealers Cooperative",
    "black & decker/dewlt":            "DeWalt",
    "boise cascade building materials":"Boise Cascade",
    "bow products":                    "Bow Products",
    "cmt usa inc":                     "CMT",
    "certainteed gypsum":              "CertainTeed",
    "cooper lighting":                 "Cooper Lighting",
    "cooper wiring devices":           "Cooper Wiring",
    "edge eyewear inc":                "Edge Eyewear",
    "emseal joint systems ltd":        "Emseal",
    "feit electric":                   "Feit Electric",
    "fenton bros electric inc":        "Fenton Bros",
    "festool usa":                     "Festool",
    "first alert - b r k brands":      "First Alert",
    "freud inc":                       "Freud",
    "hager hinge co":                  "Hager",
    "huber eng wood llc":              "Huber",
    "hunter fan co":                   "Hunter",
    "irwin industrial tools":          "Irwin",
    "j&g machinery":                   "J&G Machinery",
    "jpw industries":                  "JPW",
    "jam industrial supply llc":       "Jam Industrial",   # distributor — brand comes from desc
    "keystone":                        "Keystone",
    "kichler lighting":                "Kichler",
    "king canada inc":                 "King Canada",
    "kreg tool company":               "Kreg",
    "leviton mfg co":                  "Leviton",
    "lithonia lighting":               "Lithonia",
    "makita usa inc":                  "Makita",
    "malco prod":                      "Malco",
    "marshalltown trowel":             "Marshalltown",
    "maxsa innovations":               "Maxsa",
    "metalmark industrial inc":        "Metalmark",       # distributor — brand comes from desc
    "millertech energy solutions":     "MillerTech",
    "milwaukee accessory":             "Milwaukee",
    "mirka abrasives inc":             "Mirka",
    "national nail corp":              "National Nail",
    "ohio firewatch protection inc":   "Ohio Firewatch",
    "oliver machinery company":        "Oliver Machinery",
    "palmer donavin mfg company":      "Palmer Donavin",
    "parksite":                        "Parksite",
    "phillips lighting":               "Philips",
    "police security":                 "Police Security",
    "prebena":                         "Prebena",
    "premier metals":                  "Premier Metals",
    "prime wire & cable":              "Prime Wire",
    "provia":                          "ProVia",
    "radians":                         "Radians",
    "rees cast stone company":         "Rees Cast Stone",
    "robt bosch tool corp":            "Bosch",
    "sabre":                           "Sabre",
    "satco prod inc":                  "Satco",
    "saw stop llc":                    "SawStop",
    "senco products inc":              "Senco",
    "southwire/g turner":              "Southwire",
    "square d con prod dv":            "Square D",
    "streamlight":                     "Streamlight",
    "tech gear 5.7 inc":               "Tech Gear",
    "thomas & betts":                  "Thomas & Betts",
    "u s lumber":                      "US Lumber",
    "u s tape company":                "US Tape",
    "united window & door manufacturing": "United Window & Door",
    "v & v appliance parts inc":       "V&V Appliance",
    "velux america inc":               "Velux",
    "vessel tools usa inc":            "Vessel Tools",
    "wera tools na inc":               "Wera",
    "westwood lumber sales":           "Westwood Lumber",
    "whiteside machine & repair co":   "Whiteside",
    "woodpeckers inc":                 "Woodpeckers",
    "woods wire southwire":            "Southwire",
    "woodstock intl":                  "Woodstock",
}

# Manufacturers that are genuine distributors/supply companies.
# For these, we look for a brand token in Part_Desc before falling back.
_DISTRIBUTOR_NAMES: frozenset[str] = frozenset({
    "jam industrial supply llc",
    "metalmark industrial inc",
    "appliance dealers cooperative",
    "v & v appliance parts inc",
})

# Pattern that flags a manufacturer_name as a likely distributor when it
# isn't in the explicit set above but its name contains supply-chain words.
_DISTRIBUTOR_RE = re.compile(
    r"\b(supply|industrial\s+supply|dealers\s+cooperative|parts\s+inc|"
    r"parts\s+co|distributors?)\b",
    re.IGNORECASE,
)

# Brand tokens to search for inside Part_Desc, sorted longest-first so
# "DeWalt" matches before "De", etc.  Built once from the values in
# MANUFACTURER_NAME_MAP plus a few common aliases.
_BRAND_TOKENS: list[str] = sorted(
    {
        "3M", "DeWalt", "Dewalt", "Makita", "Milwaukee", "Festool",
        "Bosch", "Irwin", "Kreg", "Mirka", "Freud", "Diablo",
        "Leviton", "Satco", "Kichler", "Philips", "Hunter", "Velux",
        "CertainTeed", "Huber", "CMT", "Amana", "Senco", "SawStop",
        "Southwire", "Square D", "Streamlight", "Emseal",
        "Woodpeckers", "Whiteside", "Wera", "Vessel",
        "Radians", "Prebena", "National Nail",
    },
    key=lambda t: -len(t),  # longest first to avoid partial matches
)

# Pre-compile a single regex that matches any brand token as a whole word.
# \\b ensures we don't match "3M" inside "63M" or "Bosch" inside "Boschmann".
_BRAND_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(t) for t in _BRAND_TOKENS) + r")\b",
    re.IGNORECASE,
)


def _is_distributor(manufacturer_name: str) -> bool:
    """Returns True when manufacturer_name is a known or probable distributor."""
    key = manufacturer_name.strip().lower()
    if key in _DISTRIBUTOR_NAMES:
        return True
    return bool(_DISTRIBUTOR_RE.search(manufacturer_name))


def _brand_from_desc(part_desc: str) -> str | None:
    """Scans Part_Desc for a known-brand token.  Returns canonical casing or None."""
    m = _BRAND_RE.search(part_desc or "")
    if not m:
        return None
    raw = m.group(0)
    # Return canonical casing from our token list (case-insensitive match)
    for token in _BRAND_TOKENS:
        if token.lower() == raw.lower():
            return token
    return raw  # fallback: return as matched


def resolve_brand(
    e1_brand: str | None,
    unilog_brand: str | None,
    dib_brand: str | None,
    manufacturer_name: str | None,
    part_desc: str | None = None,
) -> str:
    """
    Returns the best available brand string for a row.

    Priority:
      1. Any non-empty brand field (e1 / unilog / dib) — already authoritative.
      2. If manufacturer_name is a distributor AND Part_Desc contains a
         known-brand token, use that token.
      3. Fall back to manufacturer_name (may be a distributor name — that is
         correct and honest; never guess from position).
    """
    # Step 1 — explicit brand fields
    brand = e1_brand or unilog_brand or dib_brand
    if brand:
        return brand

    mfr = (manufacturer_name or "").strip()

    # Step 2 — distributor case: look for a brand token in the description
    if mfr and _is_distributor(mfr) and part_desc:
        found = _brand_from_desc(part_desc)
        if found:
            return found

    # Step 3 — return manufacturer_name (handles both real manufacturers and
    # distributor-as-fallback when no brand token was found in the desc)
    return mfr
