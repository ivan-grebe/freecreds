from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest

from ingest import cvc_fetcher, db
from ingest.cvc_fetcher import (
    CVCClient,
    OfferingRecord,
    advertised_last_page,
    ensure_term,
    has_next_page,
    parse_school_ids,
    parse_search_html,
    parse_session_names,
    write_offerings,
)
from ingest.terms import parse_code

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


def _make_client_cls(search_fn, *, schools: list[str] | None = None):
    class StubClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def discover_filters(self):
            return {"Fall 2026"}, list(schools or [])

        async def search_html(self, term, modality, subject="*", page=1, *, school_id=None):
            result = search_fn(term, modality, subject, page, school_id)
            if asyncio.iscoroutine(result):
                return await result
            return result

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
    ).replace("ENGL1A", "1A")
    page = parse_search_html(html, term_code="FA26", modality="online_async")
    assert page.records == []
    assert page.no_matching_sessions == 1
    assert page.unparseable == ["1A - Reading & Writing"]


@pytest.mark.parametrize("code,prefix,number", [
    ("E.S.L.003C", "E.S.L.", "003C"),
    ("WE186WELD", "WE", "186WELD"),
    ("ACCT112.1", "ACCT", "112.1"),
    ("LGBTQ+001", "LGBTQ+", "001"),
    ("ECS307A4", "ECS", "307A4"),
])
def test_parse_punctuated_subjects_and_full_course_suffixes(code, prefix, number):
    page = parse_search_html(
        CARD_HTML.replace("MATH45", code), term_code="FA26", modality="online_async",
    )
    assert (page.records[0].prefix, page.records[0].number) == (prefix, number)
    assert page.unparseable == []


def test_pagination_session_and_school_parsing():
    assert has_next_page('<a href="/search?page=2" rel="next">Next</a>')
    assert not has_next_page('<span class="page next disabled">Next</span>')
    assert advertised_last_page('<a href="/search?page=2" rel="next">2</a> <a href="/search?page=493">493</a>') == 493
    assert advertised_last_page("<html></html>") is None
    filter_html = """
    <input name="filter[session_names][]" value="Spring 2026" type="checkbox">
    <input type="checkbox" value="Summer 2026" name="filter[session_names][]">
    <select name="filter[target_school_ids][]">
      <option value="">Any Institution</option>
      <option value="47">Allan Hancock</option>
      <option value="101">Santa Monica</option>
      <option value="47">Allan Hancock</option>
    </select>
    """
    assert parse_session_names(filter_html) == {"Spring 2026", "Summer 2026"}
    assert parse_school_ids(filter_html) == ["47", "101"]


def test_search_html_sends_all_universities_filter_and_retries(monkeypatch: pytest.MonkeyPatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(cvc_fetcher.asyncio, "sleep", no_sleep)
    seen_params = []

    def respond(request: httpx.Request):
        seen_params.append(list(request.url.params.multi_items()))
        if len(seen_params) == 1:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, text="<html></html>")

    async def run():
        async with CVCClient() as client:
            await client._client.aclose()
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            return await client.search_html(parse_code("FA26"), "online_async", "*", page=3, school_id="101")

    assert asyncio.run(run()) == "<html></html>"
    assert len(seen_params) == 2
    assert ("filter[search_all_universities]", "true") in seen_params[-1]
    assert ("filter[subject]", "*") in seen_params[-1]
    assert ("filter[target_school_ids][]", "101") in seen_params[-1]
    assert ("page", "3") in seen_params[-1]


def test_rate_limit_backoff_delays_and_slows_requests(monkeypatch: pytest.MonkeyPatch):
    now = [100.0]

    async def fake_sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(cvc_fetcher.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cvc_fetcher.asyncio, "sleep", fake_sleep)
    sent_at = []

    def respond(_request):
        sent_at.append(now[0])
        if len(sent_at) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, text="<html></html>")

    async def run():
        async with CVCClient(concurrency=1) as client:
            await client._client.aclose()
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            for page in (1, 2):
                assert await client.search_html(parse_code("FA26"), "online_async", page=page) is not None

    asyncio.run(run())
    assert sent_at[1] - sent_at[0] == pytest.approx(7)
    assert sent_at[2] - sent_at[1] == pytest.approx(cvc_fetcher.BACKOFF_BASE_S)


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
    sync_same = OfferingRecord(
        "Coalinga College", "MATH", "45", "FA26", "online_sync",
        "https://search.cvc.edu/courses/1842959",
    )
    write_offerings(conn, [sync_same], term)
    row = conn.execute("SELECT COUNT(*), modality FROM class_offerings").fetchone()
    assert tuple(row) == (1, "online_async")


def test_wildcard_partitions_by_college_when_hitting_window_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    db_path = _seed_db_with_offering(tmp_path)
    calls = []

    def search(_term, modality, subject, page, school_id):
        calls.append((modality, subject, page, school_id))
        if modality == "online_sync":
            return CARD_HTML.replace("/courses/", "/courses/sync-")
        if school_id is None:
            return CARD_HTML + '<a href="/search?page=2" rel="next">2</a><a href="/search?page=1000">1000</a>'
        return CARD_HTML.replace("/courses/", f"/courses/school-{school_id}-")

    monkeypatch.setattr(cvc_fetcher, "CVCClient", _make_client_cls(search, schools=["47", "101"]))
    cvc_fetcher.ingest_terms(["FA26"], db_path=db_path)

    assert ("online_async", "*", 1, None) in calls
    assert ("online_async", "*", 2, None) not in calls
    assert ("online_async", "*", 1, "47") in calls
    assert ("online_async", "*", 1, "101") in calls
    assert ("online_sync", "*", 1, None) in calls
    assert ("online_sync", "*", 1, "47") not in calls

    conn = db.connect(db_path)
    refs = {row[0] for row in conn.execute("SELECT source_ref FROM class_offerings")}
    conn.close()
    assert refs == {
        "https://search.cvc.edu/courses/school-47-1842959",
        "https://search.cvc.edu/courses/school-47-999",
        "https://search.cvc.edu/courses/school-101-1842959",
        "https://search.cvc.edu/courses/school-101-999",
        "https://search.cvc.edu/courses/sync-1842959",
        "https://search.cvc.edu/courses/sync-999",
    }


def test_crawl_fetches_advertised_pages_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    db_path = _seed_db_with_offering(tmp_path)
    in_flight = 0
    peak_in_flight = 0
    both_started = asyncio.Event()

    async def search(_term, modality, _subject, page, _school_id):
        nonlocal in_flight, peak_in_flight
        if modality == "online_sync":
            return "<html></html>"
        if page == 1:
            return (
                CARD_HTML.replace("/courses/", "/courses/p1-")
                + '<a href="/search?page=2" rel="next">2</a><a href="/search?page=3">3</a>'
            )
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        if in_flight >= 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2)
        in_flight -= 1
        return CARD_HTML.replace("/courses/", f"/courses/p{page}-")

    monkeypatch.setattr(cvc_fetcher, "CVCClient", _make_client_cls(search))
    cvc_fetcher.ingest_terms(["FA26"], db_path=db_path, concurrency=4)

    assert peak_in_flight >= 2
    conn = db.connect(db_path)
    refs = {row[0] for row in conn.execute("SELECT source_ref FROM class_offerings")}
    conn.close()
    assert refs == {
        f"https://search.cvc.edu/courses/p{p}-{c}" for p in (1, 2, 3) for c in ("1842959", "999")
    }


def test_duplicate_cards_trigger_recovery_pass_until_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    db_path = _seed_db_with_offering(tmp_path)
    calls = 0

    def search(_term, modality, _subject, page, _school_id):
        nonlocal calls
        if modality == "online_sync":
            return "<html></html>"
        calls += 1
        # Pass 1 duplicates /courses/1842959 on page 2 instead of /courses/777; pass 2 recovers it.
        if page == 1:
            return CARD_HTML + '<a href="/search?page=2" rel="next">2</a>'
        if calls <= 2:
            return CARD_HTML.replace("/courses/999", "/courses/888")
        return CARD_HTML.replace("/courses/1842959", "/courses/777").replace("/courses/999", "/courses/888")

    monkeypatch.setattr(cvc_fetcher, "CVCClient", _make_client_cls(search))
    cvc_fetcher.ingest_terms(["FA26"], db_path=db_path)

    conn = db.connect(db_path)
    refs = {row[0] for row in conn.execute("SELECT source_ref FROM class_offerings")}
    conn.close()
    assert refs == {
        "https://search.cvc.edu/courses/1842959",
        "https://search.cvc.edu/courses/999",
        "https://search.cvc.edu/courses/888",
        "https://search.cvc.edu/courses/777",
    }
    assert calls == 4


@pytest.mark.parametrize("failed_page", [1, 2])
def test_failed_crawl_preserves_existing_offerings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_page: int,
):
    db_path = _seed_db_with_offering(tmp_path)

    def search(_term, _modality, _subject, page, _school_id):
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

    def search(_term, modality, subject, page, _school_id):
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
