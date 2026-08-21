"""
Stage 2 — Taxonomy Classification (Person A)

Maps raw SKU part descriptions to standard retail taxonomy hierarchies.
Priority:
  1. 'strip' -> Lighting & Ceiling Fans>Light Fixtures>LED Strip Lights
  2. 'led' or standard bulb shape -> Lighting & Ceiling Fans>Light Bulbs>LED Bulbs
  3. 'flor', 'sodium', 'halogen', 'lamp', 'bulb', 'highbay', 'downlight', 'pendant' -> Lighting & Ceiling Fans>Light Bulbs>Light Bulbs
  4. No match -> all fields "", found=False (NOT "UNKNOWN")

Classpath uses single '>' delimiter with no spaces around it.
"""

from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(__file__))

from models import CleanRow, Classification

BULB_SHAPE_RE = re.compile(
    r"\b(A19|A15|A21|ST19|ST21|MR16|R20|R14|PAR20|PAR30|PAR38|BR30|BR40|G25|G16.5|T12|T9|T8|T5|ED28)\b",
    re.IGNORECASE,
)

STRIP_RE = re.compile(r"\b(?:strip|tape\s*l(?:igh)?t|under[\s-]?cabinet)\b", re.IGNORECASE)
LED_RE = re.compile(r"\bled\b", re.IGNORECASE)


def classify(row: CleanRow) -> Classification:
    """
    Classify a CleanRow into Dept > Class > Fine taxonomy.
    Covers Lighting & Ceiling Fans, Hardware & Tools (Abrasives, Saws, Power Tools),
    Appliances, Building Materials, and Electrical.
    Returns Classification with found=False and empty strings when unrecognized.
    """
    desc = row.part_desc or ""

    # ---------------------------------------------------------
    # 1. Lighting & Ceiling Fans
    # ---------------------------------------------------------
    # Ceiling Fans
    if re.search(r"\b(?:ceiling\s*fan|fan)\b", desc, re.IGNORECASE) and not re.search(r"\b(?:hoodie|jacket|vest)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Ceiling Fans", "Indoor Ceiling Fans"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    # Fixtures
    if STRIP_RE.search(desc):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "LED Strip Lights"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:pendant\s*l(?:igh)?t|pendant)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Pendant Lights"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:chandelier\s*l(?:igh)?t|chandelier)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Chandeliers"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:bath\s*l(?:igh)?t|vanity\s*l(?:igh)?t)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Bath & Vanity Lights"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:wall\s*l(?:igh)?t|wall\s*sconce|sconce)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Wall Lights & Sconces"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:ceiling\s*l(?:igh)?t|flush\s*mount)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Ceiling Lights"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:down\s*l(?:igh)?t|downlight|recessed\s*l(?:igh)?t)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Recessed & Downlights"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:highbay|high\s*bay|shop\s*light|wrap\s*l(?:igh)?t)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Commercial & Highbay Lights"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:post\s*l(?:igh)?t|ext\s*wall\s*l(?:igh)?t)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Lighting & Ceiling Fans", "Light Fixtures", "Outdoor Lighting"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    # Light bulbs by technology
    is_abrasive_or_tool = bool(re.search(r"\b(?:blade|disc|belt|wheel|grinder|decking|rail|tape)\b", desc, re.IGNORECASE))
    if not is_abrasive_or_tool:
        dept = "Lighting & Ceiling Fans"
        cls = "Light Bulbs"

        # 1. Fluorescent
        if re.search(r"\b(?:flor|fluorescent|cfl|circline)\b", desc, re.IGNORECASE):
            fine = "Fluorescent Bulbs"
            return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

        # 2. Incandescent (stand-alone inc, incan, incandescent — not part of company suffix 'Inc.')
        if re.search(r"(?<![A-Za-z0-9])(?:incan|incandescent)\b|\binc\b(?!\s*[\.\,\(])", desc, re.IGNORECASE):
            fine = "Incandescent Bulbs"
            return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

        # 3. Halogen / Xenon
        if re.search(r"\b(?:halogen|xenon)\b", desc, re.IGNORECASE):
            fine = "Halogen & Specialty Bulbs"
            return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

        # 4. Sodium / HID
        if re.search(r"\b(?:sodium|hid|metal\s*halide|hps)\b", desc, re.IGNORECASE):
            fine = "Sodium & HID Bulbs"
            return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

        # 5. LED
        if LED_RE.search(desc):
            fine = "LED Bulbs"
            return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

        # 6. Bulb shape or generic bulb without specific technology indicated -> Light Bulbs
        if BULB_SHAPE_RE.search(desc) or re.search(r"\b(?:lamp|bulb)\b", desc, re.IGNORECASE):
            fine = "Light Bulbs"
            return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    # ---------------------------------------------------------
    # 2. Hardware & Tools: Abrasives, Cutting & Power Tools
    # ---------------------------------------------------------
    if re.search(r"\b(?:sanding\s*belt|sanding\s*sponge)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Abrasives", "Sanding Belts"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:cut[\s-]?off\s*disc|cut[\s-]?off\s*wheel|cut\s*and\s*grind|cut\s*off)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Abrasives", "Cut-Off Wheels"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:grinding\s*wheel|grind\s*disc)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Abrasives", "Grinding Wheels"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:stikit|cubitron|hiolit|abranet|sanding\s*disc|film\s*disc|abrasive\s*disc|\b\d+[\"\'x\d\s-]*p\d{2,3}\b)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Abrasives", "Sanding Discs & Sheets"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:saw\s*blade|planer\s*blade|carbide\s*blade|blade\s*\d+pc|blade)\b", desc, re.IGNORECASE) and not re.search(r"\b(?:fan)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Saw Blades & Cutting", "Saw Blades"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:angle\s*grinder|grinder)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Power Tools", "Angle Grinders"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:rotary\s*tool|dremel)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Power Tools", "Rotary Tools"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:heated\s*hoodie|heated\s*jacket|heated\s*gear|heated\s*vest)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Workwear & Apparel", "Heated Gear"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:voltage\s*detector|pressure\s*gauge|tape\s*measure|level)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Measuring & Layout", "Testing & Measurement"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:drill\s*bit|phillips\s*bit|insert\s*bit|bit\s*\d+pk|fastener\s*bit)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Hardware & Tools", "Power Tool Accessories", "Bits & Accessories"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    # ---------------------------------------------------------
    # 3. Appliances
    # ---------------------------------------------------------
    if re.search(r"\b(?:dishwasher)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Appliances", "Kitchen Appliances", "Built-In Dishwashers"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:fridge|refrigerator|freezer)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Appliances", "Kitchen Appliances", "Refrigerators"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:wall\s*oven|cooktop|range|oven)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Appliances", "Kitchen Appliances", "Ovens & Ranges"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:coffee\s*maker|microwave)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Appliances", "Kitchen Appliances", "Small Appliances"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:dryer|washer|laundry\s*center)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Appliances", "Laundry Appliances", "Washers & Dryers"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    # ---------------------------------------------------------
    # 4. Building Materials
    # ---------------------------------------------------------
    if re.search(r"\b(?:decking|azek|trex)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Building Materials", "Decking & Railing", "Composite & PVC Decking"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:rail\s*kit|t-rail|baluster|finyline|gate\s*sq|post\s*sleeve)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Building Materials", "Decking & Railing", "Railing Systems"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:eaveguard|ice\s*guard|roofing|underlayment|mortar)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Building Materials", "Roofing & Weatherproofing", "Underlayment & Barriers"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    # ---------------------------------------------------------
    # 5. Electrical
    # ---------------------------------------------------------
    if re.search(r"\b(?:cat5e|cat6|wire|cable|cord)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Electrical", "Wire & Cable", "Data & Building Wire"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    if re.search(r"\b(?:switch|outlet|receptacle|wall\s*plate|dimmer)\b", desc, re.IGNORECASE):
        dept, cls, fine = "Electrical", "Wiring Devices", "Switches & Outlets"
        return Classification(dept=dept, cls=cls, fine=fine, classpath=f"{dept}>{cls}>{fine}", found=True)

    # Priority 6: No match -> all empty strings, found=False
    return Classification(
        dept="",
        cls="",
        fine="",
        classpath="",
        found=False,
    )


if __name__ == "__main__":
    from ingest import load_and_clean

    rows = load_and_clean("sample_data/input_slice.csv")
    found_count = 0
    for r in rows:
        c = classify(r)
        if c.found:
            found_count += 1
    print(f"Classified {found_count}/{len(rows)} rows ({100*found_count/len(rows):.1f}%)")
    for r in rows[:5]:
        c = classify(r)
        print(f"  {r.mfg_part_num} | {r.part_desc} -> {c.classpath} [found={c.found}]")
