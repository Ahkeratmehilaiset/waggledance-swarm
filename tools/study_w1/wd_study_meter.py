"""Stage 0 offline supervisor. No dispatch, account access or participant log reads.

One supervisor per task block. Supply metadata-only events for one fresh attempt,
a pinned model/CLI pair per vendor and an independent exclusive token delta.
Use begin BEFORE startup, include hidden tokens in worst_case. A trusted broker
must enforce the returned absolute monotonic ms deadline on its job tree, call
expire at cutoff or stop(session_id) at worker exit, then finish after
reconciliation. Omit stop only for synchronous finish at worker exit. No proof of remote termination.
"""
import threading
import time


def natural(x):
    return type(x) is int and x >= 0


def valid_usage(u):
    required = {"input_tokens", "output_tokens", "total_tokens"}
    optional = {"cached_input_tokens", "cache_write_input_tokens", "reasoning_tokens", "call_count"}
    if (type(u) is not dict or not required <= u.keys() <= required | optional
            or not all(natural(u[k]) for k in required)
            or any(u.get(k) is not None and not natural(u[k]) for k in optional)):
        return False
    return (u["input_tokens"] + u["output_tokens"] == u["total_tokens"] > 0
            and (u.get("reasoning_tokens") or 0) <= u["output_tokens"]
            and (u.get("cached_input_tokens") or 0) <= u["input_tokens"]
            and (u.get("cache_write_input_tokens") or 0) <= u["input_tokens"])


def counts(record):
    keys = {"input_tokens", "output_tokens", "total_tokens",
            "cached_input_tokens", "reasoning_output_tokens"}
    if not keys <= record.keys() <= keys | {"cache_write_input_tokens"}:
        raise ValueError("counter schema")
    if (not all(map(natural, record.values()))
            or record["cached_input_tokens"] > record["input_tokens"]
            or record["reasoning_output_tokens"] > record["output_tokens"]
            or record["input_tokens"] + record["output_tokens"] != record["total_tokens"]):
        raise ValueError("counter mismatch")
    return record


def parse_codex(events):
    """One fresh stream of projected token_count events. No prompt or text."""
    prev = last = None
    try:
        for event in events:
            if event.keys() - {"type", "timestamp", "payload"} or event["type"] != "event_msg":
                return None
            p = event["payload"]
            if p.keys() - {"type", "info", "rate_limits"} or p["type"] != "token_count":
                return None
            i = p["info"]
            if i.keys() - {"total_token_usage", "last_token_usage", "model_context_window",
                           "last_usage_includes_reasoning"}:
                return None
            if i.get("last_usage_includes_reasoning", True) is not True:
                return None
            cur, delta = counts(i["total_token_usage"]), counts(i["last_token_usage"])
            if cur == prev and delta == last:
                continue
            if (cur.keys() != delta.keys() or (prev and prev.keys() != cur.keys())
                    or any(cur[k] - (prev[k] if prev else 0) != delta[k] for k in cur)
                    or (prev and not delta["total_tokens"])):
                return None
            prev, last = cur.copy(), delta.copy()
    except (AttributeError, TypeError, KeyError, ValueError):
        return None
    if prev and prev["total_tokens"]:
        return {k: prev[k] for k in ("input_tokens", "output_tokens", "total_tokens")}
    return None


def slice_ms(arm, budget_ms=600000, handoff_ms=0, reducer_ms=0):
    """Reserve shared overhead first. Caller must enforce those overhead limits."""
    if (arm not in ("A1", "A2", "A3", "A4")
            or not all(map(natural, (budget_ms, handoff_ms, reducer_ms)))
            or budget_ms > 600000 or (handoff_ms and arm != "A4")):
        raise ValueError("budget")
    duration = (budget_ms - handoff_ms - reducer_ms) // {"A1":1, "A2":4, "A3":4, "A4":8}[arm]
    if duration <= 0:
        raise ValueError("no worker time")
    return duration


class Supervisor:
    def __init__(self, token_cap, pins, *, adapters=None, budget_ms=600000,
                 handoff_ms=0, reducer_ms=0, clock=lambda: time.monotonic_ns() // 1000000):
        if not natural(token_cap):
            raise ValueError("cap")
        self.remaining = token_cap
        self.pins = dict(pins)
        self.parsers = dict(adapters or {}, codex=parse_codex)
        self.clock = clock
        self.budget = budget_ms, handoff_ms, reducer_ms
        self.lock = threading.Lock()
        self.sessions, self.accounts, self.slots = set(), set(), set()
        self.deadlines, self.live, self.attempts = {}, {}, {}
        self.finishing = set()
        self.stop_times = {}
        self.spent = 0
        self.unknown = self.stopped = False

    def begin(self, *, task_id, arm, slot, pass_index, attempt, session_id,
              vendor, model, version, account, exclusive, worst_case):
        with self.lock:
            budget, handoff, reducer = self.budget
            duration = slice_ms(arm, budget, handoff if arm == "A4" else 0, reducer)
            key = task_id, arm, slot, pass_index
            if (self.stopped or exclusive is not True
                    or not all(type(v) is str and v.strip() for v in
                               (task_id, session_id, account, model, version, vendor))
                    or not all(map(natural, (slot, pass_index, attempt, worst_case)))
                    or slot >= (1 if arm == "A1" else 4) or pass_index > (arm == "A4")
                    or vendor not in ("codex", "claude", "gemini", "grok")
                    or vendor not in self.parsers or self.pins.get(vendor) != (model, version)
                    or not 0 < worst_case <= self.remaining
                    or session_id in self.sessions or account in self.accounts
                    or key in self.slots or attempt != self.attempts.get(key, 0)):
                raise ValueError("denied before dispatch")
            now = self.clock()
            deadline = self.deadlines.get(key, now + duration)
            if now >= deadline:
                raise ValueError("expired")
            self.deadlines[key] = deadline
            self.attempts[key] = attempt + 1
            self.sessions.add(session_id)
            self.accounts.add(account)
            self.slots.add(key)
            self.remaining -= worst_case
            row = dict(schema="wd.study.meter_row.v1", task_id=task_id, arm=arm,
                       slot=slot, pass_index=pass_index, attempt=attempt, session_id=session_id,
                       vendor=vendor, model=model, reserved_tokens=worst_case)
            self.live[session_id] = [row, key, account, now, False]
            return deadline

    def stop(self, session_id):
        """Latch worker exit before collecting independent account evidence."""
        with self.lock:
            if session_id not in self.live or session_id in self.finishing or session_id in self.stop_times:
                raise ValueError("inactive or already stopped")
            self.stop_times[session_id] = self.clock()

    def expire(self, terminate_tree):
        """Callback must terminate the entire leased job. Failure blocks new calls."""
        with self.lock:
            due = []
            for sid, item in self.live.items():
                if (sid not in self.finishing and sid not in self.stop_times
                        and not item[4] and self.clock() >= self.deadlines[item[1]]):
                    item[4] = True
                    due.append(sid)
        errors = []
        for sid in due:
            try:
                terminate_tree(sid)
            except Exception as exc:
                errors.append(exc)
        if errors:
            with self.lock:
                self.stopped = self.unknown = True
            raise RuntimeError("job termination failed") from errors[0]

    def finish(self, session_id, events, account_delta):
        with self.lock:
            row, key, account, start, killed = self.live[session_id]
            if session_id in self.finishing:
                raise ValueError("duplicate finish")
            end = self.stop_times.pop(session_id, None)
            if end is None:
                end = self.clock()
            deadline = self.deadlines[key]
            reason = "cutoff" if killed or end >= deadline else "complete"
            end = min(end, deadline)
            self.finishing.add(session_id)
        # Broker has stopped this job. Keep its leases during reconciliation,
        # but never hold the deadline lock while consuming an adapter stream.
        try:
            usage = self.parsers[row["vendor"]](events)
            valid = (valid_usage(usage) and natural(account_delta)
                     and usage["total_tokens"] == account_delta and end >= start)
        except Exception:
            valid = False
            reason += ":adapter_error"
        with self.lock:
            self.finishing.remove(session_id)
            if natural(account_delta) and account_delta > row["reserved_tokens"]:
                self.stopped = True
                reason += ":overrun+" + str(account_delta - row["reserved_tokens"])
            if valid:
                usage = {k: usage[k] for k in ("input_tokens", "output_tokens", "total_tokens")}
                self.remaining += row["reserved_tokens"] - account_delta
                self.spent += account_delta
            else:
                self.stopped = self.unknown = True
                reason += ":unreconciled"
            del self.live[session_id]
            self.slots.remove(key)
            self.accounts.remove(account)
            return dict(row, elapsed_ms=max(0, end-start), reason=reason,
                        status="ok" if valid else "unknown", usage=usage if valid else None)

    def total(self):
        with self.lock:
            return None if self.live or self.unknown or not self.sessions else self.spent
