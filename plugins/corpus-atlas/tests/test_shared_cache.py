import hashlib

from corpus_atlas import fulltext as ft

PDF = b'%PDF-1.7\nshared attachment'


def test_reuses_before_resolving(tmp_path, monkeypatch):
    monkeypatch.setenv('CORPUS_ATLAS_SHARED_CACHE', str(tmp_path / 'shared'))
    calls = []
    def candidates(paper, email):
        calls.append(paper)
        yield {'url': 'https://example.org/p?token=secret', 'source': 'private source', 'license': 'cc-by'}
    monkeypatch.setattr(ft, 'iter_candidates', candidates)
    monkeypatch.setattr(ft, 'http_get', lambda *a, **kw: ft.Response(200, 'application/pdf', PDF, a[0]))
    assert ft.fetch_fulltext({'doi': '10.1234/example', 'title': 'private title'})['body'] == PDF
    assert ft.fetch_fulltext({'doi': '10.1234/example', 'title': 'different corpus'})['body'] == PDF
    assert len(calls) == 1
    contents = b''.join(p.read_bytes() for p in (tmp_path / 'shared').rglob('*') if p.is_file())
    assert b'secret' not in contents and b'private title' not in contents and b'private source' not in contents


def test_generic_attachment_dedup_integrity_and_scope(tmp_path):
    from corpus_atlas.shared import SharedCache
    cache = SharedCache(tmp_path / 'shared')
    paper = {'doi': '10.1234/example'}
    cache.put(paper, 'supplement', b'a,b\n1,2', 'text/csv', attachment_id='table-1')
    cache.put({'pmid': '123'}, 'supplement', b'a,b\n1,2', 'text/csv', attachment_id='table-2')
    assert len(list((cache.root / 'objects').rglob('*' + hashlib.sha256(b'a,b\n1,2').hexdigest()))) == 1
    assert cache.get(paper, 'main') is None
    assert cache.get(paper, 'supplement', attachment_id='table-2') is None
    assert cache.get(paper, 'supplement', attachment_id='table-1')['body'] == b'a,b\n1,2'
    obj = next(p for p in (cache.root / 'objects').rglob('*') if p.is_file())
    obj.write_bytes(b'corrupt')
    assert cache.get(paper, 'supplement', attachment_id='table-1') is None
    assert cache.put({'title': 'not stable'}, 'main', PDF, 'application/pdf') is None


def test_disabled_does_not_create_cache(tmp_path, monkeypatch):
    from corpus_atlas.shared import configured_cache
    monkeypatch.delenv('CORPUS_ATLAS_SHARED_CACHE', raising=False)
    assert configured_cache() is None
    assert not list(tmp_path.iterdir())


def test_accept_policy_cannot_be_bypassed(tmp_path, monkeypatch):
    from corpus_atlas.shared import SharedCache
    monkeypatch.setenv('CORPUS_ATLAS_SHARED_CACHE', str(tmp_path))
    SharedCache(tmp_path).put({'doi': '10.1234/x'}, 'main', PDF, 'application/pdf')
    monkeypatch.setattr(ft, 'iter_candidates', lambda *a: iter([]))
    assert ft.fetch_fulltext({'doi': '10.1234/x'}, accept=lambda c: False)['status'] == 'no-oa-candidate'


def test_batch_hit_skips_metadata_and_both_transports(tmp_path, monkeypatch, capsys):
    from test_fulltext import workspace
    from corpus_atlas.shared import SharedCache
    from corpus_atlas import library
    root = workspace(tmp_path, monkeypatch, capsys, [{'title': 'Shared', 'doi': '10.1234/shared'}])
    monkeypatch.setenv('CORPUS_ATLAS_SHARED_CACHE', str(tmp_path / 'shared'))
    SharedCache(tmp_path / 'shared').put({'doi': '10.1234/shared'}, 'main', PDF, 'application/pdf')
    def prefetch(dois, email):
        assert not dois
    monkeypatch.setattr(ft, 'prefetch_metadata', prefetch)
    def unexpected(*a, **kw):
        raise AssertionError('network transport must not run')
    monkeypatch.setattr(ft, '_aria2_outcomes', unexpected)
    monkeypatch.setattr(ft, '_python_outcomes', unexpected)
    from corpus_atlas import transport
    monkeypatch.setattr(transport, 'choose', lambda name: 'aria2')
    from corpus_atlas.cli import connect
    connection = connect(root / 'atlas.sqlite3')
    summary = ft.retrieve_all(connection, root, None, 1, transport='aria2')
    assert summary['downloaded'] == 1
    assert next((root / 'attachments').iterdir()).read_bytes() == PDF


def test_listed_supplement_reuses_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv('CORPUS_ATLAS_SHARED_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setattr(ft, 'europe_pmc_lookup', lambda *a: None)
    calls = []
    def download(*a):
        calls.append(a)
        return {'body': b'a,b\n1,2', 'url': a[0], 'source': a[1], 'license': a[2], 'name': a[3], 'content_type': 'text/csv'}
    monkeypatch.setattr(ft, '_fetch_supplement', download)
    paper = {'doi': '10.1234/supp', 'citation_key': 'local-key'}
    links = [{'url': 'https://example.org/table.csv'}]
    first = ft._supplement_job(paper, links, None, True, False)
    second = ft._supplement_job({**paper, 'citation_key': 'other-key'}, links, None, True, False)
    assert first['items'][0]['body'] == second['items'][0]['body']
    assert len(calls) == 1
