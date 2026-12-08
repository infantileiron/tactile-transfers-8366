# 下一版导引：可信度校准与整版发布

月末复盘发现两类对账问题：

- 只有几条核验回执的路线，估计到达率被固定先验拉到同一个偏高区间，样本差异被掩盖；
- 回执渠道与盲测复核单存在几分偏差，回执量大的路线，其回执率仍不等于复核比例。

下一版导引（策略 `calibration: "credibility"`）把**盲测复核单作为校准锚点**，按样本量做可信度收缩与保守下界排序，并把每次发布的排序做成不可变整版快照。

## 数据契约

所有证据都以普通文档事件经 `/v1/ingest` 或 `python3 -m app operate` 进入同一套单调序列号存储，发布后才进入在线快照。

### 路线文档

```json
{
  "id": "RT-001", "kind": "route", "title": "触觉换乘线001",
  "from": "河门", "to": "展厅", "minutes": 12,
  "guides": ["tactile", "step-free"], "available": true
}
```

`available: false` 或撤回（`withdrawn=true`）的路线不参与推荐；字段损坏（`minutes` 非正整数、`guides` 不是字符串列表）计入 `degraded_routes` 且跳过。

### 核验回执（既有渠道）

```json
{"id": "RC-00000001", "kind": "receipt", "route": "RT-001",
 "minute": 12345, "arrived": true}
```

窗口规则与旧版一致：`minute - lookback < observed_minute <= query_minute`；重复回执按记录 ID 去重（幂等写入与 `verify-arrival` 单号哈希保证同一条核验单不是第二票）。

### 盲测复核单（新校准锚点）

逐份复核单：

```json
{"id": "RV-RT-001-000", "kind": "review", "route": "RT-001",
 "minute": 12000, "passed": true, "reviewer": "blind-panel"}
```

- 种类名接受 `review`、`blind_review`、`blind-review`、`盲测复核`、`复核单` 等；
- 结果字段接受布尔 `passed` / `arrived` / `success` / `ok`；
- 也接受按路线汇总的复核件：`{"kind": "review_summary", "route": "...", "minute": ..., "samples": 80, "passed": 67}`。

复核证据使用独立窗口 `review_lookback`（缺省等于 `lookback`），同样按查询分钟做左开右闭过滤。

## 校准与排序规则

策略字段（全部有安全默认值；旧策略不带 `calibration` 或任何新字段时，逐字节保留旧公式）：

| 字段 | 默认 | 含义 |
|---|---|---|
| `calibration` | 缺省 `legacy` | 设为 `"credibility"`（或 `"v2"`/`"bayes"`/`"blind"`）启用新版 |
| `review_min_samples` | 30 | “充分复核样本”阈值；达到后直接采用复核比例 |
| `review_lookback` | = `lookback` | 复核单时间窗（分钟） |
| `shrink_tries` | 12（旧键 `prior_tries` 也可） | 稀疏路线 Beta 收缩先验强度 |
| `prior_rate` | 0.65 | 收缩中心（基础抵达率） |
| `credibility_z` | 1.96 | 排序用保守下界的正态/Wilson 系数 |
| `minute_cost` | 0.015 | 每分钟代价，排序分扣除 `cost * minutes` |
| `review_weight` / `receipt_weight` | 1 / 1 | 稀疏分支中两类证据的投票权重 |
| `empirical_baseline` | false | 为 true 时用同 OD 池化率作为收缩中心 |

对每条匹配入口/出口与导引需求的路线：

1. **复核充分**（`review_samples >= review_min_samples`）：
   `estimated_arrival = review_passes / review_samples`（四舍五入 6 位）。
   因此与复核比例的差为舍入误差，远小于 2 个百分点；规模实测 394 条充分路线最大偏差为 `0.0`。
   排序抵达值取复核二项的 **Wilson 95% 下界** `credible_arrival`，再减时间代价得到 `score`。
2. **复核不足**：把回执与复核按权重合并为 `(k, n)`，向基线做 Beta 收缩：
   `point = (k + K·p0 + 0.5) / (n + K + 1)`（0.5 为 Jeffreys 底），
   并以 Beta 后验标准差的 `z` 倍构造保守下界用于排序。
   因为先验中心严格在 `(0,1)` 且有半计数底，样本再少也不会报成精确的 `0`（全断）或 `1`（全通）。
3. 排序键为 `(-score, minutes, id)`：证据越充分、率越高、不确定性越小的路线越靠前；
   两条同样 2/2 全成功的幸运小样本路线，其保守下界会显著低于数百样本的 80% 路线。

搜索响应在既有字段之外新增（均为附加字段，旧消费者不受影响）：

- `review_samples` / `review_passes` / `review_rate`
- `receipt_samples` / `receipt_arrivals` / `receipt_rate`（`evidence` 仍等于回执样本数）
- `estimated_arrival`：对外报告的校准到达率（对账字段）
- `credible_arrival`：用于排序的保守下界
- `credibility`：样本支持度 `n/(n+K)`
- `basis`：`blind_review` / `blended_evidence` / `baseline`
- `calibration`：本次求值使用的模式、阈值、基线与成熟路线数

## 性能与内存

发布时把该代际的全部文档压缩成不可变 `RankingView`：每路线每渠道只有排序后的分钟数组
（`array('q')`）与成功数前缀和（`array('q')`），窗口计数为两次二分 + 前缀差，O(log n)。
查询不再逐请求解析 20 万份 JSON，也不重算全量摘要；快照校验在视图构建时流式完成
（摘要算法与旧 `snapshot_digest` 逐字节一致，但不构造巨型字符串）。

在本机（Python 3.11.2，10 CPU）以 **400 路线、200,000 回执、394×80 份复核** 实测：

| 路径 | p50 | p95 | 备注 |
|---|---|---|---|
| 进程内 `CatalogService.search`（300 次） | 2.6 ms | **3.5 ms** | 峰值 RSS 224.8 MB（含造数/导入/发布/建视图） |
| HTTP 串行（300–400 次） | 5.3 ms | **7.5 ms** | 服务进程 VmHWM ≈ 55 MB |
| HTTP 16 线程（500–600 次） | 80 ms | **117–131 ms** | 服务进程 VmHWM ≈ 60 MB（纯查询）；发布+并发压测时 275 MB |

均满足 p95 ≤ 200 ms、峰值内存 ≤ 384 MB。复现：

```sh
python3 -m bench.scale_check --db /tmp/catalog-scale/catalog.sqlite3 --rebuild
python3 -m bench.http_bench --db /tmp/catalog-scale/catalog.sqlite3 --threads 16
python3 -m bench.concurrency_stress --db /tmp/catalog-scale/catalog.sqlite3
RUN_SCALE_SLA=1 python3 -m pytest tests/test_scale_sla.py -q
```

## 发布原子性与失败恢复

- SQLite 的 `live` 单行指针与 `releases` / `release_documents` / `postings` 在**同一个写事务**提交；
  读事务要么看到旧代际的完整快照，要么看到新代际的完整快照。
- 进程内 `RankingRegistry` 按 generation 缓存不可变 `RankingView`，构建加锁合并；
  当前指针只在候选视图**完整构建并通过校验后**才在锁内替换。
- 每次查询在入口读取一次 `active` 代际并钉住对应的完整视图，整个求值都在该视图上完成，
  因此并发查询返回的排序要么整版是上一版、要么整版是新版，不可能出现混合排序。
- 发布事务内任何校验/冲突/构建失败都会回滚，`live` 仍指向上一版，注册表指针也从未切换；
  压测中 12,355 次并发查询横跨一次 HTTP 发布，两个代际各自只有唯一完整排序，零错误。
- 回滚（`/v1/rollback`）产生一个新的代际，其成员范围取目标历史快照并叠加当前撤回/新值，
  注册表为该代际构建完整视图后原子切换；已撤回路线不会因回滚重新出现。
