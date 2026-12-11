"""Model router: task class -> (agent, model, effort), quota-aware.

Rules live in config/models.json so humans and AIs can change routing
without code changes. Quality first: the default route for each class is the
cheapest one that meets the quality bar; escalation is explicit.
"""

import json

from . import paths


def load_routes():
    with open(paths.CONFIG_DIR / "models.json", encoding="utf-8") as f:
        return json.load(f)


def choose(task_class, quota=None, escalate=0, exclude_agents=None, routes=None):
    """quota: {"codex": used_percent, "claude": used_percent_or_None}."""
    routes = routes or load_routes()
    cls = routes["classes"].get(task_class) or routes["classes"]["general"]
    ladder = cls["ladder"]
    quota = quota or {}
    exclude = set(exclude_agents or [])
    limits = routes.get("quota_policy", {})
    start = min(escalate, len(ladder) - 1)
    candidates = ladder[start:] + ladder[:start]
    for step in candidates:
        agent = step["agent"]
        if agent in exclude:
            continue
        if not routes.get("agents", {}).get(agent, {}).get("enabled", agent in ("claude", "codex")):
            continue
        used = quota.get(agent)
        if used is not None and used >= limits.get("skip_agent_at_percent", 95):
            continue
        choice = dict(step)
        if used is not None and used >= limits.get("lower_effort_at_percent", 85):
            choice["effort"] = _lower(choice.get("effort", "medium"), routes["effort_order"])
            choice["note"] = "effort lowered: %s at %.0f%%" % (agent, used)
        choice["task_class"] = task_class
        reviewer = cls.get("reviewer_agent") or _other(agent)
        if reviewer == agent:  # fallback moved the work to the configured reviewer: keep review independent
            reviewer = _other(agent)
        choice["reviewer_agent"] = reviewer
        if quota.get(reviewer) is not None and quota[reviewer] >= limits.get("skip_agent_at_percent", 95):
            choice["review_note"] = "reviewer %s is over quota: hold review until reset or assign human" % reviewer
        return choice
    return {"agent": "human", "model": None, "effort": None, "task_class": task_class,
            "note": "all agents over quota or excluded: queue for human / wait for reset"}


def _lower(effort, order):
    i = order.index(effort) if effort in order else 1
    return order[max(0, i - 1)]


def _other(agent):
    return {"claude": "codex", "codex": "claude"}.get(agent, "claude")
