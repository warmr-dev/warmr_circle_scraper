"""The fast poller: find a new post, triage it once, and never lose one.

The failures these cover are the ones the old reader actually had: a watermark
that moved on a failed read, a pinned post hiding everything below it, and the
same post arriving twice because two readers flattened it differently.
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta

import pytest
import requests

from circle_leads.storage.database import Database, get_or_create_community
from circle_leads.storage.models import Community, WatchMode, WatchState
from circle_leads.watch.poller import (
    WatchTuning,
    check_community,
    ensure_watch_rows,
)

HOST = "example.circle.so"


@pytest.fixture
def db():
    return Database("sqlite:///" + tempfile.mktemp(suffix=".db"))


@pytest.fixture
def community(db):
    with db.session() as s:
        c = get_or_create_community(s, slug="example", url=f"https://{HOST}",
                                    platform="circle", watching=True)
        s.flush()
        return c.id


def make_record(rid: int, *, title="We are hiring a Flutter developer",
                body="We need someone for a three month contract, budget 8k.",
                pinned=False, created="2026-09-23T13:00:00.000Z", space="jobs"):
    return {
        "id": rid,
        "name": title,
        "slug": f"post-{rid}",
        "space_slug": space,
        "truncated_content": body,
        "created_at": created,
        "published_at": created,
        "pin_to_top": pinned,
        "pinned_at_top_of_space": False,
        "community_member": {"id": 1, "name": "Ann Poster"},
    }


class FakeResponse:
    def __init__(self, status=200, payload=None, etag=None, text=""):
        self.status_code = status
        self._payload = payload
        self.headers = {"etag": etag} if etag else {}
        self.content = b"x" if status != 304 else b""
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Answers feed requests from a scripted list, recording what was asked."""

    def __init__(self, pages):
        self.pages = pages          # list of FakeResponse, one per call
        self.calls = []
        self.headers = {}

    def get(self, url, headers=None, cookies=None, timeout=None, allow_redirects=None):
        self.calls.append({"url": url, "headers": dict(headers or {})})
        return self.pages[min(len(self.calls) - 1, len(self.pages) - 1)]


def feed(records, has_next=False, etag="W/\"abc\""):
    return FakeResponse(200, {"records": records, "has_next_page": has_next}, etag=etag)


def state_for(db, community_id, **overrides):
    with db.session() as s:
        row = s.scalar(
            __import__("sqlalchemy").select(WatchState).where(
                WatchState.community_id == community_id)
        )
        base = {
            "id": row.id, "community_id": row.community_id, "host": row.host,
            "mode": row.mode, "tier": row.tier, "last_post_id": row.last_post_id,
            "recent_ids": list(row.recent_ids or []), "etag": row.etag,
            "consecutive_errors": row.consecutive_errors,
        }
    base.update(overrides)
    return base


def read_row(db, community_id) -> WatchState:
    from sqlalchemy import select
    with db.session() as s:
        row = s.scalar(select(WatchState).where(WatchState.community_id == community_id))
        s.expunge(row)
        return row


class Requirements:
    excluded_content: list = []
    max_post_age_days = 0


def triage_spy(calls, leads=None):
    """Stand in for triage_records, with the same shape the caller reads.

    ``new_leads`` is a property on the real TriageResult, and the poller uses
    it to decide what to report -- a spy without it hides that.
    """
    def _triage(db, records, requirements, **kw):
        calls.append({"records": records, "community": kw.get("community")})

        class R:
            def __init__(self):
                self.leads = list(leads or [])
                self.already_seen = 0

            @property
            def new_leads(self):
                return [x for x in self.leads if not x.get("is_duplicate")]
        return R()
    return _triage


# --- the watch list -------------------------------------------------------

def test_ensure_watch_rows_picks_watched_communities(db, community):
    assert ensure_watch_rows(db) == 1
    assert read_row(db, community).host == HOST
    # Running it again must not add the same community twice.
    assert ensure_watch_rows(db) == 0


def test_a_new_row_starts_on_the_tier_its_history_earns(db, community):
    """Everything on the fast tier is 86 requests a minute for 173 communities.

    The poller would not go faster; it would fall behind on all of them,
    including the ones that actually post.
    """
    from datetime import datetime, timedelta

    from circle_leads.storage.database import get_or_create_community, upsert_post
    from circle_leads.storage.models import WatchState
    from sqlalchemy import select

    with db.session() as s:
        quiet = get_or_create_community(s, slug="quiet", url="https://quiet.circle.so",
                                        platform="circle", watching=True)
        s.flush()
        quiet_id = quiet.id
        upsert_post(s, community_id=community, record={
            "source_content_id": "1", "content": "We are hiring",
            "published_at": datetime.utcnow() - timedelta(days=1)})

    ensure_watch_rows(db, quiet_days=14)

    with db.session() as s:
        tiers = {r.community_id: r.tier for r in s.scalars(select(WatchState))}
    assert tiers[community] == "fast"      # posted yesterday
    assert tiers[quiet_id] == "slow"       # never posted


def test_a_community_without_a_host_is_not_watched(db):
    with db.session() as s:
        s.add(Community(slug="nohost", url="https://discover.circle.so/products/x",
                        platform="circle", watching=True, host=None))
    assert ensure_watch_rows(db) == 0


# --- the first pass -------------------------------------------------------

def test_first_pass_only_sets_the_watermark(db, community, monkeypatch):
    """The archive came in through the harvest; re-triaging it would re-send leads."""
    ensure_watch_rows(db)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))

    session = FakeSession([feed([make_record(30), make_record(29)])])
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning(), use_llm=False)

    assert out.status == "ok" and out.new_posts == 0
    assert calls == []                      # nothing was triaged
    row = read_row(db, community)
    assert row.last_post_id == 30
    assert set(row.recent_ids) == {29, 30}


# --- finding new posts ----------------------------------------------------

def test_the_first_pass_reads_one_page_only(db, community, monkeypatch):
    """Seeding wants one number, not the archive.

    Every record on page one counts as new when there is no watermark yet, so
    without a guard the loop pages to max_pages on every community -- five
    times the requests, on every community in the list, to learn where each
    feed currently is.
    """
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))

    pages = [
        feed([make_record(30), make_record(29)], has_next=True),
        feed([make_record(28), make_record(27)], has_next=True),
    ]
    session = FakeSession(pages)
    check_community(db, state_for(db, community), Requirements(),
                    session=session, tuning=WatchTuning(per_page=2))

    assert len(session.calls) == 1
    assert read_row(db, community).last_post_id == 30


def test_a_new_post_is_triaged_once_and_moves_the_watermark(db, community, monkeypatch):
    ensure_watch_rows(db)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))
    tuning = WatchTuning()

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)

    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([feed([make_record(31), make_record(30)])]),
                          tuning=tuning)

    assert out.new_posts == 1
    assert len(calls) == 1
    assert [r["source_content_id"] for r in calls[0]["records"]] == ["31"]
    assert calls[0]["community"] == "example"       # the slug the harvest uses
    assert read_row(db, community).last_post_id == 31


def test_an_already_seen_post_is_not_triaged_again(db, community, monkeypatch):
    ensure_watch_rows(db)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))
    tuning = WatchTuning()

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(31)])]), tuning=tuning)
    calls.clear()
    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([feed([make_record(31)])]), tuning=tuning)

    assert out.new_posts == 0 and calls == []


def test_a_burst_is_paged_back_until_a_known_id(db, community, monkeypatch):
    ensure_watch_rows(db)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))
    tuning = WatchTuning(per_page=2)

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(10)])]), tuning=tuning)

    pages = [
        feed([make_record(14), make_record(13)], has_next=True),
        feed([make_record(12), make_record(11)], has_next=True),
        feed([make_record(10), make_record(9)], has_next=True),
    ]
    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession(pages), tuning=tuning)

    assert out.new_posts == 4
    ids = [r["source_content_id"] for r in calls[0]["records"]]
    assert ids == ["11", "12", "13", "14"]          # oldest first
    assert read_row(db, community).last_post_id == 14


def test_a_page_of_only_pinned_posts_does_not_hide_what_is_below(db, community, monkeypatch):
    """A pinned post sits at the top forever; stopping there loses every new post."""
    ensure_watch_rows(db)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))
    tuning = WatchTuning(per_page=2)

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(5, pinned=True)])]),
                    tuning=tuning)

    pages = [
        feed([make_record(5, pinned=True), make_record(4, pinned=True)], has_next=True),
        feed([make_record(7), make_record(3)], has_next=False),
    ]
    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession(pages), tuning=tuning)

    assert out.new_posts == 1
    assert [r["source_content_id"] for r in calls[0]["records"]] == ["7"]


# --- failures must not move the watermark ---------------------------------

@pytest.mark.parametrize("response,expected", [
    (FakeResponse(429), "ratelimited"),
    (FakeResponse(503, text="<title>just a moment</title>"), "challenge"),
    (FakeResponse(500), "http_500"),
])
def test_a_refused_read_keeps_the_watermark(db, community, monkeypatch, response, expected):
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    tuning = WatchTuning()

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    before = read_row(db, community).last_post_id

    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([response]), tuning=tuning)

    assert out.status == expected
    row = read_row(db, community)
    assert row.last_post_id == before
    assert row.consecutive_errors == 1


def test_a_network_error_keeps_the_watermark(db, community, monkeypatch):
    ensure_watch_rows(db)
    tuning = WatchTuning()
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)

    class Broken(FakeSession):
        def get(self, *a, **k):
            raise requests.ConnectTimeout("nope")

    out = check_community(db, state_for(db, community), Requirements(),
                          session=Broken([]), tuning=tuning)
    assert out.status == "error"
    assert read_row(db, community).last_post_id == 30


def test_repeated_failures_back_off(db, community, monkeypatch):
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    tuning = WatchTuning()
    gaps = []
    for _ in range(3):
        check_community(db, state_for(db, community), Requirements(),
                        session=FakeSession([FakeResponse(429)]), tuning=tuning)
        row = read_row(db, community)
        gaps.append(row.next_check_at - row.last_checked_at)
    assert gaps[0] < gaps[1] < gaps[2]


# --- 304, the cheap path --------------------------------------------------

def test_not_modified_costs_nothing_and_keeps_state(db, community, monkeypatch):
    ensure_watch_rows(db)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))
    tuning = WatchTuning()

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)], etag='W/"v1"')]),
                    tuning=tuning)

    session = FakeSession([FakeResponse(304)])
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=tuning)

    assert out.status == "not_modified" and calls == []
    assert session.calls[0]["headers"].get("If-None-Match") == 'W/"v1"'
    assert read_row(db, community).last_post_id == 30


# --- access changes -------------------------------------------------------

def test_a_feed_that_closes_without_a_session_is_switched_off(db, community, monkeypatch):
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([FakeResponse(401)]), tuning=WatchTuning())
    assert out.status == "unauthorized"
    assert read_row(db, community).mode == WatchMode.OFF.value


def test_a_cookie_feed_that_starts_refusing_is_reported_once(db, community, monkeypatch):
    from sqlalchemy import select

    from circle_leads.storage.models import Community

    ensure_watch_rows(db)
    with db.session() as s:
        row = s.scalar(select(WatchState).where(WatchState.community_id == community))
        row.mode = WatchMode.COOKIE.value
        row.last_status = "ok"
        row.last_post_id = 10
        s.get(Community, community).name = "Example Club"
    sent = []
    monkeypatch.setattr(
        "circle_leads.notify.cookies.cookie_problem",
        lambda community, problem, *, host: sent.append((community, problem, host)) or True,
    )

    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([FakeResponse(401)]), tuning=WatchTuning())
    assert out.status == "unauthorized"
    assert sent == [(
        "Example Club",
        "Куки не действуют. Нужно зайти и отправить сессию заново.",
        HOST,
    )]

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(401)]), tuning=WatchTuning())
    assert len(sent) == 1


def test_a_paused_community_is_not_told_about_a_dead_cookie(db, community, monkeypatch):
    from circle_leads.notify.cookies import report_cookie_death
    from circle_leads.storage.models import CircleConnection, ConnectionPriority

    with db.session() as s:
        s.add(CircleConnection(host=HOST, community_id=community,
                               priority=ConnectionPriority.PAUSED.value))
    sent = []
    monkeypatch.setattr(
        "circle_leads.notify.cookies.cookie_problem",
        lambda *a, **k: sent.append(a) or True,
    )
    assert report_cookie_death(db, HOST, community_id=community) is False
    assert sent == []


def test_a_scan_reports_a_login_only_when_it_newly_dies(db, monkeypatch):
    from circle_leads.scanning import _report_new_session_death
    from circle_leads.storage.models import ConnectionState

    sent = []
    monkeypatch.setattr(
        "circle_leads.notify.cookies.report_cookie_death",
        lambda *a, **k: sent.append(a) or True,
    )
    _report_new_session_death(db, HOST, ConnectionState.CONNECTED, None)
    _report_new_session_death(db, HOST, ConnectionState.SESSION_EXPIRED,
                              ConnectionState.SESSION_EXPIRED.value)
    _report_new_session_death(db, HOST, ConnectionState.SESSION_EXPIRED,
                              ConnectionState.CONNECTED.value)
    assert len(sent) == 1


def test_a_feed_that_closes_with_a_session_stored_switches_to_cookie(db, community, monkeypatch):
    from circle_leads.web.replay_store import connect_host
    ensure_watch_rows(db)
    connect_host(db, HOST, [{"name": "_circle_session", "value": "x"}],
                 member_label="test")
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(401)]), tuning=WatchTuning())
    assert read_row(db, community).mode == WatchMode.COOKIE.value


def test_a_switched_off_feed_that_answers_again_is_read_again(db, community, monkeypatch):
    """A private community that opened up used to stay on the once-a-day
    check for good, its posts readable all along."""
    from sqlalchemy import select

    ensure_watch_rows(db)
    with db.session() as s:
        s.scalar(select(WatchState).where(WatchState.community_id == community)).mode = (
            WatchMode.OFF.value)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))

    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([feed([make_record(10)])]), tuning=WatchTuning())
    assert out.status == "ok"
    row = read_row(db, community)
    assert row.mode == WatchMode.ANON.value
    assert row.next_check_at - row.last_checked_at < timedelta(hours=1)


def test_a_switched_off_feed_that_still_refuses_stays_off(db, community, monkeypatch):
    from sqlalchemy import select

    ensure_watch_rows(db)
    with db.session() as s:
        s.scalar(select(WatchState).where(WatchState.community_id == community)).mode = (
            WatchMode.OFF.value)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(401)]), tuning=WatchTuning())
    row = read_row(db, community)
    assert row.mode == WatchMode.OFF.value
    assert row.next_check_at - row.last_checked_at > timedelta(hours=12)


def test_a_dead_host_is_switched_off(db, community, monkeypatch):
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(404)]), tuning=WatchTuning())
    row = read_row(db, community)
    assert row.mode == WatchMode.OFF.value
    assert row.next_check_at - row.last_checked_at > timedelta(hours=12)


# --- tiers ----------------------------------------------------------------

def test_a_quiet_community_drops_to_the_slow_tier_and_a_post_brings_it_back(
    db, community, monkeypatch
):
    ensure_watch_rows(db)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))
    tuning = WatchTuning(quiet_days=14)

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)

    from sqlalchemy import select
    with db.session() as s:
        row = s.scalar(select(WatchState).where(WatchState.community_id == community))
        row.created_at = datetime(2026, 1, 1)
        row.last_new_at = None

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    assert read_row(db, community).tier == "slow"

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(31), make_record(30)])]),
                    tuning=tuning)
    assert read_row(db, community).tier == "fast"


def test_the_fast_tier_is_checked_sooner_than_the_slow_one(db, community, monkeypatch):
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    tuning = WatchTuning(fast_interval=120, slow_interval=900, jitter=0.0)

    # Seed, then find a post: that promotion is what puts a community on the
    # fast tier in the first place.
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(31), make_record(30)])]),
                    tuning=tuning)
    assert read_row(db, community).tier == "fast"
    fast_gap = (read_row(db, community).next_check_at
                - read_row(db, community).last_checked_at)

    # The row's tier is what counts, not what the caller was handed: the poller
    # re-reads it so a community promoted mid-cycle is scheduled correctly.
    from sqlalchemy import select
    with db.session() as s:
        row = s.scalar(select(WatchState).where(WatchState.community_id == community))
        row.tier = "slow"
        row.last_new_at = datetime(2026, 1, 1)

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(304)]), tuning=tuning)
    slow_gap = (read_row(db, community).next_check_at
                - read_row(db, community).last_checked_at)

    assert fast_gap < slow_gap


# --- reporting ------------------------------------------------------------

def test_a_new_lead_is_reported_once(db, community, monkeypatch):
    """The lead is already saved and already on its way to Vini by then."""
    ensure_watch_rows(db)
    sent = []
    monkeypatch.setattr("circle_leads.notify.send",
                        lambda text, **kw: sent.append((text, kw.get("dedup_key"))) or True)
    lead = {"job_title": "Flutter developer", "lead_score": 71,
            "budget": "8k", "url": "https://example.circle.so/c/jobs/post-31",
            "evidence_quote": "We need someone for three months",
            "is_duplicate": False}
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records",
                        triage_spy([], leads=[lead]))
    tuning = WatchTuning()

    from circle_leads.watch.poller import run_watch  # noqa: F401  (import path check)

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([feed([make_record(31), make_record(30)])]),
                          tuning=tuning)

    assert len(out.lead_payloads) == 1
    from circle_leads.watch.poller import _report_leads
    _report_leads(out)
    assert len(sent) == 1
    text, key = sent[0]
    assert "Flutter developer" in text
    assert key == "lead:https://example.circle.so/c/jobs/post-31:example"


def test_a_duplicate_lead_is_not_reported(db, community, monkeypatch):
    ensure_watch_rows(db)
    lead = {"job_title": "Flutter developer", "is_duplicate": True}
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records",
                        triage_spy([], leads=[lead]))
    tuning = WatchTuning()

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([feed([make_record(31), make_record(30)])]),
                          tuning=tuning)
    assert out.lead_payloads == []


def test_reporting_failure_does_not_break_the_poller(db, community, monkeypatch):
    ensure_watch_rows(db)
    lead = {"job_title": "Flutter developer", "is_duplicate": False}
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records",
                        triage_spy([], leads=[lead]))
    monkeypatch.setattr("circle_leads.notify.send",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("telegram down")))
    tuning = WatchTuning()

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    out = check_community(db, state_for(db, community), Requirements(),
                          session=FakeSession([feed([make_record(31), make_record(30)])]),
                          tuning=tuning)
    from circle_leads.watch.poller import _report_leads
    _report_leads(out)                       # must not raise
    assert read_row(db, community).last_post_id == 31


# --- who gets into the watch list at all ----------------------------------

def test_a_directory_community_is_still_a_circle_community(db):
    """platform="discover" meant "found via Circle's own directory", not "not Circle".

    Matching only platform="circle" here left eight ICP-fit communities out of
    the watch list, three of them with posts already read and a stored session.
    """
    with db.session() as s:
        s.add(Community(slug="viadirectory", url="https://viadirectory.circle.so",
                        platform="discover", host="viadirectory.circle.so",
                        icp_flag=True))
    assert ensure_watch_rows(db) == 1


def test_a_community_on_another_platform_is_not_watched(db):
    """A marketing site that merely had a Circle directory card has no feed."""
    with db.session() as s:
        s.add(Community(slug="notcircle", url="https://example.com",
                        platform="other", host="example.com", icp_flag=True))
    assert ensure_watch_rows(db) == 0


def test_the_running_poller_picks_up_communities_added_after_it_started(db, monkeypatch):
    """The list used to be built only by `watch --sync`, which the service never passes.

    Everything discovery and the ICP pass found after the last manual sync was
    invisible to the poller until someone restarted it with the flag.
    """
    from circle_leads.watch import poller

    with db.session() as s:
        s.add(Community(slug="late", url="https://late.circle.so",
                        platform="circle", host="late.circle.so", icp_flag=True))

    # No network: the loop should add the row before it looks for work.
    monkeypatch.setattr(poller, "due_states", lambda _db: [])
    poller.run_watch(db, once=True)

    from sqlalchemy import select

    with db.session() as s:
        hosts = set(s.scalars(select(WatchState.host)).all())
    assert "late.circle.so" in hosts


def test_the_loop_survives_its_own_five_minute_reload(db, monkeypatch):
    """The branch that only runs after 300s crashed with a NameError.

    run_watch was one function with its imports local to it. Splitting the
    loop into _run_watch_loop left the reload call site looking at a name that
    did not exist in its own scope -- so the service started cleanly, ran for
    five minutes, and died. Every five minutes. The tests all passed because
    `once=True` returned before the timer ever expired.
    """
    from circle_leads.watch import poller

    # Every reading of the clock jumps a long way, so the first pass through
    # the loop is already past both the 300s config reload and the resync.
    ticks = iter([10_000 + 1_000 * n for n in range(50)])
    monkeypatch.setattr(poller.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(poller, "due_states", lambda _db: [])

    reloads = []
    import circle_leads.storage.settings_store as store

    real = store.load_effective_requirements
    monkeypatch.setattr(
        store, "load_effective_requirements",
        lambda d: (reloads.append(1), real(d))[1])

    poller.run_watch(db, once=True)          # must not raise
    assert reloads, "the reload branch never ran, so this test proves nothing"


# --- members are read every 2 minutes ---------------------------------------

def test_storing_a_session_puts_the_community_on_the_fast_tier_now(db):
    """Exit Five: a custom domain, no platform recorded, a session stored from
    the extension -- and no watch row at all, so nothing read it quickly."""
    from circle_leads.web.replay_store import connect_host
    with db.session() as s:
        c = get_or_create_community(s, slug="community.exitfive.com",
                                    url="https://community.exitfive.com")
        s.flush()
        cid = c.id

    connect_host(db, "community.exitfive.com", [{"name": "_circle_session", "value": "x"}])

    row = read_row(db, cid)
    assert row.tier == "fast"
    assert row.next_check_at <= datetime.utcnow()


def test_a_session_for_a_host_we_have_never_seen_creates_its_row(db):
    from circle_leads.web.replay_store import connect_host
    connect_host(db, "new.example.com", [{"name": "_circle_session", "value": "x"}])
    with db.session() as s:
        from sqlalchemy import select
        from circle_leads.storage.models import CircleConnection
        c = s.scalar(select(Community).where(Community.host == "new.example.com"))
        assert c is not None and c.watching
        cid = c.id
        conn = s.scalar(select(CircleConnection).where(
            CircleConnection.host == "new.example.com"))
        assert conn is not None and conn.community_id == cid
    assert read_row(db, cid).tier == "fast"
    assert read_row(db, cid).mode == WatchMode.COOKIE.value


def test_a_joined_community_with_no_posts_starts_fast(db):
    from circle_leads.storage.models import JoinStatus
    with db.session() as s:
        c = get_or_create_community(s, slug="joined", url="https://joined.circle.so",
                                    platform="circle",
                                    join_status=JoinStatus.JOINED.value)
        s.flush()
        cid = c.id
    ensure_watch_rows(db, quiet_days=14)
    assert read_row(db, cid).tier == "fast"
    assert read_row(db, cid).mode == WatchMode.ANON.value


def test_the_resync_lifts_a_member_left_on_the_slow_tier_or_off(db, community):
    from circle_leads.web.replay_store import store_session
    from sqlalchemy import select
    ensure_watch_rows(db)
    with db.session() as s:
        row = s.scalar(select(WatchState).where(WatchState.community_id == community))
        row.tier, row.mode = "slow", WatchMode.OFF.value
    # store_session alone: the row predates the rule, nothing lifted it yet.
    store_session(db, HOST, [{"name": "_circle_session", "value": "x"}])

    ensure_watch_rows(db)
    row = read_row(db, community)
    assert row.tier == "fast"
    assert row.mode == WatchMode.COOKIE.value


def test_an_anonymous_row_with_a_stored_session_is_read_in_cookie_mode(db, community):
    """One public space answers the home feed with 200 and no cookies, so a
    row left on anon never sends the member session and never sees the
    private spaces. The resync switches it."""
    from circle_leads.web.replay_store import store_session

    ensure_watch_rows(db)
    assert read_row(db, community).mode == WatchMode.ANON.value
    store_session(db, HOST, [{"name": "_circle_session", "value": "member"}])

    ensure_watch_rows(db)
    assert read_row(db, community).mode == WatchMode.COOKIE.value


def test_watch_member_now_switches_anonymous_to_cookie_when_a_session_exists(db, community):
    from circle_leads.watch.poller import watch_member_now
    from circle_leads.web.replay_store import store_session

    ensure_watch_rows(db)
    store_session(db, HOST, [{"name": "_circle_session", "value": "member"}])
    watch_member_now(db, HOST)
    assert read_row(db, community).mode == WatchMode.COOKIE.value


def test_a_paid_community_with_a_session_starts_on_cookie(db):
    from circle_leads.web.replay_store import store_session

    with db.session() as s:
        c = get_or_create_community(s, slug="paid-bought", url="https://paid-bought.circle.so",
                                    platform="circle")
        c.join_type = "paid"
        c.icp_flag = True
        s.flush()
        cid = c.id
    store_session(db, "paid-bought.circle.so", [{"name": "_circle_session", "value": "bought"}])

    ensure_watch_rows(db)
    assert read_row(db, cid).mode == WatchMode.COOKIE.value


def test_cookie_mode_sends_the_stored_session_on_a_feed_that_also_answers_anonymously(
        db, community, monkeypatch):
    from circle_leads.web.replay_store import connect_host

    connect_host(db, HOST, [{"name": "_circle_session", "value": "member"}])
    assert read_row(db, community).mode == WatchMode.COOKIE.value
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))

    class Recording:
        def __init__(self):
            self.cookies = None
            self.headers = {}

        def get(self, url, headers=None, cookies=None, timeout=None, allow_redirects=None):
            self.cookies = cookies
            return feed([make_record(30)])

    session = Recording()
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())
    assert out.status == "ok"
    assert session.cookies == {"_circle_session": "member"}


def test_connect_host_links_the_community_and_does_not_replace_an_existing_link(db, community):
    from sqlalchemy import select
    from circle_leads.storage.models import CircleConnection, ConnectionState
    from circle_leads.web.replay_store import connect_host

    connect_host(db, HOST, [{"name": "_circle_session", "value": "member"}])
    with db.session() as s:
        conn = s.scalar(select(CircleConnection).where(CircleConnection.host == HOST))
        assert conn.community_id == community

    with db.session() as s:
        other = get_or_create_community(s, slug="other", url="https://other.circle.so",
                                        platform="circle")
        s.flush()
        other_id = other.id
        conn = s.scalar(select(CircleConnection).where(CircleConnection.host == HOST))
        conn.community_id = other_id
        conn.state = ConnectionState.CONNECTED.value
    connect_host(db, HOST, [{"name": "_circle_session", "value": "member"}])
    with db.session() as s:
        conn = s.scalar(select(CircleConnection).where(CircleConnection.host == HOST))
        assert conn.community_id == other_id


def test_a_quiet_member_stays_on_the_fast_tier(db, community, monkeypatch):
    from circle_leads.web.replay_store import connect_host
    from sqlalchemy import select
    connect_host(db, HOST, [{"name": "_circle_session", "value": "x"}])
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    tuning = WatchTuning(quiet_days=14)
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    with db.session() as s:
        row = s.scalar(select(WatchState).where(WatchState.community_id == community))
        row.created_at = datetime(2026, 1, 1)
        row.last_new_at = None

    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    assert read_row(db, community).tier == "fast"


def test_a_join_puts_the_community_on_the_fast_tier(db):
    from circle_leads.join.joiner import _persist_terminal_outcome
    from circle_leads.storage.models import JoinStatus
    with db.session() as s:
        c = get_or_create_community(s, slug="fresh", url="https://fresh.circle.so",
                                    platform="circle", icp_flag=True)
        s.flush()
        cid = c.id

    _persist_terminal_outcome(db, cid, JoinStatus.JOINED.value, "joined")

    row = read_row(db, cid)
    assert row.tier == "fast"
    assert row.next_check_at <= datetime.utcnow()


# --- members the home feed refuses: read space by space ------------------------

class RoutedSession:
    """Answers by URL: the home feed, the spaces list, one space's posts.

    ``routes`` maps a marker -- "feed", "spaces", or a space id as a string --
    to a response, or to a list of responses served in turn.
    """

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.headers = {}

    def get(self, url, headers=None, cookies=None, timeout=None, allow_redirects=None):
        if "home_page_posts" in url:
            key = "feed"
        elif "/posts" in url:
            key = url.split("/internal_api/spaces/")[1].split("/")[0]
        else:
            key = "spaces"
        self.calls.append({"key": key, "cookies": cookies})
        answer = self.routes[key]
        if isinstance(answer, list):
            return answer.pop(0) if len(answer) > 1 else answer[0]
        return answer


def spaces(*pairs):
    return FakeResponse(200, [{"id": sid, "slug": slug} for sid, slug in pairs])


@pytest.fixture(autouse=True)
def _forget_member_spaces():
    from circle_leads.watch import poller
    poller._member_spaces.clear()
    yield
    poller._member_spaces.clear()


def _member_row(db, community):
    from circle_leads.web.replay_store import connect_host
    from sqlalchemy import select
    ensure_watch_rows(db)
    connect_host(db, HOST, [{"name": "_circle_session", "value": "x"}], member_label="4")
    with db.session() as s:
        s.scalar(select(WatchState).where(WatchState.community_id == community)).mode = (
            WatchMode.COOKIE.value)


def test_a_member_the_feed_refuses_is_read_space_by_space(db, community, monkeypatch):
    """onstartups, talentcollective, future-of-saas and engage.techsoup: the
    home feed said 401 to sessions that read their spaces (2026-09-29)."""
    _member_row(db, community)
    calls = []
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy(calls))
    session = RoutedSession({
        "feed": FakeResponse(401),
        "spaces": spaces((1, "general"), (2, "locked"), (3, "jobs")),
        "1": feed([make_record(101, space="general")]),
        "2": FakeResponse(401),
        "3": feed([make_record(103, space="jobs")]),
    })

    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())
    assert out.status == "ok"
    assert "2 of 3" in out.detail
    assert not calls                      # the first pass only sets the watermark
    assert read_row(db, community).last_post_id == 103

    session.routes.update({
        "1": feed([make_record(101, space="general")]),
        "3": feed([make_record(104, space="jobs"), make_record(103, space="jobs")]),
    })
    session.calls.clear()
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())
    assert out.status == "ok" and out.new_posts == 1
    assert [c["key"] for c in session.calls] == ["1", "3"]   # no feed, no relisting
    assert all(c["cookies"] for c in session.calls)
    (post,) = calls[0]["records"]
    assert post["source_content_id"] == "104"
    assert post["url"] == f"https://{HOST}/c/jobs/post-104"
    assert post["permission_reference"] == "member_session"
    row = read_row(db, community)
    assert row.last_post_id == 104
    assert row.consecutive_errors == 0
    assert row.mode == WatchMode.COOKIE.value


def test_a_member_no_space_opens_for_reads_nothing(db, community, monkeypatch):
    _member_row(db, community)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    session = RoutedSession({
        "feed": FakeResponse(401),
        "spaces": spaces((1, "a"), (2, "b")),
        "1": FakeResponse(401),
        "2": FakeResponse(401),
    })
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())
    assert out.status == "unauthorized"
    assert "none of the 2" in out.detail
    assert read_row(db, community).last_post_id is None


def _post_in(db, community, space_slug, pid):
    from circle_leads.storage.models import Post
    with db.session() as s:
        s.add(Post(community_id=community, source_content_id=str(pid), content="x",
                   url=f"https://{HOST}/c/{space_slug}/post-{pid}", dedup_hash=f"h{pid}"))


def test_the_spaces_we_have_read_are_tried_first_and_are_enough(db, community, monkeypatch):
    """TechSoup lists 222 spaces to a member who can read one of them: the
    one our stored posts came from is tried first, and once it opens the
    other 221 are left to the cookie scan."""
    _member_row(db, community)
    _post_in(db, community, "jobs", 5)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    session = RoutedSession({
        "feed": FakeResponse(401),
        "spaces": spaces((1, "general"), (2, "random"), (3, "jobs")),
        "1": FakeResponse(401),
        "2": feed([make_record(102, space="random")]),
        "3": feed([make_record(103, space="jobs")]),
    })
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())
    assert out.status == "ok"
    assert "1 of 3" in out.detail
    assert [c["key"] for c in session.calls] == ["feed", "spaces", "3"]


def test_when_no_space_we_have_read_opens_the_others_are_tried(db, community, monkeypatch):
    _member_row(db, community)
    _post_in(db, community, "jobs", 5)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    session = RoutedSession({
        "feed": FakeResponse(401),
        "spaces": spaces((1, "general"), (3, "jobs")),
        "1": feed([make_record(101, space="general")]),
        "3": FakeResponse(401),
    })
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())
    assert out.status == "ok"
    assert [c["key"] for c in session.calls] == ["feed", "spaces", "3", "1"]


def test_a_space_that_closes_makes_the_next_check_learn_again(db, community, monkeypatch):
    _member_row(db, community)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    session = RoutedSession({
        "feed": FakeResponse(401),
        "spaces": spaces((3, "jobs")),
        "3": [feed([make_record(103, space="jobs")]), FakeResponse(401)],
    })
    check_community(db, state_for(db, community), Requirements(),
                    session=session, tuning=WatchTuning())
    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())
    assert out.status == "unauthorized"

    session.calls.clear()
    check_community(db, state_for(db, community), Requirements(),
                    session=session, tuning=WatchTuning())
    assert [c["key"] for c in session.calls][:2] == ["feed", "spaces"]


# --- addresses that stopped working for good ----------------------------------

def _redirect(location):
    resp = FakeResponse(301)
    resp.headers["location"] = location
    return resp


def test_a_domain_that_redirects_elsewhere_is_parked_after_five_tries(db, community, monkeypatch):
    """community.hailerz.com -> www.hailerz.com: 150 retries in a week."""
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    session = FakeSession([_redirect("https://www.example.com/")])
    for attempt in range(1, 6):
        out = check_community(db, state_for(db, community), Requirements(),
                              session=session, tuning=WatchTuning())
        assert out.status == "moved"
        assert out.detail == "HTTP 301 -> https://www.example.com/"
        expected = WatchMode.OFF.value if attempt == 5 else WatchMode.ANON.value
        assert read_row(db, community).mode == expected


def test_a_domain_circle_no_longer_serves_is_parked_after_five_tries(db, community, monkeypatch):
    """network.expa.com: still a CNAME to Circle, no certificate there."""
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))

    class DeadCertificate(FakeSession):
        def get(self, *args, **kwargs):
            raise requests.exceptions.SSLError("sslv3 alert handshake failure")

    for _ in range(5):
        out = check_community(db, state_for(db, community), Requirements(),
                              session=DeadCertificate([]), tuning=WatchTuning())
    assert out.status == "tls_error"
    row = read_row(db, community)
    assert row.mode == WatchMode.OFF.value
    assert row.next_check_at - row.last_checked_at > timedelta(hours=12)


class _CircleHost(requests.adapters.BaseAdapter):
    """A Circle host behind a real requests.Session: it answers a member only
    when exactly one ``_circle_session`` -- the live one -- comes in."""

    def __init__(self, live):
        super().__init__()
        self.live = live
        self.sent = []

    def send(self, request, **kwargs):
        import json
        pairs = [p.strip().split("=", 1) for p in (request.headers.get("Cookie") or "").split(";")
                 if "=" in p]
        self.sent.append(pairs)
        member = [v for k, v in pairs if k == "_circle_session"] == [self.live]
        resp = requests.Response()
        resp.status_code = 200 if member else 401
        resp._content = json.dumps(
            {"records": [], "has_next_page": False} if member
            else {"message": "You cannot perform this action."}).encode()
        resp.headers = requests.structures.CaseInsensitiveDict(
            {"Content-Type": "application/json"})
        resp.url, resp.request = request.url, request
        return resp

    def close(self):
        pass


def test_a_pasted_session_is_not_shadowed_by_a_dead_copy_in_the_watchers_jar(db, community):
    """exitfive and everythingmarketplaces, 2026-11-06: their sessions were
    pasted again at 13:10 and read fine everywhere else, but the watcher --
    up since 12:41 -- kept the old ``_circle_session`` Circle had handed back
    to it, sent both, and got 401 until it was restarted."""
    from sqlalchemy import select
    from circle_leads.web.replay_store import connect_host

    ensure_watch_rows(db)
    connect_host(db, HOST, [{"name": "_circle_session", "value": "live"},
                            {"name": "user_session_identifier", "value": "u"}],
                 member_label="person")
    with db.session() as s:
        s.scalar(select(WatchState).where(WatchState.community_id == community)).mode = (
            WatchMode.COOKIE.value)
    circle = _CircleHost(live="live")
    session = requests.Session()
    session.mount("https://", circle)
    session.cookies.set("_circle_session", "dead", domain=HOST, path="/")
    session.cookies.set("__cf_bm", "cf", domain="." + HOST, path="/")

    out = check_community(db, state_for(db, community), Requirements(),
                          session=session, tuning=WatchTuning())

    assert out.status != "unauthorized", out.detail
    first = dict(circle.sent[0])
    assert [k for k, _ in circle.sent[0]].count("_circle_session") == 1
    assert first["_circle_session"] == "live"
    assert first["__cf_bm"] == "cf"           # the jar's other cookies still go out


def _sql(db, fn) -> list[str]:
    from sqlalchemy import event

    statements: list[str] = []

    def _record(conn, cursor, statement, *args):
        statements.append(" ".join(statement.split()).lower())

    event.listen(db.engine, "before_cursor_execute", _record)
    try:
        fn()
    finally:
        event.remove(db.engine, "before_cursor_execute", _record)
    return statements


def test_a_quiet_check_does_not_read_the_watermark_back(db, community, monkeypatch):
    """The wide column on watch_state is recent_ids. A 304 already has it
    from the batch that scheduled the check, so finishing must not fetch it."""
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    state = state_for(db, community)
    statements = _sql(db, lambda: check_community(
        db, state, Requirements(),
        session=FakeSession([FakeResponse(304)]),
        tuning=WatchTuning(jitter=0.0),
    ))
    selected = [q for q in statements if q.startswith("select") and "watch_state" in q]
    assert selected, statements
    assert all("recent_ids" not in q and "last_detail" not in q for q in selected), selected
    assert not any(q.startswith("select") and " from communities" in q for q in statements)


def test_due_states_leaves_the_unread_columns_behind(db, community):
    ensure_watch_rows(db)
    from circle_leads.watch.poller import due_states

    with db.session() as s:
        from sqlalchemy import select
        row = s.scalar(select(WatchState).where(WatchState.community_id == community))
        row.next_check_at = datetime(2020, 1, 1)
    statements = _sql(db, lambda: due_states(db))
    selected = [q for q in statements if "from watch_state" in q and q.startswith("select")]
    assert selected
    batch = [q for q in selected if "next_check_at" in q]
    assert batch
    # The batch carries the small counters finish used to re-read. The watermark
    # is not one of them: a cold cache loads that column on its own.
    assert all("recent_ids" not in q and "last_detail" not in q for q in batch)
    assert any("posts_seen" in q for q in batch)
    assert any("recent_ids" in q and "posts_seen" not in q for q in selected)
    again = _sql(db, lambda: due_states(db))
    assert not any("recent_ids" in q for q in again)


def test_a_public_fast_community_waits_five_minutes_and_a_member_two(db, community, monkeypatch):
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    tuning = WatchTuning(
        fast_interval=120, anon_fast_interval=300, slow_interval=900, jitter=0.0,
    )
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(30)])]), tuning=tuning)
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([feed([make_record(31), make_record(30)])]),
                    tuning=tuning)
    row = read_row(db, community)
    assert row.tier == "fast" and row.mode == WatchMode.ANON.value
    assert row.next_check_at - row.last_checked_at == timedelta(seconds=300)

    from circle_leads.storage.models import JoinStatus
    with db.session() as s:
        from sqlalchemy import select
        s.get(Community, community).join_status = JoinStatus.JOINED.value
        watched = s.scalar(select(WatchState).where(WatchState.community_id == community))
        watched.tier = "fast"
        watched.mode = WatchMode.ANON.value
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(304)]), tuning=tuning)
    row = read_row(db, community)
    assert row.mode == WatchMode.ANON.value
    assert row.next_check_at - row.last_checked_at == timedelta(seconds=120)

    from circle_leads.web.replay_store import connect_host
    connect_host(db, HOST, [{"name": "_circle_session", "value": "x"}])
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(304)]), tuning=tuning)
    row = read_row(db, community)
    assert row.mode == WatchMode.COOKIE.value
    assert row.next_check_at - row.last_checked_at == timedelta(seconds=120)


def test_an_error_still_backs_off_from_the_same_formula(db, community, monkeypatch):
    """Rate-limit backoff did not move when public feeds slowed down.

    The first refusal is ``300 * 2^consecutive`` (consecutive is already 1),
    which is the formula the member interval always used. It is not the
    public five-minute interval and not ``fast_interval``.
    """
    ensure_watch_rows(db)
    monkeypatch.setattr("circle_leads.triage.pipeline.triage_records", triage_spy([]))
    tuning = WatchTuning(
        fast_interval=120, anon_fast_interval=300, jitter=0.0,
    )
    check_community(db, state_for(db, community), Requirements(),
                    session=FakeSession([FakeResponse(429)]), tuning=tuning)
    row = read_row(db, community)
    assert row.next_check_at - row.last_checked_at == timedelta(seconds=600)


def test_the_public_interval_follows_the_setting_then_the_env(db, monkeypatch):
    from circle_leads.storage.settings_store import set_setting
    from circle_leads.watch.poller import resolve_anon_fast_interval

    monkeypatch.delenv("WATCH_ANON_FAST_INTERVAL", raising=False)
    assert resolve_anon_fast_interval(db) == 300
    monkeypatch.setenv("WATCH_ANON_FAST_INTERVAL", "450")
    assert resolve_anon_fast_interval(db) == 450
    set_setting(db, "watch_anon_fast_interval", "600")
    assert resolve_anon_fast_interval(db) == 600
    set_setting(db, "watch_anon_fast_interval", "5")  # too small to trust
    assert resolve_anon_fast_interval(db) == 450
