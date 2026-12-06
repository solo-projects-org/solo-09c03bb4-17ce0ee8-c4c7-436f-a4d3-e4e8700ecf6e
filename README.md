# 同店销售周报底表服务

FastAPI + SQLite 服务：按门店和营业日保存日结净额（整数分），支持整批补录 / 更正 / 撤回，
并能从任意一段周报窗口里挑出「前后两期都由同一批门店逐日完整报数」的最长连续周段。

## 规则实现

- 数据模型：`daily_settlements(store_id, business_date, net_cents)`，主键
  `(store_id, business_date)`，`net_cents` 为整数分；`batches` 记录每批提交。
- 批量写入 `POST /batches`：`set` 新增、`correct` 改已有、`retract` 删除已有。
  整批在一个 SQLite `BEGIN IMMEDIATE` 事务内先全量校验、再落库；任何一条语义冲突
  （对已存在的记录 `set`、对不存在的记录 `correct`/`retract`、同批同一门店同一天出现两次）
  或净额越界都会回滚整批并返回 `409`，附带逐条错误（含 `store_id` / `business_date` /
  `operation` / `reason`），日结一行不改、也不产生新批号。
- 64 位整数边界：SQLite `INTEGER` 是有符号 64 位整数。`set` / `correct` 的单笔
  `amount_cents` 一旦超出 `[-2^63, 2^63-1]`，该条即记为错误并退回整批；边界值本身合法。
  校验发生在任何写入之前，因此不会再把 Python 的 `OverflowError` 漏成 500。
- 查询 `POST /reports/weekly-total`：
  - `start_monday` 含、`end_monday` 不含，二者都必须是周一，跨度必须是整周且不超过 52 周；
  - 对照期 = 本期整体前移 364 天（52 周），因此对照期同样是周一对齐；
  - 一家门店对「某个连续周段」合格，当且仅当它在本期和对照期的每一天都有日结记录
    （净额为零也算有记录；`set` 过 0 元同样保留）；
  - 在窗口内找出满足「合格门店数 ≥ `min_store_count`」的最长连续周段；等长时取结束更晚的；
  - 返回两段日期、周数、门店数，以及所有合格门店的 `current_net_cents` / `prior_net_cents`。
    零元、负数都照常参与汇总；只汇总入选门店，未入选（缺报）门店的行不会影响取数。
  - 合计精度：汇总在 Python 侧用任意精度整数逐行累加，而不是交给 SQLite 的 `SUM()`。
    后者是 64 位算术，中间结果一旦越界就抛 `integer overflow`（正负大数先抵消、只剩几分的
    情形同样会炸）。因此即使合计超出有符号 64 位，接口仍按原字段返回精确的整数分；JSON 整数
    本身没有精度上限。取数游标按行流式迭代（不做 `fetchall`），满 52 周也不会一次性载入全部明细。
  - 找不到时 `found=false`、日期为 `null`，并在 `message` 里明确说明。
- 一致性：每次查询在一个只读事务里先读取 `MAX(batch_id)` 钉住 WAL 快照，再做后续扫描，
  因此查询期间新提交的批次对本次查询不可见；返回的 `snapshot_id` 即本次查询所见的最后一批。
  WAL 读不阻塞写，补报可以持续进行。

## 设计取舍：合格门店的判定

「同一批门店完整报数」按**整个入选周段**判定：某门店在该周段的每一天（本期与对照期各
`7*周数` 天）都有日结。这等价于它在该段每一周都完整。于是实现上按「每 7 天是否齐全」
做位掩码，取两期的交集，再枚举连续周段。这样返回的门店集合可直接用于同店汇总对比，
也避免出现「逐周凑够门店数、但整段没有任何一家店完整」的退化结果。

## 实测

`python3 -m pytest tests -q` → **22 passed**。在原有 14 项（最长周段与等长取后、缺一天即剔除、
0 元计入、整批回滚、更正+撤回同批、快照期间并发补报不可见、HTTP 422/409 等）之外，新增：

- 单笔净额超有符号 64 位（`set` 与 `correct`、正向与反向越界）整批 409，错误点名门店与营业日，
  日结不变、批号不增；越界与语义冲突同批时逐条全部报出；边界值 `±2^63` 正常入库；
- 周合计超过 64 位时接口 200 并原样返回精确整数分；正负大数抵消到只剩几分也不再 500；
  未入选门店自身的越界行不会拖垮查询；
- 取数路径全程无 `fetchall`（游标流式迭代）；旧库（既有 schema）直接打开即用，无需迁移。

另以 500 家门店、每店前后两期各 364 天（36.4 万行，含两日合计为 `2^63` 的门店）实测：
52 周窗口查询约 4.3 秒，`tracemalloc` 峰值约 0.3 MiB（仅统计本次查询内的 Python 分配），
越界门店合计精确返回。演示脚本 `examples/api-requests.sh` 已在本地 uvicorn 上全流程跑通
（取数 → 补录 → 更正 → 整批拒绝 → 撤回 → 64 位边界入库 → 越界整批退回 → 周报精确取数）。
容器内 `docker compose` 未能在当前环境实测（无 Docker 守护进程）；compose/Dockerfile 未改动。

### 旧库兼容

表结构（`daily_settlements` / `batches` / `idx_settlements_date`）没有变化，启动时的
`CREATE TABLE IF NOT EXISTS` 对既有库是空操作，旧的 SQLite 文件直接挂载即可用。

## 运行（Docker Compose）

```bash
docker compose up -d --build
curl -s localhost:8000/health
docker compose exec api python -m examples.seed_demo   # 可选：灌入演示数据
bash examples/api-requests.sh                          # 试跑取数 + 补录 + 撤回
```

数据存放在名为 `settlement-data` 的卷里（`/data/settlements.sqlite3`）。
交互式文档：<http://localhost:8000/docs>。

## 本地测试

```bash
python3 -m pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest tests -q
```

## API 速查

`POST /batches`

```json
{
  "mutations": [
    {"store_id": "S001", "business_date": "2025-01-10", "amount_cents": 900000, "operation": "correct"},
    {"store_id": "S999", "business_date": "2025-01-19", "operation": "retract"}
  ]
}
```

整批被退回时返回 `409`（语义冲突或 `amount_cents` 超出有符号 64 位都走这里）：

```json
{
  "accepted": false,
  "errors": [
    {
      "store_id": "S001",
      "business_date": "2025-01-10",
      "operation": "correct",
      "reason": "amount_cents must be a signed 64-bit integer (-9223372036854775808..9223372036854775807)"
    }
  ]
}
```

`POST /reports/weekly-total`

```json
{"start_monday": "2025-01-06", "end_monday": "2025-01-20", "min_store_count": 2}
```

响应（节选）：

```json
{
  "found": true,
  "message": "找到最长连续周段 2 周（等长时取结束较晚者），共 3 家门店在本期与对照期逐日完整报数",
  "store_count": 3,
  "week_count": 2,
  "current_start": "2025-01-06",
  "current_end": "2025-01-20",
  "prior_start": "2024-01-08",
  "prior_end": "2024-01-22",
  "stores": [{"store_id": "S001", "current_net_cents": 140910, "prior_net_cents": 140910}],
  "snapshot_id": 1
}
```
