"""
Standalone Verification & Diagnostics Suite for Source Retrieval,
Multi-Signal Identity Validation, and Attribute Provenance.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))

from models import Attribute, EnrichedRow, make_found_attr, make_blank_attr, CleanRow
from retrieve import validate_source_identity, compute_source_authority_weight, is_allowed_source_url, retrieve
from enrich import enrich, _validate_evidence_in_source
from pipeline import build_output_row, load_real_headers, run


class TestSourceSearchAndProvenance(unittest.TestCase):

    def test_domain_filtering(self):
        """Marketplace domains must be blocked; official and industrial domains allowed."""
        self.assertFalse(is_allowed_source_url('https://www.amazon.com/dp/B0719CHL8G'))
        self.assertFalse(is_allowed_source_url('https://www.ebay.com/itm/123456'))
        self.assertFalse(is_allowed_source_url('https://www.homedepot.com/p/12345'))
        self.assertTrue(is_allowed_source_url('https://www.usa.lighting.philips.com/consumer/p/12345'))
        self.assertTrue(is_allowed_source_url('https://www.satco.com/products/65-1222'))

    def test_source_authority_ranking(self):
        """Manufacturer site (Tier 1) > PDF (Tier 2) > Distributor (Tier 3) > Other (Tier 4)."""
        t1, w1 = compute_source_authority_weight('https://www.satco.com/products/65-1222', 'Satco Prod Inc')
        self.assertEqual(t1, 1)
        self.assertEqual(w1, 1.00)

        t2, w2 = compute_source_authority_weight('https://distributor.com/docs/spec-sheet.pdf', 'Satco Prod Inc')
        self.assertEqual(t2, 2)
        self.assertEqual(w2, 0.95)

        t3, w3 = compute_source_authority_weight('https://www.taytools.com/3m-775l-sanding-disc', '3M')
        self.assertEqual(t3, 3)
        self.assertEqual(w3, 0.80)

    def test_identity_validation_scoring(self):
        """Exact MPN + Brand + Desc overlap gives >= 0.85 (VERIFIED)."""
        text_match = 'Official Philips lighting product. Part number 565374 75W LED bulb A19 medium base 2700K.'
        score, status = validate_source_identity('565374', 'Phillips Lighting', '565374 75W Led A19 Med 27k 4pk', text_match)
        self.assertGreaterEqual(score, 0.85)
        self.assertEqual(status, 'VERIFIED')

        # Irrelevant page must be REJECTED (< 0.60)
        text_irrelevant = 'Lawn mowers and garden hoses on discount sale.'
        score_irr, status_irr = validate_source_identity('565374', 'Phillips Lighting', '565374 75W Led A19 Med 27k 4pk', text_irrelevant)
        self.assertLess(score_irr, 0.60)
        self.assertEqual(status_irr, 'REJECTED')

    def test_llm_evidence_validation(self):
        """Evidence string must exist in source text to be verified."""
        source_text = 'This A19 lamp delivers 1100 lumens of soft white light with a rated life of 15,000 hours.'
        self.assertTrue(_validate_evidence_in_source('1100 lumens', source_text))
        self.assertTrue(_validate_evidence_in_source('delivers 1100 lumens of soft white light', source_text))
        self.assertFalse(_validate_evidence_in_source('delivers 3000 lumens ultra high output', source_text))

    def test_export_gatekeeper(self):
        """Only attributes with is_exportable=True and non-None values appear in delivery columns."""
        clean_row = CleanRow('565374', '565374 75W Led A19 Med 27k 4pk', None, None, None, 'Phillips Lighting', '5831')
        headers = load_real_headers()
        out = build_output_row(clean_row, headers)

        self.assertEqual(out.get('ATTRIBUTE_LABEL 1'), 'Wattage')
        self.assertEqual(out.get('ATTRIBUTE_VALUE 1'), '75')
        self.assertEqual(out.get('ATTRIBUTE_UOM 1'), 'W')
        self.assertTrue(out.get('MFR URL', '').startswith('https://'))

    def test_end_to_end_metrics(self):
        """Full pipeline execution produces dynamic, verified metrics."""
        metrics = run('sample_data/input_slice.csv', 'output_demo.csv', limit=10)
        self.assertEqual(metrics['total_processed'], 10)
        self.assertGreater(metrics['taxonomy_classified'], 0)
        self.assertGreater(metrics['attributes_exported_total'], 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
