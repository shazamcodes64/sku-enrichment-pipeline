"""
Stage 6 — Description Building  (Person B)

Generates the four description fields from FOUND attributes only.
BLANK attributes are silently omitted — no placeholder text is ever inserted.

Lighting-specific formats (derived from the Frigidaire/Whirlpool ground truth
structure and adapted for the Lighting category attributes):

  INVOICE_DESC: "LED BULB 75W E26 4PK"          ALL CAPS, ≤40 chars
  MOBILE_DESC:  "Philips, LED Bulb, 75 W, 2700 K, E26, 4-Pack"
  SHORT_DESC:   "Philips 565374 LED Bulb, 75 W, E26 Base, 2700 K, 800 lm, 4-Pack"
  LONG_DESC1:   "Philips LED Bulb, 75 W, 2700 K, 800 lm, 11000 h, E26 Base, 4-Pack, Dimmable"

All four values are always str (never None).
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from models import Attribute, EnrichedRow


import re

# ---------------------------------------------------------------------------
# Helper: look up a FOUND attribute value by label
# ---------------------------------------------------------------------------

def _found(attributes: list[Attribute], label: str) -> str | None:
    """Return the value of the first FOUND attribute whose label matches, or None."""
    for a in attributes:
        if a.label == label and a.value is not None:
            return a.value
    return None


def _found_uom(attributes: list[Attribute], label: str) -> str | None:
    """Return the UOM of the first FOUND attribute whose label matches, or None."""
    for a in attributes:
        if a.label == label and a.value is not None:
            return a.uom
    return None


def _with_uom(value: str, uom: str | None = None) -> str:
    """Format value+uom with one space: '75 W', '2700 K'."""
    if uom:
        return f"{value} {uom}".strip()
    return value.strip()


def _extract_product_noun(desc: str, mpn: str = "") -> str:
    """
    Dynamically identifies the standard product noun from the cleansed description.
    Never hardcodes 'LED Bulb' for non-lighting items.
    """
    d = desc or ""

    # Lighting & Fans
    if re.search(r"\b(?:ceiling\s*fan|fan)\b", d, re.IGNORECASE) and not re.search(r"\b(?:hoodie|jacket|vest)\b", d, re.IGNORECASE):
        return "Ceiling Fan"
    if re.search(r"\b(?:strip|tape\s*l(?:igh)?t|under[\s-]?cabinet)\b", d, re.IGNORECASE):
        return "LED Strip Light"
    if re.search(r"\b(?:pendant\s*l(?:igh)?t|pendant)\b", d, re.IGNORECASE):
        return "Pendant Light"
    if re.search(r"\b(?:chandelier\s*l(?:igh)?t|chandelier)\b", d, re.IGNORECASE):
        return "Chandelier"
    if re.search(r"\b(?:bath\s*l(?:igh)?t|vanity\s*l(?:igh)?t)\b", d, re.IGNORECASE):
        return "Bath Light"
    if re.search(r"\b(?:wall\s*l(?:igh)?t|wall\s*sconce|sconce)\b", d, re.IGNORECASE):
        return "Wall Light"
    if re.search(r"\b(?:ceiling\s*l(?:igh)?t|flush\s*mount)\b", d, re.IGNORECASE):
        return "Ceiling Light"
    if re.search(r"\b(?:down\s*l(?:igh)?t|downlight|recessed\s*l(?:igh)?t)\b", d, re.IGNORECASE):
        return "Downlight"
    if re.search(r"\b(?:highbay|high\s*bay|shop\s*light|wrap\s*l(?:igh)?t)\b", d, re.IGNORECASE):
        return "Highbay Light"
    if re.search(r"\b(?:post\s*l(?:igh)?t|ext\s*wall\s*l(?:igh)?t)\b", d, re.IGNORECASE):
        return "Outdoor Light"

    # Bulbs by technology
    is_abrasive_or_tool = bool(re.search(r"\b(?:blade|disc|belt|wheel|grinder|decking|rail|tape)\b", d, re.IGNORECASE))
    if not is_abrasive_or_tool:
        if re.search(r"\b(?:flor|fluorescent|cfl|circline)\b", d, re.IGNORECASE):
            return "Fluorescent Bulb"
        if re.search(r"(?<![A-Za-z0-9])(?:incan|incandescent)\b|\binc\b(?!\s*[\.\,\(])", d, re.IGNORECASE):
            return "Incandescent Bulb"
        if re.search(r"\b(?:halogen|xenon)\b", d, re.IGNORECASE):
            return "Halogen Bulb"
        if re.search(r"\b(?:sodium|hid|metal\s*halide|hps)\b", d, re.IGNORECASE):
            return "Sodium Bulb"
        if re.search(r"\bled\b", d, re.IGNORECASE):
            return "LED Bulb"
        if re.search(r"\b(?:lamp|bulb|a19|a15|a21|st19|mr16|r20|par20|par30|par38|br30|br40|g25|t8|t12|t9|t5)\b", d, re.IGNORECASE):
            return "Light Bulb"

    # Abrasives & Tools
    if re.search(r"\b(?:sanding\s*belt|sanding\s*sponge)\b", d, re.IGNORECASE):
        return "Sanding Belt"
    if re.search(r"\b(?:cut[\s-]?off\s*disc|cut[\s-]?off\s*wheel|cut\s*off)\b", d, re.IGNORECASE):
        return "Cut-Off Disc"
    if re.search(r"\b(?:grinding\s*wheel|grind\s*disc)\b", d, re.IGNORECASE):
        return "Grinding Wheel"
    if re.search(r"\b(?:stikit|cubitron|hiolit|abranet|sanding\s*disc|film\s*disc)\b", d, re.IGNORECASE):
        return "Sanding Disc"
    if re.search(r"\b(?:saw\s*blade|planer\s*blade|carbide\s*blade|blade)\b", d, re.IGNORECASE):
        return "Saw Blade"
    if re.search(r"\b(?:angle\s*grinder|grinder)\b", d, re.IGNORECASE):
        return "Angle Grinder"
    if re.search(r"\b(?:rotary\s*tool|dremel)\b", d, re.IGNORECASE):
        return "Rotary Tool"
    if re.search(r"\b(?:heated\s*hoodie|heated\s*jacket|heated\s*gear)\b", d, re.IGNORECASE):
        return "Heated Gear"

    # Appliances
    if re.search(r"\b(?:dishwasher)\b", d, re.IGNORECASE):
        return "Dishwasher"
    if re.search(r"\b(?:fridge|refrigerator)\b", d, re.IGNORECASE):
        return "Refrigerator"
    if re.search(r"\b(?:wall\s*oven|cooktop|range|oven)\b", d, re.IGNORECASE):
        return "Wall Oven"
    if re.search(r"\b(?:dryer)\b", d, re.IGNORECASE):
        return "Dryer"
    if re.search(r"\b(?:washer|laundry\s*center)\b", d, re.IGNORECASE):
        return "Washer"
    if re.search(r"\b(?:coffee\s*maker)\b", d, re.IGNORECASE):
        return "Coffee Maker"
    if re.search(r"\b(?:microwave)\b", d, re.IGNORECASE):
        return "Microwave"

    # Building Materials & Electrical
    if re.search(r"\b(?:decking|azek|trex)\b", d, re.IGNORECASE):
        return "Decking"
    if re.search(r"\b(?:rail\s*kit|t-rail|baluster|finyline)\b", d, re.IGNORECASE):
        return "Railing Kit"
    if re.search(r"\b(?:cat5e|cat6|wire|cable)\b", d, re.IGNORECASE):
        return "Wire & Cable"

    # Fallback: clean snippet from desc without leading MPN
    cleaned = d
    if mpn and cleaned.lower().startswith(mpn.lower()):
        cleaned = cleaned[len(mpn):].lstrip(' -:_/,"')
    return cleaned.strip() or "Product"


DIM_RE = re.compile(
    r'(?<![A-Za-z0-9])(\d+(?:[/-]\d+)?\"?\s*x\s*\d+(?:[/-]\d+)?\"?(?:\s*x\s*\d+(?:[/-]\d+)?\"?)?|\d+(?:-\d+/\d+|\.\d+|/\d+)?\"|\d+\'(?:x\d+\')?)',
    re.IGNORECASE,
)
GRIT_RE = re.compile(r"\b(P\d{2,4})\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# INVOICE_DESC — ALL CAPS, ≤40 chars
# ---------------------------------------------------------------------------

def build_invoice_desc(enriched: EnrichedRow, manufacturer_name: str | None) -> str:
    """
    ALL CAPS, at most 40 characters.
    Incorporates: Product Noun, Wattage/Dimensions, Base/Grit, Pack Quantity.
    Truncates to the last full word within 40 chars.
    """
    attrs = enriched.attributes
    desc = enriched.part_desc
    noun = _extract_product_noun(desc, enriched.mfg_part_num)

    wattage  = _found(attrs, "Wattage")
    base     = _found(attrs, "Base Type")
    pack     = _found(attrs, "Pack Quantity")
    watt_uom = _found_uom(attrs, "Wattage")

    bulb_nouns = {"LED Bulb", "Fluorescent Bulb", "Incandescent Bulb", "Halogen Bulb", "Sodium Bulb", "Light Bulb"}
    if noun in bulb_nouns:
        parts = [noun.upper()]
        if wattage:
            parts.append(f"{wattage}{watt_uom or 'W'}")
        if base:
            parts.append(base)
        if pack:
            parts.append(f"{pack}PK")
        result = " ".join(parts).upper()
        if len(result) > 40:
            short_noun = noun.replace("Incandescent", "INC").replace("Fluorescent", "FLOR").upper()
            parts[0] = short_noun
            result = " ".join(parts).upper()
    else:
        # Non-bulb product: use clean title summary.
        # manufacturer_name is already the resolved brand (callers pass
        # resolve_brand() output, not the raw Part_Manuf string), so use
        # it directly rather than taking a positional first-word token.
        brand = (manufacturer_name or "").strip()
        parts = []
        if brand:
            # Use first word of the resolved brand as the short invoice token
            # e.g. "Freud" -> "FREUD", "3M" -> "3M", "Kichler" -> "KICHLER"
            # This is now always the real brand, never "JAM" from a distributor.
            parts.append(brand.split()[0])
        parts.append(noun)

        # Append key specs if found in description
        dim_match = DIM_RE.search(desc)
        if dim_match:
            parts.append(dim_match.group(1).replace('"', 'IN'))
        grit_match = GRIT_RE.search(desc)
        if grit_match:
            parts.append(grit_match.group(1))
        if pack:
            parts.append(f"{pack}PK")

        result = " ".join(parts).upper()

    # Truncate to last full word within 40 chars
    if len(result) > 40:
        truncated = result[:40]
        last_space = truncated.rfind(" ")
        result = truncated[:last_space] if last_space > 0 else truncated

    return result


# ---------------------------------------------------------------------------
# MOBILE_DESC — brand-led, sentence case, ~60-80 chars
# ---------------------------------------------------------------------------

def build_mobile_desc(enriched: EnrichedRow, manufacturer_name: str | None) -> str:
    """
    Brand-led, sentence case.
    Starts with manufacturer_name, followed by product noun, then FOUND attributes.
    """
    attrs  = enriched.attributes
    brand  = (manufacturer_name or "").strip() or "Unknown Brand"
    desc   = enriched.part_desc
    noun   = _extract_product_noun(desc, enriched.mfg_part_num)

    wattage = _found(attrs, "Wattage")
    cct     = _found(attrs, "Color Temperature")
    base    = _found(attrs, "Base Type")
    pack    = _found(attrs, "Pack Quantity")
    w_uom   = _found_uom(attrs, "Wattage")
    c_uom   = _found_uom(attrs, "Color Temperature")

    parts = [brand, noun]
    if wattage is not None:
        parts.append(_with_uom(wattage, w_uom or "W"))
    if cct is not None:
        parts.append(_with_uom(cct, c_uom or "K"))
    if base is not None:
        parts.append(base)

    # Check non-lighting specs from desc
    if noun != "LED Bulb":
        dim_match = DIM_RE.search(desc)
        if dim_match:
            d_val = dim_match.group(1)
            if d_val and d_val not in parts:
                parts.append(d_val)
        grit_match = GRIT_RE.search(desc)
        if grit_match:
            g_val = grit_match.group(1)
            if g_val and g_val.upper() not in parts:
                parts.append(g_val.upper())

    if pack is not None:
        parts.append(f"{pack}-Pack")

    return ", ".join(parts)


# ---------------------------------------------------------------------------
# SHORT_DESC — title/product-name style
# ---------------------------------------------------------------------------

def build_short_desc(enriched: EnrichedRow, manufacturer_name: str | None) -> str:
    """
    Title/product-name style with brand, MPN, and key FOUND attributes.
    """
    attrs  = enriched.attributes
    brand  = (manufacturer_name or "").strip() or "Unknown Brand"
    mpn    = enriched.mfg_part_num
    desc   = enriched.part_desc
    noun   = _extract_product_noun(desc, mpn)

    wattage = _found(attrs, "Wattage")
    base    = _found(attrs, "Base Type")
    cct     = _found(attrs, "Color Temperature")
    lumens  = _found(attrs, "Lumens")
    pack    = _found(attrs, "Pack Quantity")
    w_uom   = _found_uom(attrs, "Wattage")
    c_uom   = _found_uom(attrs, "Color Temperature")
    lm_uom  = _found_uom(attrs, "Lumens")

    # Headline: e.g. "Philips 565374 LED Bulb" or "Freud Inc DCB518ASTS06G Sanding Belt"
    headline = f"{brand} {mpn} {noun}"
    specs = []

    if wattage:
        specs.append(_with_uom(wattage, w_uom or "W"))
    if base:
        specs.append(f"{base} Base")
    if cct:
        specs.append(_with_uom(cct, c_uom or "K"))
    if lumens:
        specs.append(_with_uom(lumens, lm_uom or "lm"))

    if noun != "LED Bulb":
        dim_match = DIM_RE.search(desc)
        if dim_match:
            specs.append(dim_match.group(1))
        grit_match = GRIT_RE.search(desc)
        if grit_match:
            specs.append(grit_match.group(1).upper())

    if pack:
        specs.append(f"{pack}-Pack")

    if specs:
        return headline + ", " + ", ".join(specs)
    return headline


# ---------------------------------------------------------------------------
# LONG_DESC1 — full spec list
# ---------------------------------------------------------------------------

def build_long_desc(enriched: EnrichedRow, manufacturer_name: str | None) -> str:
    """
    Full comma-separated specification string.
    BLANK attributes are silently omitted (no placeholders).
    """
    attrs  = enriched.attributes
    brand  = (manufacturer_name or "").strip() or "Unknown Brand"
    desc   = enriched.part_desc
    noun   = _extract_product_noun(desc, enriched.mfg_part_num)

    # Build ordered spec list
    spec_order = [
        ("Wattage",           _found_uom(attrs, "Wattage")           or "W"),
        ("Color Temperature", _found_uom(attrs, "Color Temperature") or "K"),
        ("Lumens",            _found_uom(attrs, "Lumens")            or "lm"),
        ("Rated Life",        _found_uom(attrs, "Rated Life")        or "h"),
        ("Base Type",         None),
        ("Pack Quantity",     None),
        ("Dimmable",          None),
    ]

    bits = [f"{brand} {noun}"]

    for label, uom in spec_order:
        val = _found(attrs, label)
        if val is None:
            continue
        if label == "Base Type":
            bits.append(f"{val} Base")
        elif label == "Pack Quantity":
            bits.append(f"{val}-Pack")
        elif label == "Dimmable":
            bits.append("Dimmable")
        else:
            bits.append(_with_uom(val, uom))

    if noun != "LED Bulb":
        dim_match = DIM_RE.search(desc)
        if dim_match:
            d_val = dim_match.group(1)
            if d_val and d_val not in bits:
                bits.append(d_val)
        grit_match = GRIT_RE.search(desc)
        if grit_match:
            g_val = grit_match.group(1)
            if g_val and g_val.upper() not in bits:
                bits.append(g_val.upper())

    # If nothing was found beyond the brand prefix, return brand + noun
    if len(bits) == 1:
        return f"{brand} {noun}"

    return ", ".join(bits)


# ---------------------------------------------------------------------------
# build_all — single call returns all five descriptions
# ---------------------------------------------------------------------------

def build_all(enriched: EnrichedRow, manufacturer_name: str | None) -> dict[str, str]:
    """
    Returns a dict with exactly five keys:
        INVOICE_DESC, MOBILE_DESC, SHORT_DESC, LONG_DESC1, RETAIL_DESC
    All values are str (never None).
    """
    attrs  = enriched.attributes
    brand  = (manufacturer_name or "").strip() or "Unknown Brand"
    desc   = enriched.part_desc
    noun   = _extract_product_noun(desc, enriched.mfg_part_num)

    wattage = _found(attrs, "Wattage")
    cct     = _found(attrs, "Color Temperature")
    base    = _found(attrs, "Base Type")
    pack    = _found(attrs, "Pack Quantity")
    lumens  = _found(attrs, "Lumens")
    w_uom   = _found_uom(attrs, "Wattage")
    c_uom   = _found_uom(attrs, "Color Temperature")
    lm_uom  = _found_uom(attrs, "Lumens")

    retail_parts = [f"{brand} {noun}"]
    if wattage is not None:
        retail_parts.append(_with_uom(wattage, w_uom or "W"))
    if cct is not None:
        retail_parts.append(_with_uom(cct, c_uom or "K"))
    if base is not None:
        retail_parts.append(f"{base} Base")
    if lumens is not None:
        retail_parts.append(_with_uom(lumens, lm_uom or "lm"))

    # Include non-lighting dimensions/grit if present
    if noun != "LED Bulb":
        dim_match = DIM_RE.search(desc)
        if dim_match:
            d_val = dim_match.group(1)
            if d_val and d_val not in retail_parts:
                retail_parts.append(d_val)
        grit_match = GRIT_RE.search(desc)
        if grit_match:
            g_val = grit_match.group(1)
            if g_val and g_val.upper() not in retail_parts:
                retail_parts.append(g_val.upper())

    if pack is not None:
        retail_parts.append(f"{pack}-Pack")

    retail_desc = ", ".join(retail_parts) if len(retail_parts) > 1 else f"{brand} {noun}"

    return {
        "INVOICE_DESC": build_invoice_desc(enriched, manufacturer_name),
        "MOBILE_DESC":  build_mobile_desc(enriched, manufacturer_name),
        "SHORT_DESC":   build_short_desc(enriched, manufacturer_name),
        "LONG_DESC1":   build_long_desc(enriched, manufacturer_name),
        "RETAIL_DESC":  retail_desc,
    }


# ---------------------------------------------------------------------------
# Quick smoke test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import os as _os
    _os.environ.pop("XAI_API_KEY", None)

    from models import CleanRow

    try:
        from ingest import load_and_clean
        from enrich import enrich
        rows = {r.mfg_part_num: r for r in load_and_clean("sample_data/input_slice.csv")}
    except ImportError:
        from enrich import enrich
        rows = {
            "565374": CleanRow("565374", "565374 75W Led A19 Med 27k 4pk",
                               None, None, None, "Phillips Lighting", "5831"),
        }

    for part_num in ["565374", "586875"]:
        if part_num not in rows:
            continue
        raw_row  = rows[part_num]
        enriched = enrich(raw_row)
        descs    = build_all(enriched, raw_row.manufacturer_name)

        print(f"\n{part_num} | {raw_row.part_desc}")
        for key, val in descs.items():
            print(f"  {key} ({len(val)} chars): {val}")
