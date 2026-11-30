"""Runtime settings stored in the DB, editable from the dashboard.

The harvest schedule lives here so it can be changed without a redeploy: the
worker reads it each run and decides whether enough time has passed.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from circle_leads.storage.database import Database
from circle_leads.storage.models import Setting, utcnow

# Named intervals the dashboard offers, in hours. "off" disables the schedule.
SCHEDULE_INTERVALS = {
    "off": None,
    "hourly": 1,
    "every_6h": 6,
    "every_12h": 12,
    "daily": 24,
    "twice_daily": 12,   # kept for label compatibility
    "weekly": 168,
}
DEFAULT_SCHEDULE = "twice_daily"

KEY_SCHEDULE = "harvest_schedule"
KEY_LAST_RUN = "harvest_last_run"
# Written when a harvest reaches the end. Without it, a harvest that is
# interrupted -- and on a stock Ubuntu box the daily unattended-upgrade
# restarts our services mid-run -- is indistinguishable from one that
# finished, because the start was already recorded. Prod spent two days that
# way: a harvest began, apt restarted the worker seconds later, and the next
# attempt waited the full six hours.
KEY_LAST_FINISH = "harvest_last_finish"
# How soon to try again after an interrupted harvest. Long enough that a
# harvest which crashes on startup cannot spin, short enough that a restart
# does not cost a whole schedule interval.
RETRY_AFTER_INTERRUPT_MINUTES = 10


def get_setting(db: Database, key: str, default: str | None = None) -> str | None:
    with db.session() as s:
        # The value alone. ``s.get`` also downloaded ``updated_at``, and the
        # heartbeat used to do that for a ~1 KB runtime snapshot it was about
        # to overwrite.
        found = s.execute(select(Setting.value).where(Setting.key == key)).first()
        return default if found is None else found[0]


def set_setting(db: Database, key: str, value: str | None) -> None:
    """Write ``key`` without reading it back first.

    The requirements blob is cached in this process (see
    ``get_requirements_override``). A write drops that entry so the same
    process sees the new value on the next read; other processes pick it up
    when their TTL ends.

    Heartbeats call this every minute per service (and write a ~1 KB runtime
    snapshot beside each beat). Loading the row before changing it fetched
    that snapshot over the wire on every beat. An UPDATE returns no rows; only
    a key seen for the first time costs an INSERT. A concurrent insert of the
    same new key retries as an update.
    """
    if key == REQUIREMENTS_KEY:
        _requirements_cache.pop(_requirements_cache_key(db), None)
    with db.session() as s:
        result = s.execute(
            update(Setting)
            .where(Setting.key == key)
            .values(value=value, updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        if result.rowcount:
            return
        try:
            s.add(Setting(key=key, value=value))
            s.flush()
        except IntegrityError:
            s.rollback()
            s.execute(
                update(Setting)
                .where(Setting.key == key)
                .values(value=value, updated_at=utcnow())
                .execution_options(synchronize_session=False)
            )


def get_schedule(db: Database) -> str:
    return get_setting(db, KEY_SCHEDULE, DEFAULT_SCHEDULE) or DEFAULT_SCHEDULE


def _schedule_hours(schedule: str) -> int | None:
    """Hours for a schedule name, or a custom:<hours> value. None = off.

    Kept for callers that think in whole hours; sub-hour schedules round up to
    1 here. Use ``_schedule_minutes`` for the true (minute-granular) interval.
    """
    minutes = _schedule_minutes(schedule)
    if minutes is None:
        return None
    return max(1, round(minutes / 60))


def _schedule_minutes(schedule: str) -> int | None:
    """Interval in minutes, or None for 'off'.

    Accepts the named presets (in hours), ``custom:<hours>``, and a minute form
    ``custom:<n>m`` / ``every_5min`` for near-real-time polling.
    """
    if schedule in ("every_5min", "every_5m"):
        return 5
    if schedule in ("every_15min", "every_15m"):
        return 15
    if schedule.startswith("custom:"):
        raw = schedule.split(":", 1)[1].strip().lower()
        try:
            if raw.endswith("m"):
                minutes = int(raw[:-1])
            elif raw.endswith("h"):
                minutes = int(raw[:-1]) * 60
            else:
                minutes = int(raw) * 60  # bare number = hours (back-compat)
        except (ValueError, IndexError):
            return None
        return minutes if minutes > 0 else None
    hours = SCHEDULE_INTERVALS.get(schedule)
    return hours * 60 if hours is not None else None


_NAMED_SCHEDULES = set(SCHEDULE_INTERVALS) | {"every_5min", "every_15min"}


def set_schedule(db: Database, schedule: str) -> None:
    if schedule.startswith("custom:"):
        if _schedule_minutes(schedule) is None:
            raise ValueError(
                f"Invalid custom schedule {schedule!r}; use custom:<hours> or "
                f"custom:<n>m (e.g. custom:5m)"
            )
    elif schedule not in _NAMED_SCHEDULES:
        raise ValueError(
            f"Unknown schedule {schedule!r}; choose from {sorted(_NAMED_SCHEDULES)} "
            f"or custom:<hours> / custom:<n>m"
        )
    set_setting(db, KEY_SCHEDULE, schedule)


def _parse_ts(raw: str | None) -> datetime | None:
    """Parse a stored ISO timestamp as a naive-UTC datetime.

    Timestamps we write are naive UTC, but a value set by hand via SQL
    (``now()::text``) carries a ``+00`` offset. Normalise to naive UTC so the
    ``now - last`` comparisons in the due-checks never mix aware and naive.
    """
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def is_harvest_due(db: Database, *, now: datetime | None = None) -> bool:
    """True when the configured interval has elapsed since the last harvest.

    The worker calls this: if the schedule is 'off' -> never; otherwise compares
    the interval against the recorded last-run time.

    A harvest that started but never reached the end is also due again, after
    ``RETRY_AFTER_INTERRUPT_MINUTES``. The start is recorded before the work so
    a crash loop cannot hammer the schedule, but treating that stamp as proof
    of a completed harvest is how an interrupted run cost a full interval.
    """
    schedule = get_schedule(db)
    minutes = _schedule_minutes(schedule)
    if minutes is None:
        return False  # 'off'
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    last = _parse_ts(get_setting(db, KEY_LAST_RUN))
    if last is None:
        return True  # never run
    if now - last >= timedelta(minutes=minutes):
        return True

    finished = _parse_ts(get_setting(db, KEY_LAST_FINISH))
    interrupted = finished is None or finished < last
    if interrupted:
        return now - last >= timedelta(minutes=RETRY_AFTER_INTERRUPT_MINUTES)
    return False


def mark_harvest_run(db: Database, *, now: datetime | None = None) -> None:
    """Record that a harvest has STARTED."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    set_setting(db, KEY_LAST_RUN, now.isoformat())


def mark_harvest_finished(db: Database, *, now: datetime | None = None,
                          result: dict | None = None) -> None:
    """Record that a harvest reached the end. Only then does it count as done."""
    record_stage_finish(db, "harvest", now=now, result=result)


# --- How each scheduled stage ended ------------------------------------------
#
# The *_last_run keys are stamped when a stage STARTS, so a crash loop cannot
# hammer the schedule. That also made a stage that crashed look exactly like
# one that worked: the only trace of the error was the exception's class name
# in the worker's stdout, on a host the dashboard cannot read. These keys say
# how the last run ended. <stage>_last_finish stays a plain ISO string because
# is_harvest_due parses harvest_last_finish.

def record_stage_finish(db: Database, stage: str, *, now: datetime | None = None,
                        result: dict | None = None) -> None:
    """A stage reached its end: ``<stage>_last_finish``, plus what it did."""
    import json

    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    set_setting(db, f"{stage}_last_finish", now.isoformat())
    if result is not None:
        set_setting(db, f"{stage}_last_result", json.dumps(result, default=str)[:4000])


def record_stage_error(db: Database, stage: str, exc: BaseException, *,
                       step: str | None = None, now: datetime | None = None) -> None:
    """A stage failed: ``<stage>_last_error`` = {at, error}. Never raises."""
    import json

    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    error = f"{type(exc).__name__}: {exc}"
    if step:
        error = f"{step}: {error}"
    try:
        set_setting(db, f"{stage}_last_error",
                    json.dumps({"at": now.isoformat(), "error": error[:500]}))
    except Exception:  # noqa: BLE001 - the database may be the thing that failed
        pass


# --- Discovery (web-search) sub-schedule ----------------------------------
#
# Every harvest has two phases: DISCOVER new communities (web search -- Exa +
# DuckDuckGo, both rate-limited and metered) and READ the communities we
# already know (free conditional GETs). Reading is cheap and wants to run
# often; discovery is expensive and only needs to run occasionally. This
# second schedule gates the discovery phase independently of the harvest
# schedule, so the worker can e.g. read every 6h but search only once a day.

KEY_DISCOVERY = "harvest_search"
KEY_DISCOVERY_LAST_RUN = "harvest_last_search"
DEFAULT_DISCOVERY = "daily"

# "every_run" -> search on every harvest (the old always-on behaviour).
# "off"       -> never search (read-only harvests).
# any preset / custom:<n> -> search only when that interval has elapsed.
_DISCOVERY_SCHEDULES = _NAMED_SCHEDULES | {"every_run"}


def get_discovery_schedule(db: Database) -> str:
    return get_setting(db, KEY_DISCOVERY, DEFAULT_DISCOVERY) or DEFAULT_DISCOVERY


def set_discovery_schedule(db: Database, schedule: str) -> None:
    if schedule.startswith("custom:"):
        if _schedule_minutes(schedule) is None:
            raise ValueError(
                f"Invalid custom schedule {schedule!r}; use custom:<hours> or "
                f"custom:<n>m (e.g. custom:5m)"
            )
    elif schedule not in _DISCOVERY_SCHEDULES:
        raise ValueError(
            f"Unknown discovery schedule {schedule!r}; choose from "
            f"{sorted(_DISCOVERY_SCHEDULES)} or custom:<hours> / custom:<n>m"
        )
    set_setting(db, KEY_DISCOVERY, schedule)


def is_discovery_due(db: Database, *, now: datetime | None = None) -> bool:
    """True when the discovery (web-search) phase should run on this harvest.

    'every_run' -> always; 'off' -> never; otherwise the configured interval
    must have elapsed since the last recorded discovery run.
    """
    schedule = get_discovery_schedule(db)
    if schedule == "every_run":
        return True
    minutes = _schedule_minutes(schedule)
    if minutes is None:
        return False  # 'off'
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    last = _parse_ts(get_setting(db, KEY_DISCOVERY_LAST_RUN))
    if last is None:
        return True  # never searched
    return now - last >= timedelta(minutes=minutes)


def mark_discovery_run(db: Database, *, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    set_setting(db, KEY_DISCOVERY_LAST_RUN, now.isoformat())


# --- ICP classification sub-schedule ---------------------------------------
#
# classify_icp_pending (circle_leads/pipeline.py) is text-only -- no browser,
# no HTTP -- so it's cheap enough to run over the whole newly-discovered
# backlog on its own cadence, independently of the harvest/discovery
# schedules above. Was previously CLI-only (`filter-relevant`), which meant
# freshly-discovered communities sat unflagged until a human ran it by hand.

KEY_ICP = "icp_classification_schedule"
KEY_ICP_LAST_RUN = "icp_classification_last_run"
DEFAULT_ICP_SCHEDULE = "hourly"

_ICP_SCHEDULES = _NAMED_SCHEDULES | {"every_run"}


def get_icp_schedule(db: Database) -> str:
    return get_setting(db, KEY_ICP, DEFAULT_ICP_SCHEDULE) or DEFAULT_ICP_SCHEDULE


def set_icp_schedule(db: Database, schedule: str) -> None:
    if schedule.startswith("custom:"):
        if _schedule_minutes(schedule) is None:
            raise ValueError(
                f"Invalid custom schedule {schedule!r}; use custom:<hours> or "
                f"custom:<n>m (e.g. custom:5m)"
            )
    elif schedule not in _ICP_SCHEDULES:
        raise ValueError(
            f"Unknown ICP schedule {schedule!r}; choose from "
            f"{sorted(_ICP_SCHEDULES)} or custom:<hours> / custom:<n>m"
        )
    set_setting(db, KEY_ICP, schedule)


def is_icp_classification_due(db: Database, *, now: datetime | None = None) -> bool:
    """True when ICP classification should run now.

    'every_run' -> always (checked every worker loop pass, so effectively
    "whenever the queue is empty"); 'off' -> never; otherwise the configured
    interval must have elapsed since the last recorded run.
    """
    schedule = get_icp_schedule(db)
    if schedule == "every_run":
        return True
    minutes = _schedule_minutes(schedule)
    if minutes is None:
        return False  # 'off'
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    last = _parse_ts(get_setting(db, KEY_ICP_LAST_RUN))
    if last is None:
        return True  # never run
    return now - last >= timedelta(minutes=minutes)


def mark_icp_classification_run(db: Database, *, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    set_setting(db, KEY_ICP_LAST_RUN, now.isoformat())


# --- Join-type re-check sub-schedule ---------------------------------------
#
# classify_join_type_pending (discovery/join_type.py) asks a community's own
# API whether it is free, paid or invite-only. It is plain HTTP, no browser,
# so the server can run it -- but nothing ever scheduled it, and it only ran
# when someone typed the CLI command. On the machine that moved to the server
# it simply stopped: 446 named communities sat at join_type "unknown" for
# days, which keeps them out of every downstream queue because nothing knows
# whether we could get in.

KEY_JOIN_TYPE = "join_type_schedule"
KEY_JOIN_TYPE_LAST_RUN = "join_type_last_run"
DEFAULT_JOIN_TYPE_SCHEDULE = "every_6h"

_JOIN_TYPE_SCHEDULES = _NAMED_SCHEDULES | {"every_run"}


def get_join_type_schedule(db: Database) -> str:
    return get_setting(db, KEY_JOIN_TYPE, DEFAULT_JOIN_TYPE_SCHEDULE) or DEFAULT_JOIN_TYPE_SCHEDULE


def set_join_type_schedule(db: Database, schedule: str) -> None:
    if schedule.startswith("custom:"):
        if _schedule_minutes(schedule) is None:
            raise ValueError(
                f"Invalid custom schedule {schedule!r}; use custom:<hours> or "
                f"custom:<n>m (e.g. custom:5m)"
            )
    elif schedule not in _JOIN_TYPE_SCHEDULES:
        raise ValueError(
            f"Unknown join-type schedule {schedule!r}; choose from "
            f"{sorted(_JOIN_TYPE_SCHEDULES)} or custom:<hours> / custom:<n>m"
        )
    set_setting(db, KEY_JOIN_TYPE, schedule)


def is_join_type_check_due(db: Database, *, now: datetime | None = None) -> bool:
    schedule = get_join_type_schedule(db)
    if schedule == "every_run":
        return True
    minutes = _schedule_minutes(schedule)
    if minutes is None:
        return False  # 'off'
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    last = _parse_ts(get_setting(db, KEY_JOIN_TYPE_LAST_RUN))
    if last is None:
        return True  # never run
    return now - last >= timedelta(minutes=minutes)


def mark_join_type_check_run(db: Database, *, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    set_setting(db, KEY_JOIN_TYPE_LAST_RUN, now.isoformat())


# --- Lead requirements override (stored in the DB, not the file) -----------
#
# The packaged requirements.yaml is read-only on a serverless deploy
# (/var/task, Errno 30). So dashboard edits are persisted here, in the DB, and
# merged on top of the packaged defaults at load time.

REQUIREMENTS_KEY = "requirements_override"

# The override is about 4 KB and the worker used to read it on every empty-queue
# pass (every few seconds). Five minutes matches the watcher's own reload.
# ``REQUIREMENTS_CACHE_TTL=0`` turns the cache off.
REQUIREMENTS_CACHE_TTL_S = 300
_requirements_cache: dict[int, tuple[float, str | None]] = {}


def _requirements_cache_ttl() -> float:
    raw = os.environ.get("REQUIREMENTS_CACHE_TTL")
    if raw is None or str(raw).strip() == "":
        return float(REQUIREMENTS_CACHE_TTL_S)
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return float(REQUIREMENTS_CACHE_TTL_S)


def _requirements_cache_key(db: Database) -> str:
    # Two Database objects can share one file (the dashboard tests build both).
    # Keying on the object would hide a write made through the other one.
    return getattr(db, "url", None) or str(id(db))


def _cached_requirements_blob(db: Database) -> str | None:
    ttl = _requirements_cache_ttl()
    now = time.monotonic()
    key = _requirements_cache_key(db)
    if ttl > 0:
        hit = _requirements_cache.get(key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    raw = get_setting(db, REQUIREMENTS_KEY)
    if ttl > 0:
        _requirements_cache[key] = (now, raw)
    return raw


def get_requirements_override(db: Database) -> dict | None:
    """Return the stored requirements override dict, or None if unset.

    The raw blob is cached per process for ``REQUIREMENTS_CACHE_TTL`` seconds
    (default 300). ``set_setting`` drops the entry when this key is written.
    """
    import json

    raw = _cached_requirements_blob(db)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def set_requirements_override(db: Database, data: dict) -> None:
    """Persist the requirements override dict in the DB (writable on serverless)."""
    import json

    set_setting(db, REQUIREMENTS_KEY, json.dumps(data))


def load_effective_requirements(db: Database, config_path=None):
    """Packaged requirements.yaml with the dashboard's DB override merged on top.

    The dashboard persists config edits in the DB (the packaged YAML is
    read-only on serverless). The worker and CLI must read the same override so
    a setting changed in the dashboard actually reaches the automated harvest.
    Falls back to the packaged defaults on any error.
    """
    from circle_leads.config.settings import load_requirements, validate_requirements

    try:
        override = get_requirements_override(db)
    except Exception:  # noqa: BLE001 - a fresh/empty DB just means no override
        override = None
    if override:
        try:
            return validate_requirements(override)
        except Exception:  # noqa: BLE001 - a bad stored blob must not brick startup
            pass
    return load_requirements(config_path)
