"""Read scanned White House 278-T forms into review only; nothing here is published."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re

from unison_snapshot.scan_278t_form import READER_VERSION, is_scanned, read_scanned_form
from unison_snapshot.whitehouse_disclosures import read_archived_pdf

STATUS_SCHEMA = 'whitehouse-278t-scan-form-status/v1'


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')), encoding='utf-8')


def _latest_date(metadata: dict) -> date:
    """No trade can be later than the day the official file appeared. This is not a filing date."""
    modified = metadata.get('headers', {}).get('last-modified')
    return parsedate_to_datetime(modified).date() if modified else date.fromisoformat(metadata['retrieved_at'][:10])


def trusted_words(review_root: Path, scanned_documents: set[str]) -> Counter:
    """Words from names in current candidates, except those read from these same scans."""
    words = Counter()
    for path in sorted((review_root / 'candidates/sources').glob('*-current.json')):
        candidate = json.loads(path.read_text(encoding='utf-8'))
        for row in [*candidate.get('transactions', []), *candidate.get('reported_holdings', [])]:
            if row.get('filing_id') not in scanned_documents:
                words.update(set(re.findall(r"[A-Z0-9&'./%-]+", (row.get('asset_name') or '').upper())))
    return words


def run(evidence_root: Path, review_root: Path, *, page_limit: int) -> dict:
    scans = []
    for path in sorted((evidence_root / 'whitehouse/disclosures/reports').glob('*/*.json')):
        metadata = json.loads(path.read_text(encoding='utf-8'))
        if metadata.get('document_type_from_label') != '278t':
            continue
        pdf = read_archived_pdf(evidence_root, metadata)
        pages = is_scanned(pdf)
        if pages:
            scans.append((metadata, pages))
    words = trusted_words(review_root, {metadata['document_id'] for metadata, _ in scans})
    used, pending, reports = 0, 0, []
    for metadata, pages in scans:
        target = (review_root / 'whitehouse/scan_forms' / metadata['document_id'].removeprefix('wh-url:') /
                  metadata['sha256'] / (READER_VERSION.replace('/', '-') + '.json'))
        if not target.is_file():
            if used and used + pages > page_limit:
                pending += 1
                continue
            used += pages
            result = read_scanned_form(read_archived_pdf(evidence_root, metadata),
                                       latest_date=_latest_date(metadata), trusted_words=words)
            _write(target, {**(result or {'reader_version': READER_VERSION, 'source_sha256': metadata['sha256'],
                                          'rows': [], 'numbering_complete': False}),
                            'form_recognized': result is not None, 'document_id': metadata['document_id'],
                            'source_url': metadata['document_url']})
        value = json.loads(target.read_text(encoding='utf-8'))
        reasons = Counter(reason for row in value['rows'] for reason in row['reasons'])
        reports.append({'document_id': metadata['document_id'], 'link_label': metadata.get('link_label'),
                        'form_recognized': value['form_recognized'], 'numbering_complete': value['numbering_complete'],
                        'row_count': len(value['rows']), 'complete_row_count': sum(not r['reasons'] for r in value['rows']),
                        'reasons': dict(sorted(reasons.items()))})
        print(json.dumps(reports[-1], ensure_ascii=False), flush=True)
    status = {'schema_version': STATUS_SCHEMA, 'reader_version': READER_VERSION, 'pending_count': pending,
              'reports': reports}
    _write(review_root / 'whitehouse/scan-forms-current.json', status)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-root', type=Path, required=True)
    parser.add_argument('--review-root', type=Path, required=True)
    parser.add_argument('--page-limit', type=int, default=400)
    args = parser.parse_args(argv)
    run(args.evidence_root, args.review_root, page_limit=args.page_limit)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
