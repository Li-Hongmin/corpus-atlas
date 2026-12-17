from urllib.parse import parse_qs, urlsplit

from corpus_atlas import scholarly
from corpus_atlas.cli import parser


def test_datacite_mapping(monkeypatch):
    def fetch(url):
        assert urlsplit(url).netloc == 'api.datacite.org'
        assert parse_qs(urlsplit(url).query)['query'] == ['a & b']
        return {'data': [{'attributes': {'doi': '10.1234/test', 'titles': [{'title': 'Dataset'}],
                'creators': [{'name': 'Ada'}], 'publicationYear': 2026,
                'descriptions': [{'descriptionType': 'Abstract', 'description': 'Summary'}],
                'relatedIdentifiers': [{'relationType': 'References', 'relatedIdentifier': '10.1234/ref'}]}}]}
    monkeypatch.setattr(scholarly, 'request_json', fetch)
    row, = scholarly.discover('a & b', 'datacite', 1)
    assert row['title'] == 'Dataset'
    assert row['authors'] == ['Ada']
    assert row['abstract'] == 'Summary'
    assert row['references'] == ['10.1234/ref']
    assert row['metadata_source'] == 'DataCite'


def test_pubmed_search_summary(monkeypatch):
    calls = []
    def fetch(url):
        calls.append(url)
        if 'esearch.fcgi' in url:
            assert parse_qs(urlsplit(url).query)['term'] == ['a & b']
            return {'esearchresult': {'idlist': ['123']}}
        assert 'esummary.fcgi' in url
        return {'result': {'uids': ['123'], '123': {'title': 'Clinical trial',
                'authors': [{'name': 'Ada A'}], 'pubdate': '2025 Dec',
                'fulljournalname': 'Medicine', 'articleids': [{'idtype': 'doi', 'value': '10.1/test'}]}}}
    monkeypatch.setattr(scholarly, 'request_json', fetch)
    row, = scholarly.discover('a & b', 'pubmed', 1)
    assert row['pmid'] == '123'
    assert row['year'] == 2025
    assert row['doi'] == '10.1/test'
    assert row['authors'] == ['Ada A']
    assert row['url'] == 'https://pubmed.ncbi.nlm.nih.gov/123/'
    assert len(calls) == 2


def test_pubmed_empty_skips_summary(monkeypatch):
    calls = []
    def fetch(url):
        calls.append(url)
        return {'esearchresult': {'idlist': []}}
    monkeypatch.setattr(scholarly, 'request_json', fetch)
    assert scholarly.discover('missing', 'pubmed', 5) == []
    assert len(calls) == 1


def test_aixiv_mapping(monkeypatch):
    def fetch(url):
        assert urlsplit(url).netloc == 'aixiv.online'
        assert parse_qs(urlsplit(url).query) == {'q': ['a & b'], 'limit': ['1']}
        return {'papers': [{'aixiv_id': '2612.00001', 'title': 'Proof', 'authors': ['Ada'],
                           'published': '2026-12-01', 'abstract': 'Claim',
                           'url': 'https://aixiv.online/abs/2612.00001', 'withdrawn': True,
                           'reproduction_status': 'unverified'}]}
    monkeypatch.setattr(scholarly, 'request_json', fetch)
    row, = scholarly.discover('a & b', 'aixiv', 1)
    assert row['year'] == 2026
    assert row['aixiv_id'] == '2612.00001'
    assert row['withdrawn'] is True
    assert row['reproduction_status'] == 'unverified'
    assert 'arxiv' not in row


def test_provider_choices():
    for provider in ('datacite', 'pubmed', 'aixiv'):
        args = parser().parse_args(['paper', 'discover', '.', '--query', 'test', '--provider', provider])
        assert args.provider == provider


def test_empty_providers(monkeypatch):
    monkeypatch.setattr(scholarly, 'request_json', lambda url: {})
    for provider in ('datacite', 'pubmed', 'aixiv'):
        assert scholarly.discover('missing', provider, 1) == []


def test_pubmed_api_error(monkeypatch):
    import pytest
    monkeypatch.setattr(scholarly, 'request_json', lambda url: {'error': 'API rate limit exceeded'})
    with pytest.raises(ValueError, match='PubMed search error'):
        scholarly.discover('test', 'pubmed', 1)


def test_transport_errors_propagate(monkeypatch):
    import pytest
    from urllib.error import HTTPError
    def fail(url):
        raise HTTPError(url, 503, 'Unavailable', {}, None)
    monkeypatch.setattr(scholarly, 'request_json', fail)
    for provider in ('datacite', 'pubmed', 'aixiv'):
        with pytest.raises(HTTPError):
            scholarly.discover('test', provider, 1)


def test_unknown_provider_rejected():
    import pytest
    with pytest.raises(ValueError, match='provider'):
        scholarly.discover('test', 'typo', 1)