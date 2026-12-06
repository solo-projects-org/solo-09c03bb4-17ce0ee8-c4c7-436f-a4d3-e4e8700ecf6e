from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from .db import BatchConflict, SettlementStore
from .models import BatchIn, BatchOut, WeeklyTotalIn, WeeklyTotalOut

DEFAULT_DB_PATH = "data/settlements.sqlite3"


def create_app(db_path: str | None = None) -> FastAPI:
    app = FastAPI(
        title="同店销售周报底表",
        description=(
            "按门店与营业日存储日结净额（整数分）。支持整批补录/更正/撤回，"
            "并可查询前后两期（对照期整体前移 364 天）均由同一批门店逐日完整报数的"
            "最长连续周段。"
        ),
        version="1.0.0",
    )
    store = SettlementStore(
        db_path or os.environ.get("SETTLEMENT_DB_PATH", DEFAULT_DB_PATH)
    )
    app.state.store = store

    @app.exception_handler(BatchConflict)
    async def batch_conflict_handler(_request, exc: BatchConflict) -> JSONResponse:
        return JSONResponse(
            status_code=409, content={"accepted": False, "errors": exc.errors}
        )

    @app.get("/health")
    def health() -> dict:
        with store._read_snapshot() as (_conn, snapshot_id):
            return {"status": "ok", "snapshot_id": snapshot_id}

    @app.post("/batches", response_model=BatchOut, status_code=201)
    def create_batch(batch: BatchIn) -> BatchOut:
        """Atomically apply a batch of set / correct / retract mutations.

        A batch is all-or-nothing: if any mutation targets the wrong state
        (set on an existing record, correct/retract on a missing one), the whole
        batch is rejected with 409 and nothing is written.
        """
        if not batch.mutations:  # guarded by schema too; kept explicit
            raise HTTPException(status_code=422, detail="batch is empty")
        return store.apply_batch(batch.mutations)

    @app.post("/reports/weekly-total", response_model=WeeklyTotalOut)
    def weekly_total(req: WeeklyTotalIn) -> WeeklyTotalOut:
        """Find the longest qualifying run of weeks and compare the two periods.

        start_monday is inclusive, end_monday is exclusive; both must be Mondays
        and the span may be at most 52 weeks. The comparison period is shifted
        back exactly 364 days. A store qualifies only if it has a settlement on
        every day of both selected periods (a zero-cent settlement counts).
        """
        return store.weekly_comparison(req)

    return app


app = create_app()
