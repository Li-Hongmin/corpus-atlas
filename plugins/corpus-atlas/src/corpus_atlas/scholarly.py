from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .urls import sanitize_obj, sanitize_url
from .yamlio import YAMLError, load_yaml


USER_AGENT = "Mozilla/5.0 (compatible; CorpusAtlas/0.3; +https://github.com/Li-Hongmin/corpus-atlas)"


def current_time() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_doi(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text or None


def normalize_arxiv(value: Any) -> str | None:
    text = str(value or "").strip()
    text = re.sub(r"^(?:arxiv:|https?://arxiv.org/(?:abs|pdf)/)", "", text, flags=re.I)
    return re.sub(r"\.pdf$", "", text) or None


def normalized_title(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def authors_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        result = []
        for author in value:
            if isinstance(author, dict):
                result.append(author.get("name") or " ".join(filter(None, [author.get("given"), author.get("family")])))
            else:
                result.append(str(author))
        return [item.strip() for item in result if item and item.strip()]
    return [item.strip() for item in re.split(r"\s*;\s*|\s+and\s+", str(value)) if item.strip()]


TITLE_KEY_STOPWORDS = {"a", "an", "and", "for", "from", "in", "of", "on", "the", "to", "toward", "towards", "using", "via",
                       "with", "no", "title", "untitled", "pdf", "unknown"}
NAME_PARTICLES = {"van", "von", "de", "der", "den", "da", "di", "del", "la", "le", "du", "dos", "das"}


def ascii_slug(value: Any, limit: int = 64, fallback: str = "record") -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return (slug or fallback)[:limit].rstrip("-")


def first_family_name(authors: list[str]) -> str:
    if not authors:
        return "unknown"
    first = authors[0].strip()
    if "," in first:
        return first.split(",", 1)[0]
    parts = first.split()
    return parts[-1] if parts else "unknown"


def citation_key(record: dict[str, Any]) -> str:
    """Google Scholar-style key: <family><year><first title keyword>; no year -> omitted;
    unknown author -> two keywords. Matches common Google Scholar BibTeX keys."""
    authors = authors_list(record.get("authors") or record.get("author"))
    author = ascii_slug(first_family_name(authors), 24, "unknown").replace("-", "")
    match = re.search(r"(?:1[5-9]|20)\d{2}", str(record.get("year") or ""))
    year = match.group(0) if match else ""
    words = [w for w in ascii_slug(record.get("title"), 96, "work").split("-") if w not in TITLE_KEY_STOPWORDS]
    keyword = "".join((words or ["work"])[:2 if author == "unknown" else 1])[:32]
    return f"{author}{year}{keyword}"


def parse_relation(value: Any) -> list[Any]:
    if value in (None, "", []):
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    try:
        parsed = json.loads(str(value))
        return parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        return [item.strip() for item in re.split(r"[;\n]", str(value)) if item.strip()]


def stable_identifier(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("doi", "DOI", "arxiv", "pmid", "openalex_id", "id", "title"):
            if value.get(key):
                return f"{key.lower()}:{value[key]}"
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def parse_simple_yaml(text: str) -> Any:
    """Backward-compatible alias: full YAML via :func:`corpus_atlas.yamlio.load_yaml`."""
    return load_yaml(text)


def load_records(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() in {".csv", ".tsv"}:
        with path.open(encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream, delimiter="\t" if path.suffix.lower() == ".tsv" else ","))
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        if path.suffix.lower() not in {".yaml", ".yml"}:
            raise SystemExit(f"Could not parse {path.name} as JSON")
        try:
            data = load_yaml(text)
        except YAMLError as error:
            raise SystemExit(f"Could not parse {path.name} as YAML: {error}") from error
    if isinstance(data, dict) and isinstance(data.get("records") or data.get("papers"), list):
        data = data.get("records") or data.get("papers")
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and all(isinstance(row, dict) for row in data):
        return data
    raise SystemExit("Input must contain a JSON/YAML object or list, or CSV/TSV records")


def unique_key(connection: sqlite3.Connection, base: str, paper_id: str | None = None) -> str:
    candidate = base
    suffix = ord("a")
    while connection.execute("SELECT 1 FROM papers WHERE citation_key=? AND id IS NOT ?", (candidate, paper_id)).fetchone():
        candidate = f"{base}{chr(suffix)}"
        suffix += 1
    return candidate


def find_existing(connection: sqlite3.Connection, record: dict[str, Any]) -> sqlite3.Row | None:
    for field, value in (("doi", normalize_doi(record.get("doi"))), ("arxiv", normalize_arxiv(record.get("arxiv") or record.get("eprint"))), ("pmid", record.get("pmid"))):
        if value:
            row = connection.execute(f"SELECT * FROM papers WHERE {field}=?", (str(value),)).fetchone()
            if row:
                return row
    title = normalized_title(record.get("title"))
    if title:
        for row in connection.execute("SELECT * FROM papers"):
            if normalized_title(row["title"]) == title and (not record.get("year") or str(row["year"]) == str(record.get("year"))):
                return row
    return None


def cache_record(connection: sqlite3.Connection, record: dict[str, Any]) -> tuple[str, bool]:
    if not record.get("title"):
        raise ValueError("paper title is required")
    existing = find_existing(connection, record)
    paper_id = existing["id"] if existing else f"pap_{uuid.uuid4().hex[:12]}"
    authors = authors_list(record.get("authors") or record.get("author"))
    values = {
        "title": str(record["title"]).strip(), "authors": json.dumps(authors, ensure_ascii=False),
        "year": int(record["year"]) if str(record.get("year") or "").isdigit() else None,
        "doi": normalize_doi(record.get("doi")), "arxiv": normalize_arxiv(record.get("arxiv") or record.get("eprint")),
        "pmid": str(record.get("pmid") or "") or None, "semantic_scholar_id": record.get("semantic_scholar_id"),
        "openalex_id": record.get("openalex_id"), "venue": record.get("venue") or record.get("journal"),
        "publisher": record.get("publisher"), "abstract": record.get("abstract"), "url": sanitize_url(record.get("url")),
        "metadata_source": record.get("metadata_source") or record.get("source"),
        "search_date": record.get("search_date") or datetime.now().date().isoformat(),
        "reading_status": record.get("reading_status") or ("metadata-only" if not existing else None),
        "fulltext_status": record.get("fulltext_status") or ("metadata-only" if not existing else None),
    }
    key = unique_key(connection, citation_key(record), paper_id if existing else None)
    if existing:
        merged = {name: values[name] if values[name] not in (None, "", "[]") else existing[name] for name in values}
        connection.execute("""UPDATE papers SET citation_key=?, title=?,authors=?,year=?,doi=?,arxiv=?,pmid=?,semantic_scholar_id=?,openalex_id=?,venue=?,publisher=?,abstract=?,url=?,metadata_source=?,search_date=?,reading_status=?,fulltext_status=?,updated_at=? WHERE id=?""",
                           (key, *merged.values(), current_time(), paper_id))
    else:
        stamp = current_time()
        connection.execute("""INSERT INTO papers (id,citation_key,title,authors,year,doi,arxiv,pmid,semantic_scholar_id,openalex_id,venue,publisher,abstract,url,metadata_source,search_date,reading_status,fulltext_status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (paper_id, key, *values.values(), stamp, stamp))
    for direction in ("references", "citations"):
        for related in parse_relation(record.get(direction)):
            identifier = stable_identifier(related)
            connection.execute("INSERT OR IGNORE INTO paper_relations VALUES (?,?,?,?,?)",
                               (f"rel_{uuid.uuid4().hex[:12]}", paper_id, direction, identifier,
                                json.dumps(related, ensure_ascii=False) if isinstance(related, dict) else None))
    from .library import store_record_links
    store_record_links(connection, paper_id, record)
    return paper_id, not bool(existing)


def request_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def openalex_abstract(index: Any) -> str | None:
    if not isinstance(index, dict):
        return None
    positions = [(position, word) for word, values in index.items() for position in values]
    return " ".join(word for _, word in sorted(positions)) or None


def discover(query: str, provider: str, limit: int) -> list[dict[str, Any]]:
    if provider not in {"openalex", "crossref", "semanticscholar", "datacite", "pubmed", "aixiv"}:
        raise ValueError(f"Unknown discovery provider: {provider}")
    limit = max(1, min(limit, 100))
    encoded = urllib.parse.quote(query)
    if provider == "pubmed":
        base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
        data = request_json(base + "esearch.fcgi?" + urllib.parse.urlencode({"db": "pubmed", "term": query, "retmode": "json", "retmax": limit}))
        if data.get("error") or data.get("esearchresult", {}).get("ERROR"):
            raise ValueError(f"PubMed search error: {data}")
        ids = data.get("esearchresult", {}).get("idlist", [])[:limit]
        if not ids:
            return []
        data = request_json(base + "esummary.fcgi?" + urllib.parse.urlencode({"db": "pubmed", "id": ",".join(ids), "retmode": "json"}))
        if data.get("error"):
            raise ValueError(f"PubMed summary error: {data['error']}")
        rows = []
        for pmid in ids:
            work = data.get("result", {}).get(pmid, {})
            if not work.get("title"):
                continue
            year = re.search(r"\b(?:19|20)\d{2}\b", work.get("pubdate") or work.get("epubdate") or "")
            rows.append({"title": work["title"], "authors": authors_list(work.get("authors")),
                         "year": int(year.group()) if year else None, "pmid": pmid,
                         "doi": next((i.get("value") for i in work.get("articleids", []) if i.get("idtype") == "doi"), None),
                         "venue": work.get("fulljournalname") or work.get("source"),
                         "publisher": work.get("publishername"), "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                         "metadata_source": "PubMed"})
        return rows
    if provider == "aixiv":
        data = request_json("https://aixiv.online/api/v1/papers?" + urllib.parse.urlencode({"q": query, "limit": limit}))
        rows = []
        for work in data.get("papers", [])[:limit]:
            year = re.search(r"\b(?:19|20)\d{2}\b", work.get("published") or "")
            rows.append({"title": work.get("title"), "authors": authors_list(work.get("authors")),
                         "year": int(year.group()) if year else None, "aixiv_id": work.get("aixiv_id"),
                         "url": work.get("url"), "abstract": work.get("abstract"), "metadata_source": "aiXiv",
                         "withdrawn": work.get("withdrawn", False), "reproduction_status": work.get("reproduction_status")})
        return rows
    if provider == "semanticscholar":
        from .fulltext import semantic_scholar_search
        return semantic_scholar_search(query, limit)
    if provider == "datacite":
        data = request_json("https://api.datacite.org/dois?" + urllib.parse.urlencode({"query": query, "page[size]": limit}))
        rows = []
        for item in data.get("data", []):
            work = item.get("attributes") or {}
            rows.append({"title": next((t.get("title") for t in work.get("titles", []) if t.get("title")), ""),
                         "authors": [c.get("name") or " ".join(filter(None, [c.get("givenName"), c.get("familyName")])) for c in work.get("creators", [])],
                         "year": work.get("publicationYear"), "doi": work.get("doi") or item.get("id"),
                         "publisher": work.get("publisher"), "venue": (work.get("container") or {}).get("title"),
                         "url": work.get("url"),
                         "abstract": next((d.get("description") for d in work.get("descriptions", []) if d.get("descriptionType") == "Abstract"), None),
                         "references": [r["relatedIdentifier"] for r in work.get("relatedIdentifiers", []) if r.get("relationType") in {"References", "Cites"} and r.get("relatedIdentifier")],
                         "metadata_source": "DataCite"})
        return rows
    if provider == "openalex":
        data = request_json(f"https://api.openalex.org/works?search={encoded}&per-page={limit}")
        rows = []
        for work in data.get("results", []):
            rows.append({"title": work.get("title"), "authors": [a.get("author", {}).get("display_name") for a in work.get("authorships", [])],
                         "year": work.get("publication_year"), "doi": work.get("doi"), "openalex_id": work.get("id"),
                         "venue": ((work.get("primary_location") or {}).get("source") or {}).get("display_name"),
                         "url": (work.get("primary_location") or {}).get("landing_page_url"),
                         "abstract": openalex_abstract(work.get("abstract_inverted_index")),
                         "references": work.get("referenced_works", []), "metadata_source": "OpenAlex"})
        return rows
    data = request_json(f"https://api.crossref.org/works?query={encoded}&rows={limit}")
    rows = []
    for work in data.get("message", {}).get("items", []):
        date_parts = (work.get("published-print") or work.get("published-online") or {}).get("date-parts", [[]])
        rows.append({"title": (work.get("title") or [""])[0], "authors": work.get("author", []),
                     "year": date_parts[0][0] if date_parts and date_parts[0] else None, "doi": work.get("DOI"),
                     "venue": (work.get("container-title") or [None])[0], "publisher": work.get("publisher"),
                     "url": work.get("URL"), "abstract": work.get("abstract"),
                     "references": work.get("reference", []), "metadata_source": "Crossref"})
    return rows


def bib_escape(value: Any) -> str:
    return str(value or "").replace("\\", "\\textbackslash{}").replace("{", "\\{").replace("}", "\\}")


def scholarly_snapshot(connection: sqlite3.Connection) -> dict[str, Any]:
    return {
        "papers": [dict(row) for row in connection.execute("SELECT * FROM papers ORDER BY citation_key")],
        "paper_relations": [dict(row) for row in connection.execute("SELECT * FROM paper_relations ORDER BY paper_id,direction")],
        "paper_files": [dict(row) for row in connection.execute("SELECT * FROM paper_files ORDER BY paper_id,role")],
    }


def add_scholarly_parsers(commands: argparse._SubParsersAction) -> None:
    paper = commands.add_parser("paper", help="discover, cache, retrieve, and export scholarly records").add_subparsers(dest="paper_command", required=True)
    for name, text in (("import", "cache records from JSON/YAML/CSV/TSV (alias: cache-record)"), ("cache-record", "cache metadata, abstract, references, citations"),
                       ("import-matrix", "cache a literature matrix CSV (open_access_pdf, supplement_urls columns)")):
        imp = paper.add_parser(name, help=text); imp.add_argument("path"); imp.add_argument("--from", dest="input", required=True)
    br = paper.add_parser("import-browser-results", help="ingest files fetched manually/in a browser (preview by default)"); br.add_argument("path"); br.add_argument("--from", dest="input", required=True); br.add_argument("--apply", action="store_true")
    q = paper.add_parser("browser-queue", help="show reports/browser-queue.csv (manual/browser retrieval worklist)"); q.add_argument("path")
    norm = paper.add_parser("normalize", help="canonical citation keys and attachment names (preview by default)"); norm.add_argument("path"); norm.add_argument("--apply", action="store_true")
    discover_p = paper.add_parser("discover"); discover_p.add_argument("path"); discover_p.add_argument("--query", required=True); discover_p.add_argument("--provider", choices=("openalex", "crossref", "semanticscholar", "datacite", "pubmed", "aixiv"), default="openalex"); discover_p.add_argument("--limit", type=int, default=10); discover_p.add_argument("--cache", action="store_true")
    search = paper.add_parser("search"); search.add_argument("path"); search.add_argument("query")
    retrieve = paper.add_parser("retrieve"); retrieve.add_argument("path"); retrieve.add_argument("--paper", required=True); retrieve.add_argument("--url", help="explicit legal URL; omit to auto-resolve OA locations"); retrieve.add_argument("--license"); retrieve.add_argument("--source"); retrieve.add_argument("--role", choices=("main", "supplement"), default="main"); retrieve.add_argument("--filename")
    retrieve.add_argument("--no-fallback", action="store_true", help="do not try alternative OA locations when the URL fails"); retrieve.add_argument("--email")
    batch = paper.add_parser("retrieve-all", help="resolve and download legal OA full texts for all cached papers"); batch.add_argument("path"); batch.add_argument("--email", help="contact email for Unpaywall/OpenAlex (or CORPUS_ATLAS_EMAIL)"); batch.add_argument("--max-workers", type=int, default=4); batch.add_argument("--limit", type=int); batch.add_argument("--skip-failed", action="store_true", help="do not retry papers that failed before"); batch.add_argument("--transport", choices=("auto", "python", "aria2"), default="auto", help="bulk download transport (auto: aria2c when on PATH)"); batch.add_argument("--connections", type=int, default=2, help="aria2 connections per server/file (1-4)"); batch.add_argument("--no-python-fallback", action="store_true", help="with aria2, do not retry failures with the Python transport")
    resolve = paper.add_parser("resolve", help="list legal OA candidates for one paper"); resolve.add_argument("path"); resolve.add_argument("--paper", required=True); resolve.add_argument("--email")
    supp = paper.add_parser("supplements", help="discover/backfill repository supplementary files (preview by default)"); supp.add_argument("path"); supp.add_argument("--paper"); supp.add_argument("--email"); supp.add_argument("--apply", action="store_true"); supp.add_argument("--no-publisher-pages", action="store_true", help="skip publisher-page ESM/mmc rules"); supp.add_argument("--max-workers", type=int, default=4); supp.add_argument("--transport", choices=("auto", "python", "aria2"), default="auto", help="bulk download transport (auto: aria2c when on PATH)"); supp.add_argument("--connections", type=int, default=2, help="aria2 connections per server/file (1-4)"); supp.add_argument("--no-python-fallback", action="store_true", help="with aria2, do not retry failures with the Python transport")
    pubs = paper.add_parser("publications", help="check preprints for published versions (preview by default)"); pubs.add_argument("path"); pubs.add_argument("--email"); pubs.add_argument("--apply", action="store_true"); pubs.add_argument("--no-download", action="store_true", help="only record the published DOI; do not fetch the published PDF"); pubs.add_argument("--prune-preprint", action="store_true", help="delete the preprint attachment once the published PDF is verified (default: keep it as role=preprint)")
    chk = paper.add_parser("check", help="verify attachments by sha256; optional restore preview"); chk.add_argument("path"); chk.add_argument("--restore-from"); chk.add_argument("--apply", action="store_true")
    cites = paper.add_parser("citations", help="cache forward citations of a paper"); cites.add_argument("path"); cites.add_argument("--paper", required=True); cites.add_argument("--provider", choices=("openalex", "semanticscholar"), default="openalex"); cites.add_argument("--limit", type=int, default=25); cites.add_argument("--cache", action="store_true"); cites.add_argument("--email")
    dedupe = paper.add_parser("dedupe", help="DOI/arXiv/PMID/title/sha256 duplicate groups (preview; --apply merges)"); dedupe.add_argument("path"); dedupe.add_argument("--apply", action="store_true"); dedupe.add_argument("--preferences", help="YAML/JSON duplicate preferences (default: <workspace>/config/duplicate-preferences.yaml)"); dedupe.add_argument("--require-preferences", action="store_true", help="fail if any duplicate group has no explicit preference")
    bib = paper.add_parser("export-bib", help="canonical BibTeX export"); bib.add_argument("path"); bib.add_argument("--output", required=True); bib.add_argument("--include-files", action="store_true")


def dispatch_scholarly(args: argparse.Namespace, workspace: Callable, connect: Callable, write_snapshot: Callable) -> None:
    root, database = workspace(args.path)
    with connect(database) as connection:
        connection.executescript("PRAGMA foreign_keys=ON")
        if args.paper_command in {"import", "cache-record", "import-matrix"}:
            created = updated = skipped = 0
            for record in load_records(Path(args.input).expanduser().resolve()):
                try:
                    _, fresh = cache_record(connection, record); created += int(fresh); updated += int(not fresh)
                except (ValueError, sqlite3.IntegrityError): skipped += 1
            write_snapshot(root, connection)
            print(json.dumps({"created": created, "updated": updated, "skipped": skipped}, indent=2)); return
        if args.paper_command == "discover":
            rows = discover(args.query, args.provider, max(1, min(args.limit, 100)))
            if args.cache:
                for row in rows: cache_record(connection, row)
                write_snapshot(root, connection)
            print(json.dumps(rows, ensure_ascii=False, indent=2)); return
        if args.paper_command == "search":
            term = f"%{args.query}%"
            rows = [dict(row) for row in connection.execute("SELECT * FROM papers WHERE title LIKE ? OR authors LIKE ? OR abstract LIKE ? OR doi LIKE ? ORDER BY year DESC", (term,term,term,term))]
            print(json.dumps(rows, ensure_ascii=False, indent=2)); return
        from . import fulltext as ft
        email = ft.resolve_email(getattr(args, "email", None))
        def find_paper(ref: str) -> sqlite3.Row:
            row = connection.execute("SELECT * FROM papers WHERE id=? OR citation_key=? OR doi=?", (ref, ref, normalize_doi(ref))).fetchone()
            if not row: raise SystemExit(f"Unknown paper: {ref}")
            return row
        def emit(value: Any) -> None: print(json.dumps(sanitize_obj(value), ensure_ascii=False, indent=2))
        if args.paper_command == "retrieve" and not args.url:
            paper_row = find_paper(args.paper)
            data = dict(paper_row)
            from .library import record_links
            data["_links"] = record_links(connection, paper_row["id"], "pdf")
            outcome = ft.fetch_fulltext(data, email)
            if outcome["status"] != "downloaded":
                raise SystemExit("No legal OA full text found:\n" + "\n".join(f"  - {a['url']}: {a['reason']}" for a in outcome["attempts"]))
            c = outcome["candidate"]
            stored = ft.store_file(connection, root, paper_row, "main", outcome["body"], c["url"], c["source"], c["license"], outcome["content_type"])
            write_snapshot(root, connection); emit({**stored, "file": str(root / stored["file"]), "source": c["source"], "license": c["license"]}); return
        if args.paper_command == "retrieve":
            if not (args.source and args.license):
                raise SystemExit("--url requires both --source and --license")
            paper_row = find_paper(args.paper)
            response = ft.http_get(args.url, ft.PDF_ACCEPT, email, timeout=90)
            ok = response.status == 200 and (args.role != "main" or response.body.startswith(b"%PDF-"))
            candidate = {"url": args.url, "source": args.source, "license": args.license}
            attempts = [] if ok else [{"url": args.url, "source": args.source, "reason": response.error or ("not a PDF" if response.status == 200 else f"HTTP {response.status}")}]
            if not ok and args.role == "main" and not args.no_fallback:
                outcome = ft.fetch_fulltext(dict(paper_row), email); attempts += outcome["attempts"]
                if outcome["status"] == "downloaded":
                    ok, candidate = True, outcome["candidate"]
                    response = ft.Response(200, outcome["content_type"], outcome["body"], candidate["url"])
            if not ok:
                raise SystemExit("Download failed; no legal alternative succeeded:\n" + "\n".join(f"  - {a['url']}: {a['reason']}" for a in attempts))
            stored = ft.store_file(connection, root, paper_row, args.role, response.body, candidate["url"], candidate["source"], candidate["license"], response.content_type, args.filename or "")
            write_snapshot(root, connection); emit({**stored, "file": str(root / stored["file"]), "source": candidate["source"], "fallback_attempts": attempts}); return
        if args.paper_command == "retrieve-all":
            summary = ft.retrieve_all(connection, root, email, args.max_workers, args.limit, not args.skip_failed, args.transport, args.connections, not args.no_python_fallback)
            write_snapshot(root, connection); emit(summary); return
        if args.paper_command == "resolve":
            emit(ft.resolve_candidates(dict(find_paper(args.paper)), email)); return
        if args.paper_command == "supplements":
            report = ft.supplements(connection, root, email, args.apply, args.paper, not args.no_publisher_pages, args.max_workers, args.transport, args.connections, not args.no_python_fallback)
            if args.apply: write_snapshot(root, connection)
            emit(report); return
        if args.paper_command == "publications":
            report = ft.publications(connection, email, args.apply, root, not args.no_download, args.prune_preprint)
            if args.apply: write_snapshot(root, connection)
            emit(report); return
        if args.paper_command == "check":
            emit(ft.check(connection, root, Path(args.restore_from).expanduser().resolve() if args.restore_from else None, args.apply)); return
        if args.paper_command == "citations":
            paper_row = find_paper(args.paper)
            rows = ft.forward_citations(dict(paper_row), args.provider, max(1, min(args.limit, 100)), email)
            for row in rows:
                identifier = f"doi:{normalize_doi(row['doi'])}" if row.get("doi") else stable_identifier(row)
                connection.execute("INSERT OR IGNORE INTO paper_relations VALUES (?,?,?,?,?)", (f"rel_{uuid.uuid4().hex[:12]}", paper_row["id"], "citations", identifier, json.dumps(row, ensure_ascii=False)))
                if args.cache and row.get("title"): cache_record(connection, row)
            write_snapshot(root, connection); emit(rows); return
        from . import library as lib
        if args.paper_command == "dedupe":
            pref_path = lib.find_preferences(root, args.preferences)
            report = lib.dedupe(connection, args.apply, lib.load_preferences(pref_path) if pref_path else {}, args.require_preferences)
            if args.apply: write_snapshot(root, connection)
            emit(report); return
        if args.paper_command == "normalize":
            report = lib.normalize_keys(connection, root, args.apply)
            if args.apply: write_snapshot(root, connection)
            emit(report); return
        if args.paper_command == "import-browser-results":
            report = lib.import_browser_results(connection, root, Path(args.input).expanduser().resolve(), args.apply)
            if args.apply: write_snapshot(root, connection)
            emit(report); return
        if args.paper_command == "browser-queue":
            path = root / "reports" / "browser-queue.csv"
            emit(list(csv.DictReader(path.open(encoding="utf-8"))) if path.exists() else []); return
        if args.paper_command == "export-bib":
            output = Path(args.output).expanduser().resolve(); output.write_text(lib.bibtex(connection, args.include_files), encoding="utf-8"); print(output); return
