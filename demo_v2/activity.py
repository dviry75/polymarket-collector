"""Cached diagnostic timers, independent of decision gates and financial state."""


class ActivityWatch:
    def __init__(self, *, missing_seconds=180, idle_seconds=300):
        self.missing_seconds = missing_seconds
        self.idle_seconds = idle_seconds
        self.last_sample = None
        self.missing_elapsed = 0.0
        self.idle = {}
        self.missing = False
        self.idle_rules = ()

    def entered(self, rule_id):
        self.idle[rule_id] = 0.0

    def sample(self, at, scheduled_rules, eligible_rules, markets_available):
        # Do not count process downtime or an event-loop stall as observation.
        delta = min(1.0, max(0.0, at-self.last_sample)) if self.last_sample is not None else 0.0
        self.last_sample = at
        self.missing_elapsed = self.missing_elapsed + delta if scheduled_rules and not markets_available else 0.0
        self.idle = {key: self.idle.get(key, 0.0) + (delta if key in eligible_rules else 0.0)
                     for key in scheduled_rules}
        self.missing = self.missing_elapsed >= self.missing_seconds
        self.idle_rules = tuple(sorted(key for key, age in self.idle.items() if age >= self.idle_seconds))

    def snapshot(self):
        return {"no_markets_seconds": self.missing_elapsed,
                "eligible_seconds_without_entry": dict(self.idle),
                "no_markets_alert": self.missing, "idle_rule_ids": self.idle_rules,
                "missing_threshold_seconds": self.missing_seconds,
                "idle_threshold_seconds": self.idle_seconds,
                "idle_semantics": "DIAGNOSTIC_ONLY_NOT_PROOF_OF_A_MISSED_TRIGGER"}
