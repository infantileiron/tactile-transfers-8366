from collections import Counter

from app.jsoncodec import integer, text


def route_request(query):
    start = text(query.get("from"), "入口", 50)
    end = text(query.get("to"), "出口", 50)
    minute = integer(query.get("minute"), "查询分钟")
    requirements = query.get("required", [])
    if not isinstance(requirements, list) or len(requirements) > 8:
        raise ValueError("导引要求应为至多八项的列表")
    return start, end, minute, {text(value, "导引要求", 30) for value in requirements}


def recent_evidence(records, minute, lookback):
    trials, arrivals = Counter(), Counter()
    for row in records:
        observed = row.get("minute")
        route = row.get("route")
        if (row.get("kind") != "receipt" or type(observed) is not int
                or not minute - lookback < observed <= minute
                or type(row.get("arrived")) is not bool or not isinstance(route, str)):
            continue
        trials[route] += 1
        arrivals[route] += row["arrived"]
    return trials, arrivals


def parameters(policy):
    prior_tries = integer(policy.get("prior_tries"), "平滑回执数", 1, 100)
    prior_rate = policy.get("prior_rate")
    cost = policy.get("minute_cost")
    if any(type(value) not in (int, float) or not 0 <= value <= 1 for value in (prior_rate, cost)):
        raise ValueError("基础抵达率和每分钟代价须在 0–1 范围内")
    return prior_tries, prior_rate, cost, integer(policy.get("lookback"), "回执时间窗", 1, 60_000)
