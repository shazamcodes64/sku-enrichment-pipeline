"""
Shared data models for the SKU Enrichment Pipeline.

All pipeline stages import from here. These are the interface contracts
between the four team members' modules — agree on these before splitting.

Do NOT add stage-specific logic here. This file is models only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


# ---------------------------------------------------------------------------
# CleanRow — output of ingest.py
# ---------------------------------------------------------------------------

@dataclass
class CleanRow:
    """
    A sanitised input row with placeholder brand values removed and the
    manufacturer code parsed out of Part_Manuf.

    Fields are never mutated after construction.
    mfg_part_num and part_desc are always non-empty stripped strings.
    All brand/manufacturer fields may be None.
    """
    mfg_part_num: str           # stripped, never None or empty
    part_desc: str              # stripped, never None or empty
    e1_brand: str | None        # None if placeholder ("-- Unbranded --") or empty
    unilog_brand: str | None    # None if placeholder or empty
    dib_brand: str | None       # None if placeholder or empty
    manufacturer_name: str | None   # text before the parenthesis in Part_Manuf, or None
    manufacturer_code: str | None   # alphanumeric code inside parenthesis, e.g. "5831"


# ---------------------------------------------------------------------------
# Attribute — core data contract for extracted product characteristics
# ---------------------------------------------------------------------------

@dataclass
class Attribute:
    """
    A single extracted product characteristic with complete provenance.

    Status flags:
        VERIFIED            — value confirmed with direct source evidence, exportable
        EXTRACTED_FROM_INPUT — value parsed deterministically from input Part_Desc, exportable
        REVIEW_REQUIRED     — value ambiguous or unverified evidence, NOT exported
        NOT_FOUND           — value not present in text/source, NOT exported
        NOT_APPLICABLE      — attribute does not apply to this category, NOT exported

    is_exportable is True when status is VERIFIED or EXTRACTED_FROM_INPUT and value is not None.
    """
    label: str                              # e.g. "Wattage", "Color Temperature"
    value: str | None                       # plain numeric or text, no unit (e.g. "75" not "75 W")
    uom: str | None = None                  # unit abbreviation (e.g. "W", "K", "lm") or None
    confidence: Literal["High", "Medium", "Low"] | float = "Low"
    evidence_note: str = ""                 # source description / URL for the review UI
    evidence_text: str | None = None        # exact snippet/quote extracted from evidence source
    source_url: str | None = None           # URL of the source providing this attribute
    status: Literal["VERIFIED", "EXTRACTED_FROM_INPUT", "REVIEW_REQUIRED", "NOT_FOUND", "NOT_APPLICABLE"] = "NOT_FOUND"
    extraction_method: Literal["deterministic_part_desc", "deterministic_source", "llm_source", "manual_override"] = "deterministic_part_desc"
    is_exportable: bool = False             # Export gatekeeper for Unilog CSV
    is_novel_value: bool = False            # True if value is not in our known LOV — flag for review UI

    @property
    def state(self) -> Literal["FOUND", "BLANK"]:
        """Backward compatibility for existing state checks."""
        return "FOUND" if (self.value is not None and self.is_exportable) else "BLANK"

    def __post_init__(self) -> None:
        # Normalize numeric confidence or categorical
        if isinstance(self.confidence, str):
            if self.confidence not in ("High", "Medium", "Low"):
                raise ValueError(f"Attribute '{self.label}': invalid confidence {self.confidence!r}")
            if self.value is None and self.confidence in ("High", "Medium"):
                raise ValueError(
                    f"Attribute '{self.label}': BLANK state (value=None) requires "
                    f"confidence='Low', got {self.confidence!r}."
                )
        elif isinstance(self.confidence, (int, float)):
            if not (0.0 <= self.confidence <= 1.0):
                raise ValueError(f"Attribute '{self.label}': numeric confidence must be between 0.0 and 1.0")

        # Set default status/exportability if defaults were passed
        if self.value is not None and self.status == "NOT_FOUND":
            # Default: if value present but status not set, mark as EXTRACTED_FROM_INPUT
            self.status = "EXTRACTED_FROM_INPUT"
            self.is_exportable = True
        elif self.value is not None and self.status in ("VERIFIED", "EXTRACTED_FROM_INPUT"):
            self.is_exportable = True
        elif self.value is not None and self.status == "REVIEW_REQUIRED":
            self.is_exportable = False
        elif self.value is None:
            self.is_exportable = False
            if self.status in ("VERIFIED", "EXTRACTED_FROM_INPUT"):
                self.status = "NOT_FOUND"


# ---------------------------------------------------------------------------
# Classification — output of classify.py
# ---------------------------------------------------------------------------

@dataclass
class Classification:
    """
    Taxonomy assignment for a single input row.

    When found=True, dept/cls/fine/classpath are all populated.
    When found=False, all four fields are empty string "" (NOT "UNKNOWN").
    The ground truth uses blank cells for unclassified items.

    Classpath format: single ">" delimiter, no spaces.
    Example: "Lighting & Ceiling Fans>Light Bulbs>LED Bulbs"
    """
    dept: str       # e.g. "Lighting & Ceiling Fans" or ""
    cls: str        # e.g. "Light Bulbs" or ""
    fine: str       # e.g. "LED Bulbs" or ""
    classpath: str  # e.g. "Lighting & Ceiling Fans>Light Bulbs>LED Bulbs" or ""
    found: bool     # True when at least one keyword/shape signal was matched


# ---------------------------------------------------------------------------
# EnrichedRow — output of enrich.py
# ---------------------------------------------------------------------------

@dataclass
class EnrichedRow:
    """
    The fully enriched record for a single input row, ready for output assembly.
    """
    mfg_part_num: str
    part_desc: str
    mfr_url: str | None = None          # None if no manufacturer source was retrieved
    ref_urls: list[str] = field(default_factory=list)   # up to 5 entries
    attributes: list[Attribute] = field(default_factory=list)  # extracted attributes
    marketing_description: str | None = None  # from manufacturer page only — never generated
    item_features: list[str] = field(default_factory=list)  # from manufacturer page only
    upc: str | None = None       # extracted product/UPC code from manufacturer evidence
    ean: str | None = None       # extracted EAN code from manufacturer evidence
    gtin: str | None = None      # extracted GTIN code from manufacturer evidence
    source_identity_score: float = 0.0
    source_status: Literal["VERIFIED", "POSSIBLE", "REJECTED", "NO_SOURCE"] = "NO_SOURCE"


# ---------------------------------------------------------------------------
# Convenience factory helpers (used by enrich.py)
# ---------------------------------------------------------------------------

def make_found_attr(
    label: str,
    value: str,
    uom: str | None = None,
    confidence: Literal["High", "Medium", "Low"] | float = "High",
    evidence_note: str = "",
    evidence_text: str | None = None,
    source_url: str | None = None,
    status: Literal["VERIFIED", "EXTRACTED_FROM_INPUT", "REVIEW_REQUIRED"] = "VERIFIED",
    extraction_method: Literal["deterministic_part_desc", "deterministic_source", "llm_source", "manual_override"] = "deterministic_part_desc",
    is_novel_value: bool = False,
) -> Attribute:
    """Create a verified/exportable Attribute with full provenance."""
    if not value:
        raise ValueError(f"make_found_attr called with empty value for label '{label}'")
    is_exp = status in ("VERIFIED", "EXTRACTED_FROM_INPUT")
    return Attribute(
        label=label,
        value=value,
        uom=uom,
        confidence=confidence,
        evidence_note=evidence_note or (source_url or "Part_Desc"),
        evidence_text=evidence_text,
        source_url=source_url,
        status=status,
        extraction_method=extraction_method,
        is_exportable=is_exp,
        is_novel_value=is_novel_value,
    )


def make_blank_attr(
    label: str,
    evidence_note: str = "not in Part_Desc",
    status: Literal["NOT_FOUND", "NOT_APPLICABLE", "REVIEW_REQUIRED"] = "NOT_FOUND",
) -> Attribute:
    """Create a non-exportable BLANK Attribute with Low confidence."""
    return Attribute(
        label=label,
        value=None,
        uom=None,
        confidence="Low",
        evidence_note=evidence_note,
        status=status,
        is_exportable=False,
    )


# ---------------------------------------------------------------------------
# Fixed attribute label order (used by enrich.py and pipeline.py)
# ---------------------------------------------------------------------------

ATTRIBUTE_LABELS: list[str] = [
    "Wattage",
    "Color Temperature",
    "Pack Quantity",
    "Base Type",
    "Lumens",
    "Rated Life",
    "Dimmable",
]
