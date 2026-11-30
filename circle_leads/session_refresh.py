"""Sign an already-joined community back in when its stored session has died.

The join walk is what types the password. This module decides which hosts are
due, which account owns the membership, and what to write after Circle accepts
the new cookies. It does not join a community and it does not clear
``settings.community_intake_state``.

Host routing:

- ``*.circle.so`` uses only the central entry (``login.circle.so`` with
  ``request_host``). A full email-and-code login on one of those communities
  ends the bot's other central sessions, so a dead central session stops with
  ``needs_central_login`` or ``challenge_stop``. The rest of the ``*.circle.so``
  hosts in that run are left for later, and none of them is tried again until
  the cooldown.
- A custom domain tries the central entry first, then one visit to that
  community's own ``/users/sign_in``. A non-Circle identity provider stops as
  ``external_login``. Turnstile stops as ``challenge_stop``. Neither is looped.

A paused host is in the default sweep only when the pause is explained by the
dead session: ``state`` is ``session_expired``, or the watch row last answered
``unauthorized`` or ``moved`` to ``/users/sign_out``. A pause of a community
whose session is still fine stays paused. Notes containing ``[keep paused]``
are an operator hold: the host is refreshed only when named with ``--host`` or
``--include-paused``, and a success does not set the priority back to normal.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from sqlalchemy import select

from circle_leads.connector.credentials import _slug
from circle_leads.join.accounts import RETIRED_ACCOUNTS, resolve_account
from circle_leads.storage.activity import log_activity
from circle_leads.storage.database import Database
from circle_leads.storage.models import (
    ActivityLog, CircleConnection, Community, ConnectionPriority, ConnectionState,
    ReplaySession, WatchMode, WatchState,
)
from circle_leads.web.sections.common import account_label

logger = logging.getLogger(__name__)

CENTRAL_LOGIN_HOST = "login.circle.so"
KEEP_PAUSED_MARK = "[keep paused]"
SESSION_COOKIE_NAMES = ("_circle_session", "user_session_identifier", "remember_user_token")
REQUIRED_COOKIE_NAMES = ("_circle_session", "user_session_identifier")
CENTRAL_COOKIE_HOSTS = frozenset({
    "login.circle.so", "app.circle.so", "discover.circle.so", "circle.so",
})
# A dead central login. Further *.circle.so hosts in the same run are skipped,
# and the next runs skip them until this record is older than the cooldown.
CENTRAL_STOP = frozenset({"needs_central_login", "challenge_stop"})
DEFAULT_LIMIT = 2
DEFAULT_COOLDOWN_HOURS = 6.0
MAX_LIMIT = 10

# Shown on Attention until a later success for the same host.
REFRESH_ATTENTION_STATUSES = frozenset({
    "needs_central_login", "challenge_stop", "external_login", "needs_login",
    "login_code_needed", "email_code_needed", "wrong_account", "retired_account",
    "missing_credentials", "unknown_account", "incomplete_cookies", "rejected",
    "driver_error", "dead_host", "nav_failed", "not_circle",
})


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def normalize_host(host: str) -> str:
    """The connection host: no scheme, no path, no port."""
    raw = (host or "").strip()
    if "://" in raw:
        raw = urlparse(raw).hostname or raw
    return raw.split("/")[0].split(":")[0].lower().strip(".")


def route_for_host(host: str) -> str:
    """``central_only`` for ``*.circle.so``, otherwise ``central_then_local``."""
    name = normalize_host(host)
    if name == "circle.so" or name.endswith(".circle.so"):
        return "central_only"
    return "central_then_local"


def watch_signed_out(status: str | None, detail: str | None) -> bool:
    """The feed watcher saw a dead member session, not a community that moved."""
    if status == "unauthorized":
        return True
    if status == "moved" and detail and "sign_out" in detail.lower():
        return True
    return False


def session_death(state: str | None, watches: list[tuple[str | None, str | None]]) -> bool:
    if state == ConnectionState.SESSION_EXPIRED.value:
        return True
    return any(watch_signed_out(status, detail) for status, detail in watches)


def keep_paused(notes: str | None) -> bool:
    return KEEP_PAUSED_MARK in (notes or "").lower()


def default_limit() -> int:
    raw = os.environ.get("REFRESH_SESSION_LIMIT", str(DEFAULT_LIMIT))
    try:
        value = int(str(raw).strip())
    except ValueError:
        return DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


def default_cooldown_hours() -> float:
    raw = os.environ.get("REFRESH_SESSION_COOLDOWN_HOURS", str(DEFAULT_COOLDOWN_HOURS))
    try:
        value = float(str(raw).strip())
    except ValueError:
        return DEFAULT_COOLDOWN_HOURS
    return max(0.0, value)


@dataclass(frozen=True)
class AccountProblem:
    status: str
    detail: str


@dataclass(frozen=True)
class ChosenAccount:
    email: str
    password: str
    account_key: str | None
    source: str

    def __repr__(self) -> str:
        return (f"ChosenAccount(account_key={self.account_key!r}, source={self.source!r}, "
                f"password=<redacted>)")

    __str__ = __repr__


def _account_key(label: str | None) -> str | None:
    """The join-bot account a stored label names, if it names one."""
    text = account_label(label)
    if not text:
        return None
    token = text.split()[0]
    try:
        return resolve_account(token).key
    except ValueError:
        return None


def choose_account(host: str, *, connection_label: str | None, join_account: str | None,
                   session_label: str | None, env: dict | None = None) -> ChosenAccount | AccountProblem:
    """The login for ``host``.

    A per-host ``CIRCLE_EMAIL__<slug>`` / ``CIRCLE_PASSWORD__<slug>`` pair wins.
    One of the two without the other is an error, not a fall-through to a
    different account. Otherwise the membership owner is the connection's
    ``member_label``, then ``communities.join_account``, then the session
    label. The first label that names an account is the owner, including a
    retired one: a retired owner is not silently replaced. Numbered accounts
    read ``CIRCLE_EMAILn`` / ``CIRCLE_PASSWORDn``. The password is never put
    in an error.
    """
    env = os.environ if env is None else env
    slug = _slug(normalize_host(host))
    email_var = f"CIRCLE_EMAIL__{slug}"
    password_var = f"CIRCLE_PASSWORD__{slug}"
    override_email = str(env.get(email_var) or "").strip()
    override_password = str(env.get(password_var) or "").strip()
    if override_email or override_password:
        if not override_email or not override_password:
            return AccountProblem(
                "missing_credentials",
                f"Set both {email_var} and {password_var} in the environment. "
                "One without the other is not used.",
            )
        return ChosenAccount(
            email=override_email, password=override_password,
            account_key=None, source="host_override",
        )

    owner = None
    for label in (connection_label, join_account, session_label):
        key = _account_key(label)
        if key:
            owner = key
            break
    if owner is None:
        return AccountProblem(
            "unknown_account",
            f"No join-bot account is recorded for {normalize_host(host)}. "
            "Set the connection member label or communities.join_account, "
            f"or set {email_var} and {password_var}.",
        )
    account = resolve_account(owner)
    if account.number in RETIRED_ACCOUNTS:
        return AccountProblem(
            "retired_account",
            f"Account {account.key} owns this membership and is no longer in use. "
            f"Set {email_var} and {password_var}, or join again with an active account.",
        )
    email = str(env.get(account.email_var) or "").strip()
    password = str(env.get(account.password_var) or "").strip()
    if not email or not password:
        return AccountProblem(
            "missing_credentials",
            f"Account {account.key} owns this membership but {account.email_var} "
            f"or {account.password_var} is not set.",
        )
    return ChosenAccount(
        email=email, password=password, account_key=account.key, source="membership",
    )


def filter_community_cookies(cookies: list[dict] | None, connection_host: str) -> list[dict]:
    """The cookies a scan can replay, stored under the connection host.

    Keeps ``_circle_session`` and ``user_session_identifier`` (and
    ``remember_user_token`` when it is there). Drops ``login.circle.so`` and
    any ``*.circle.so`` alias when the connection is a custom domain. An
    incomplete pair is stored as nothing, so the old row stays.
    """
    host = normalize_host(connection_host)
    allowed_domains = {host, f"www.{host}"}
    if host.startswith("www."):
        allowed_domains.add(host[4:])
    kept: dict[str, str] = {}
    for cookie in cookies or []:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "")
        if name not in SESSION_COOKIE_NAMES or name in kept:
            continue
        value = cookie.get("value")
        if not isinstance(value, str) or not value:
            continue
        domain = str(cookie.get("domain") or host).lstrip(".").lower()
        if domain in CENTRAL_COOKIE_HOSTS:
            continue
        custom = not (host == "circle.so" or host.endswith(".circle.so"))
        if custom and (domain == "circle.so" or domain.endswith(".circle.so")):
            continue
        if domain not in allowed_domains and domain != host:
            continue
        kept[name] = value
    if any(name not in kept for name in REQUIRED_COOKIE_NAMES):
        return []
    return [
        {"domain": host, "name": name, "value": kept[name], "path": "/",
         "secure": True, "session": True}
        for name in SESSION_COOKIE_NAMES if name in kept
    ]


def redact(text: str, secrets: list[str]) -> str:
    """Remove passwords and cookie values from a sentence before it is stored."""
    out = text or ""
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "<redacted>")
    return out


@dataclass
class PlannedHost:
    host: str
    route: str
    reason: str
    unpause: bool
    account_key: str | None = None
    source: str | None = None
    problem: str | None = None
    problem_detail: str | None = None


@dataclass
class Outcome:
    host: str
    status: str
    detail: str


@dataclass
class RefreshReport:
    planned: list[PlannedHost] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)
    dry_run: bool = False


def _labels(db: Database) -> dict[str, dict[str, Any]]:
    """Per connection host: labels, pause, state, and whether the session died."""
    with db.session() as s:
        connections = s.execute(select(
            CircleConnection.host, CircleConnection.state, CircleConnection.priority,
            CircleConnection.member_label, CircleConnection.notes, CircleConnection.community_id,
        )).all()
        join_accounts: dict[str, str] = {}
        for host, account in s.execute(select(
            Community.host, Community.join_account,
        ).where(
            Community.host.is_not(None), Community.join_account.is_not(None),
        ).order_by(Community.id)).all():
            join_accounts.setdefault(host, account)
        session_labels = dict(s.execute(select(
            ReplaySession.host, ReplaySession.member_label,
        )).all())
        watches: dict[str, list[tuple[str | None, str | None]]] = {}
        for host, status, detail in s.execute(select(
            WatchState.host, WatchState.last_status, WatchState.last_detail,
        )).all():
            watches.setdefault(host, []).append((status, detail))
    rows = {}
    for host, state, priority, member_label, notes, _community_id in connections:
        rows[host] = {
            "state": state,
            "priority": priority,
            "notes": notes,
            "connection_label": member_label,
            # Match the community by host. circle_connections.community_id is
            # not used: a wrong link must not pick another community's account.
            "join_account": join_accounts.get(host),
            "session_label": session_labels.get(host),
            "death": session_death(state, watches.get(host, [])),
            "has_session": host in session_labels,
        }
    return rows


def _cooled(db: Database, now: datetime, hours: float) -> set[str]:
    """Hosts whose latest refresh inside the window was not a success."""
    if hours <= 0:
        return set()
    since = now - timedelta(hours=hours)
    with db.session() as s:
        rows = s.execute(select(
            ActivityLog.community, ActivityLog.detail, ActivityLog.level,
        ).where(
            ActivityLog.kind == "session_refresh",
            ActivityLog.created_at >= since,
        ).order_by(ActivityLog.id.asc())).all()
    latest: dict[str, str] = {}
    for community, detail, level in rows:
        host = (detail or {}).get("host") or community
        if host:
            latest[host] = level
    return {host for host, level in latest.items() if level != "success"}


def select_hosts(db: Database, *, host: str | None = None, include_paused: bool = False,
                 limit: int | None = None, cooldown_hours: float | None = None,
                 now: datetime | None = None) -> list[PlannedHost]:
    """Hosts this run would sign in, in the order it would try them.

    ``host`` is one connection, including a paused one, and it ignores the
    cooldown. The default sweep is every dead session, including a host paused
    only because that session is dead, and it skips a host that failed inside
    the cooldown. Custom domains come before ``*.circle.so``.
    """
    from circle_leads.scraper.angelsquad import is_angelsquad_host

    now = now or _now()
    hours = default_cooldown_hours() if cooldown_hours is None else cooldown_hours
    cap = default_limit() if limit is None else max(1, min(int(limit), MAX_LIMIT))
    rows = _labels(db)
    explicit = normalize_host(host) if host else None
    cooled = set() if explicit else _cooled(db, now, hours)
    central_blocked = CENTRAL_LOGIN_HOST in cooled

    if explicit:
        row = rows.get(explicit)
        if row is None:
            raise ValueError(f"No circle_connections row for {explicit}.")
        chosen = [(explicit, row)]
    else:
        chosen = []
        for name, row in rows.items():
            if name in CENTRAL_COOKIE_HOSTS or is_angelsquad_host(name):
                continue
            if name in cooled:
                continue
            death = row["death"]
            paused = row["priority"] == ConnectionPriority.PAUSED.value
            held = keep_paused(row["notes"])
            if death and not held:
                chosen.append((name, row))
                continue
            # A pause that is not the dead session needs --include-paused.
            # "[keep paused]" is a hold: only --host refreshes it, and a
            # success does not return it to normal.
            if include_paused and paused and not held and (death or row["has_session"]):
                chosen.append((name, row))

    planned: list[PlannedHost] = []
    skipped_central = central_blocked and not explicit
    ordered = sorted(chosen, key=lambda item: (
        0 if route_for_host(item[0]) == "central_then_local" else 1, item[0],
    ))
    for name, row in ordered:
        route = route_for_host(name)
        if skipped_central and route == "central_only":
            continue
        if is_angelsquad_host(name):
            planned.append(PlannedHost(
                host=name, route=route, reason="not a Circle login",
                unpause=False, problem="not_circle",
                problem_detail=("Angel Squad does not use a Circle session. "
                                "Refresh was not attempted."),
            ))
            continue
        death = row["death"]
        paused = row["priority"] == ConnectionPriority.PAUSED.value
        held = keep_paused(row["notes"])
        unpause = bool(paused and death and not held)
        if death and paused and not held:
            reason = "paused because the session is dead"
        elif death:
            reason = "session dead"
        else:
            reason = "named host" if explicit else "paused, included by flag"
        choice = choose_account(
            name,
            connection_label=row["connection_label"],
            join_account=row["join_account"],
            session_label=row["session_label"],
        )
        if isinstance(choice, AccountProblem):
            planned.append(PlannedHost(
                host=name, route=route, reason=reason, unpause=unpause,
                problem=choice.status, problem_detail=choice.detail,
            ))
        else:
            planned.append(PlannedHost(
                host=name, route=route, reason=reason, unpause=unpause,
                account_key=choice.account_key, source=choice.source,
            ))
        if len(planned) >= cap and not explicit:
            break
    return planned


def _choice_for(db: Database, host: str) -> ChosenAccount | AccountProblem:
    rows = _labels(db)
    row = rows.get(host)
    if row is None:
        return AccountProblem("unknown_account", f"No circle_connections row for {host}.")
    return choose_account(
        host,
        connection_label=row["connection_label"],
        join_account=row["join_account"],
        session_label=row["session_label"],
    )


def record_refresh(db: Database, host: str, status: str, detail: str, *,
                   secrets: list[str] | None = None) -> None:
    """One activity row. The summary is what Attention shows. No secrets."""
    clean = redact(detail, secrets or [])
    level = "success" if status == "refreshed" else "warning"
    summary = f"{host}: refresh-session {status} — {clean}"
    with db.session() as s:
        log_activity(
            s, kind="session_refresh", level=level, community=host[:255],
            summary=summary, detail={"host": host, "status": status},
        )
    logger.info("refresh-session %s: %s", host, status)


def commit_refreshed_session(db: Database, host: str, cookies: list[dict], *,
                             account_key: str | None, unpause: bool,
                             verify: Callable[..., dict] | None = None) -> Outcome:
    """Verify, then store. A 401 keeps the old row. Anything else is saved.

    On a save: ``connect_host``, ``record_result``, ``apply_session_check``,
    the watch row back to cookie mode, and a priority-0 scan. Priority goes
    from ``paused`` to ``normal`` only when ``unpause`` is set (the pause was
    the dead session, and the notes do not say ``[keep paused]``).
    """
    from circle_leads.scanning import apply_session_check, verify_session
    from circle_leads.storage.job_queue import enqueue
    from circle_leads.web.replay_store import connect_host, record_result

    host = normalize_host(host)
    filtered = filter_community_cookies(cookies, host)
    if not filtered:
        return Outcome(
            host, "incomplete_cookies",
            "The new login did not yield both _circle_session and "
            "user_session_identifier for this host. The stored session was left as it was.",
        )
    check = (verify or verify_session)(host, {c["name"]: c["value"] for c in filtered})
    if check.get("verdict") == "rejected":
        return Outcome(
            host, "rejected",
            check.get("detail") or "Circle rejected the new cookies. The stored session was left as it was.",
        )
    connect_host(db, host, filtered, member_label=account_key)
    record_result(db, host, str(check.get("verdict") or ""), str(check.get("detail") or ""))
    apply_session_check(db, host, check)
    with db.session() as s:
        if unpause:
            conn = s.scalar(select(CircleConnection).where(CircleConnection.host == host))
            if conn is not None and conn.priority == ConnectionPriority.PAUSED.value:
                conn.priority = ConnectionPriority.NORMAL.value
        for watch in s.scalars(select(WatchState).where(WatchState.host == host)).all():
            watch.mode = WatchMode.COOKIE.value
            watch.consecutive_errors = 0
            if watch.last_status in ("unauthorized", "moved"):
                watch.last_status = None
                watch.last_detail = "Session refreshed; next feed check pending."
    if check.get("verdict") in ("valid", "unverified", "forbidden"):
        enqueue(db, "scan", host=host, priority=0)
    return Outcome(host, "refreshed", str(check.get("detail") or "Session saved."))


def run_refresh(db: Database, *, host: str | None = None, include_paused: bool = False,
                limit: int | None = None, cooldown_hours: float | None = None,
                dry_run: bool = False, now: datetime | None = None,
                browser: Any = None, verify: Callable[..., dict] | None = None) -> RefreshReport:
    """Refresh due hosts. ``browser.login(host, email, password)`` does one visit.

    The browser is not opened for a dry run, and a Turnstile or central-login
    stop is not followed by another login on that host. A central stop also
    skips every other ``*.circle.so`` host in the run.
    """
    now = now or _now()
    planned = select_hosts(
        db, host=host, include_paused=include_paused, limit=None if host else limit,
        cooldown_hours=0 if host else cooldown_hours, now=now,
    )
    # select_hosts already caps the sweep. An explicit host ignores cooldown
    # inside select_hosts via the explicit path. Re-apply the cap for safety.
    cap = 1 if host else (default_limit() if limit is None else max(1, min(int(limit), MAX_LIMIT)))
    if not host:
        planned = planned[:cap]
    report = RefreshReport(planned=planned, dry_run=dry_run)
    if dry_run:
        return report

    hours = default_cooldown_hours() if cooldown_hours is None else cooldown_hours
    central_blocked = (not host) and CENTRAL_LOGIN_HOST in _cooled(db, now, hours)
    attempted = 0
    try:
        for item in planned:
            if attempted >= cap:
                break
            if central_blocked and item.route == "central_only":
                continue
            if item.problem:
                record_refresh(db, item.host, item.problem, item.problem_detail or item.problem)
                report.outcomes.append(Outcome(item.host, item.problem, item.problem_detail or ""))
                attempted += 1
                continue
            choice = _choice_for(db, item.host)
            if isinstance(choice, AccountProblem):
                record_refresh(db, item.host, choice.status, choice.detail)
                report.outcomes.append(Outcome(item.host, choice.status, choice.detail))
                attempted += 1
                continue
            if browser is None:
                raise RuntimeError("No browser was provided for session refresh.")
            try:
                login = browser.login(item.host, choice.email, choice.password)
            except Exception:  # noqa: BLE001 - one dead browser ends the sweep
                # The exception text can quote a typed value. Record the type
                # of failure only, and do not try the next host.
                record_refresh(
                    db, item.host, "driver_error",
                    "The browser visit failed. Nothing was retried.",
                )
                report.outcomes.append(Outcome(
                    item.host, "driver_error",
                    "The browser visit failed. Nothing was retried.",
                ))
                break
            attempted += 1
            secrets = [choice.password]
            for cookie in login.cookies or []:
                value = cookie.get("value") if isinstance(cookie, dict) else None
                if isinstance(value, str):
                    secrets.append(value)
            status = str(getattr(login, "status", "") or "driver_error")
            detail = redact(str(getattr(login, "detail", "") or ""), secrets)
            if status == "refreshed":
                outcome = commit_refreshed_session(
                    db, item.host, list(login.cookies or []),
                    account_key=choice.account_key, unpause=item.unpause, verify=verify,
                )
                outcome = Outcome(outcome.host, outcome.status, redact(outcome.detail, secrets))
                record_refresh(db, item.host, outcome.status, outcome.detail, secrets=secrets)
                report.outcomes.append(outcome)
                if item.route == "central_only" and outcome.status == "refreshed":
                    record_refresh(
                        db, CENTRAL_LOGIN_HOST, "refreshed",
                        "A *.circle.so community signed in through the central session.",
                    )
                    central_blocked = False
                continue
            record_refresh(db, item.host, status, detail, secrets=secrets)
            report.outcomes.append(Outcome(item.host, status, detail))
            if item.route == "central_only" and status in CENTRAL_STOP:
                record_refresh(db, CENTRAL_LOGIN_HOST, status, detail, secrets=secrets)
                report.outcomes.append(Outcome(CENTRAL_LOGIN_HOST, status, detail))
                central_blocked = True
    finally:
        if browser is not None and hasattr(browser, "close"):
            browser.close()
    return report


def open_cdp_browser(*, cdp_url: str | None = None, screenshot_dir: str | None = None,
                     code_timeout: int = 420):
    """The droplet browser. One attachment for the whole sweep. Caller closes it."""
    from circle_leads.join.cdp_driver import DEFAULT_CDP_URL, attach
    from circle_leads.join.cdp_join import refresh_community
    from circle_leads.join.email_code import fetch_login_code

    class _Browser:
        def __init__(self) -> None:
            self._cm = attach(cdp_url or DEFAULT_CDP_URL)
            self.page = None

        def __enter__(self):
            self.page = self._cm.__enter__()
            return self

        def __exit__(self, *exc):
            return self._cm.__exit__(*exc)

        def close(self) -> None:
            self.__exit__(None, None, None)

        def login(self, host: str, email: str, password: str):
            fetch = None
            if os.environ.get("CIRCLE_MAIL_USER") and os.environ.get("CIRCLE_MAIL_APP_PASSWORD"):
                def fetch(since, recipient=email):  # noqa: E306 - closed over this login
                    return fetch_login_code(
                        recipient, since=since, timeout_seconds=code_timeout,
                    )
            result = refresh_community(
                self.page, f"https://{host}/", email=email, password=password,
                fetch_code=fetch, screenshot_dir=screenshot_dir,
            )
            return result

    return _Browser()
