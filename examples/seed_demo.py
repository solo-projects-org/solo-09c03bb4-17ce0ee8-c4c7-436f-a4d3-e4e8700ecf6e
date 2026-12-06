#!/usr/bin/env python3
"""Seed a demo SQLite database with complete settlement data.

Run inside the Compose container so the file lands in the shared volume:

    docker compose exec api python -m examples.seed_demo

The demo covers two periods (current and 364 days earlier) for stores S001,
S002 and S003, plus a prior-period-only store S999, so the sample queries in
examples/api-requests.sh have something to find and something to exclude.
Re-running is safe: existing rows are corrected instead of re-inserted.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, timedelta

from app.db import SettlementStore
from app.models import MutationIn, Operation

START_MONDAY = date(2025, 1, 6)
WEEKS = 2
PRIOR_SHIFT = 364
STORES = ("S001", "S002", "S003")


def existing(conn: sqlite3.Connection, store_id: str, business_date: date) -> bool:
    row = conn.execute(
        "SELECT 1 FROM daily_settlements WHERE store_id = ? AND business_date = ?",
        (store_id, business_date.isoformat()),
    ).fetchone()
    return row is not None


def main() -> None:
    db_path = os.environ.get("SETTLEMENT_DB_PATH", "data/settlements.sqlite3")
    store = SettlementStore(db_path)

    conn = sqlite3.connect(db_path, timeout=10)
    mutations: list[MutationIn] = []

    def add(store_id: str, business_date: date, cents: int) -> None:
        op = (
            Operation.CORRECT
            if existing(conn, store_id, business_date)
            else Operation.SET
        )
        mutations.append(
            MutationIn(
                store_id=store_id,
                business_date=business_date,
                amount_cents=cents,
                operation=op,
            )
        )

    for idx, store_id in enumerate(STORES):
        for base in (START_MONDAY - timedelta(days=PRIOR_SHIFT), START_MONDAY):
            for day in range(WEEKS * 7):
                add(
                    store_id,
                    base + timedelta(days=day),
                    100_00 + idx * 50_00 + day * 10,
                )

    # S999 only reported the prior period, so it is excluded from the comparison.
    for day in range(WEEKS * 7):
        add(
            "S999",
            START_MONDAY - timedelta(days=PRIOR_SHIFT) + timedelta(days=day),
            1000,
        )
    conn.close()

    out = store.apply_batch(mutations)
    print(f"seeded {out.applied} settlements in batch {out.batch_id} -> {db_path}")


if __name__ == "__main__":
    main()
