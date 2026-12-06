from __future__ import annotations

import sqlite3
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator

from .models import (
    BatchOut,
    MutationIn,
    Operation,
    StoreComparisonOut,
    WeeklyTotalIn,
    WeeklyTotalOut,
)

PRIOR_SHIFT_DAYS = 364

# SQLite INTEGER is a signed 64-bit value; anything outside this range cannot
# be stored in net_cents. Pydantic accepts arbitrary-size ints, so the limit is
# enforced where the batch is validated and reported per offending mutation.
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


class BatchConflict(Exception):
    """Raised when a batch is semantically invalid and must be rejected as a whole."""

    def __init__(self, errors: list[dict]):
        self.errors = errors
        super().__init__("batch rejected")


class SettlementStore:
    def __init__(self, db_path: str):
        # A plain ":memory:" database is private to a single connection, but each
        # operation opens its own connection. Use a shared-cache memory database
        # with a keeper connection so ":memory:" works for tests too.
        self._keeper: sqlite3.Connection | None = None
        self._uri = db_path.startswith("file:")
        if db_path == ":memory:":
            # Unique name so two stores never share one in-memory database.
            name = f"settlement-memory-{uuid.uuid4().hex}"
            self.db_path = f"file:{name}?mode=memory&cache=shared"
            self._uri = True
            self._keeper = sqlite3.connect(
                self.db_path, uri=True, isolation_level=None, check_same_thread=False
            )
            self._keeper.execute("PRAGMA busy_timeout = 5000")
        else:
            self.db_path = db_path
            parent = Path(db_path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path, timeout=10, isolation_level=None, uri=self._uri
        )
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            if not (self._uri and "memory" in self.db_path):
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_settlements (
                    store_id      TEXT    NOT NULL,
                    business_date TEXT    NOT NULL,
                    net_cents     INTEGER NOT NULL,
                    PRIMARY KEY (store_id, business_date)
                ) WITHOUT ROWID
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batches (
                    batch_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    committed_at   TEXT    NOT NULL,
                    mutation_count INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_settlements_date"
                " ON daily_settlements (business_date)"
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def _read_snapshot(
        self,
        pause_after_snapshot: float = 0.0,
        after_snapshot: Callable[[], None] | None = None,
    ) -> Iterator[tuple[sqlite3.Connection, int]]:
        """Open a read transaction immediately and pin its snapshot.

        The first read (MAX(batch_id)) establishes the WAL snapshot. Everything
        done through this connection afterwards -- including later SELECTs --
        sees data committed as of that instant, even if batches commit while the
        query is running. The transaction is read-only, so WAL readers never
        block writers.

        ``after_snapshot`` is a test hook that runs after the snapshot is pinned
        and before the query reads the settlement rows.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            # Pinning the snapshot must happen before the hook so that any
            # concurrent commit is invisible to this query.
            snapshot_id = int(
                conn.execute(
                    "SELECT COALESCE(MAX(batch_id), 0) FROM batches"
                ).fetchone()[0]
            )
            if pause_after_snapshot > 0:
                time.sleep(pause_after_snapshot)
            if after_snapshot is not None:
                after_snapshot()
            yield conn, snapshot_id
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ writes
    def apply_batch(self, mutations: list[MutationIn]) -> BatchOut:
        """Apply all mutations atomically, or reject the whole batch.

        Semantics:
          set      -> insert a new store/day record (existing target is a conflict)
          correct  -> update an existing store/day record
          retract  -> delete an existing store/day record
        All targets are validated before any write; one conflict rejects everything.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            errors = self._validate_mutations(conn, mutations)
            if errors:
                raise BatchConflict(errors)

            for m in mutations:
                key = (m.store_id, m.business_date.isoformat())
                if m.operation is Operation.SET:
                    conn.execute(
                        "INSERT INTO daily_settlements (store_id, business_date, net_cents)"
                        " VALUES (?, ?, ?)",
                        (*key, m.amount_cents),
                    )
                elif m.operation is Operation.CORRECT:
                    conn.execute(
                        "UPDATE daily_settlements SET net_cents = ?"
                        " WHERE store_id = ? AND business_date = ?",
                        (m.amount_cents, *key),
                    )
                else:  # RETRACT
                    conn.execute(
                        "DELETE FROM daily_settlements WHERE store_id = ? AND business_date = ?",
                        key,
                    )

            committed_at = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                "INSERT INTO batches (committed_at, mutation_count) VALUES (?, ?)",
                (committed_at, len(mutations)),
            )
            batch_id = int(cur.lastrowid)
            conn.execute("COMMIT")
        except BatchConflict:
            self._rollback(conn)
            raise
        except Exception:
            self._rollback(conn)
            raise
        finally:
            conn.close()

        return BatchOut(
            accepted=True,
            applied=len(mutations),
            batch_id=batch_id,
            committed_at=committed_at,
        )

    @staticmethod
    def _rollback(conn: sqlite3.Connection) -> None:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            # The transaction may already be closed (e.g. COMMIT failed).
            pass

    @staticmethod
    def _validate_mutations(
        conn: sqlite3.Connection, mutations: list[MutationIn]
    ) -> list[dict]:
        errors: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for m in mutations:
            key = (m.store_id, m.business_date.isoformat())
            if key in seen:
                errors.append(
                    {
                        "store_id": m.store_id,
                        "business_date": m.business_date.isoformat(),
                        "operation": m.operation.value,
                        "reason": "duplicate store_id/business_date within the batch",
                    }
                )
                continue
            seen.add(key)
            if m.operation is not Operation.RETRACT:
                amount = m.amount_cents
                if amount is None or amount < INT64_MIN or amount > INT64_MAX:
                    errors.append(
                        {
                            "store_id": m.store_id,
                            "business_date": m.business_date.isoformat(),
                            "operation": m.operation.value,
                            "reason": (
                                "amount_cents must be a signed 64-bit integer"
                                f" ({INT64_MIN}..{INT64_MAX})"
                            ),
                        }
                    )
                    # No point probing the row state for an amount the schema
                    # cannot hold; the batch is rejected either way.
                    continue
            row = conn.execute(
                "SELECT 1 FROM daily_settlements WHERE store_id = ? AND business_date = ?",
                (m.store_id, m.business_date.isoformat()),
            ).fetchone()
            exists = row is not None
            if m.operation is Operation.SET and exists:
                errors.append(
                    {
                        "store_id": m.store_id,
                        "business_date": m.business_date.isoformat(),
                        "operation": m.operation.value,
                        "reason": "record already exists; use correct to change it",
                    }
                )
            elif m.operation is Operation.CORRECT and not exists:
                errors.append(
                    {
                        "store_id": m.store_id,
                        "business_date": m.business_date.isoformat(),
                        "operation": m.operation.value,
                        "reason": "no existing record to correct; use set to backfill it",
                    }
                )
            elif m.operation is Operation.RETRACT and not exists:
                errors.append(
                    {
                        "store_id": m.store_id,
                        "business_date": m.business_date.isoformat(),
                        "operation": m.operation.value,
                        "reason": "no existing record to retract",
                    }
                )
        return errors

    # ------------------------------------------------------------------ query
    def weekly_comparison(
        self,
        req: WeeklyTotalIn,
        pause_after_snapshot: float = 0.0,
        after_snapshot: Callable[[], None] | None = None,
    ) -> WeeklyTotalOut:
        weeks = (req.end_monday - req.start_monday).days // 7
        prior_start = req.start_monday - timedelta(days=PRIOR_SHIFT_DAYS)

        with self._read_snapshot(pause_after_snapshot, after_snapshot) as (
            conn,
            snapshot_id,
        ):
            # Pass 1: count settled days per store per week. The prior block
            # [prior_start, prior_start + 7*weeks) is followed immediately by the
            # current block; week 52 onward is the current block (364 days = 52
            # weeks). A store is eligible for a week iff both that week and its
            # 364-day counterpart have all 7 days, so the per-store bitmask is
            # the intersection of the two period masks.
            mask_to_stores, total_stores = self._week_masks(
                conn, req.start_monday, prior_start, weeks
            )

            best = self._longest_block(mask_to_stores, weeks, req.min_store_count)
            if best is None:
                return WeeklyTotalOut(
                    found=False,
                    message=(
                        f"在 {req.start_monday.isoformat()} 至 {req.end_monday.isoformat()}"
                        f"（含起不含止，共 {weeks} 周）范围内，没有找到任何连续周段，"
                        f"能在本期与对照期均由至少 {req.min_store_count} 家门店逐日完整报数"
                        f"（共扫描 {total_stores} 家门店）"
                    ),
                    snapshot_id=snapshot_id,
                )

            start_idx, end_idx = best
            length = end_idx - start_idx
            needed = ((1 << length) - 1) << start_idx
            eligible_ids = [
                store_id
                for mask, store_ids in mask_to_stores.items()
                if (mask & needed) == needed
                for store_id in store_ids
            ]

            current_start = req.start_monday + timedelta(days=7 * start_idx)
            current_end = req.start_monday + timedelta(days=7 * end_idx)
            selected_prior_start = current_start - timedelta(days=PRIOR_SHIFT_DAYS)
            selected_prior_end = current_end - timedelta(days=PRIOR_SHIFT_DAYS)

            sums = self._period_sums(
                conn, eligible_ids, current_start, current_end, selected_prior_start
            )
            stores = [
                StoreComparisonOut(
                    store_id=store_id,
                    current_net_cents=sums.get(store_id, (0, 0))[0],
                    prior_net_cents=sums.get(store_id, (0, 0))[1],
                )
                for store_id in sorted(eligible_ids)
            ]

        return WeeklyTotalOut(
            found=True,
            message=(
                f"找到最长连续周段 {length} 周（等长时取结束较晚者），"
                f"共 {len(stores)} 家门店在本期与对照期逐日完整报数"
            ),
            store_count=len(stores),
            week_count=length,
            current_start=current_start,
            current_end=current_end,
            prior_start=selected_prior_start,
            prior_end=selected_prior_end,
            stores=stores,
            snapshot_id=snapshot_id,
        )

    @staticmethod
    def _week_masks(
        conn: sqlite3.Connection, start_monday: date, prior_start: date, weeks: int
    ) -> tuple[dict[int, list[str]], int]:
        """Bitmask of weeks in which a store settled all 7 days, in both periods.

        Query spans 2*weeks*7 consecutive days. GROUP BY store, week yields at
        most 2*weeks rows per store instead of one row per settled day, which
        keeps the Python side cheap for large windows.
        """
        rows = conn.execute(
            """
            WITH week_no AS (
                SELECT store_id,
                       CAST(
                         (julianday(business_date) - julianday(:prior_start)) / 7
                         AS INTEGER
                       ) AS week
                FROM daily_settlements
                WHERE business_date >= :prior_start
                  AND business_date < :range_end
            )
            SELECT store_id, week, COUNT(*) AS days
            FROM week_no
            GROUP BY store_id, week
            ORDER BY store_id, week
            """,
            {
                "prior_start": prior_start.isoformat(),
                "range_end": (start_monday + timedelta(days=7 * weeks)).isoformat(),
            },
        )
        result: dict[int, list[str]] = defaultdict(list)
        total_stores = 0
        current_store = None
        prior_week_mask = 0
        current_week_mask = 0
        for store_id, week, days in rows:
            if store_id != current_store:
                if current_store is not None:
                    mask = prior_week_mask & current_week_mask
                    result[mask].append(current_store)
                    total_stores += 1
                current_store = store_id
                prior_week_mask = 0
                current_week_mask = 0
            if days < 7:
                continue
            if 0 <= week < weeks:
                prior_week_mask |= 1 << week
            elif PRIOR_SHIFT_DAYS // 7 <= week < PRIOR_SHIFT_DAYS // 7 + weeks:
                # 364 days = 52 weeks, so the current block starts at week 52
                # regardless of the requested window length.
                current_week_mask |= 1 << (week - PRIOR_SHIFT_DAYS // 7)
        if current_store is not None:
            mask = prior_week_mask & current_week_mask
            result[mask].append(current_store)
            total_stores += 1
        return result, total_stores

    @staticmethod
    def _longest_block(
        mask_to_stores: dict[int, list[str]], weeks: int, min_store_count: int
    ) -> tuple[int, int] | None:
        # Longest first. For a given length, scan starts from the right so the
        # first hit is the block ending latest (tie-break requirement).
        for length in range(weeks, 0, -1):
            needed = (1 << length) - 1
            for start in range(weeks - length, -1, -1):
                block = needed << start
                count = sum(
                    len(store_ids)
                    for mask, store_ids in mask_to_stores.items()
                    if (mask & block) == block
                )
                if count >= min_store_count:
                    return start, start + length
        return None

    @staticmethod
    def _period_sums(
        conn: sqlite3.Connection,
        store_ids: list[str],
        current_start: date,
        current_end: date,
        prior_start: date,
    ) -> dict[str, tuple[int, int]]:
        if not store_ids:
            return {}
        wanted = set(store_ids)
        prior_end = prior_start + (current_end - current_start)
        cur_start_s = current_start.isoformat()
        cur_end_s = current_end.isoformat()
        prior_start_s = prior_start.isoformat()
        prior_end_s = prior_end.isoformat()

        # Rows are streamed one settlement at a time (never fetchall), so a full
        # 52-week window does not load every detail into Python at once. Totals
        # are accumulated with Python ints on purpose: SQLite SUM() works in
        # signed 64-bit arithmetic and raises "integer overflow" once an
        # intermediate total leaves that range -- including the case where large
        # positives and negatives cancel back to a few cents. Python ints keep
        # full precision, so totals beyond 64 bits still come back exactly in
        # the original integer-cents fields. Non-selected stores are skipped.
        current_sum: dict[str, int] = defaultdict(int)
        prior_sum: dict[str, int] = defaultdict(int)
        for store_id, business_date, net_cents in conn.execute(
            """
            SELECT store_id, business_date, net_cents
            FROM daily_settlements
            WHERE business_date >= ? AND business_date < ?
            """,
            (prior_start_s, cur_end_s),
        ):
            if store_id not in wanted:
                continue
            if cur_start_s <= business_date < cur_end_s:
                current_sum[store_id] += int(net_cents)
            elif prior_start_s <= business_date < prior_end_s:
                prior_sum[store_id] += int(net_cents)
        return {
            store_id: (current_sum.get(store_id, 0), prior_sum.get(store_id, 0))
            for store_id in store_ids
        }
