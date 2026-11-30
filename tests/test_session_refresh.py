"""Refresh an expired session without joining the community again.

No browser and no network. The login walk is steered by a stub page, and the
sweep is steered by a stub that records each visit.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from circle_leads.join.cdp_join import _ForeignLogin, _Walk
from circle_leads.session_refresh import (
    AccountProblem, ChosenAccount, choose_account, commit_refreshed_session,
    filter_community_cookies, record_refresh, route_for_host, run_refresh,
    select_hosts,
)
from circle_leads.storage.activity import log_activity
from circle_leads.storage.database import Database, get_or_create_community
from circle_leads.storage.models import (
    ActivityLog, CircleConnection, Community, ReplaySession, ScanJob, WatchState,
)
from circle_leads.web.replay_store import connect_host, load_cookies

PASSWORD = "s3cret-password-value"
OTHER_PASSWORD = "other-account-password"
ROOT = Path(__file__).resolve().parents[1]
CUSTOM = "community.freelancemvp.com"
ALIAS = "mvp.circle.so"


def _db(tmp_path, monkeypatch) -> Database:
    monkeypatch.delenv("CIRCLE_CRED_KEY", raising=False)
    return Database(f"sqlite:///{tmp_path / 'refresh.db'}")


def _account_env(monkeypatch, **extra):
    for key in ("CIRCLE_EMAIL", "CIRCLE_PASSWORD", "CIRCLE_EMAIL4", "CIRCLE_PASSWORD4",
                "CIRCLE_EMAIL__freelancemvp"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CIRCLE_EMAIL4", "four@example.com")
    monkeypatch.setenv("CIRCLE_PASSWORD4", PASSWORD)
    for key, value in extra.items():
        monkeypatch.setenv(key, value)


def _host(db, host, *, state="session_expired", priority="normal", label=None,
          join_account="4", watch_status="unauthorized", watch_detail="HTTP 401",
          notes=None, linked_host=None, linked_account="main"):
    with db.session() as s:
        community = get_or_create_community(s, slug=host.split(".")[0], url=f"https://{host}")
        community.host = host
        community.join_account = join_account
        linked = None
        if linked_host:
            linked = get_or_create_community(
                s, slug=linked_host.split(".")[0], url=f"https://{linked_host}")
            linked.host = linked_host
            linked.join_account = linked_account
        conn = CircleConnection(
            host=host, state=state, priority=priority, member_label=label, notes=notes,
            community_id=linked.id if linked is not None else community.id,
        )
        s.add(conn)
        s.flush()
        if watch_status is not None:
            s.add(WatchState(
                community_id=community.id, host=host, mode="off", tier="fast",
                next_check_at=datetime(2026, 11, 30), last_status=watch_status,
                last_detail=watch_detail, consecutive_errors=4, recent_ids=[],
            ))
    return community


class _Page:
    def __init__(self, url):
        self.url = url
        self.filled = []

    def fill(self, selector, value):
        self.filled.append((selector, value))


class _Probe(_Walk):
    def __init__(self, host, **flags):
        super().__init__(
            _Page(f"https://{host}/"), f"https://{host}/",
            email="four@example.com", password=PASSWORD,
            fetch_code=None, answer_profile=None, screenshot_dir=None,
            now=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc),
        )
        self.calls = []
        self.flags = flags

    def _navigate(self, target):
        self.calls.append(("navigate", target))
        return None

    def _settle(self, max_ms=15000):
        self.calls.append("settle")
        return True

    def _central_entry(self):
        self.calls.append("central")
        return self.flags.get("central", False)

    def _turnstile_shown(self):
        self.calls.append("turnstile")
        return self.flags.get("turnstile", False)

    def _page_state(self):
        self.calls.append("page_state")
        return {"challenge": self.flags.get("challenge", False), "hasLogin": False}

    def _attempt_login(self, *, on_login_page=False):
        self.calls.append(("attempt_login", getattr(self, "_credential_hosts", "circle")))
        return self.flags.get("login", {"ok": False, "reason": "no"})

    def _session_cookies(self):
        self.calls.append("cookies")
        return self.flags.get("cookies", [
            {"name": "_circle_session", "value": "NEWCOOKIEVALUE123456"},
            {"name": "user_session_identifier", "value": "USERVALUE123456"},
        ])

    def _on_code_page(self):
        return False

    def _member_state(self):
        return {"api": True, "logged_in": True, "other_account": False}


def _attempts(walk):
    return [call for call in walk.calls if isinstance(call, tuple) and call[0] == "attempt_login"]


# --- routing ----------------------------------------------------------------------


def test_circle_so_uses_only_the_central_entry():
    assert route_for_host("foo.circle.so") == "central_only"
    assert route_for_host("https://Login.Circle.so/x") == "central_only"
    walk = _Probe("foo.circle.so")
    result = walk.refresh()
    assert result.status == "needs_central_login"
    assert _attempts(walk) == []
    assert not any(call[1].endswith("/users/sign_in") for call in walk.calls if call[0] == "navigate"
                   if isinstance(call, tuple))
    assert PASSWORD not in (result.detail or "")


def test_circle_so_turnstile_stops_without_a_second_try():
    walk = _Probe("foo.circle.so", turnstile=True)
    result = walk.refresh()
    assert result.status == "challenge_stop"
    assert _attempts(walk) == []
    assert walk.calls.count("turnstile") == 1


def test_custom_domain_tries_central_then_one_local_login():
    assert route_for_host(CUSTOM) == "central_then_local"
    assert route_for_host("learn.buildingasecondbrain.com") == "central_then_local"
    walk = _Probe(CUSTOM, login={"ok": False, "challenge": True})
    result = walk.refresh()
    assert result.status == "challenge_stop"
    assert _attempts(walk) == [("attempt_login", "community")]
    sign_ins = [call[1] for call in walk.calls
                if isinstance(call, tuple) and call[0] == "navigate" and str(call[1]).endswith("/users/sign_in")]
    assert sign_ins == [f"https://{CUSTOM}/users/sign_in"]


def test_custom_domain_stops_on_a_non_circle_identity_provider():
    walk = _Probe(CUSTOM, login={"ok": False, "foreign": "auth0.example.com"})
    result = walk.refresh()
    assert result.status == "external_login"
    assert "auth0.example.com" in result.detail
    assert _attempts(walk) == [("attempt_login", "community")]
    assert PASSWORD not in result.detail


def test_a_central_success_does_not_type_the_password_and_stores_the_connection_host():
    walk = _Probe(CUSTOM, central=True)
    result = walk.refresh()
    assert result.status == "refreshed"
    assert _attempts(walk) == []
    assert {c["domain"] for c in result.cookies} == {CUSTOM}
    assert walk.community_host == CUSTOM


def test_password_is_not_typed_on_login_circle_or_another_site():
    page = _Page("https://login.circle.so/sign_in?request_host=community.example.com")
    walk = _Walk(page, "https://community.example.com/", email="e@x.com", password=PASSWORD,
                 fetch_code=None, answer_profile=None, screenshot_dir=None,
                 now=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc))
    walk._credential_hosts = "community"
    with pytest.raises(_ForeignLogin, match="login.circle.so"):
        walk._fill_credential("input[type=password]", PASSWORD)
    assert page.filled == []

    page.url = "https://auth0.example.com/authorize"
    with pytest.raises(_ForeignLogin, match="auth0.example.com"):
        walk._fill_credential("input[type=password]", PASSWORD)
    assert page.filled == []


# --- account ----------------------------------------------------------------------


def test_membership_account_maps_to_its_env_vars():
    chosen = choose_account(
        CUSTOM, connection_label="Speak_ Roblox", join_account="4", session_label="main",
        env={"CIRCLE_EMAIL4": "four@example.com", "CIRCLE_PASSWORD4": PASSWORD,
             "CIRCLE_EMAIL": "retired@example.com", "CIRCLE_PASSWORD": OTHER_PASSWORD},
    )
    assert isinstance(chosen, ChosenAccount)
    assert chosen.account_key == "4"
    assert chosen.email == "four@example.com"
    assert chosen.password == PASSWORD
    assert PASSWORD not in repr(chosen)


def test_connection_label_wins_and_a_retired_owner_is_not_replaced():
    retired = choose_account(
        "foo.circle.so", connection_label="main", join_account="4", session_label="4",
        env={"CIRCLE_EMAIL4": "four@example.com", "CIRCLE_PASSWORD4": PASSWORD},
    )
    assert isinstance(retired, AccountProblem)
    assert retired.status == "retired_account"
    assert PASSWORD not in retired.detail


def test_per_host_override_wins_and_a_partial_one_does_not_fall_through():
    partial = choose_account(
        CUSTOM, connection_label="4", join_account="4", session_label="4",
        env={"CIRCLE_EMAIL__freelancemvp": "override@example.com",
             "CIRCLE_EMAIL4": "four@example.com", "CIRCLE_PASSWORD4": PASSWORD},
    )
    assert isinstance(partial, AccountProblem)
    assert partial.status == "missing_credentials"
    assert "CIRCLE_PASSWORD__freelancemvp" in partial.detail
    assert PASSWORD not in partial.detail

    both = choose_account(
        CUSTOM, connection_label="4", join_account="4", session_label="4",
        env={"CIRCLE_EMAIL__freelancemvp": "override@example.com",
             "CIRCLE_PASSWORD__freelancemvp": OTHER_PASSWORD,
             "CIRCLE_EMAIL4": "four@example.com", "CIRCLE_PASSWORD4": PASSWORD},
    )
    assert isinstance(both, ChosenAccount)
    assert both.source == "host_override"
    assert both.email == "override@example.com"
    assert both.account_key is None
    assert OTHER_PASSWORD not in repr(both)


def test_missing_numbered_password_names_the_variable_only():
    missing = choose_account(
        "foo.circle.so", connection_label="4", join_account=None, session_label=None,
        env={"CIRCLE_EMAIL4": "four@example.com"},
    )
    assert missing.status == "missing_credentials"
    assert "CIRCLE_PASSWORD4" in missing.detail
    assert "four@example.com" not in missing.detail


# --- cookies ----------------------------------------------------------------------


def test_cookie_filter_keeps_the_connection_host_and_drops_central_and_alias():
    cookies = filter_community_cookies([
        {"name": "_circle_session", "value": "ALIAS", "domain": ALIAS},
        {"name": "_circle_session", "value": "CENTRAL", "domain": "login.circle.so"},
        {"name": "_circle_session", "value": "NEWCOOKIEVALUE123456", "domain": CUSTOM},
        {"name": "user_session_identifier", "value": "USERVALUE123456", "domain": f".{CUSTOM}"},
        {"name": "remember_user_token", "value": "REMEMBERVALUE123", "domain": CUSTOM},
        {"name": "other", "value": "nope", "domain": CUSTOM},
        {"name": "_circle_session", "value": "", "domain": CUSTOM},
    ], CUSTOM)
    by_name = {c["name"]: c for c in cookies}
    assert set(by_name) == {"_circle_session", "user_session_identifier", "remember_user_token"}
    assert by_name["_circle_session"]["value"] == "NEWCOOKIEVALUE123456"
    assert {c["domain"] for c in cookies} == {CUSTOM}
    assert filter_community_cookies(
        [{"name": "_circle_session", "value": "ONLY", "domain": "login.circle.so"}], CUSTOM,
    ) == []


# --- sweep and the write ----------------------------------------------------------


class _Browser:
    def __init__(self, fn):
        self.fn = fn
        self.calls = []
        self.closed = False

    def login(self, host, email, password):
        self.calls.append((host, email, password))
        return self.fn(host, email, password)

    def close(self):
        self.closed = True


def _texts(db) -> str:
    with db.session() as s:
        rows = s.scalars(select(ActivityLog).where(ActivityLog.kind == "session_refresh")).all()
        return "\n".join(f"{r.level} {r.summary} {r.detail}" for r in rows)


def test_a_rejected_check_keeps_the_old_row_and_does_not_unpause(tmp_path, monkeypatch):
    _account_env(monkeypatch)
    db = _db(tmp_path, monkeypatch)
    _host(db, CUSTOM, priority="paused", watch_status="moved",
          watch_detail="HTTP 302 -> https://community.freelancemvp.com/users/sign_out")
    connect_host(db, CUSTOM, [
        {"name": "_circle_session", "value": "OLDCOOKIEVALUE123", "domain": CUSTOM},
        {"name": "user_session_identifier", "value": "OLDUSERVALUE123", "domain": CUSTOM},
    ], member_label="4")
    with db.session() as s:
        before = s.scalar(select(ReplaySession.encrypted_cookies).where(ReplaySession.host == CUSTOM))

    seen = {}

    def verify(host, cookies, **kwargs):
        seen["cookies"] = dict(cookies)
        return {"verdict": "rejected", "spaces": 0, "detail": "Circle rejected the session."}

    browser = _Browser(lambda host, email, password: SimpleNamespace(
        status="refreshed", detail="signed in",
        cookies=[{"name": "_circle_session", "value": "NEWCOOKIEVALUE123456", "domain": CUSTOM},
                 {"name": "user_session_identifier", "value": "USERVALUE123456", "domain": CUSTOM}],
    ))
    report = run_refresh(db, host=CUSTOM, browser=browser, verify=verify)
    assert [o.status for o in report.outcomes] == ["rejected"]
    assert seen["cookies"]["_circle_session"] == "NEWCOOKIEVALUE123456"
    with db.session() as s:
        assert s.scalar(select(ReplaySession.encrypted_cookies).where(ReplaySession.host == CUSTOM)) == before
        assert s.scalar(select(CircleConnection.priority).where(CircleConnection.host == CUSTOM)) == "paused"
        assert s.scalar(select(ScanJob.id)) is None
    assert "NEWCOOKIEVALUE123456" not in _texts(db)
    assert PASSWORD not in _texts(db)
    assert browser.closed


def test_a_success_resets_the_dead_session_and_stores_the_custom_domain(tmp_path, monkeypatch):
    _account_env(monkeypatch)
    db = _db(tmp_path, monkeypatch)
    _host(db, CUSTOM, priority="paused", label="Speak_ Roblox", linked_host=ALIAS,
          watch_status="moved",
          watch_detail="HTTP 302 -> https://community.freelancemvp.com/users/sign_out")
    browser = _Browser(lambda host, email, password: SimpleNamespace(
        status="refreshed", detail=f"ok {PASSWORD}",
        cookies=[
            {"name": "_circle_session", "value": "ALIASCOOKIE", "domain": ALIAS},
            {"name": "_circle_session", "value": "CENTRALCOOKIE", "domain": "login.circle.so"},
            {"name": "_circle_session", "value": "NEWCOOKIEVALUE123456", "domain": CUSTOM},
            {"name": "user_session_identifier", "value": "USERVALUE123456", "domain": CUSTOM},
            {"name": "remember_user_token", "value": "REMEMBERVALUE123", "domain": CUSTOM},
            {"name": "sid", "value": "ignore", "domain": CUSTOM},
        ],
    ))

    def verify(host, cookies, **kwargs):
        assert host == CUSTOM
        assert cookies["_circle_session"] == "NEWCOOKIEVALUE123456"
        assert "CENTRALCOOKIE" not in cookies.values()
        return {"verdict": "valid", "spaces": 3, "detail": "Circle lists 3 space(s)."}

    report = run_refresh(db, browser=browser, verify=verify, limit=5)
    assert [(o.host, o.status) for o in report.outcomes] == [(CUSTOM, "refreshed")]
    assert browser.calls[0][1] == "four@example.com"
    assert browser.calls[0][2] == PASSWORD
    stored = load_cookies(db, CUSTOM)
    assert {c["name"] for c in stored} == {
        "_circle_session", "user_session_identifier", "remember_user_token"}
    assert {c["domain"] for c in stored} == {CUSTOM}
    assert load_cookies(db, ALIAS) is None
    with db.session() as s:
        conn = s.scalar(select(CircleConnection).where(CircleConnection.host == CUSTOM))
        assert conn.priority == "normal"
        assert conn.state == "connected"
        # The wrong community_id is left in place. Account selection did not follow it.
        assert conn.community_id == s.scalar(select(Community.id).where(Community.host == ALIAS))
        watch = s.scalar(select(WatchState).where(WatchState.host == CUSTOM))
        assert watch.mode == "cookie"
        assert watch.consecutive_errors == 0
        assert watch.last_status is None
        job = s.scalar(select(ScanJob).where(ScanJob.host == CUSTOM))
        assert job.kind == "scan" and job.priority == 0
        assert s.scalar(select(ReplaySession.member_label).where(ReplaySession.host == CUSTOM)) == "4"
    blob = _texts(db)
    assert PASSWORD not in blob
    assert "NEWCOOKIEVALUE123456" not in blob
    assert "CENTRALCOOKIE" not in blob


def test_an_operator_pause_is_not_swept_and_is_not_cleared(tmp_path, monkeypatch):
    _account_env(monkeypatch)
    db = _db(tmp_path, monkeypatch)
    _host(db, "kept.example.com", state="connected", priority="paused",
          watch_status="ok", watch_detail=None, notes="[Keep Paused] on purpose")
    _host(db, "quiet.example.com", state="connected", priority="paused",
          watch_status="ok", watch_detail=None)
    connect_host(db, "quiet.example.com", [
        {"name": "_circle_session", "value": "QUIETCOOKIEVALUE1", "domain": "quiet.example.com"},
        {"name": "user_session_identifier", "value": "QUIETUSERVALUE123", "domain": "quiet.example.com"},
    ])
    connect_host(db, "kept.example.com", [
        {"name": "_circle_session", "value": "KEPTCOOKIEVALUE123", "domain": "kept.example.com"},
        {"name": "user_session_identifier", "value": "KEPTUSERVALUE1234", "domain": "kept.example.com"},
    ])
    assert select_hosts(db) == []
    flagged = select_hosts(db, include_paused=True)
    assert [item.host for item in flagged] == ["quiet.example.com"]
    assert flagged[0].unpause is False
    named = select_hosts(db, host="kept.example.com")
    assert named[0].host == "kept.example.com" and named[0].unpause is False

    def verify(host, cookies, **kwargs):
        return {"verdict": "valid", "spaces": 1, "detail": "ok"}

    browser = _Browser(lambda host, email, password: SimpleNamespace(
        status="refreshed", detail="ok",
        cookies=[{"name": "_circle_session", "value": "NEWCOOKIEVALUE123456", "domain": host},
                 {"name": "user_session_identifier", "value": "USERVALUE123456", "domain": host}],
    ))
    run_refresh(db, host="quiet.example.com", browser=browser, verify=verify)
    with db.session() as s:
        assert s.scalar(select(CircleConnection.priority).where(
            CircleConnection.host == "quiet.example.com")) == "paused"


def test_pause_for_a_dead_session_is_in_the_sweep_and_a_challenge_is_not_retried(tmp_path, monkeypatch):
    _account_env(monkeypatch)
    db = _db(tmp_path, monkeypatch)
    _host(db, CUSTOM, priority="paused")
    _host(db, "a.circle.so")
    _host(db, "b.circle.so")
    planned = select_hosts(db, limit=10)
    assert [item.host for item in planned] == [CUSTOM, "a.circle.so", "b.circle.so"]
    assert planned[0].unpause is True
    assert planned[0].route == "central_then_local"
    assert planned[1].route == "central_only"

    def login(host, email, password):
        if host.endswith(".circle.so"):
            return SimpleNamespace(status="challenge_stop", detail="Turnstile checkbox", cookies=None)
        return SimpleNamespace(status="external_login", detail="auth0.example.com", cookies=None)

    browser = _Browser(login)
    report = run_refresh(db, browser=browser, verify=lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("no cookies to check")), limit=10)
    assert [call[0] for call in browser.calls] == [CUSTOM, "a.circle.so"]
    assert [(o.host, o.status) for o in report.outcomes] == [
        (CUSTOM, "external_login"), ("a.circle.so", "challenge_stop"),
        ("login.circle.so", "challenge_stop"),
    ]
    assert "b.circle.so" not in _texts(db)
    again = select_hosts(db, limit=10)
    assert [item.host for item in again] == []
    forced = select_hosts(db, host="b.circle.so")
    assert [item.host for item in forced] == ["b.circle.so"]


def test_account_comes_from_the_host_not_the_linked_community_id(tmp_path, monkeypatch):
    _account_env(monkeypatch)
    db = _db(tmp_path, monkeypatch)
    _host(db, CUSTOM, label="Speak_ Roblox", join_account="4", linked_host=ALIAS, linked_account="main")
    planned = select_hosts(db, host=CUSTOM)
    assert planned[0].account_key == "4"
    assert planned[0].problem is None


def test_attention_shows_a_refresh_failure_until_a_later_success(tmp_path, monkeypatch):
    from tests.dash_fixtures import NOW, make_app

    client, db, app = make_app(tmp_path, monkeypatch)
    with db.session() as s:
        log_activity(s, kind="session_refresh", level="warning", community=CUSTOM,
                     summary=f"{CUSTOM}: refresh-session external_login — own site",
                     detail={"host": CUSTOM, "status": "external_login"})
        log_activity(s, kind="session_refresh", level="warning", community="login.circle.so",
                     summary="login.circle.so: refresh-session needs_central_login — carry the session",
                     detail={"host": "login.circle.so", "status": "needs_central_login"})
        # Inside the attention clock, so the log rule would see it if it were not excluded.
        for row in s.scalars(select(ActivityLog)).all():
            row.created_at = NOW
    app.state.cache.clear()
    rules = {rule["key"]: rule for rule in client.get("/api/dash/attention").json()["rules"]}
    assert {item["key"] for item in rules["session_refresh"]["items"]} == {
        f"refresh:{CUSTOM}", "refresh:login.circle.so"}
    titles = {item["key"]: item["title"] for item in rules["session_refresh"]["items"]}
    assert titles["refresh:login.circle.so"] == "Central Circle login needs a person"
    assert "external_login" in titles[f"refresh:{CUSTOM}"]
    log_items = rules["log_problems"]["items"]
    assert all("refresh-session" not in (item["title"] + (item["detail"] or "")) for item in log_items)

    with db.session() as s:
        log_activity(s, kind="session_refresh", level="success", community=CUSTOM,
                     summary=f"{CUSTOM}: refresh-session refreshed — saved",
                     detail={"host": CUSTOM, "status": "refreshed"})
        s.scalar(select(ActivityLog).where(ActivityLog.level == "success")).created_at = NOW + timedelta(minutes=1)
    app.state.cache.clear()
    rules = {rule["key"]: rule for rule in client.get("/api/dash/attention").json()["rules"]}
    keys = {item["key"] for item in rules["session_refresh"]["items"]}
    assert f"refresh:{CUSTOM}" not in keys
    assert "refresh:login.circle.so" in keys


def test_cli_dry_run_does_not_print_the_password(tmp_path, monkeypatch):
    _account_env(monkeypatch)
    db_url = f"sqlite:///{tmp_path / 'cli.db'}"
    db = Database(db_url)
    _host(db, CUSTOM)
    from click.testing import CliRunner
    from circle_leads.cli.main import cli

    result = CliRunner().invoke(cli, ["--db", db_url, "refresh-session", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert CUSTOM in result.output
    assert "central_then_local" in result.output
    assert PASSWORD not in result.output
    assert "four@example.com" not in result.output


def test_join_timer_refreshes_after_the_join_and_has_no_force_flag():
    script = (ROOT / "deploy/droplet/warmr-join-run.sh").read_text()
    unit = (ROOT / "deploy/droplet/warmr-join.service").read_text()
    assert script.index("auto-join") < script.index("refresh-session")
    assert "--limit 2" in script
    assert "--force" not in script
    assert "warmr-join-run.sh" in unit
    assert "TimeoutStartSec=45min" in unit
    import subprocess
    subprocess.run(["sh", "-n", str(ROOT / "deploy/droplet/warmr-join-run.sh")], check=True)


def test_commit_leaves_a_challenge_status_alone(tmp_path, monkeypatch):
    db = _db(tmp_path, monkeypatch)
    _host(db, CUSTOM, watch_status="challenge", watch_detail="cloudflare")
    with db.session() as s:
        community_id = s.scalar(select(Community.id).where(Community.host == CUSTOM))
    outcome = commit_refreshed_session(
        db, CUSTOM,
        [{"name": "_circle_session", "value": "NEWCOOKIEVALUE123456", "domain": CUSTOM},
         {"name": "user_session_identifier", "value": "USERVALUE123456", "domain": CUSTOM}],
        account_key="4", unpause=False,
        verify=lambda host, cookies, **kwargs: {"verdict": "valid", "spaces": 1, "detail": "ok"},
    )
    assert outcome.status == "refreshed"
    with db.session() as s:
        watch = s.scalar(select(WatchState).where(WatchState.community_id == community_id))
        assert watch.last_status == "challenge"
        assert watch.mode == "cookie"
        assert watch.consecutive_errors == 0
