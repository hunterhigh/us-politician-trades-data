"""Read the ruled 278-T scan using the original page's cell boundaries."""
from bisect import bisect_right
import re
from .oge_reports import parse_table_rows
from .whitehouse_278t import MIN_OCR_ROW_CONFIDENCE, _ocr_type


def _lines(gray, length):
    import cv2
    import numpy as np
    # Isolate straight table rules for geometry only. OCR always sees the original.
    mask = cv2.morphologyEx((gray < 160).astype('uint8'), cv2.MORPH_OPEN,
                            np.ones((1, length), np.uint8))
    return cv2.connectedComponentsWithStats(mask)[2][1:].tolist()


def grid(page):
    import numpy as np
    image = page.to_image(resolution=216).original.convert('L')
    gray = np.asarray(image)
    return boundaries(_lines(gray, 130), _lines(gray.T, 92), *image.size)


def boundaries(horizontal, vertical, width, height):
    def centers(lines, span):
        return sorted((y + h / 2) / 3 for x, y, w, h, _ in lines
                      if w > span and y > 0 and h < 24)
    x = centers(vertical, height / 4)
    y = centers(horizontal, width * 2 / 3)
    if len(x) != 7 or len(y) < 3:
        return None
    # The tall six-column heading separates the report title and the transaction body.
    header = [i for i in range(1, len(y)) if y[i] - y[i-1] > 25]
    if len(header) != 1:
        return None
    rows = y[header[0]:]
    if len(rows) < 2 or any(not 8 <= b-a <= 25 for a,b in zip(rows,rows[1:])):
        return None
    return x, rows


def read_cells(words, x, y):
    lines = [[] for _ in y[1:]]
    for w in words:
        row = bisect_right(y, (w['top'] + w['bottom']) / 2) - 1
        if 0 <= row < len(lines):
            lines[row].append(w)
    result = []
    for line in lines:
        cells = [[] for _ in range(6)]
        confidences = []
        for w in sorted(line, key=lambda w:w['x0']):
            col = bisect_right(x, (w['x0'] + w['x1']) / 2) - 1
            text = w['text']
            if not 0 <= col < 6 or text == '|':
                continue
            joined = re.fullmatch(r'(?i)(yes|no)\|?(\$[\d,]+)', text)
            if joined and col in (4, 5):
                cells[4].append(joined[1])
                cells[5].append(joined[2])
                confidences.append(w['ocr_confidence'])
            else:
                cells[col].append(text)
                if col in (1, 2, 3, 5):
                    confidences.append(w['ocr_confidence'])
        values = [' '.join(c).strip('| ') for c in cells]
        values[2] = _ocr_type(values[2])
        confidence = round(sum(confidences)/len(confidences), 2) if confidences else 0.
        result.append((values,confidence))
    return result


def cover_profile(sha, url, document_id):
    """Exact-source cover readings, independent of the OCR parser choice."""
    from datetime import datetime
    import hashlib
    import json
    from pathlib import Path

    observations = Path(__file__).resolve().parents[2] / 'data/source_observations/whitehouse_278t.json'
    entry = json.loads(observations.read_bytes()).get(sha)
    if not entry or entry['document_url'] != url or document_id != 'wh-url:' + hashlib.sha256(url.encode()).hexdigest()[:24]:
        return None
    raw = entry['link_label'].split()[-1]
    day = datetime.strptime(raw, '%m.%d.%y').date().isoformat()
    if day != entry['signature_date']:
        return None
    source = {'source_url': url, 'source_sha256': sha}
    identity = {**source, 'pdf_filer_name': entry['pdf_filer_name'],
                'pdf_position_title': entry['pdf_position_title'], 'page_number': 1,
                'agency_basis': 'exact_sha_official_disclosure_catalog_alias'}
    date_evidence = {**source, 'basis': 'exact_sha_official_disclosure_link_label',
                     'raw': raw, 'normalized': day, 'page_sha256': entry['page_sha256'],
                     'label': entry['link_label'], 'signature_date_raw': entry['signature_date_raw'],
                     'page_number': 1}
    return {'source_profile': {**entry, 'report_date': day}, 'person': {'id': entry['person_id']},
            'oge_copy_url': entry['oge_copy_url'],
            'header': {**source, 'document_id': document_id, 'page_count': entry['page_count'],
                       'filed_at': day, 'signature_method': 'official_disclosure_date_source_bound',
                       'filing_date_evidence': date_evidence, 'filer_identity_evidence': identity,
                       'pdf_filer_name': entry['pdf_filer_name'], 'pdf_position_title': entry['pdf_position_title'],
                       'pdf_agency_label': None}}


def _verification_copy(root, source):
    import hashlib
    import json
    from .oge import OgeCatalogError

    digest, doc_id = source['oge_copy_sha256'], source['oge_copy_id']
    rel = f'oge/reports/{doc_id}/{digest}.pdf'
    path = root / rel
    receipt = json.loads(path.with_suffix('.json').read_bytes())
    if (receipt['document_url'] != source['oge_copy_url'] or receipt['document_id'] != doc_id
            or receipt['sha256'] != digest or receipt['archive_path'] != rel
            or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
        raise OgeCatalogError('Unverified companion scan')
    return path


def _descriptions(page, start, count):
    # The embedded layer can veto an OCR result, never supply a missing field.
    edges = grid(page)
    if not edges or len(edges[1]) != count + 1:
        return {}
    x, y = edges
    slots = [([], []) for _ in range(count)]
    for word in sorted(page.extract_words(), key=lambda w: w['x0']):
        i = bisect_right(y, (word['top'] + word['bottom']) / 2) - 1
        j = bisect_right(x, (word['x0'] + word['x1']) / 2) - 1
        if 0 <= i < count and j in (0, 1):
            slots[i][j].append(word['text'])
    return {i: ' '.join(name) for i, (number, name) in enumerate(slots, start)
            if number == [str(i)] and name}


def _read_row(page, ordinal, top, first, second, sha, filed, verification):
    cells, score = first
    other, second_score = second
    confidence = min(score, second_score)
    accepted, rejected = parse_table_rows([(page, cells)], source_sha=sha)
    reasons = []
    if not accepted and not rejected:
        # No transaction fields can be asserted for an unreadable physical slot.
        import hashlib
        key = hashlib.sha256(f'{sha}|{page}|{ordinal}'.encode()).hexdigest()[:24]
        row = {'extraction_id': 'oge-278t:' + key, 'page_number': page, 'row_number': None,
               'cells': cells}
        reasons.append('observed_row_relation_unresolved')
    else:
        row = (accepted or rejected)[0]
        reasons.extend(row.get('reasons', []))
    if cells[0] != str(ordinal):
        reasons.append('row_number_invalid')
    if cells != other:
        reasons.append('observed_row_relation_unresolved')
    if confidence < MIN_OCR_ROW_CONFIDENCE:
        reasons.append('ocr_row_confidence_below_threshold')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.,& /()%-]*', cells[1]):
        reasons.append('description_reading_unresolved')
    if verification == cells[1]:
        row['confirmed_description'] = verification
    if not re.fullmatch(r'\d{1,2}/\d{1,2}/20\d\d', cells[3]):
        reasons.append('transaction_date_invalid')
    if cells[4].lower() not in ('yes', 'no'):
        reasons.append('observed_row_relation_unresolved')
    if not re.fullmatch(r'\$[0-9,]+ - \$[0-9,]+', cells[5]):
        reasons.append('amount_range_unsupported')
    if row.get('transaction_date') and row['transaction_date'] > filed:
        reasons.append('transaction_after_official_report_date')
    row.update(geometry_row_index=ordinal, geometry_top=top, ocr_raw_cells=cells,
               ocr_confidence=confidence, secondary_ocr_cells=other)
    if reasons:
        row['reasons'] = sorted(set(reasons))
    return row


def extract_ruled_scan(path, metadata, evidence_root):
    import pdfplumber
    from .whitehouse_disclosures import parse_disclosure_index
    from .whitehouse_278t import EXTRACTION_SCHEMA, RULED_PARSER_VERSION, ocr_pdf_pages
    from .oge import OgeCatalogError

    sha = metadata['sha256']
    profile = cover_profile(sha, metadata['document_url'], metadata['document_id'])
    if not profile:
        raise OgeCatalogError('White House scan has no verified cover and listing date')
    source = profile['source_profile']
    page_path = evidence_root / 'whitehouse/disclosures/pages' / (source['page_sha256'] + '.html')
    index = parse_disclosure_index(page_path.read_bytes())
    if (index['page_sha256'] != metadata['page_sha256'] or
            any(source[k] != metadata[k] for k in ('link_label', 'page_sha256')) or
            not any(r['document_url'] == source['document_url'] and r['link_label'] == source['link_label']
                    and r['document_type_from_label'] == '278t' for r in index['reports'])):
        raise OgeCatalogError('White House scan differs from official listing')
    rows = []
    companion = _verification_copy(evidence_root, source)
    with pdfplumber.open(path) as doc, pdfplumber.open(companion) as copy:
        if len(doc.pages) != source['page_count'] or len(copy.pages) != len(doc.pages):
            raise OgeCatalogError('White House scan differs from verified cover')
        # These reviewed forms end in a Summary of Contents, following the final numbered row.
        for page in doc.pages[1:-1]:
            edges = grid(page)
            if not edges:
                raise OgeCatalogError('White House scanned table boundaries unresolved')
            readings = []
            for dpi in (200, 300):
                pages, engine = ocr_pdf_pages(doc, resolution=dpi, page_numbers=[page.page_number])
                readings.append(read_cells(pages[0].extract_words(), *edges))
            names = _descriptions(copy.pages[page.page_number - 1], len(rows) + 1, len(edges[1]) - 1)
            for top, a, b in zip(edges[1][:-1], *readings, strict=True):
                ordinal = len(rows) + 1
                rows.append(_read_row(page.page_number, ordinal, top, a, b, sha, source['report_date'],
                                      names.get(ordinal)))
    if len(rows) != source['last_row']:
        raise OgeCatalogError('White House scanned table count differs from verified final row')
    return {**profile['header'], 'schema_version': EXTRACTION_SCHEMA, 'source_id': 'oge',
            'parser_version': RULED_PARSER_VERSION, 'filer_name': metadata['filer_name_from_label'],
            'description_verification': {'url': source['oge_copy_url'], 'sha256': source['oge_copy_sha256']},
            'amended_label': metadata['link_label'], 'document_reasons': [], 'evidence_complete': True,
            'extraction_method': 'tesseract_ocr_geometry', 'ocr_engine': engine,
            'source_row_count': len(rows), 'transactions': [r for r in rows if not r.get('reasons')],
            'quarantined': [r for r in rows if r.get('reasons')]}
