"""Client-side timings for the isolated Chat workload. No request data is exported."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from time import perf_counter as clock
from unittest.mock import patch

from httpcore._async.connection_pool import AsyncPoolRequest
from run import summary


@contextmanager
def observe_pool():
    # HTTPX has no trace event for this wait in our pinned httpcore version.
    wait = AsyncPoolRequest.wait_for_connection

    async def timed(pool_request, timeout=None):  # noqa: ASYNC109 - match httpcore
        metric = pool_request.request.extensions.get("load_timing")
        if pool_request.connection is not None or not metric:
            return await wait(pool_request, timeout)
        client, operation = metric
        start = clock()
        try:
            return await wait(pool_request, timeout)
        finally:
            client.pool[operation].append(clock() - start)

    with patch.object(AsyncPoolRequest, "wait_for_connection", timed):
        yield


class Traffic:
    def __init__(self):
        self.diagnostics = False
        self.traces = {}
        self.timings = {}
        self.pool = defaultdict(list)
        self.durations = defaultdict(list)
        self.begin = None
        self.per_minute = defaultdict(lambda: defaultdict(list))

    def observe(self, trace, begin):
        # Durations only. HTTPX info can contain headers and response bodies.
        metrics = self.timings[trace] = {}
        if self.begin is not None:
            metrics["offset"] = round((begin - self.begin) * 1_000_000)
        stages = {
            "connection.connect_tcp.complete": "tcp",
            "connection.start_tls.complete": "tls",
            "http11.send_request_body.complete": "sent",
            "http11.receive_response_headers.complete": "headers",
            "http11.receive_response_body.complete": "received",
        }

        async def sample(event, _info):
            if event in stages:
                metrics[stages[event]] = round((clock() - begin) * 1_000_000)

        return sample

    def record(self, operation, status, begin, end, trace):
        if trace:
            outcome = status
            if isinstance(status, str):
                outcome = "timeout" if status.endswith("Timeout") else "error"
            self.traces[trace] = (operation, outcome)
            self.timings.setdefault(trace, {})["total"] = round((end - begin) * 1_000_000)
        label = f"{operation} {status}"
        self.durations[label].append(end - begin)
        if self.begin is not None and operation in ("send", "list", "history"):
            minute = int((begin - self.begin) / 60) + 1
            self.per_minute[minute][label].append(end - begin)

    def report(self, sends):
        result = {
            "milliseconds_by_status": {k: summary(v) for k, v in self.durations.items()},
            "above_300_ms": {k: sum(x > 0.3 for x in v) for k, v in self.durations.items()},
            "pool_wait_ms": {k: summary(v) for k, v in self.pool.items()},
        }
        if not sends:
            return result
        starts = self.starts(sends)
        changes = []
        deadlines = defaultdict(list)
        for send in sends:
            changes.append((send.start, 1))
            if send.end is not None:
                changes.append((send.end, -1))
                deadlines[str(send.status)].append(send.end - send.deadline)
        peak = active = 0
        for _, change in sorted(changes):
            active += change
            peak = max(peak, active)
        return result | {
            "send_starts_per_second": [starts[i] for i in range(max(starts) + 1)],
            "send_in_flight_peak": peak,
            "send_from_deadline_ms": {k: summary(v) for k, v in deadlines.items()},
            "retries_skipped": sum(s.retry and not s.ack for s in sends),
            "minutes_ms": {
                minute: {k: summary(v) for k, v in times.items()}
                for minute, times in self.per_minute.items()
            },
        }

    def starts(self, sends):
        return Counter(int(send.start - self.begin) for send in sends)


def verify_window(load, case, seconds, rate, strict):
    expected = {"send": (201, rate * seconds), "retry": (200, seconds)}
    for operation in ("list", "history", "search"):
        if case in (operation, "combined", "staggered"):
            expected[operation] = (200, (4 if operation == "search" else 1) * seconds)
    if case in ("combined", "staggered"):
        expected["denied"] = (404, 2 * ((seconds + 4) // 5))
    for op, (code, count) in expected.items():
        durations = load.traffic.durations[f"{op} {code}"]
        if len(durations) != count:
            load.errors[f"incomplete_{op}"] += 1
        limit = {"send": 300, "list": 500, "history": 500}.get(op)
        if strict and limit and durations and summary(durations)["p95"] > limit:
            load.errors[f"slow_{op}"] += 1
    if strict and load.sends:
        # A generator which falls behind and later catches up cannot pass on
        # low HTTP latency alone. Bound schedule lag by one send interval.
        late = [s.start - s.deadline for s in load.sends]
        if summary(late)["p95"] > 1000 / rate:
            load.errors["slow_generator"] += 1
        starts = load.traffic.starts(load.sends)
        if any(starts[second] != rate for second in range(seconds)):
            load.errors["uneven_send_rate"] += 1
