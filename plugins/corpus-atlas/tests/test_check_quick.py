import hashlib
from corpus_atlas import fulltext as ft
from corpus_atlas.cli import connect, parser


def fixture(tmp_path):
    connection = connect(tmp_path / 'atlas.sqlite3')
    connection.execute("INSERT INTO papers (id,citation_key,title,created_at,updated_at) VALUES ('p','key','title','','')")
    body = b'%PDF-example'
    target = tmp_path / 'attachments' / 'a.pdf'
    target.parent.mkdir()
    target.write_bytes(body)
    connection.execute('INSERT INTO paper_files VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        ('f', 'p', 'main', 'attachments/a.pdf', 'https://example.org/a.pdf', 'test', 'cc-by', 'a.pdf', 'application/pdf', hashlib.sha256(body).hexdigest(), len(body), ''))
    return connection, target


def test_quick_checks_size_without_hashing(tmp_path, monkeypatch):
    connection, target = fixture(tmp_path)
    monkeypatch.setattr(ft, 'file_sha256', lambda path: (_ for _ in ()).throw(AssertionError('hashed')))
    assert ft.check(connection, tmp_path, None, False, quick=True)['ok'] == 1
    target.write_bytes(b'short')
    assert ft.check(connection, tmp_path, None, False, quick=True)['problems'][0]['problem'] == 'size-mismatch'


def test_check_rejects_external_attachment(tmp_path):
    connection, target = fixture(tmp_path)
    connection.execute("UPDATE paper_files SET local_file='../outside.pdf'")
    assert ft.check(connection, tmp_path, None, False)['problems'][0]['problem'] == 'unsafe-path'


def test_online_is_opt_in_and_exact(tmp_path, monkeypatch):
    connection, target = fixture(tmp_path)
    target.unlink()
    calls = []
    import io
    import socket
    class Reply(io.BytesIO):
        status = 200
        def geturl(self):
            return 'https://example.org/a.pdf'
    class Opener:
        def open(self, request, **kwargs):
            calls.append(request.full_url)
            return Reply(b'%PDF-example')
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('93.184.216.34', 443))])
    monkeypatch.setattr(ft.urllib.request, 'build_opener', lambda *args: Opener())
    assert ft.check(connection, tmp_path, None, False)['restore'] == []
    assert calls == []
    report = ft.check(connection, tmp_path, None, False, online=True)
    assert not target.exists()
    assert report['restore'][0]['applied'] is False
    ft.check(connection, tmp_path, None, True, online=True)
    assert target.read_bytes() == b'%PDF-example'


def test_online_rejects_private_url(tmp_path, monkeypatch):
    import socket
    connection, target = fixture(tmp_path)
    target.unlink()
    connection.execute("UPDATE paper_files SET source_url='https://127.0.0.1/file'")
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('127.0.0.1', 443))])
    monkeypatch.setattr(ft.urllib.request, 'build_opener', lambda *a: (_ for _ in ()).throw(AssertionError('network')))
    report = ft.check(connection, tmp_path, None, True, online=True)
    assert report['restore'][0]['applied'] is False
    assert 'error' in report['restore'][0]
    assert not target.exists()


def test_cli_quick_option():
    assert parser().parse_args(['paper', 'check', '/workspace', '--quick']).quick is True
