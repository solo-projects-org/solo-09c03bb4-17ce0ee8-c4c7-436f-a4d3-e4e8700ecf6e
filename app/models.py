from __future__ import annotations

from datetime import date
from enum import Enum

from pydantic import BaseModel, Field, field_validator, model_validator


class Operation(str, Enum):
    SET = "set"
    CORRECT = "correct"
    RETRACT = "retract"


class MutationIn(BaseModel):
    store_id: str = Field(min_length=1, max_length=64)
    business_date: date
    # Net amount in integer cents. Ignored for retract.
    amount_cents: int | None = None
    operation: Operation = Operation.SET

    @model_validator(mode="after")
    def check_amount(self) -> "MutationIn":
        if self.operation is Operation.RETRACT:
            # Retract deletes the record; an accompanying amount is ignored.
            self.amount_cents = None
        elif self.amount_cents is None:
            raise ValueError("amount_cents is required for set/correct")
        return self


class BatchIn(BaseModel):
    mutations: list[MutationIn] = Field(min_length=1)

    @model_validator(mode="after")
    def check_no_duplicate_targets(self) -> "BatchIn":
        seen: set[tuple[str, date]] = set()
        for m in self.mutations:
            key = (m.store_id, m.business_date)
            if key in seen:
                raise ValueError(
                    f"duplicate store_id/business_date in batch: {m.store_id} {m.business_date}"
                )
            seen.add(key)
        return self


class WeeklyTotalIn(BaseModel):
    # Monday of the first week of the current period (inclusive)
    start_monday: date
    # Monday of the first week after the current period (exclusive end)
    end_monday: date
    min_store_count: int = Field(ge=1)

    @field_validator("start_monday", "end_monday")
    @classmethod
    def must_be_monday(cls, v: date) -> date:
        if v.weekday() != 0:
            raise ValueError("date must be a Monday")
        return v

    @model_validator(mode="after")
    def check_range(self) -> "WeeklyTotalIn":
        if self.end_monday <= self.start_monday:
            raise ValueError("end_monday must be after start_monday")
        weeks = (self.end_monday - self.start_monday).days // 7
        if (self.end_monday - self.start_monday).days % 7 != 0:
            raise ValueError(
                "end_monday must be exactly a whole number of weeks after start_monday"
            )
        if weeks > 52:
            raise ValueError("period may span at most 52 weeks")
        return self


class StoreComparisonOut(BaseModel):
    store_id: str
    current_net_cents: int
    prior_net_cents: int


class WeeklyTotalOut(BaseModel):
    found: bool
    message: str
    store_count: int = 0
    week_count: int = 0
    # Selected current period is [current_start, current_end); prior is
    # [prior_start, prior_end), exactly 364 days earlier.
    current_start: date | None = None
    current_end: date | None = None
    prior_start: date | None = None
    prior_end: date | None = None
    stores: list[StoreComparisonOut] = Field(default_factory=list)
    # Highest batch id committed at the instant the query pinned its snapshot.
    snapshot_id: int = 0


class BatchOut(BaseModel):
    accepted: bool
    applied: int
    batch_id: int
    committed_at: str
