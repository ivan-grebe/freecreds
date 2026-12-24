"""Fetch CVC offerings via wildcard/college-partitioned async crawl; aborts on errors or implausibly small crawls."""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sqlite3
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from typing import Self
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup, SoupStrainer

from . import db
from .cvc_college_map import lookup as cvc_code_for
from .terms import Term, parse_code

log = logging.getLogger(__name__)

CVC_BASE_URL = "https://search.cvc.edu"
USER_AGENT = "FreeCreds/0.1 (+https://github.com/ivan-grebe/freecreds)"
CVC_WILDCARD_SUBJECT = "*"
CVC_RESULT_WINDOW_CAP = 1_000
DEFAULT_CONCURRENCY = 12
BACKOFF_BASE_S = 0.25
MAX_THROTTLE_S = 1.5
MAX_RETRY_AFTER_S = 60
CVC_MAX_RETRIES = 4
CVC_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
MAX_PAGES_PER_QUERY = 1_000  # emergency ceiling if CVC omits its advertised final page
MAX_DRIFT_RECOVERY_PASSES = 2
MIN_REFRESH_BASELINE = 100
MIN_REFRESH_RATIO = 0.2
MODALITIES = ("online_sync", "online_async")
WRITE_COUNT_KEYS = ("written", "skipped_unknown_college", "skipped_missing_institution")

_SEARCH_STRAINER = SoupStrainer(["div", "a"])
_TITLE_TOKEN_RE = re.compile(r"^([A-Z][A-Z&/.+]*)\s*([0-9]+(?:[.-][0-9]+)?[A-Z0-9]*)(?=\s|$)")


def _empty_write_counts() -> dict[str, int]:
    return {key: 0 for key in WRITE_COUNT_KEYS}


def _add_write_counts(total: dict[str, int], counts: dict[str, int]) -> None:
    for key in WRITE_COUNT_KEYS:
        total[key] += counts.get(key, 0)


@dataclass(frozen=True)
class OfferingRecord:
    college_name: str
    prefix: str
    number: str
    term_code: str
    modality: str
    source_ref: str


@dataclass(frozen=True)
class OfferingLookups:
    institutions_by_code: dict[str, int]
    courses_by_key: dict[tuple[int, str, str], int]


@dataclass
class SearchPage:
    records: list[OfferingRecord]
    card_count: int
    no_matching_sessions: int
    unparseable: list[str]


@dataclass
class QueryCrawl:
    records: list[OfferingRecord]
    pages: int = 0
    no_matching_sessions: int = 0
    hit_window_cap: bool = False


def _as_soup(
    html: str | BeautifulSoup, *, strainer: SoupStrainer | None = None
) -> BeautifulSoup:
    if isinstance(html, BeautifulSoup):
        return html
    return BeautifulSoup(html, "html.parser", parse_only=strainer)


def parse_search_html(
    html: str | BeautifulSoup,
    *,
    term_code: str,
    modality: str,
) -> SearchPage:
    cards = _as_soup(html, strainer=_SEARCH_STRAINER).select("div.course.border-gray-400")
    result = SearchPage([], len(cards), 0, [])
    for card in cards:
        if "No upcoming sessions matching your filter" in card.get_text():
            result.no_matching_sessions += 1
            continue
        college_el = card.select_one("div.font-semibold.text-sm")
        link_el = card.select_one("a.course-details-link[href]")
        if not (college_el and link_el):
            result.unparseable.append("missing college or course link")
            continue
        college = college_el.get_text(strip=True)
        href = str(link_el["href"]).strip()
        title_text = link_el.get_text(strip=True)
        token = _TITLE_TOKEN_RE.match(title_text.upper())
        if not token:
            result.unparseable.append(title_text)
            continue
        prefix, number = token.group(1), token.group(2)
        base_href = href.split("?", 1)[0]
        source_ref = base_href if base_href.startswith("http") else CVC_BASE_URL + base_href
        result.records.append(OfferingRecord(
            college_name=college,
            prefix=prefix,
            number=number,
            term_code=term_code,
            modality=modality,
            source_ref=source_ref,
        ))
    return result


def has_next_page(html: str | BeautifulSoup) -> bool:
    return _as_soup(html, strainer=_SEARCH_STRAINER).select_one('a[rel~="next"]') is not None


def advertised_last_page(html: str | BeautifulSoup) -> int | None:
    page_numbers = [
        int(value)
        for link in _as_soup(html, strainer=_SEARCH_STRAINER).select("a[href]")
        for value in parse_qs(urlsplit(str(link["href"])).query).get("page", [])
        if value.isdecimal()
    ]
    return max(page_numbers, default=None)


def parse_session_names(html: str | BeautifulSoup) -> set[str]:
    return {
        value
        for el in _as_soup(html).select('input[name="filter[session_names][]"]')
        if (value := str(el.get("value") or "").strip())
    }


def parse_school_ids(html: str | BeautifulSoup) -> list[str]:
    seen: set[str] = set()
    school_ids: list[str] = []
    for option in _as_soup(html).select('select[name="filter[target_school_ids][]"] option'):
        value = str(option.get("value") or "").strip()
        if value and value not in seen:
            seen.add(value)
            school_ids.append(value)
    return school_ids


class _AsyncRateController:
    def __init__(self, concurrency: int = DEFAULT_CONCURRENCY) -> None:
        self.semaphore = asyncio.Semaphore(max(1, concurrency))
        self._lock = asyncio.Lock()
        self._interval = 0.0
        self._next_request_at = 0.0

    async def wait(self) -> None:
        # Holding the lock across sleep keeps queued tasks behind a shared 429 backoff.
        async with self._lock:
            now = time.monotonic()
            delay = self._next_request_at - now
            if delay > 0:
                await asyncio.sleep(delay)
                now = time.monotonic()
            if self._interval > 0:
                self._next_request_at = now + self._interval
                self._interval = 0.0 if self._interval < 0.02 else self._interval * 0.95

    async def back_off(self, delay: float) -> None:
        async with self._lock:
            self._interval = min(MAX_THROTTLE_S, max(BACKOFF_BASE_S, self._interval * 2))
            self._next_request_at = max(self._next_request_at, time.monotonic() + delay)


def _retry_after_seconds(response: httpx.Response) -> int:
    value = response.headers.get("Retry-After", "")
    return min(int(value), MAX_RETRY_AFTER_S) if value.isdecimal() else 0


class CVCClient:
    def __init__(
        self,
        base_url: str = CVC_BASE_URL,
        *,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._limiter = _AsyncRateController(concurrency)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=20.0, write=15.0, pool=10.0),
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            follow_redirects=True,
            limits=httpx.Limits(
                max_connections=concurrency + 4,
                max_keepalive_connections=concurrency + 4,
            ),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def discover_filters(self) -> tuple[set[str] | None, list[str]]:
        """Returns (available_sessions_or_None, target_school_ids) from one discovery fetch."""
        params = [
            ("filter[search_type]", "open_search"),
            ("filter[search_all_universities]", "true"),
            ("filter[start_date]", ""),
            ("filter[show_only_available]", "false"),
            ("filter[oei_phase_2_filter]", "false"),
            ("filter[subject]", CVC_WILDCARD_SUBJECT),
        ]
        try:
            response = await self._get_with_retries(f"{self.base_url}/search", params=params, page=1)
        except httpx.HTTPError as exc:
            log.warning("Could not discover CVC filters: %s", exc)
            return None, []
        if response.status_code >= 400:
            log.warning("CVC filter discovery returned HTTP %d", response.status_code)
            return None, []
        soup = BeautifulSoup(response.text, "html.parser")
        sessions = parse_session_names(soup) or None
        if sessions is None:
            log.warning("CVC search page contained no session filters")
        return sessions, parse_school_ids(soup)

    async def _get_with_retries(
        self, url: str, *, params: list[tuple[str, str]], page: int
    ) -> httpx.Response:
        last_error: httpx.HTTPError | None = None
        for attempt in range(1, CVC_MAX_RETRIES + 1):
            delay = 2 ** (attempt - 1)
            rate_limited = False
            async with self._limiter.semaphore:
                await self._limiter.wait()
                try:
                    response = await self._client.get(url, params=params)
                except httpx.HTTPError as exc:
                    last_error = exc
                    detail = str(exc)
                else:
                    if response.status_code not in CVC_RETRYABLE_STATUS_CODES:
                        return response
                    detail = f"HTTP {response.status_code}"
                    if attempt == CVC_MAX_RETRIES:
                        return response
                    rate_limited = response.status_code == 429
                    if rate_limited:
                        delay = max(delay, _retry_after_seconds(response))
            log.warning(
                "CVC request failed (page %d, attempt %d/%d): %s; retrying in %ds",
                page, attempt, CVC_MAX_RETRIES, detail, delay,
            )
            if rate_limited:
                await self._limiter.back_off(delay)
            else:
                await asyncio.sleep(delay)
        assert last_error is not None
        raise last_error

    async def search_html(
        self,
        term: Term,
        modality_subtype: str,
        subject: str = CVC_WILDCARD_SUBJECT,
        page: int = 1,
        *,
        school_id: str | None = None,
    ) -> str | None:
        params = [
            ("filter[search_type]", "open_search"),
            ("filter[search_all_universities]", "true"),
            ("filter[session_names][]", term.label),
            ("filter[delivery_method_subtypes][]", modality_subtype),
            # CVC defaults hide started classes and restrict enrollment eligibility.
            ("filter[start_date]", ""),
            ("filter[show_only_available]", "false"),
            ("filter[oei_phase_2_filter]", "false"),
            ("filter[subject]", subject.lower()),
            ("page", str(page)),
        ]
        if school_id is not None:
            params.append(("filter[target_school_ids][]", school_id))
        url = f"{self.base_url}/search"
        try:
            resp = await self._get_with_retries(url, params=params, page=page)
        except httpx.HTTPError as e:
            log.warning("CVC HTTP error (page %d): %s", page, e)
            return None
        if resp.status_code == 429:
            log.warning("CVC rate limited — stopping.")
            return None
        if resp.status_code >= 400:
            log.warning("CVC returned %d for %s", resp.status_code, resp.url)
            return None
        return resp.text


def write_offerings(
    conn: sqlite3.Connection,
    records: Iterable[OfferingRecord],
    term: Term,
    source: str = "cvc",
    *,
    staging: bool = False,
    lookups: OfferingLookups | None = None,
) -> dict[str, int]:
    counts = _empty_write_counts()
    term_id = db.get_term_id_by_code(conn, term.code)
    if term_id is None:
        raise ValueError(f"Term {term.code} not in DB — call ensure_term first")
    fetched_at = datetime.now(UTC).isoformat(timespec="seconds")

    if lookups is None:
        lookups = _load_offering_lookups(conn)

    payload: list[tuple[int, int | None, str, str, int, str, str, str, str]] = []
    for rec in records:
        code = cvc_code_for(rec.college_name)
        if not code:
            counts["skipped_unknown_college"] += 1
            log.debug("No ASSIST code for CVC college %r", rec.college_name)
            continue
        institution_id = lookups.institutions_by_code.get(code.strip().upper())
        if institution_id is None:
            counts["skipped_missing_institution"] += 1
            log.debug("No ingested institution row for ASSIST code %s", code)
            continue
        prefix = rec.prefix.strip().upper()
        number = rec.number.strip().upper()
        course_id = lookups.courses_by_key.get((institution_id, prefix, number))
        payload.append((
            institution_id, course_id, prefix, number, term_id,
            rec.modality, source, rec.source_ref, fetched_at,
        ))
        counts["written"] += 1

    if staging:
        conn.executemany(
            """INSERT INTO cvc_offerings_staging
                 (institution_id, course_id, prefix, number, term_id,
                  modality, source, source_ref, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(institution_id, prefix, number, term_id, source_ref)
               DO UPDATE SET course_id=excluded.course_id,
                             modality=CASE
                               WHEN cvc_offerings_staging.modality = 'online_async'
                                 OR excluded.modality = 'online_async'
                               THEN 'online_async'
                               ELSE excluded.modality
                             END,
                             fetched_at=excluded.fetched_at""",
            payload,
        )
    else:
        db.upsert_class_offerings(conn, payload)
    return counts


def _load_offering_lookups(conn: sqlite3.Connection) -> OfferingLookups:
    institutions = {
        row["code"].strip().upper(): row["id"]
        for row in conn.execute("SELECT id, code FROM institutions WHERE category = 'CCC'")
    }
    courses = {
        (row["institution_id"], row["prefix"].upper(), row["number"].upper()): row["id"]
        for row in conn.execute(
            """SELECT c.id, c.institution_id, c.prefix, c.number
               FROM courses c
               JOIN institutions i ON i.id = c.institution_id
               WHERE i.category = 'CCC'"""
        )
    }
    return OfferingLookups(institutions_by_code=institutions, courses_by_key=courses)


def _prepare_offering_staging(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS temp.cvc_offerings_staging")
    conn.execute(
        """CREATE TEMP TABLE cvc_offerings_staging (
             institution_id INTEGER NOT NULL,
             course_id INTEGER,
             prefix TEXT NOT NULL,
             number TEXT NOT NULL,
             term_id INTEGER NOT NULL,
             modality TEXT NOT NULL,
             source TEXT NOT NULL,
             source_ref TEXT NOT NULL,
             fetched_at TEXT NOT NULL,
             UNIQUE(institution_id, prefix, number, term_id, source_ref)
           )"""
    )


def _publish_staged_offerings(
    conn: sqlite3.Connection,
    *,
    source: str,
    term_ids: list[int],
) -> None:
    with conn:
        db.clear_offerings(conn, source=source, term_ids=term_ids)
        conn.execute(
            """INSERT INTO class_offerings
                 (institution_id, course_id, prefix, number, term_id,
                  modality, source, source_ref, fetched_at)
               SELECT institution_id, course_id, prefix, number, term_id,
                      modality, source, source_ref, fetched_at
               FROM cvc_offerings_staging"""
        )


def _validate_staged_offerings(
    conn: sqlite3.Connection,
    *,
    source: str,
    term_ids: list[int],
    allow_small_refresh: bool,
) -> None:
    term_marks = ",".join("?" for _ in term_ids)
    staged_count = conn.execute(
        "SELECT COUNT(*) FROM cvc_offerings_staging WHERE source = ?",
        (source,),
    ).fetchone()[0]
    live_count = conn.execute(
        f"SELECT COUNT(*) FROM class_offerings "
        f"WHERE source = ? AND term_id IN ({term_marks})",
        (source, *term_ids),
    ).fetchone()[0]

    if staged_count == 0:
        raise RuntimeError(
            "CVC refresh produced no offerings; existing offerings were preserved"
        )
    if (
        not allow_small_refresh
        and live_count >= MIN_REFRESH_BASELINE
        and staged_count < live_count * MIN_REFRESH_RATIO
    ):
        raise RuntimeError(
            "CVC refresh produced an implausibly small result "
            f"({staged_count} rows versus {live_count} existing); "
            "existing offerings were preserved. Re-run with "
            "--allow-small-refresh only after verifying CVC manually."
        )


def ensure_term(conn: sqlite3.Connection, term: Term) -> int:
    return db.upsert_term(
        conn, code=term.code, label=term.label, season=term.season, year=term.year
    )


def _query_label(subject: str, school_id: str | None) -> str:
    return f"school={school_id}" if school_id is not None else f"subject={subject}"


async def _fetch_page(
    client: CVCClient,
    term: Term,
    modality: str,
    subject: str,
    page: int,
    *,
    school_id: str | None = None,
) -> tuple[SearchPage, BeautifulSoup]:
    label = _query_label(subject, school_id)
    html = await client.search_html(term, modality, subject, page=page, school_id=school_id)
    if html is None:
        raise RuntimeError(
            f"CVC refresh incomplete at {term.code}/{modality} {label} page={page}; "
            "existing offerings were preserved"
        )
    soup = BeautifulSoup(html, "html.parser", parse_only=_SEARCH_STRAINER)
    parsed = parse_search_html(soup, term_code=term.code, modality=modality)
    if parsed.unparseable:
        log.warning(
            "Skipping %d/%d unrecognized CVC cards at %s/%s %s page=%d: %s",
            len(parsed.unparseable), parsed.card_count, term.code, modality, label, page,
            "; ".join(parsed.unparseable[:3]),
        )
    return parsed, soup


def _append_page(crawl: QueryCrawl, parsed: SearchPage) -> None:
    crawl.records.extend(parsed.records)
    crawl.pages += 1
    crawl.no_matching_sessions += parsed.no_matching_sessions


async def _crawl_query(
    client: CVCClient,
    term: Term,
    modality: str,
    subject: str = CVC_WILDCARD_SUBJECT,
    *,
    school_id: str | None = None,
    stop_on_cap: bool = False,
) -> QueryCrawl:
    crawl = QueryCrawl([])
    first_parsed, first_soup = await _fetch_page(
        client, term, modality, subject, 1, school_id=school_id
    )
    if first_parsed.card_count == 0:
        return crawl

    last_page = advertised_last_page(first_soup) or 1
    if stop_on_cap and last_page >= CVC_RESULT_WINDOW_CAP:
        return QueryCrawl([], pages=1, hit_window_cap=True)

    _append_page(crawl, first_parsed)
    if not has_next_page(first_soup):
        return crawl

    target_last = min(last_page, MAX_PAGES_PER_QUERY)
    last_soup = first_soup
    if target_last >= 2:
        rest = await asyncio.gather(*(
            _fetch_page(client, term, modality, subject, page, school_id=school_id)
            for page in range(2, target_last + 1)
        ))
        for parsed, soup in rest:
            if parsed.card_count == 0:
                return crawl
            _append_page(crawl, parsed)
            last_soup = soup

    page = target_last
    while has_next_page(last_soup):
        page += 1
        if page > MAX_PAGES_PER_QUERY:
            label = _query_label(subject, school_id)
            raise RuntimeError(
                f"CVC refresh hit the pagination safety cap at {term.code}/{modality} {label}; "
                "existing offerings were preserved"
            )
        parsed, last_soup = await _fetch_page(
            client, term, modality, subject, page, school_id=school_id
        )
        if parsed.card_count == 0:
            break
        _append_page(crawl, parsed)
    await _recover_replica_drift(client, term, modality, subject, crawl, school_id=school_id)
    return crawl


async def _recover_replica_drift(
    client: CVCClient,
    term: Term,
    modality: str,
    subject: str,
    crawl: QueryCrawl,
    *,
    school_id: str | None = None,
) -> None:
    """Re-fetch multi-page queries when duplicate URLs signal Elasticsearch replica drift."""
    expected = len(crawl.records)
    if crawl.pages < 2 or not expected:
        return
    seen = {record.source_ref for record in crawl.records}
    if len(seen) >= expected:
        return
    page_count = crawl.pages
    for _ in range(MAX_DRIFT_RECOVERY_PASSES):
        pages = await asyncio.gather(*(
            _fetch_page(client, term, modality, subject, page, school_id=school_id)
            for page in range(1, page_count + 1)
        ))
        crawl.pages += page_count
        for parsed, _soup in pages:
            for record in parsed.records:
                if record.source_ref not in seen:
                    seen.add(record.source_ref)
                    crawl.records.append(record)
        if len(seen) >= expected:
            return


async def _crawl_pair(
    client: CVCClient,
    term: Term,
    modality: str,
    *,
    school_ids: list[str],
    subjects: list[str] | None,
) -> QueryCrawl:
    if subjects is not None:
        crawls = await asyncio.gather(*(
            _crawl_query(client, term, modality, subject) for subject in subjects
        ))
        return _merge_crawls(crawls)

    wildcard = await _crawl_query(client, term, modality, CVC_WILDCARD_SUBJECT, stop_on_cap=True)
    if not wildcard.hit_window_cap:
        return wildcard
    if not school_ids:
        raise RuntimeError(
            f"CVC {term.code}/{modality} hit the {CVC_RESULT_WINDOW_CAP}-page cap with no schools "
            "discovered; existing offerings were preserved"
        )
    log.info(
        "%s/%s hit %d-page cap; partitioning across %d colleges",
        term.code, modality, CVC_RESULT_WINDOW_CAP, len(school_ids),
    )
    crawls = await asyncio.gather(*(
        _crawl_query(client, term, modality, CVC_WILDCARD_SUBJECT, school_id=school_id)
        for school_id in school_ids
    ))
    return _merge_crawls(crawls)


def _merge_crawls(crawls: Iterable[QueryCrawl]) -> QueryCrawl:
    merged = QueryCrawl([])
    for crawl in crawls:
        merged.records.extend(crawl.records)
        merged.pages += crawl.pages
        merged.no_matching_sessions += crawl.no_matching_sessions
    return merged


async def _ingest_terms_async(
    term_codes: list[str],
    db_path: Path,
    subjects: list[str] | None,
    allow_small_refresh: bool,
    concurrency: int,
) -> None:
    requested = [parse_code(code) for code in term_codes]
    async with CVCClient(concurrency=concurrency) as client:
        available_sessions, school_ids = await client.discover_filters()
        if available_sessions is not None:
            skipped = [t.label for t in requested if t.label not in available_sessions]
            terms = [t for t in requested if t.label in available_sessions]
            log.info(
                "CVC advertises %d sessions (%s) and %d colleges",
                len(available_sessions), ", ".join(sorted(available_sessions)), len(school_ids),
            )
            if skipped:
                log.info("Skipping unavailable CVC sessions: %s", ", ".join(skipped))
        else:
            terms = requested
        if not terms:
            log.info("None of the requested terms are currently available on CVC")
            return

        conn = db.connect(db_path)
        try:
            db.init_db(conn)
            term_ids = [ensure_term(conn, term) for term in terms]
            conn.commit()
            lookups = _load_offering_lookups(conn)
            _prepare_offering_staging(conn)
            totals = _empty_write_counts()
            started_at = time.monotonic()

            for term, modality in product(terms, MODALITIES):
                pair_started = time.monotonic()
                crawl = await _crawl_pair(
                    client, term, modality, school_ids=school_ids, subjects=subjects
                )
                counts = write_offerings(
                    conn, crawl.records, term, staging=True, lookups=lookups
                )
                _add_write_counts(totals, counts)
                log.info(
                    "  %s/%s: %d pages, %d offerings (%d without sessions), %d upserts in %.1fs",
                    term.code, modality, crawl.pages, len(crawl.records),
                    crawl.no_matching_sessions, counts["written"], time.monotonic() - pair_started,
                )

            for term, term_id in zip(terms, term_ids):
                distinct_count = conn.execute(
                    "SELECT COUNT(*) FROM cvc_offerings_staging WHERE term_id = ?", (term_id,)
                ).fetchone()[0]
                log.info("Term %s: %d distinct offerings", term.code, distinct_count)

            _validate_staged_offerings(
                conn, source="cvc", term_ids=term_ids, allow_small_refresh=allow_small_refresh
            )
            _publish_staged_offerings(conn, source="cvc", term_ids=term_ids)
            log.info("Totals in %.1fs: %s", time.monotonic() - started_at, totals)
        finally:
            conn.close()


def ingest_terms(
    term_codes: list[str],
    db_path: Path = db.DEFAULT_DB_PATH,
    subjects: list[str] | None = None,
    allow_small_refresh: bool = False,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(
        _ingest_terms_async(term_codes, db_path, subjects, allow_small_refresh, concurrency)
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--terms", default="", help="Comma-separated term codes, e.g. FA26,SP27")
    p.add_argument("--db", default=str(db.DEFAULT_DB_PATH))
    p.add_argument(
        "--subjects",
        default="",
        help="Optional comma-separated subject prefixes (default: wildcard crawl with college partitioning)",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help="Max concurrent CVC requests (default: %(default)s)",
    )
    p.add_argument(
        "--allow-small-refresh",
        action="store_true",
        help="Publish an unusually small CVC crawl after manually verifying it",
    )
    args = p.parse_args(argv)

    if args.terms:
        codes = [c.strip() for c in args.terms.split(",") if c.strip()]
    else:
        from datetime import date

        from .terms import upcoming_terms
        codes = [t.code for t in upcoming_terms(date.today())]

    subjects = None
    if args.subjects:
        subjects = [s.strip().upper() for s in args.subjects.split(",") if s.strip()]

    ingest_terms(
        codes,
        db_path=Path(args.db),
        subjects=subjects,
        allow_small_refresh=args.allow_small_refresh,
        concurrency=args.concurrency,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
