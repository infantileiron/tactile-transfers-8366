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
DEMOS = [
    ({"from": "河门", "to": "展厅", "required": ["tactile"], "minute": 495}, "TG-COVER"),
    ({"from": "河门", "to": "展厅", "required": ["tactile"], "minute": 700}, "TG-RIVER"),
    ({"from": "河门", "to": "展厅", "required": ["audio"], "minute": 495}, None),
]
COMMANDS = {"verify-arrival": "归档一条路线实测回执", "close-route": "现场封闭指定导引段"}
