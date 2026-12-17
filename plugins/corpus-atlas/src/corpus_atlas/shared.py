"""Opt-in, local cross-corpus content-addressed attachment cache.

Set CORPUS_ATLAS_SHARED_CACHE to an absolute private directory to enable.
Only opaque identifier hashes, content hashes and MIME types are persisted;
never corpus paths, titles, authors, URLs, credentials or source labels.
Attachment bytes themselves can be sensitive: use a trusted per-user directory.
This is not a mechanism for sharing documents with other users.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

MAX_BYTES = 200 * 1024 * 1024


def stable_id(paper):
    """Prefer DOI over preprint IDs; never conflate publication and preprint."""
    doi = str(paper.get('doi') or '').strip().lower()
    doi = re.sub(r'^https?://(?:dx\.)?doi\.org/', '', doi)
    if re.fullmatch(r'10\.\d{4,9}/[^\s?#]+', doi):
        return 'doi:' + doi
    arxiv = str(paper.get('arxiv') or '').strip()
    if re.fullmatch(r'(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?', arxiv):
        return 'arxiv:' + arxiv
    pmid = str(paper.get('pmid') or '')
    if re.fullmatch(r'[1-9]\d*', pmid):
        return 'pmid:' + pmid
    return None


def _atomic(path, body):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.write-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(body)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class SharedCache:
    def __init__(self, root):
        self.root = Path(root).expanduser()

    def _key(self, paper, role, attachment_id):
        identifier = stable_id(paper)
        if not identifier or not role or (role != 'main' and not attachment_id):
            return None
        raw = json.dumps([identifier, role, attachment_id], separators=(',', ':'))
        return hashlib.sha256(raw.encode()).hexdigest()

    def get(self, paper, role='main', *, attachment_id=''):
        key = self._key(paper, role, attachment_id)
        if key is None:
            return None
        try:
            meta = json.loads((self.root / 'index' / key).read_text())
            digest = meta['sha256']
            if not re.fullmatch(r'[a-f0-9]{64}', digest):
                return None
            path = self.root / 'objects' / digest[:2] / digest
            if path.stat().st_size > MAX_BYTES:
                return None
            body = path.read_bytes()
            if hashlib.sha256(body).hexdigest() != digest:
                return None
            return {'body': body, 'sha256': digest, 'content_type': meta['content_type']}
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def put(self, paper, role, body, content_type='', *, attachment_id=''):
        key = self._key(paper, role, attachment_id)
        if key is None or not body or len(body) > MAX_BYTES:
            return None
        digest = hashlib.sha256(body).hexdigest()
        # MIME only, no arbitrary server metadata or parameters.
        mime = content_type.split(';', 1)[0].strip().lower()
        if not re.fullmatch(r'[a-z0-9.+-]+/[a-z0-9.+-]+', mime):
            mime = 'application/octet-stream'
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            _atomic(self.root / 'objects' / digest[:2] / digest, body)
            _atomic(self.root / 'index' / key, json.dumps({'sha256': digest, 'content_type': mime}).encode())
            return digest
        except OSError:
            return None  # optional cache must never block retrieval


def configured_cache():
    value = os.environ.get('CORPUS_ATLAS_SHARED_CACHE', '').strip()
    if not value or not Path(value).expanduser().is_absolute():
        return None
    return SharedCache(value)
