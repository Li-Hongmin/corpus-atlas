"""Locate candidate PDF pages, not proof of a claim."""
import json
import re
import subprocess
import unicodedata
from pathlib import Path


def normalize(text):
    text = unicodedata.normalize('NFKC', text).casefold()
    return ' '.join(re.sub(r'(?<=\w)-\r?\n(?=\w)', '', text).split())


def hits(text, phrase):
    needle = normalize(phrase)
    for page, body in enumerate(text.split('\f'), 1):
        if needle and needle in normalize(body):
            yield page


def locate(args):
    pdf = str(Path(args.pdf).resolve(strict=True))
    if not normalize(args.phrase) or any(n < 1 for n in args.ocr):
        raise SystemExit('Supply a nonempty phrase and positive PDF page numbers.')
    try:
        pages = set()
        for mode in ([], ['-raw']):
            text = subprocess.check_output(['pdftotext', *mode, pdf, '-'], timeout=90)
            pages.update(hits(text.decode('utf8', 'replace'), args.phrase))
        scanned = []
        for n in sorted(set(args.ocr)):
            image = subprocess.check_output(['pdftoppm', '-singlefile', '-scale-to', '2600',
                                             '-f', str(n), '-l', str(n), pdf], timeout=45)
            text = subprocess.check_output(['tesseract', 'stdin', 'stdout', '-l', args.lang],
                                           input=image, timeout=90)
            if next(hits(text.decode('utf8', 'replace'), args.phrase), None):
                scanned.append(n)
        print(json.dumps({'pdf_pages': sorted(pages), 'ocr_pages': scanned}))
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f'PDF lookup failed (requires Poppler; OCR requires Tesseract): {exc}') from exc
