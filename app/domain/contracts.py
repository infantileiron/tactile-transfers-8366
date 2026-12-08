PROFILE = {
    "title": "点径站·触觉步行换乘导引",
    "summary": "展馆交通口按无台阶与触觉标线要求推荐换乘路径，用核验回执校准到达率。",
    "object": "馆际触觉步行换乘段与导引核验回执",
    "outcome": "附到达率与样本支持量的符合无障碍偏好的导引",
    "workflow": ["按入口出口和导引需求查找路线", "记录已核验的抵达回执与失败回执",
                 "校准下一版路线得分", "临停路线立即停止推荐"],
}
RECORDS = [
    {"id": "TG-RIVER", "kind": "route", "title": "廊桥触觉线", "from": "河门", "to": "展厅",
     "minutes": 12, "guides": ["tactile", "step-free"], "available": True},
    {"id": "TG-COVER", "kind": "route", "title": "有盖触觉线", "from": "河门", "to": "展厅",
     "minutes": 14, "guides": ["tactile", "step-free", "covered"], "available": True},
    {"id": "TG-STAIRS", "kind": "route", "title": "庭院短线", "from": "河门", "to": "展厅",
     "minutes": 5, "guides": ["stairs"], "available": True},
    *[{"id": f"TG-C{i}", "kind": "receipt", "route": "TG-COVER", "minute": 480 + i,
       "arrived": True} for i in range(4)],
]
POLICY = {"prior_tries": 4, "prior_rate": 0.65, "lookback": 120, "minute_cost": 0.015}
OTHER_POLICY = {**POLICY, "minute_cost": 0.10}

# 下一版校准：盲测复核单作为充分样本的校准锚点，稀疏路线做 Beta 可信度收缩，
# 排序按 Wilson/Beta 保守下界（可信度优先），小样本永不报 0 或 1。
CALIBRATED_POLICY = {
    "calibration": "credibility",
    "prior_tries": 4,
    "prior_rate": 0.65,
    "lookback": 120,
    "review_lookback": 120,
    "minute_cost": 0.015,
    "review_min_samples": 24,
    "shrink_tries": 12,
    "credibility_z": 1.96,
}

# 月末盲测复核单：TG-COVER 的 30 份独立盲测，26 份判定抵达（复核率 0.8667）。
# 分钟落在演示查询 minute=495、lookback=120 的窗口 (375, 495] 内；
# minute=700 的查询窗口 (580, 700] 不再包含它们，用于验证证据过期回退。
CALIBRATION_RECORDS = [
    {"id": f"TG-RV-COVER-{i:02d}", "kind": "review", "route": "TG-COVER",
     "minute": 480 + (i % 16), "passed": i not in {3, 11, 19, 27},
     "reviewer": "blind-panel"}
    for i in range(30)
]

DEMOS = [
    ({"from": "河门", "to": "展厅", "required": ["tactile"], "minute": 495}, "TG-COVER"),
    ({"from": "河门", "to": "展厅", "required": ["tactile"], "minute": 700}, "TG-RIVER"),
    ({"from": "河门", "to": "展厅", "required": ["audio"], "minute": 495}, None),
]
COMMANDS = {"verify-arrival": "归档一条路线实测回执", "close-route": "现场封闭指定导引段"}
