from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import httpx
import pytest

from freecreds import cvc_fetcher, db
from freecreds.cvc_fetcher import (
    CVC_HOME_UNIVERSITY_ID,
    CVCClient,
    OfferingRecord,
    advertised_last_page,
    ensure_term,
    has_next_page,
    parse_search_html,
    parse_session_names,
    write_offerings,
)
from freecreds.terms import parse_code

CARD_HTML = """
<div id="search-results">
  <div class="course border-gray-400 border rounded-t-md bg-white">
    <div class="course-head">
      <div class="font-semibold text-sm">Coalinga College</div>
      <h3>
        <a class="course-details-link" href="/courses/1842959?filter%5Buniversity_id%5D=101">
          MATH45 - Contemporary Math
        </a>
      </h3>
    </div>
  </div>
  <div class="course border-gray-400 border rounded-t-md bg-white">
    <div class="course-head">
      <div class="font-semibold text-sm">San Jose City College</div>
      <h3>
        <a class="course-details-link" href="/courses/999">ENGL1A - Reading &amp; Writing</a>
      </h3>
    </div>
  </div>
</div>
"""


def _seed_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    db.init_db(conn)
    for code, name in [
        ("SMCC", "Santa Monica College"),
        ("WHC", "Coalinga College"),
        ("SJCC", "San Jose City College"),
    ]:
        conn.execute(
            """INSERT INTO institutions (assist_id, code, name, category, term_type)
               VALUES (?, ?, ?, 'CCC', 'Semester')""",
            (hash(code) & 0x7FFFFFFF, code, name),
        )
    conn.commit()
    return conn


def _seed_db_with_offering(tmp_path: Path, terms: list[str] | None = None) -> Path:
    db_path = tmp_path / "assist.db"
    conn = db.connect(db_path)
    db.init_db(conn)
    cc_id = db.upsert_institution(conn, 200, "WHC", "Coalinga College", 2, 0)
    db.upsert_institution(conn, 201, "SJCC", "San Jose City College", 2, 0)
    db.upsert_course(conn, cc_id, 2000, "MATH", "45", "Math", 3.0, 3.0)
    for code in terms or ["FA26"]:
        term_id = ensure_term(conn, parse_code(code))
        db.upsert_class_offering(
            conn, cc_id, None, "MATH", "45", term_id, "online_async", "cvc",
            f"https://search.cvc.edu/courses/original-{code}", "2026-01-01T00:00:00+00:00",
        )
    conn.commit()
    conn.close()
    return db_path


def _make_client_cls(search_fn):
    class StubClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def available_session_names(self):
            return {"Fall 2026"}

        def search_html(self, term, modality, subject, page=1):
            return search_fn(term, modality, subject, page)

    return StubClient


def test_parse_search_html_decodes_entities_and_strips_query_strings():
    html = CARD_HTML.replace("Coalinga College", "Coalinga&#32;College").replace("MATH45", "MATH&#52;5")
    records = parse_search_html(html, term_code="FA26", modality="online_async").records
    assert [(r.college_name, r.prefix, r.number) for r in records] == [
        ("Coalinga College", "MATH", "45"),
        ("San Jose City College", "ENGL", "1A"),
    ]
    assert records[0].source_ref.endswith("/courses/1842959")


def test_parse_search_html_skips_unparseable_and_no_session_cards():
    html = CARD_HTML.replace(
        "</h3>",
        '</h3><div class="term">No upcoming sessions matching your filter</div>',
        1,
    ).replace("ENGL1A", "MATH1.5")
    page = parse_search_html(html, term_code="FA26", modality="online_async")
    assert page.records == []
    assert page.no_matching_sessions == 1
    assert page.unparseable == ["MATH1.5 - Reading & Writing"]


@pytest.mark.parametrize("code,prefix,number", [
    ("E.S.L.003C", "E.S.L.", "003C"),
    ("WE186WELD", "WE", "186WELD"),
])
def test_parse_punctuated_subjects_and_full_course_suffixes(code, prefix, number):
    page = parse_search_html(
        CARD_HTML.replace("MATH45", code), term_code="FA26", modality="online_async",
    )
    assert (page.records[0].prefix, page.records[0].number) == (prefix, number)
    assert page.unparseable == []


def test_pagination_and_session_name_parsing():
    assert has_next_page('<a href="/search?page=2" rel="next">Next</a>')
    assert not has_next_page('<span class="page next disabled">Next</span>')
    assert advertised_last_page('<a href="/search?page=2" rel="next">2</a> <a href="/search?page=493">493</a>') == 493
    assert advertised_last_page("<html></html>") is None
    session_html = """
    <input name="filter[session_names][]" value="Spring 2026" type="checkbox">
    <input type="checkbox" value="Summer 2026" name="filter[session_names][]">
    <input name="other" value="Fall 2099">
    """
    assert parse_session_names(session_html) == {"Spring 2026", "Summer 2026"}


def test_search_html_sends_home_context_and_retries_transient_errors(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cvc_fetcher.time, "sleep", lambda _seconds: None)
    seen_params = []

    def respond(request: httpx.Request):
        seen_params.append(list(request.url.params.multi_items()))
        if len(seen_params) == 1:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, text="<html></html>")

    client = CVCClient()
    client._client = httpx.Client(transport=httpx.MockTransport(respond))

    assert client.search_html(parse_code("FA26"), "online_async", "MATH", page=3) == "<html></html>"
    assert len(seen_params) == 2
    assert ("filter[university_id]", CVC_HOME_UNIVERSITY_ID) in seen_params[-1]
    assert ("filter[subject]", "math") in seen_params[-1]
    assert ("filter[search_all_universities]", "false") in seen_params[-1]
    assert ("filter[display_home_school]", "false") in seen_params[-1]
    assert ("page", "3") in seen_params[-1]


def test_rate_limit_backoff_delays_and_slows_all_requests(monkeypatch: pytest.MonkeyPatch):
    now = [100.0]
    monkeypatch.setattr(cvc_fetcher.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        cvc_fetcher.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
    )
    sent_at = []

    def respond(_request):
        sent_at.append(now[0])
        if len(sent_at) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, text="<html></html>")

    client = CVCClient()
    client._client = httpx.Client(transport=httpx.MockTransport(respond))
    for subject in ["MATH", "ENGL"]:
        assert client.search_html(parse_code("FA26"), "online_async", subject) is not None

    assert sent_at[1] - sent_at[0] == pytest.approx(7)
    assert sent_at[2] - sent_at[1] == pytest.approx(2 * cvc_fetcher.THROTTLE_S)


def test_write_offerings_upserts_idempotently_and_tracks_skipped_colleges():
    conn = _seed_conn()
    term = parse_code("FA26")
    ensure_term(conn, term)
    conn.execute("DELETE FROM institutions WHERE code = 'SMCC'")
    conn.commit()

    records = [
        OfferingRecord("Coalinga College", "MATH", "45", "FA26", "online_async", "https://search.cvc.edu/courses/1842959"),
        OfferingRecord("Unknown Unmapped College", "MATH", "10", "FA26", "online_async", "x"),
        OfferingRecord("Santa Monica College", "MATH", "45", "FA26", "online_async", "https://search.cvc.edu/courses/1"),
    ]
    counts = write_offerings(conn, records, term)
    assert counts == {"written": 1, "skipped_unknown_college": 1, "skipped_missing_institution": 1}

    write_offerings(conn, [records[0]], term)
    assert conn.execute("SELECT COUNT(*) FROM class_offerings").fetchone()[0] == 1


@pytest.mark.parametrize("failed_page", [1, 2])
def test_failed_crawl_preserves_existing_offerings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_page: int,
):
    db_path = _seed_db_with_offering(tmp_path)

    def search(_term, _modality, _subject, page):
        if page == failed_page:
            return None
        return CARD_HTML + '<a href="/search?page=2" rel="next">Next</a>'

    monkeypatch.setattr(cvc_fetcher, "CVCClient", _make_client_cls(search))
    with pytest.raises(RuntimeError, match="existing offerings were preserved"):
        cvc_fetcher.ingest_terms(["FA26"], db_path=db_path, subjects=["MATH"])

    conn = db.connect(db_path)
    refs = [row[0] for row in conn.execute("SELECT source_ref FROM class_offerings")]
    conn.close()
    assert refs == ["https://search.cvc.edu/courses/original-FA26"]


@pytest.mark.parametrize("html", [
    "<html><body><p>No recognizable cards</p></body></html>",
    CARD_HTML.replace("MATH45", "45").replace("ENGL1A", "1A"),
])
def test_empty_crawl_preserves_existing_offerings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, html: str,
):
    db_path = _seed_db_with_offering(tmp_path)
    monkeypatch.setattr(cvc_fetcher, "CVCClient", _make_client_cls(lambda *_args: html))

    with pytest.raises(RuntimeError, match="produced no offerings"):
        cvc_fetcher.ingest_terms(["FA26"], db_path=db_path, subjects=["MATH"])

    conn = db.connect(db_path)
    refs = [row[0] for row in conn.execute("SELECT source_ref FROM class_offerings")]
    conn.close()
    assert refs == ["https://search.cvc.edu/courses/original-FA26"]


@pytest.mark.parametrize("bad_page,bad_html", [
    (1, '<div class="course border-gray-400"><p>New markup</p></div>'),
    (2, CARD_HTML.replace("MATH45", "45").replace("ENGL1A", "1A")),
    (3, CARD_HTML.replace("MATH45", "45")),
])
def test_unparseable_cards_do_not_block_pagination_or_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad_page: int,
    bad_html: str,
):
    db_path = _seed_db_with_offering(tmp_path, terms=["FA26", "SP27"])
    requests = []

    def search(_term, modality, subject, page):
        requests.append((modality, subject, page))
        if modality == "online_sync":
            return "<html></html>"
        html = bad_html if subject == "MATH" and page == bad_page else CARD_HTML
        html = html.replace("/courses/", f"/courses/{subject}-{page}-")
        if subject == "MATH" and page < 3:
            html += f'<a href="/search?page={page + 1}" rel="next">Next</a>'
        return html

    monkeypatch.setattr(cvc_fetcher, "CVCClient", _make_client_cls(search))
    cvc_fetcher.ingest_terms(["FA26"], db_path=db_path, subjects=["MATH", "ZOO"])

    assert sorted(requests) == [
        ("online_async", "MATH", 1),
        ("online_async", "MATH", 2),
        ("online_async", "MATH", 3),
        ("online_async", "ZOO", 1),
        ("online_sync", "MATH", 1),
        ("online_sync", "ZOO", 1),
    ]
    conn = db.connect(db_path)
    refs = {row[0] for row in conn.execute("SELECT source_ref FROM class_offerings")}
    conn.close()
    expected = {
        f"https://search.cvc.edu/courses/MATH-{page}-{course}"
        for page in [1, 2, 3] if page != bad_page
        for course in ["1842959", "999"]
    } | {
        "https://search.cvc.edu/courses/ZOO-1-1842959",
        "https://search.cvc.edu/courses/ZOO-1-999",
        "https://search.cvc.edu/courses/original-SP27",
    }
    if "ENGL1A" in bad_html:
        expected.add(f"https://search.cvc.edu/courses/MATH-{bad_page}-999")
    assert refs == expected
    assert any(record.levelname == "WARNING" for record in caplog.records)
    assert f"FA26/online_async subject=MATH page={bad_page}" in caplog.text


def _add_course(conn: sqlite3.Connection, assist_id: int, prefix: str) -> int:
    cc_id = conn.execute("SELECT id FROM institutions WHERE code = 'WHC'").fetchone()[0]
    return db.upsert_course(conn, cc_id, assist_id, prefix, "1", "Course", 3.0, 3.0)


def test_subject_prefixes_dedupe_punctuation_without_articulations():
    conn = _seed_conn()
    for index, prefix in enumerate(["AH-", "ah", "AHIS", "A&P", "A P", "--"]):
        _add_course(conn, 3000 + index, prefix)
    assert cvc_fetcher.ccc_subject_prefixes(conn) == ["A P", "AH", "AHIS"]


def test_subject_prefixes_only_include_articulated_sending_courses():
    conn = _seed_conn()
    math_id = _add_course(conn, 3000, "MATH")
    _add_course(conn, 3001, "WELD")
    cc_id = conn.execute("SELECT id FROM institutions WHERE code = 'WHC'").fetchone()[0]
    university_id = db.upsert_institution(conn, 900, "UCX", "University", 1, 0)
    receiving_id = db.upsert_course(
        conn, university_id, 3002, "UNIMATH", "1", "Calculus", 4.0, 4.0
    )
    db.insert_reverse_index_rows(
        conn, [(receiving_id, cc_id, math_id, True, [], 76, "AllDepartments", [])]
    )
    assert cvc_fetcher.ccc_subject_prefixes(conn) == ["MATH"]


def test_crawl_fetches_subjects_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = _seed_db_with_offering(tmp_path)
    barrier = threading.Barrier(2, timeout=5)

    def search(_term, _modality, subject, _page):
        barrier.wait()
        return CARD_HTML.replace("/courses/", f"/courses/{subject}-")

    monkeypatch.setattr(cvc_fetcher, "CVCClient", _make_client_cls(search))
    cvc_fetcher.ingest_terms(["FA26"], db_path=db_path, subjects=["MATH", "ZOO"], workers=2)

    conn = db.connect(db_path)
    refs = {row[0] for row in conn.execute("SELECT source_ref FROM class_offerings")}
    conn.close()
    assert refs == {
        "https://search.cvc.edu/courses/MATH-1842959",
        "https://search.cvc.edu/courses/MATH-999",
        "https://search.cvc.edu/courses/ZOO-1842959",
        "https://search.cvc.edu/courses/ZOO-999",
    }


def test_implausibly_small_refresh_requires_explicit_override():
    conn = _seed_conn()
    term_id = ensure_term(conn, parse_code("FA26"))
    institution_id = conn.execute(
        "SELECT id FROM institutions WHERE code = 'WHC'"
    ).fetchone()[0]
    for index in range(cvc_fetcher.MIN_REFRESH_BASELINE):
        db.upsert_class_offering(
            conn, institution_id, None, "MATH", str(index), term_id,
            "online_async", "cvc", f"https://search.cvc.edu/courses/old-{index}",
            "2026-01-01T00:00:00+00:00",
        )
    cvc_fetcher._prepare_offering_staging(conn)
    conn.execute(
        """INSERT INTO cvc_offerings_staging
             (institution_id, course_id, prefix, number, term_id, modality,
              source, source_ref, fetched_at)
           VALUES (?, NULL, 'MATH', '1', ?, 'online_async', 'cvc',
                   'https://search.cvc.edu/courses/new', '2026-02-01T00:00:00+00:00')""",
        (institution_id, term_id),
    )

    with pytest.raises(RuntimeError, match="implausibly small"):
        cvc_fetcher._validate_staged_offerings(
            conn, source="cvc", term_ids=[term_id], allow_small_refresh=False,
        )

    cvc_fetcher._validate_staged_offerings(
        conn, source="cvc", term_ids=[term_id], allow_small_refresh=True,
    )
