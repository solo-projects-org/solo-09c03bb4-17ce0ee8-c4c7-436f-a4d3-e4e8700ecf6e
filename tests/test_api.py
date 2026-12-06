from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SETTLEMENT_DB_PATH", ":memory:")

from app.db import INT64_MAX, INT64_MIN, BatchConflict, SettlementStore  # noqa: E402
from app.models import MutationIn, Operation, WeeklyTotalIn  # noqa: E402
from app.main import create_app  # noqa: E402

MONDAY = date(2025, 1, 6)


def seed(
    store: SettlementStore, store_id: str, start: date, days: int, cents: int = 100
) -> None:
    """One batch covering ``days`` consecutive days from ``start``."""
    store.apply_batch(
        [
            MutationIn(
                store_id=store_id,
                business_date=start + timedelta(days=i),
                amount_cents=cents,
                operation=Operation.SET,
            )
            for i in range(days)
        ]
    )


def seed_two_periods(
    store: SettlementStore, store_id: str, weeks: int, cents: int = 100
) -> None:
    days = weeks * 7
    seed(store, store_id, MONDAY - timedelta(days=364), days, cents)
    seed(store, store_id, MONDAY, days, cents)


def latest_batch_id(store: SettlementStore) -> int:
    with store._read_snapshot() as (_conn, snapshot_id):
        return snapshot_id


# ------------------------------------------------------------------ selection
def test_found_with_complete_prior_and_current(tmp_path):
    st = SettlementStore(str(tmp_path / "a.db"))
    seed_two_periods(st, "S1", 4, 100)
    seed_two_periods(st, "S2", 4, 200)

    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=4),
            min_store_count=2,
        )
    )
    assert result.found is True
    assert result.week_count == 4
    assert result.current_start == MONDAY
    assert result.current_end == MONDAY + timedelta(weeks=4)
    assert result.prior_start == MONDAY - timedelta(days=364)
    assert result.prior_end == MONDAY + timedelta(weeks=4) - timedelta(days=364)
    assert [s.store_id for s in result.stores] == ["S1", "S2"]
    # 28 days each; S1 at 100 cents/day, S2 at 200.
    for s in result.stores:
        per_day = 100 if s.store_id == "S1" else 200
        assert s.current_net_cents == 28 * per_day
        assert s.prior_net_cents == 28 * per_day


def test_zero_amount_counts_as_reported(tmp_path):
    st = SettlementStore(str(tmp_path / "zero.db"))
    seed_two_periods(st, "A", 2, 0)
    seed_two_periods(st, "B", 2, 500)

    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=2),
            min_store_count=1,
        )
    )
    assert result.found and result.week_count == 2
    assert [s.store_id for s in result.stores] == ["A", "B"]
    a = next(s for s in result.stores if s.store_id == "A")
    assert a.current_net_cents == 0
    assert a.prior_net_cents == 0


def test_store_missing_one_day_is_excluded(tmp_path):
    st = SettlementStore(str(tmp_path / "miss.db"))
    seed_two_periods(st, "A", 2, 100)
    # B misses day 3 of the current period (week 0 only).
    seed(st, "B", MONDAY - timedelta(days=364), 14, 100)
    for i in range(14):
        if i != 3:
            st.apply_batch(
                [
                    MutationIn(
                        store_id="B",
                        business_date=MONDAY + timedelta(days=i),
                        amount_cents=1,
                    )
                ]
            )

    # Over the two-week window the longest qualifying run is week 1 alone
    # (week 0 is disqualified for B).  With min_store_count=3 nothing qualifies.
    partial = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=2),
            min_store_count=2,
        )
    )
    assert partial.found is True
    assert partial.week_count == 1
    assert partial.current_start == MONDAY + timedelta(weeks=1)
    assert [s.store_id for s in partial.stores] == ["A", "B"]

    none = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=2),
            min_store_count=3,
        )
    )
    assert none.found is False
    assert none.store_count == 0
    assert "没有找到" in none.message
    assert none.current_start is None and none.current_end is None

    # A single-week window on week 0 also fails for two stores.
    week0 = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=2,
        )
    )
    assert week0.found is False

    # Week 1 alone is complete for both, so it qualifies.
    week1 = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY + timedelta(weeks=1),
            end_monday=MONDAY + timedelta(weeks=2),
            min_store_count=2,
        )
    )
    assert week1.found is True
    assert week1.week_count == 1
    assert [s.store_id for s in week1.stores] == ["A", "B"]


def test_missing_day_in_prior_period_excludes_store(tmp_path):
    st = SettlementStore(str(tmp_path / "prior_miss.db"))
    seed_two_periods(st, "A", 2, 100)
    seed(st, "B", MONDAY, 14, 100)
    for i in range(14):
        if i > 6:  # B misses day 5 of the prior period (week 0 only)
            st.apply_batch(
                [
                    MutationIn(
                        store_id="B",
                        business_date=MONDAY - timedelta(days=364) + timedelta(days=i),
                        amount_cents=1,
                    )
                ]
            )

    # Week 0 is disqualified for B because of the missing prior-period day, so
    # no two-week run exists; week 1 alone remains valid.
    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=2),
            min_store_count=2,
        )
    )
    assert result.found is True
    assert result.week_count == 1
    assert result.current_start == MONDAY + timedelta(weeks=1)

    # Restrict the window to week 0 and B no longer qualifies at all.
    week0 = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=2,
        )
    )
    assert week0.found is False


def test_longest_run_and_late_tie_break(tmp_path):
    st = SettlementStore(str(tmp_path / "tie.db"))

    # A covers all 8 weeks, B weeks 0-2, C weeks 4-6. No 4-week block has two
    # stores; the two 3-week blocks tie and the later one must win.
    def fill(store_id: str, start_week: int, end_week: int) -> None:
        for base in (MONDAY - timedelta(days=364), MONDAY):
            for i in range(start_week * 7, end_week * 7):
                st.apply_batch(
                    [
                        MutationIn(
                            store_id=store_id,
                            business_date=base + timedelta(days=i),
                            amount_cents=10,
                        )
                    ]
                )

    fill("A", 0, 8)
    fill("B", 0, 3)
    fill("C", 4, 7)

    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=8),
            min_store_count=2,
        )
    )
    assert result.found is True
    assert result.week_count == 3
    assert result.current_start == MONDAY + timedelta(weeks=4)
    assert result.current_end == MONDAY + timedelta(weeks=7)
    assert result.prior_start == MONDAY + timedelta(weeks=4) - timedelta(days=364)
    assert [s.store_id for s in result.stores] == ["A", "C"]


def test_not_found_message(tmp_path):
    st = SettlementStore(str(tmp_path / "none.db"))
    seed_two_periods(st, "S1", 1, 1)
    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=2,
        )
    )
    assert result.found is False
    assert result.message
    assert result.snapshot_id == latest_batch_id(st)


# ------------------------------------------------------------------ batch write
def test_batch_is_all_or_nothing(tmp_path):
    st = SettlementStore(str(tmp_path / "batch.db"))
    seed(st, "S1", MONDAY, 1, 100)
    # The second mutation is invalid (correct without a record), so the valid
    # first mutation must not be applied either.
    batch = [
        MutationIn(
            store_id="S2", business_date=MONDAY, amount_cents=1, operation=Operation.SET
        ),
        MutationIn(
            store_id="S1",
            business_date=MONDAY + timedelta(days=1),
            amount_cents=2,
            operation=Operation.CORRECT,
        ),
    ]
    with pytest.raises(BatchConflict) as exc:
        st.apply_batch(batch)
    assert len(exc.value.errors) == 1
    assert (
        st.weekly_comparison(
            WeeklyTotalIn(
                start_monday=MONDAY,
                end_monday=MONDAY + timedelta(weeks=1),
                min_store_count=1,
            )
        ).found
        is False
    )
    assert latest_batch_id(st) == 1


def test_correct_and_retract_applied_in_one_batch(tmp_path):
    st = SettlementStore(str(tmp_path / "crud.db"))
    seed_two_periods(st, "S1", 1, 100)
    seed_two_periods(st, "S2", 1, 300)
    batch_id = latest_batch_id(st)

    out = st.apply_batch(
        [
            MutationIn(
                store_id="S1",
                business_date=MONDAY,
                amount_cents=900,
                operation=Operation.CORRECT,
            ),
            MutationIn(
                store_id="S1",
                business_date=MONDAY + timedelta(days=2),
                amount_cents=900,
                operation=Operation.CORRECT,
            ),
            MutationIn(
                store_id="S2",
                business_date=MONDAY + timedelta(days=3),
                operation=Operation.RETRACT,
            ),
        ]
    )
    assert out.applied == 3
    assert out.batch_id == batch_id + 1

    only_one = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=1,
        )
    )
    assert only_one.found is True
    assert [s.store_id for s in only_one.stores] == ["S1"]
    # 5 untouched days at 100 plus two corrected days at 900.
    assert only_one.stores[0].current_net_cents == 5 * 100 + 2 * 900
    assert only_one.stores[0].prior_net_cents == 7 * 100


# ------------------------------------------------------------------ snapshot
def test_query_uses_start_snapshot_while_batches_continue(tmp_path):
    st = SettlementStore(str(tmp_path / "snap.db"))
    seed_two_periods(st, "S1", 1, 10)
    pinned_batch_id = latest_batch_id(st)

    def add_s2_during_query() -> None:
        seed_two_periods(st, "S2", 1, 20)

    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=2,
        ),
        after_snapshot=add_s2_during_query,
    )

    # The query pinned batch N before S2 landed, so it must not see S2.
    assert result.found is False
    assert result.snapshot_id == pinned_batch_id
    assert latest_batch_id(st) == pinned_batch_id + 2

    # A query started afterwards does see S2.
    fresh = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=2,
        )
    )
    assert fresh.found is True
    assert fresh.snapshot_id == pinned_batch_id + 2
    assert fresh.store_count == 2


def test_concurrent_query_and_commits_threaded(tmp_path):
    """A query running in another thread keeps its pinned snapshot while
    batches commit concurrently on the writer connection."""
    st = SettlementStore(str(tmp_path / "threads.db"))
    seed_two_periods(st, "S1", 1, 10)
    pinned_batch_id = latest_batch_id(st)
    holder: dict[str, object] = {}
    pinned = threading.Event()
    committed = threading.Event()

    def after_pin() -> None:
        pinned.set()
        assert committed.wait(timeout=5)
        # Give the writer thread time to finish its COMMIT.
        time.sleep(0.05)

    def run() -> None:
        holder["result"] = st.weekly_comparison(
            WeeklyTotalIn(
                start_monday=MONDAY,
                end_monday=MONDAY + timedelta(weeks=1),
                min_store_count=2,
            ),
            after_snapshot=after_pin,
        )

    t = threading.Thread(target=run)
    t.start()
    assert pinned.wait(timeout=5)
    seed_two_periods(st, "S2", 1, 20)
    committed.set()
    t.join(timeout=10)

    result = holder["result"]
    assert result.found is False
    assert result.snapshot_id == pinned_batch_id
    assert latest_batch_id(st) == pinned_batch_id + 2


# ------------------------------------------------------------------ int64 limits
def _seed_full_week_both_periods(st: SettlementStore, store_id: str, cents) -> None:
    for base in (MONDAY - timedelta(days=364), MONDAY):
        st.apply_batch(
            [
                MutationIn(
                    store_id=store_id,
                    business_date=base + timedelta(days=i),
                    amount_cents=cents,
                    operation=Operation.SET,
                )
                for i in range(7)
            ]
        )


def test_batch_amount_at_int64_boundaries_is_accepted(tmp_path):
    st = SettlementStore(str(tmp_path / "edge.db"))
    out = st.apply_batch(
        [
            MutationIn(
                store_id="S1", business_date=MONDAY, amount_cents=INT64_MAX,
                operation=Operation.SET,
            ),
            MutationIn(
                store_id="S1",
                business_date=MONDAY + timedelta(days=1),
                amount_cents=INT64_MIN,
                operation=Operation.SET,
            ),
        ]
    )
    assert out.accepted and out.applied == 2
    assert latest_batch_id(st) == out.batch_id


def test_batch_amount_outside_int64_rejected_with_store_and_day(tmp_path):
    st = SettlementStore(str(tmp_path / "edge2.db"))
    seed(st, "S1", MONDAY, 1, 100)
    batch_id_before = latest_batch_id(st)

    # One oversized set, one oversized correct, one in-range valid mutation.
    # Nothing may be applied and no new batch row may be created.
    batch = [
        MutationIn(
            store_id="S2",
            business_date=MONDAY,
            amount_cents=INT64_MAX + 1,
            operation=Operation.SET,
        ),
        MutationIn(
            store_id="S1",
            business_date=MONDAY,
            amount_cents=INT64_MIN - 1,
            operation=Operation.CORRECT,
        ),
        MutationIn(
            store_id="S3",
            business_date=MONDAY,
            amount_cents=7,
            operation=Operation.SET,
        ),
    ]
    with pytest.raises(BatchConflict) as exc:
        st.apply_batch(batch)
    errors = exc.value.errors
    assert len(errors) == 2
    by_target = {(e["store_id"], e["business_date"]): e for e in errors}
    assert ("S2", MONDAY.isoformat()) in by_target
    assert ("S1", MONDAY.isoformat()) in by_target
    for err in errors:
        assert "64-bit" in err["reason"]

    # No daily rows changed: S1 keeps its original value, S2/S3 do not exist.
    with st._read_snapshot() as (conn, _snapshot):
        kept = conn.execute(
            "SELECT net_cents FROM daily_settlements WHERE store_id = 'S1'"
        ).fetchone()
        assert kept == (100,)
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_settlements WHERE store_id IN ('S2','S3')"
        ).fetchone() == (0,)
    # No new batch id was minted for the rejected batch.
    assert latest_batch_id(st) == batch_id_before


def test_oversized_amount_and_semantic_conflict_both_reported(tmp_path):
    st = SettlementStore(str(tmp_path / "edge3.db"))
    seed(st, "S1", MONDAY, 1, 100)
    with pytest.raises(BatchConflict) as exc:
        st.apply_batch(
            [
                # oversized amount (range error)
                MutationIn(
                    store_id="S2",
                    business_date=MONDAY,
                    amount_cents=INT64_MAX + 1,
                    operation=Operation.SET,
                ),
                # set over an existing row (semantic conflict)
                MutationIn(
                    store_id="S1",
                    business_date=MONDAY,
                    amount_cents=1,
                    operation=Operation.SET,
                ),
                # retract of a missing row (semantic conflict)
                MutationIn(
                    store_id="S4",
                    business_date=MONDAY,
                    operation=Operation.RETRACT,
                ),
            ]
        )
    reasons = {(e["store_id"], e["reason"]) for e in exc.value.errors}
    assert any("64-bit" in r for _s, r in reasons)
    assert len(exc.value.errors) == 3
    assert latest_batch_id(st) == 1


def test_weekly_total_survives_sum_overflow_and_keeps_exact_ints(tmp_path):
    st = SettlementStore(str(tmp_path / "overflow.db"))
    # Store A: two days whose sum exceeds int64, both periods complete.
    big_days = [INT64_MAX, 1] + [0] * 5
    for base in (MONDAY - timedelta(days=364), MONDAY):
        st.apply_batch(
            [
                MutationIn(
                    store_id="A",
                    business_date=base + timedelta(days=i),
                    amount_cents=cents,
                    operation=Operation.SET,
                )
                for i, cents in enumerate(big_days)
            ]
        )
    _seed_full_week_both_periods(st, "B", 100)

    # A non-selected (incomplete) store also carries rows whose SQL SUM would
    # overflow; it must not be able to break the report.
    conn = st._connect()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO daily_settlements VALUES (?, ?, ?)",
        ("NOPE", MONDAY.isoformat(), INT64_MAX),
    )
    conn.execute(
        "INSERT INTO daily_settlements VALUES (?, ?, ?)",
        ("NOPE", (MONDAY + timedelta(days=1)).isoformat(), 1),
    )
    conn.execute("COMMIT")
    conn.close()

    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=1,
        )
    )
    assert result.found is True
    assert sorted(s.store_id for s in result.stores) == ["A", "B"]
    by_store = {s.store_id: s for s in result.stores}
    expected = INT64_MAX + 1  # == 2**63, outside signed 64-bit range
    assert by_store["A"].current_net_cents == expected
    assert by_store["A"].prior_net_cents == expected
    assert by_store["B"].current_net_cents == 700
    assert by_store["B"].prior_net_cents == 700


def test_weekly_total_cancelling_large_amounts_keeps_small_remainder(tmp_path):
    st = SettlementStore(str(tmp_path / "cancel.db"))
    # Huge positives and negatives cancel to 5 cents per week; SQLite SUM would
    # overflow on the intermediate total but the exact remainder must survive.
    days = [INT64_MAX, INT64_MAX, -INT64_MAX, -(INT64_MAX - 5)] + [0, 0, 0]
    for base in (MONDAY - timedelta(days=364), MONDAY):
        st.apply_batch(
            [
                MutationIn(
                    store_id="A",
                    business_date=base + timedelta(days=i),
                    amount_cents=cents,
                    operation=Operation.SET,
                )
                for i, cents in enumerate(days)
            ]
        )
    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=1,
        )
    )
    assert result.found is True
    (store_a,) = result.stores
    assert store_a.current_net_cents == 5
    assert store_a.prior_net_cents == 5


def test_weekly_total_does_not_load_all_rows_at_once(tmp_path):
    """The totals pass must stream rows instead of fetchall-ing everything."""
    st = SettlementStore(str(tmp_path / "stream.db"))
    _seed_full_week_both_periods(st, "A", 100)

    fetchall_calls = {"n": 0}
    real_connect = st._connect

    class NoFetchallCursor:
        def __init__(self, cursor):  # type: ignore[no-untyped-def]
            self._cursor = cursor

        def fetchall(self):  # type: ignore[no-untyped-def]
            fetchall_calls["n"] += 1
            return self._cursor.fetchall()

        def __iter__(self):  # type: ignore[no-untyped-def]
            return iter(self._cursor)

        def __getattr__(self, name):  # type: ignore[no-untyped-def]
            return getattr(self._cursor, name)

    class TrackingConnection:
        def __init__(self, conn):  # type: ignore[no-untyped-def]
            self._conn = conn

        def cursor(self, *a, **k):  # type: ignore[no-untyped-def]
            return NoFetchallCursor(self._conn.cursor(*a, **k))

        def __getattr__(self, name):  # type: ignore[no-untyped-def]
            attr = getattr(self._conn, name)
            if name == "execute":
                # execute() itself returns a cursor on the sqlite3 module.
                def tracked_execute(*a, **k):  # type: ignore[no-untyped-def]
                    return NoFetchallCursor(attr(*a, **k))

                return tracked_execute
            return attr

    st._connect = lambda: TrackingConnection(real_connect())  # type: ignore[method-assign]
    try:
        result = st.weekly_comparison(
            WeeklyTotalIn(
                start_monday=MONDAY,
                end_monday=MONDAY + timedelta(weeks=1),
                min_store_count=1,
            )
        )
    finally:
        st._connect = real_connect  # type: ignore[method-assign]
    assert result.found is True
    # No fetchall anywhere in the read path (mask pass and sums pass included).
    assert fetchall_calls["n"] == 0


def test_legacy_database_opens_and_works_directly(tmp_path):
    """A database created by the previous release (same schema) needs no migration."""
    import shutil

    legacy = Path(__file__).resolve().parents[1] / "data" / "settlements.sqlite3"
    db_path = tmp_path / "legacy.db"
    shutil.copy(legacy, db_path)
    st = SettlementStore(str(db_path))  # must not alter/recreate the schema
    seed_two_periods(st, "S1", 1, 100)
    result = st.weekly_comparison(
        WeeklyTotalIn(
            start_monday=MONDAY,
            end_monday=MONDAY + timedelta(weeks=1),
            min_store_count=1,
        )
    )
    assert result.found is True
    assert result.stores[0].current_net_cents == 700


# ------------------------------------------------------------------ HTTP API
def test_api_validation(tmp_path):
    app = create_app(str(tmp_path / "api.db"))
    client = TestClient(app)
    assert client.get("/health").status_code == 200

    def post(payload: dict) -> int:
        return client.post("/reports/weekly-total", json=payload).status_code

    # Not a Monday (both dates must be Mondays).
    assert (
        post(
            {
                "start_monday": "2025-01-07",
                "end_monday": "2025-02-03",
                "min_store_count": 1,
            }
        )
        == 422
    )
    # End must be later than start.
    assert (
        post(
            {
                "start_monday": "2025-01-06",
                "end_monday": "2025-01-06",
                "min_store_count": 1,
            }
        )
        == 422
    )
    # Not a whole number of weeks.
    assert (
        post(
            {
                "start_monday": "2025-01-06",
                "end_monday": "2025-01-21",
                "min_store_count": 1,
            }
        )
        == 422
    )
    # 53 weeks exceeds the 52-week cap.
    assert (
        post(
            {
                "start_monday": "2025-01-06",
                "end_monday": "2026-01-12",
                "min_store_count": 1,
            }
        )
        == 422
    )
    # min_store_count must be >= 1.
    assert (
        post(
            {
                "start_monday": "2025-01-06",
                "end_monday": "2025-01-13",
                "min_store_count": 0,
            }
        )
        == 422
    )
    # Exactly 52 weeks is allowed.
    assert (
        post(
            {
                "start_monday": "2025-01-06",
                "end_monday": "2026-01-05",
                "min_store_count": 1,
            }
        )
        == 200
    )


def test_api_batch_conflict_409_and_retract(tmp_path):
    app = create_app(str(tmp_path / "api2.db"))
    client = TestClient(app)
    ok = client.post(
        "/batches",
        json={
            "mutations": [
                {
                    "store_id": "S1",
                    "business_date": "2024-01-08",
                    "amount_cents": 123,
                    "operation": "set",
                }
            ]
        },
    )
    assert ok.status_code == 201
    assert ok.json()["applied"] == 1

    conflict = client.post(
        "/batches",
        json={
            "mutations": [
                {
                    "store_id": "S1",
                    "business_date": "2024-01-08",
                    "amount_cents": 1,
                    "operation": "set",
                },
                {
                    "store_id": "S2",
                    "business_date": "2024-01-08",
                    "operation": "retract",
                },
            ]
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["accepted"] is False
    assert len(conflict.json()["errors"]) == 2

    retract = client.post(
        "/batches",
        json={
            "mutations": [
                {
                    "store_id": "S1",
                    "business_date": "2024-01-08",
                    "operation": "retract",
                }
            ]
        },
    )
    assert retract.status_code == 201

    empty = client.post("/batches", json={"mutations": []})
    assert empty.status_code == 422

    duplicate = client.post(
        "/batches",
        json={
            "mutations": [
                {"store_id": "S1", "business_date": "2024-01-09", "amount_cents": 1},
                {"store_id": "S1", "business_date": "2024-01-09", "amount_cents": 2},
            ]
        },
    )
    assert duplicate.status_code == 422


def test_duplicate_targets_rejected_at_store_level(tmp_path):
    st = SettlementStore(str(tmp_path / "dup.db"))
    batch = [
        MutationIn(
            store_id="S1", business_date=MONDAY, amount_cents=1, operation=Operation.SET
        ),
        MutationIn(
            store_id="S1", business_date=MONDAY, amount_cents=2, operation=Operation.SET
        ),
    ]
    with pytest.raises(BatchConflict) as exc:
        st.apply_batch(batch)
    assert (
        exc.value.errors[0]["reason"]
        == "duplicate store_id/business_date within the batch"
    )
    assert latest_batch_id(st) == 0


def test_api_oversized_amount_returns_409_and_report_returns_exact_ints(tmp_path):
    app = create_app(str(tmp_path / "api4.db"))
    client = TestClient(app)
    store = app.state.store
    # Two fully reported stores, one with amounts summing past int64.
    big_days = [INT64_MAX, 1] + [0] * 5
    for base in (MONDAY - timedelta(days=364), MONDAY):
        store.apply_batch(
            [
                MutationIn(
                    store_id="A",
                    business_date=base + timedelta(days=i),
                    amount_cents=cents,
                )
                for i, cents in enumerate(big_days)
            ]
        )
        store.apply_batch(
            [
                MutationIn(
                    store_id="B",
                    business_date=base + timedelta(days=i),
                    amount_cents=100,
                )
                for i in range(7)
            ]
        )

    # /batches: an out-of-int64 single net amount rejects the whole batch as 409.
    rejected = client.post(
        "/batches",
        json={
            "mutations": [
                {
                    "store_id": "A",
                    "business_date": MONDAY.isoformat(),
                    "amount_cents": INT64_MAX + 1,
                    "operation": "correct",
                }
            ]
        },
    )
    assert rejected.status_code == 409
    body = rejected.json()
    assert body["accepted"] is False
    err = body["errors"][0]
    assert err["store_id"] == "A"
    assert err["business_date"] == MONDAY.isoformat()
    assert "64-bit" in err["reason"]

    # The settlement was not changed and no new batch id was created.
    before = client.get("/health").json()["snapshot_id"]
    again = client.post(
        "/batches",
        json={
            "mutations": [
                {
                    "store_id": "A",
                    "business_date": MONDAY.isoformat(),
                    "amount_cents": INT64_MIN - 1,
                    "operation": "correct",
                }
            ]
        },
    )
    assert again.status_code == 409
    assert client.get("/health").json()["snapshot_id"] == before

    # /reports/weekly-total: 200 with the exact beyond-64-bit integer in JSON.
    resp = client.post(
        "/reports/weekly-total",
        json={
            "start_monday": MONDAY.isoformat(),
            "end_monday": (MONDAY + timedelta(weeks=1)).isoformat(),
            "min_store_count": 1,
        },
    )
    assert resp.status_code == 200
    report = resp.json()
    assert report["found"] is True
    store_a = next(s for s in report["stores"] if s["store_id"] == "A")
    # JSON ints have no precision cap; the exact cents value must survive.
    assert store_a["current_net_cents"] == INT64_MAX + 1
    assert store_a["prior_net_cents"] == INT64_MAX + 1


def test_api_found_report_shape(tmp_path):
    app = create_app(str(tmp_path / "api3.db"))
    client = TestClient(app)
    seed_two_periods(app.state.store, "S1", 1, 100)
    seed_two_periods(app.state.store, "S2", 1, 100)
    resp = client.post(
        "/reports/weekly-total",
        json={
            "start_monday": "2025-01-06",
            "end_monday": "2025-01-13",
            "min_store_count": 2,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["found"] is True
    assert body["current_start"] == "2025-01-06"
    assert body["current_end"] == "2025-01-13"
    assert body["prior_start"] == "2024-01-08"
    assert body["prior_end"] == "2024-01-15"
    assert body["store_count"] == 2
    assert len(body["stores"]) == 2
