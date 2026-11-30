"""Tests for DB-backed runtime settings and the harvest schedule."""

from datetime import datetime, timedelta

import pytest

from circle_leads.storage.database import Database
from circle_leads.storage.settings_store import (
    DEFAULT_DISCOVERY,
    DEFAULT_ICP_SCHEDULE,
    DEFAULT_SCHEDULE,
    get_discovery_schedule,
    get_icp_schedule,
    get_schedule,
    is_discovery_due,
    is_harvest_due,
    is_icp_classification_due,
    mark_discovery_run,
    mark_harvest_run,
    mark_icp_classification_run,
    set_discovery_schedule,
    set_icp_schedule,
    set_schedule,
    get_setting,
    set_setting,
)


@pytest.fixture
def db(tmp_path):
    return Database(f"sqlite:///{tmp_path}/settings.db")


def test_default_schedule(db):
    assert get_schedule(db) == DEFAULT_SCHEDULE


def test_set_and_get_schedule(db):
    set_schedule(db, "hourly")
    assert get_schedule(db) == "hourly"


def test_invalid_schedule_rejected(db):
    with pytest.raises(ValueError):
        set_schedule(db, "every_minute")


def test_off_schedule_never_due(db):
    set_schedule(db, "off")
    assert is_harvest_due(db) is False


def test_due_when_never_run(db):
    set_schedule(db, "hourly")
    assert is_harvest_due(db) is True


def test_not_due_right_after_run(db):
    set_schedule(db, "hourly")
    mark_harvest_run(db)
    assert is_harvest_due(db) is False


def test_due_again_after_interval(db):
    set_schedule(db, "hourly")
    mark_harvest_run(db)
    later = datetime.utcnow() + timedelta(hours=2)
    assert is_harvest_due(db, now=later) is True


def test_daily_not_due_after_a_few_hours(db):
    from circle_leads.storage.settings_store import mark_harvest_finished

    set_schedule(db, "daily")
    mark_harvest_run(db)
    # A harvest counts as done only once it reaches the end; a start with no
    # finish is an interrupted run and becomes due again shortly.
    mark_harvest_finished(db)
    soon = datetime.utcnow() + timedelta(hours=3)
    assert is_harvest_due(db, now=soon) is False


def test_generic_setting_roundtrip(db):
    set_setting(db, "foo", "bar")
    assert get_setting(db, "foo") == "bar"
    assert get_setting(db, "missing", "default") == "default"


def test_custom_schedule(db):
    from circle_leads.storage.settings_store import mark_harvest_finished

    set_schedule(db, "custom:3")
    assert get_schedule(db) == "custom:3"
    mark_harvest_run(db)
    mark_harvest_finished(db)
    soon = datetime.utcnow() + timedelta(hours=2)
    later = datetime.utcnow() + timedelta(hours=4)
    assert is_harvest_due(db, now=soon) is False    # < 3h
    assert is_harvest_due(db, now=later) is True     # > 3h


def test_invalid_custom_schedule_rejected(db):
    with pytest.raises(ValueError):
        set_schedule(db, "custom:abc")
    with pytest.raises(ValueError):
        set_schedule(db, "custom:0")


# --- Discovery (web-search) sub-schedule ----------------------------------

def test_discovery_default_is_daily(db):
    assert get_discovery_schedule(db) == DEFAULT_DISCOVERY == "daily"


def test_discovery_every_run_is_always_due(db):
    set_discovery_schedule(db, "every_run")
    mark_discovery_run(db)
    assert is_discovery_due(db) is True  # just searched, but "every_run"


def test_discovery_off_is_never_due(db):
    set_discovery_schedule(db, "off")
    assert is_discovery_due(db) is False


def test_discovery_due_when_never_searched(db):
    set_discovery_schedule(db, "daily")
    assert is_discovery_due(db) is True


def test_discovery_not_due_right_after_a_search(db):
    set_discovery_schedule(db, "daily")
    mark_discovery_run(db)
    soon = datetime.utcnow() + timedelta(hours=6)
    assert is_discovery_due(db, now=soon) is False


def test_discovery_due_again_after_a_day(db):
    set_discovery_schedule(db, "daily")
    mark_discovery_run(db)
    later = datetime.utcnow() + timedelta(hours=25)
    assert is_discovery_due(db, now=later) is True


def test_discovery_independent_of_harvest_schedule(db):
    # Reading schedule and discovery schedule are separate keys.
    set_schedule(db, "every_6h")
    set_discovery_schedule(db, "weekly")
    assert get_schedule(db) == "every_6h"
    assert get_discovery_schedule(db) == "weekly"


def test_discovery_invalid_rejected(db):
    with pytest.raises(ValueError):
        set_discovery_schedule(db, "sometimes")


# --- ICP classification schedule --------------------------------------------


def test_icp_default_is_hourly(db):
    assert get_icp_schedule(db) == DEFAULT_ICP_SCHEDULE == "hourly"


def test_icp_every_run_is_always_due(db):
    set_icp_schedule(db, "every_run")
    mark_icp_classification_run(db)
    assert is_icp_classification_due(db) is True


def test_icp_off_is_never_due(db):
    set_icp_schedule(db, "off")
    assert is_icp_classification_due(db) is False


def test_icp_due_when_never_run(db):
    set_icp_schedule(db, "hourly")
    assert is_icp_classification_due(db) is True


def test_icp_not_due_right_after_a_run(db):
    set_icp_schedule(db, "hourly")
    mark_icp_classification_run(db)
    soon = datetime.utcnow() + timedelta(minutes=10)
    assert is_icp_classification_due(db, now=soon) is False


def test_icp_due_again_after_an_hour(db):
    set_icp_schedule(db, "hourly")
    mark_icp_classification_run(db)
    later = datetime.utcnow() + timedelta(hours=2)
    assert is_icp_classification_due(db, now=later) is True


def test_icp_independent_of_harvest_and_discovery_schedules(db):
    set_schedule(db, "every_6h")
    set_discovery_schedule(db, "weekly")
    set_icp_schedule(db, "every_run")
    assert get_schedule(db) == "every_6h"
    assert get_discovery_schedule(db) == "weekly"
    assert get_icp_schedule(db) == "every_run"


def test_icp_invalid_rejected(db):
    with pytest.raises(ValueError):
        set_icp_schedule(db, "sometimes")
    with pytest.raises(ValueError):
        set_discovery_schedule(db, "custom:nope")


def test_due_checks_tolerate_a_tz_aware_stored_timestamp(db):
    # A timestamp set by hand via SQL (now()::text) carries a "+00" offset.
    # The due-checks must not raise "can't subtract offset-naive and
    # offset-aware datetimes" on it. Computed relative to "now" (not a
    # hardcoded date) -- a fixed past date eventually ages past the "daily"/
    # "every_6h" window it was meant to sit inside, flipping this test to a
    # false failure with the passage of real time rather than a code change.
    recent = datetime.utcnow() - timedelta(minutes=5)
    set_discovery_schedule(db, "daily")
    set_setting(db, "harvest_last_search", recent.strftime("%Y-%m-%d %H:%M:%S.%f") + "+00")
    set_schedule(db, "every_6h")
    set_setting(db, "harvest_last_run", recent.strftime("%Y-%m-%d %H:%M:%S.%f") + "+00:00")
    assert is_discovery_due(db) is False   # < 24h ago, no crash
    assert is_harvest_due(db) is False     # < 6h ago, no crash


def test_parse_ts_normalises_tz_aware_to_naive_utc():
    from circle_leads.storage.settings_store import _parse_ts
    dt = _parse_ts("2026-09-10 12:00:00+02:00")
    assert dt is not None and dt.tzinfo is None
    assert dt == datetime(2026, 9, 10, 10, 0, 0)  # shifted to UTC, tz dropped


# --- Sub-hourly (near-real-time) schedules ---------------------------------

from circle_leads.storage.settings_store import _schedule_minutes, set_schedule


def test_schedule_minutes_named_and_custom():
    assert _schedule_minutes("every_5min") == 5
    assert _schedule_minutes("every_15min") == 15
    assert _schedule_minutes("hourly") == 60
    assert _schedule_minutes("daily") == 1440
    assert _schedule_minutes("off") is None
    assert _schedule_minutes("custom:5m") == 5
    assert _schedule_minutes("custom:90m") == 90
    assert _schedule_minutes("custom:2h") == 120
    assert _schedule_minutes("custom:3") == 180  # bare number = hours (back-compat)
    assert _schedule_minutes("custom:0m") is None
    assert _schedule_minutes("nonsense") is None


def test_five_minute_schedule_due_logic(tmp_path):
    from datetime import datetime, timedelta, timezone
    from circle_leads.storage.database import Database
    from circle_leads.storage.settings_store import (
        is_harvest_due, mark_harvest_run,
    )

    db = Database("sqlite:///" + str(tmp_path / "s.db"))
    set_schedule(db, "every_5min")
    assert is_harvest_due(db) is True  # never run

    mark_harvest_run(db)
    assert is_harvest_due(db) is False  # just ran

    # Due again after 5 minutes.
    now = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=6)
    assert is_harvest_due(db, now=now) is True


def test_set_schedule_accepts_minute_forms(tmp_path):
    from circle_leads.storage.database import Database
    db = Database("sqlite:///" + str(tmp_path / "s.db"))
    set_schedule(db, "every_5min")     # no raise
    set_schedule(db, "custom:10m")     # no raise
    import pytest
    with pytest.raises(ValueError):
        set_schedule(db, "custom:0m")


# --- effective requirements (YAML defaults + DB override) -----------------

def test_load_effective_requirements_returns_defaults_without_override(db):
    from circle_leads.storage.settings_store import load_effective_requirements

    req = load_effective_requirements(db)
    assert req.max_post_age_days == 365  # packaged/model default


def test_load_effective_requirements_applies_the_db_override(db):
    from circle_leads.storage.settings_store import (
        load_effective_requirements, set_requirements_override,
    )
    from circle_leads.config.settings import requirements_to_dict

    base = requirements_to_dict(load_effective_requirements(db))
    base["max_post_age_days"] = 90
    set_requirements_override(db, base)

    assert load_effective_requirements(db).max_post_age_days == 90


def test_requirements_override_is_not_read_again_until_it_changes(db):
    from sqlalchemy import event

    from circle_leads.storage.settings_store import (
        REQUIREMENTS_KEY, get_requirements_override, set_setting,
    )

    statements: list[str] = []

    def _record(conn, cursor, statement, *args):
        statements.append(" ".join(statement.split()).lower())

    event.listen(db.engine, "before_cursor_execute", _record)
    try:
        assert get_requirements_override(db) is None
        assert get_requirements_override(db) is None
        reads = [q for q in statements if q.startswith("select") and "from settings" in q]
        assert len(reads) == 1
        set_setting(db, REQUIREMENTS_KEY, '{"max_post_age_days": 90}')
        assert get_requirements_override(db)["max_post_age_days"] == 90
        reads = [q for q in statements if q.startswith("select") and "from settings" in q]
        assert len(reads) == 2
    finally:
        event.remove(db.engine, "before_cursor_execute", _record)


def test_load_effective_requirements_ignores_a_corrupt_override(db):
    from circle_leads.storage.settings_store import load_effective_requirements
    from circle_leads.storage.settings_store import REQUIREMENTS_KEY

    set_setting(db, REQUIREMENTS_KEY, "{not valid json")
    req = load_effective_requirements(db)
    assert req.max_post_age_days == 365  # fell back to defaults


# --- an interrupted harvest must not count as a finished one ---------------
#
# A stock Ubuntu box runs unattended-upgrades daily and needrestart restarts
# every service whose libraries changed. In prod that killed the worker eight
# seconds after a harvest began. The start was already recorded, so the
# schedule believed the harvest had run and waited the full six hours; two
# days passed with no completed harvest and no new community found.

def test_a_harvest_that_finished_waits_the_full_interval(db):
    from circle_leads.storage.settings_store import (
        is_harvest_due, mark_harvest_finished, mark_harvest_run, set_schedule,
    )

    set_schedule(db, "every_6h")
    now = datetime(2026, 9, 24, 12, 0, 0)
    mark_harvest_run(db, now=now)
    mark_harvest_finished(db, now=now + timedelta(minutes=30))

    assert not is_harvest_due(db, now=now + timedelta(hours=1))
    assert not is_harvest_due(db, now=now + timedelta(hours=5))
    assert is_harvest_due(db, now=now + timedelta(hours=6, minutes=1))


def test_an_interrupted_harvest_is_due_again_soon(db):
    from circle_leads.storage.settings_store import (
        RETRY_AFTER_INTERRUPT_MINUTES, is_harvest_due, mark_harvest_run, set_schedule,
    )

    set_schedule(db, "every_6h")
    now = datetime(2026, 9, 24, 12, 0, 0)
    mark_harvest_run(db, now=now)          # started ...
    # ... and killed: no finish stamp ever written.

    # Not instantly, or a harvest that dies on startup would spin.
    assert not is_harvest_due(db, now=now + timedelta(minutes=1))
    assert is_harvest_due(
        db, now=now + timedelta(minutes=RETRY_AFTER_INTERRUPT_MINUTES + 1))


def test_a_stale_finish_stamp_does_not_count_for_a_later_run(db):
    """Finish from the previous harvest, start from one that was then killed."""
    from circle_leads.storage.settings_store import (
        is_harvest_due, mark_harvest_finished, mark_harvest_run, set_schedule,
    )

    set_schedule(db, "every_6h")
    base = datetime(2026, 9, 24, 6, 0, 0)
    mark_harvest_run(db, now=base)
    mark_harvest_finished(db, now=base + timedelta(minutes=20))
    mark_harvest_run(db, now=base + timedelta(hours=6))   # killed seconds later

    assert is_harvest_due(db, now=base + timedelta(hours=6, minutes=15))


def test_the_join_type_check_has_its_own_schedule(db):
    from circle_leads.storage.settings_store import (
        DEFAULT_JOIN_TYPE_SCHEDULE, is_join_type_check_due,
        mark_join_type_check_run, set_join_type_schedule,
    )

    assert DEFAULT_JOIN_TYPE_SCHEDULE == "every_6h"
    now = datetime(2026, 9, 24, 12, 0, 0)
    assert is_join_type_check_due(db, now=now)        # never run
    mark_join_type_check_run(db, now=now)
    assert not is_join_type_check_due(db, now=now + timedelta(hours=5))
    assert is_join_type_check_due(db, now=now + timedelta(hours=6, minutes=1))

    set_join_type_schedule(db, "off")
    assert not is_join_type_check_due(db, now=now + timedelta(days=7))


def test_set_setting_writes_without_reading_the_row_back(db):
    """A heartbeat write must not download the value it is about to replace:
    on Supabase every SELECT of the ~1 KB runtime snapshot counts as egress."""
    from sqlalchemy import event

    from circle_leads.storage.settings_store import get_setting, set_setting

    set_setting(db, "watcher_runtime", "x" * 900)
    statements: list[str] = []

    def _record(conn, cursor, statement, *args):
        statements.append(statement.lstrip().upper())

    event.listen(db.engine, "before_cursor_execute", _record)
    try:
        set_setting(db, "watcher_runtime", "fresh")
    finally:
        event.remove(db.engine, "before_cursor_execute", _record)

    assert not [q for q in statements if q.startswith("SELECT") and "SETTINGS" in q]
    assert get_setting(db, "watcher_runtime") == "fresh"


def test_set_setting_creates_a_missing_key(db):
    from circle_leads.storage.settings_store import get_setting, set_setting

    set_setting(db, "brand_new_key", "1")
    assert get_setting(db, "brand_new_key") == "1"
    set_setting(db, "brand_new_key", None)
    assert get_setting(db, "brand_new_key", "default") is None  # stored NULL, as before
