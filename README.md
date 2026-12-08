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

## 业务流程

- 按入口出口和导引需求查找路线
- 记录已核验的抵达回执与失败回执
- 校准下一版路线得分
- 临停路线立即停止推荐

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
