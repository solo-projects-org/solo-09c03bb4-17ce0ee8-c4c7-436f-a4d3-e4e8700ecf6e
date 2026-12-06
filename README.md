# 同店销售周报底表服务

FastAPI + SQLite 服务：按门店和营业日保存日结净额（整数分），支持整批补录 / 更正 / 撤回，
并能从任意一段周报窗口里挑出「前后两期都由同一批门店逐日完整报数」的最长连续周段。

## 规则实现

- 数据模型：`daily_settlements(store_id, business_date, net_cents)`，主键
  `(store_id, business_date)`，`net_cents` 为整数分；`batches` 记录每批提交。
- 批量写入 `POST /batches`：`set` 新增、`correct` 改已有、`retract` 删除已有。
  整批在一个 SQLite `BEGIN IMMEDIATE` 事务内先全量校验、再落库；任何一条语义冲突
  （对已存在的记录 `set`、对不存在的记录 `correct`/`retract`、同批同一门店同一天出现两次）
  都会回滚整批并返回 `409`，附带逐条错误。
- 查询 `POST /reports/weekly-total`：
  - `start_monday` 含、`end_monday` 不含，二者都必须是周一，跨度必须是整周且不超过 52 周；
  - 对照期 = 本期整体前移 364 天（52 周），因此对照期同样是周一对齐；
  - 一家门店对「某个连续周段」合格，当且仅当它在本期和对照期的每一天都有日结记录
    （净额为零也算有记录；`set` 过 0 元同样保留）；
  - 在窗口内找出满足「合格门店数 ≥ `min_store_count`」的最长连续周段；等长时取结束更晚的；
  - 返回两段日期、周数、门店数，以及所有合格门店的 `current_net_cents` / `prior_net_cents`。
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

`python3 -m pytest tests -q` → **14 passed**。覆盖：最长周段与等长取后、缺一天（本期 / 对照期）
即剔除、0 元计入、整批回滚、更正 + 撤回同批生效、查询钉住快照期间并发补报不可见、
HTTP 422/409 校验与返回结构。

另以 500 家门店、每店前后两期各 364 天（36.4 万行）实测：52 周窗口查询约 2 秒。
演示脚本 `examples/api-requests.sh` 已在本地 uvicorn 上全流程跑通（取数 → 补录 → 更正 →
整批拒绝 → 撤回）。容器内 `docker compose` 未能在当前环境实测（无 Docker 守护进程）。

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
