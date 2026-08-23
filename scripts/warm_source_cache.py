"""
Batch Cache Warming Utility

Uses the exact same retrieve.py and validate_source_identity logic to warm
the local curated sources cache for batch catalogs.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from ingest import load_and_clean
from retrieve import retrieve, CURATED_DIR, MANIFEST_PATH, is_allowed_source_url, has_usable_spec_content

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger('warm_cache')


def prune_stub_entries(manifest: dict) -> dict:
    """
    Remove manifest entries whose cached source text is a stub page
    (title-only SPA shells, redirect notices) or whose file is missing.
    Returns the cleaned manifest; pruned files are deleted so the warm loop
    re-discovers proper sources for those SKUs.
    """
    pruned = []
    for mpn in list(manifest.keys()):
        entry = manifest[mpn]
        source_file = entry.get('source_file')
        file_path = os.path.join(CURATED_DIR, source_file) if source_file else None
        text = None
        if file_path and os.path.exists(file_path):
            try:
                with open(file_path, encoding='utf-8') as f:
                    text = f.read()
            except Exception as e:
                logger.warning('Could not read %s: %s', file_path, e)
        if not has_usable_spec_content(text):
            if file_path and os.path.exists(file_path):
                os.remove(file_path)
            del manifest[mpn]
            pruned.append(mpn)

    if pruned:
        logger.info('Pruned %d stub/empty cache entries: %s', len(pruned), ', '.join(pruned))
        with open(MANIFEST_PATH, 'w', encoding='utf-8') as f:
            json.dump(manifest, f, indent=2)
    else:
        logger.info('No stub cache entries found — nothing to prune.')
    return manifest


def warm_cache(input_path: str, limit: int | None = None, delay_sec: float = 1.0, prune: bool = False) -> None:
    rows = load_and_clean(input_path)
    if limit is not None:
        rows = rows[:limit]

    logger.info('Starting batch cache warming for %d SKUs from %s', len(rows), input_path)
    os.makedirs(CURATED_DIR, exist_ok=True)

    manifest = {}
    if os.path.exists(MANIFEST_PATH):
        try:
            with open(MANIFEST_PATH, encoding='utf-8') as f:
                manifest = json.load(f)
        except Exception as e:
            logger.warning('Could not load existing manifest: %s', e)

    if prune:
        manifest = prune_stub_entries(manifest)

    cached_count = 0
    new_verified_count = 0

    for i, r in enumerate(rows, 1):
        mpn = r.mfg_part_num
        if mpn in manifest:
            logger.info('[%d/%d] %s already cached in manifest -> skipping', i, len(rows), mpn)
            cached_count += 1
            continue

        logger.info('[%d/%d] Discovering official source for %s (%s)...', i, len(rows), mpn, r.manufacturer_name)
        source = retrieve(mpn, r.manufacturer_name, r.part_desc)

        if source and source.get('identity_status') == 'VERIFIED':
            url = source['source_url']
            text = source['source_text']
            safe_filename = f"{mpn.replace('/', '_').replace(' ', '_')}_source.txt"
            file_path = os.path.join(CURATED_DIR, safe_filename)

            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(text)

            manifest[mpn] = {
                'source_file': safe_filename,
                'source_url': url,
                'identity_score': source.get('identity_score', 1.0),
                'authority_tier': source.get('authority_tier', 1),
            }
            new_verified_count += 1
            logger.info('  -> VERIFIED & SAVED: %s (Score: %.2f)', url, source.get('identity_score', 1.0))
        elif source and source.get('identity_status') == 'POSSIBLE':
            logger.info('  -> QUARANTINED (POSSIBLE): %s scored %.2f (not saved to auto-manifest)', source['source_url'], source.get('identity_score', 0.0))
        else:
            logger.info('  -> NO_SOURCE / REJECTED')

        time.sleep(delay_sec)

    with open(MANIFEST_PATH, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, indent=2)

    logger.info('Cache warming complete: %d already cached, %d newly verified, total manifest entries: %d', cached_count, new_verified_count, len(manifest))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', default='sample_data/input_slice.csv')
    parser.add_argument('--limit', type=int, default=None)
    parser.add_argument('--delay', type=float, default=1.0)
    parser.add_argument('--prune', action='store_true',
                        help='remove stub/empty cached sources before warming so they are re-discovered')
    args = parser.parse_args()
    warm_cache(args.input, args.limit, args.delay, prune=args.prune)
