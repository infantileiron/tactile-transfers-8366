# 点径站·触觉步行换乘导引

展馆交通口按无台阶与触觉标线要求推荐换乘路径，用核验回执校准到达率。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `TG-COVER`。异常样例结果为空或需澄清。

## 下一版可信度校准

在线发布的种子策略为 `calibration: "credibility"`：盲测复核单（`kind: "review"`，
结果字段 `passed`）作为充分样本（默认 ≥30 份）的校准锚点，报告到达率与复核比例一致
（偏差为 0，远小于 2%）；样本稀少的路线用 Beta 收缩 + Jeffreys 底，永不报成精确全通/全断；
排序按 Wilson/Beta 保守下界扣除时间代价，让证据更充分、更可信的路线靠前。
旧策略（不带 `calibration` 字段）保持原平滑公式不变。字段、数学规则与数据契约见
[校准设计](docs/calibration.md)，发布原子性见 [变更发布](docs/releases.md)。

规模验收（20 万回执、400 路线，p95 ≤ 200ms、峰值内存 ≤ 384MB）：

```sh
python3 -m bench.scale_check --db /tmp/catalog-scale/catalog.sqlite3 --rebuild
python3 -m bench.http_bench --db /tmp/catalog-scale/catalog.sqlite3 --threads 16
python3 -m bench.concurrency_stress --db /tmp/catalog-scale/catalog.sqlite3
```

## 业务流程

- 按入口出口和导引需求查找路线
- 记录已核验的抵达回执与失败回执
- 校准下一版路线得分
- 临停路线立即停止推荐

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
