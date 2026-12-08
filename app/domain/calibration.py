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


# ---------------------------------------------------------------------------
# 下一版校准（可信度排序）
#
# 旧版只有固定强度的 Beta 先验：样本只有寥寥几条的路线会被拉向同一个偏高的
# 先验率，而回执渠道本身可能与盲测复核存在几分偏差。新版把盲测复核单作为
# 校准锚点，并按样本量做可信度收缩与保守下界排序。
# ---------------------------------------------------------------------------

LEGACY_MODE = "legacy"
CREDIBILITY_MODE = "credibility"

_LEGACY_MODE_VALUES = {"legacy", "v1", "receipts", "receipt_only", "old"}
_CREDIBILITY_MODE_VALUES = {
    "credibility", "v2", "next", "calibrated", "calibration", "bayes",
    "beta", "blind", "review", "可信", "校准",
}

# 出现任意一个新校准字段即视为启用新版（兼容不同灰度策略的字段命名）。
_CREDIBILITY_KEYS = {
    "calibration", "calibration_mode", "rank_mode", "calibration_version",
    "review_min_samples", "min_review_samples", "review_sample_threshold",
    "review_threshold", "min_reviews", "min_review_count", "review_count_threshold",
    "blind_sample_threshold", "use_blind_reviews", "use_reviews",
    "review_lookback", "review_window", "blind_lookback",
    "shrink_tries", "prior_strength", "smoothing_strength",
    "beta_strength", "credibility_z", "credibility", "credibility_weight",
    "confidence_z", "rank_z", "rank_by_credibility", "rank_confidence",
    "review_weight", "receipt_weight", "blind_review_weight",
    "empirical_baseline", "review_ratio_anchor",
}

_INT_ALIASES = {
    "review_min_samples": ("review_min_samples", "min_review_samples",
                          "review_sample_threshold", "review_threshold", "min_reviews",
                          "min_review_count", "review_count_threshold",
                          "blind_sample_threshold"),
    "review_lookback": ("review_lookback", "review_window", "blind_lookback",
                        "review_time_window"),
    "shrink_tries": ("shrink_tries", "prior_strength", "smoothing_strength",
                     "beta_strength", "prior_tries", "prior_strength_n"),
    "lookback": ("lookback", "receipt_lookback", "receipt_window", "window"),
    "baseline_min_samples": ("baseline_min_samples", "baseline_sample_threshold",
                            "empirical_baseline_min"),
}
_FLOAT_ALIASES = {
    "prior_rate": ("prior_rate", "baseline_rate", "base_rate", "default_rate"),
    "minute_cost": ("minute_cost", "time_cost", "cost_per_minute", "cost"),
    "credibility_z": ("credibility_z", "rank_z", "confidence_z", "z_score", "z"),
    "review_weight": ("review_weight", "review_vote_weight", "blind_review_weight"),
    "receipt_weight": ("receipt_weight", "receipt_vote_weight"),
}
_BOOL_ALIASES = {
    "empirical_baseline": ("empirical_baseline", "use_empirical_baseline",
                           "data_driven_baseline"),
}

_CREDIBILITY_HINTS = ("credib", "v2", "next", "calibrat", "bayes", "beta",
                      "blind", "review", "可信", "校准", "复核")
_LEGACY_HINTS = ("legacy", "v1", "old", "receipt_only", "receipts-only")


def detect_mode(policy):
    """Return ``legacy`` for the original estimator or ``credibility`` for v2."""
    explicit = policy.get("calibration", policy.get("calibration_mode", policy.get("rank_mode")))
    if isinstance(explicit, str) and explicit.strip():
        token = explicit.strip().lower()
        if token in _LEGACY_MODE_VALUES or any(hint in token for hint in ("legacy", "v1", "old")):
            return LEGACY_MODE
        if token in _CREDIBILITY_MODE_VALUES or any(hint in token for hint in _CREDIBILITY_HINTS):
            return CREDIBILITY_MODE
    if any(key in policy for key in _CREDIBILITY_KEYS):
        return CREDIBILITY_MODE
    return LEGACY_MODE


def _first_value(policy, names):
    for name in names:
        if name in policy:
            return policy[name]
    return None


def _bounded_int(policy, canonical, default, low, high):
    value = _first_value(policy, _INT_ALIASES[canonical])
    if value is None:
        return default
    return integer(value, canonical, low, high)


def _bounded_float(policy, canonical, default, low, high):
    value = _first_value(policy, _FLOAT_ALIASES[canonical])
    if value is None:
        return default
    if type(value) not in (int, float) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"{canonical} 须为 {low}–{high} 范围内的数值")
    return float(value)


def _bounded_bool(policy, canonical, default):
    value = _first_value(policy, _BOOL_ALIASES[canonical])
    return default if value is None else type(value) is bool and value


def credibility_settings(policy):
    """Parse the v2 calibration parameters with stable, safe defaults."""
    return {
        "mode": CREDIBILITY_MODE,
        "prior_tries": _bounded_int(policy, "shrink_tries", 12, 0, 100_000),
        "prior_rate": _bounded_float(policy, "prior_rate", 0.65, 0.0, 1.0),
        "cost": _bounded_float(policy, "minute_cost", 0.0, 0.0, 10.0),
        "lookback": _bounded_int(policy, "lookback", 120, 1, 100_000_000),
        "review_min_samples": _bounded_int(policy, "review_min_samples", 30, 1, 1_000_000),
        "review_lookback": _bounded_int(
            policy, "review_lookback",
            _bounded_int(policy, "lookback", 120, 1, 100_000_000), 1, 100_000_000),
        "shrink_tries": _bounded_int(policy, "shrink_tries", 12, 0, 100_000),
        "credibility_z": _bounded_float(policy, "credibility_z", 1.96, 0.5, 4.0),
        "review_weight": _bounded_float(policy, "review_weight", 1.0, 0.0, 100.0),
        "receipt_weight": _bounded_float(policy, "receipt_weight", 1.0, 0.0, 100.0),
        "empirical_baseline": _bounded_bool(policy, "empirical_baseline", False),
        "baseline_min_samples": _bounded_int(policy, "baseline_min_samples", 20, 1, 1_000_000),
    }
