#!/usr/bin/env bash
# Demo: query the weekly report, then backfill a missing day and retract a
# record, all against the Compose service on http://localhost:8000.
#
#   docker compose up -d --build
#   docker compose exec api python -m examples.seed_demo
#   bash examples/api-requests.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
POST() { curl -sS -X POST "$BASE$1" -H 'content-type: application/json' -d "$2"; echo; }

echo '== health =='
curl -sS "$BASE/health"; echo

echo '== 1) weekly report for 2025-01-06..2025-01-20 (2 weeks, >=2 stores) =='
POST /reports/weekly-total '{
  "start_monday": "2025-01-06",
  "end_monday": "2025-01-20",
  "min_store_count": 2
}'

echo '== 2) backfill S999 (current period) in one batch, then re-run the report =='
POST /batches '{
  "mutations": [
    {"store_id":"S999","business_date":"2025-01-06","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-07","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-08","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-09","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-10","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-11","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-12","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-13","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-14","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-15","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-16","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-17","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-18","amount_cents":1000,"operation":"set"},
    {"store_id":"S999","business_date":"2025-01-19","amount_cents":1000,"operation":"set"}
  ]
}'
POST /reports/weekly-total '{
  "start_monday": "2025-01-06",
  "end_monday": "2025-01-20",
  "min_store_count": 2
}'

echo '== 3) correct one day for S001 (9000 cents bonus) =='
POST /batches '{
  "mutations": [
    {"store_id":"S001","business_date":"2025-01-10","amount_cents":900000,"operation":"correct"}
  ]
}'

echo '== 4) reject a whole batch: set over an existing row + retract a missing row =='
POST /batches '{
  "mutations": [
    {"store_id":"S001","business_date":"2025-01-10","amount_cents":1,"operation":"set"},
    {"store_id":"S404","business_date":"2025-01-10","operation":"retract"}
  ]
}'

echo '== 5) retract S999 2025-01-19, then report drops it from the eligible set =='
POST /batches '{
  "mutations": [
    {"store_id":"S999","business_date":"2025-01-19","operation":"retract"}
  ]
}'
POST /reports/weekly-total '{
  "start_monday": "2025-01-06",
  "end_monday": "2025-01-20",
  "min_store_count": 2
}'

echo '== 6) 64-bit boundary: backfill SBIG for a full week in both periods =='
echo '   (two days sum to 2^63 = 9223372036854775808, outside signed int64) =='
# Prior-period week (2024-01-08..2024-01-14) and current week (2025-01-06..2025-01-12).
POST /batches '{
  "mutations": [
    {"store_id":"SBIG","business_date":"2024-01-08","amount_cents":9223372036854775807,"operation":"set"},
    {"store_id":"SBIG","business_date":"2024-01-09","amount_cents":1,"operation":"set"},
    {"store_id":"SBIG","business_date":"2024-01-10","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2024-01-11","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2024-01-12","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2024-01-13","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2024-01-14","amount_cents":0,"operation":"set"}
  ]
}'
POST /batches '{
  "mutations": [
    {"store_id":"SBIG","business_date":"2025-01-06","amount_cents":9223372036854775807,"operation":"set"},
    {"store_id":"SBIG","business_date":"2025-01-07","amount_cents":1,"operation":"set"},
    {"store_id":"SBIG","business_date":"2025-01-08","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2025-01-09","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2025-01-10","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2025-01-11","amount_cents":0,"operation":"set"},
    {"store_id":"SBIG","business_date":"2025-01-12","amount_cents":0,"operation":"set"}
  ]
}'

echo '== 7) weekly report still returns the exact integer cents (no 500) =='
POST /reports/weekly-total '{
  "start_monday": "2025-01-06",
  "end_monday": "2025-01-13",
  "min_store_count": 1
}'

echo '== 8) whole-batch rejection: single net amount outside signed 64-bit =='
echo '   (positive overflow on correct; negative overflow on set) =='
SNAP_BEFORE="$(curl -sS "$BASE/health" | sed -E 's/.*"snapshot_id":([0-9]+).*/\1/')"
echo "snapshot_id before rejected batch: $SNAP_BEFORE"
POST /batches '{
  "mutations": [
    {"store_id":"SBIG","business_date":"2025-01-06","amount_cents":9223372036854775808,"operation":"correct"},
    {"store_id":"SNEW","business_date":"2025-01-06","amount_cents":-9223372036854775809,"operation":"set"}
  ]
}'
SNAP_AFTER="$(curl -sS "$BASE/health" | sed -E 's/.*"snapshot_id":([0-9]+).*/\1/')"
echo "snapshot_id after rejected batch:  $SNAP_AFTER (must equal the value above; no new batch id)"

echo '== 9) boundary values themselves are legal: INT64_MIN correct on SBIG day =='
POST /batches '{
  "mutations": [
    {"store_id":"SBIG","business_date":"2025-01-08","amount_cents":-9223372036854775808,"operation":"correct"}
  ]
}'
