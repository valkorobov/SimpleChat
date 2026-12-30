"""Measure Go Chat Write admission and timing counters on a disposable stack."""

import json

_FIELDS = ("admitted", "waited", "rejected", "actions")


async def capture(stack):
    values = json.loads(
        await stack.compose(
            "exec",
            "-T",
            "chat-write",
            "wget",
            "-qO-",
            "-T",
            "5",
            "http://127.0.0.1:8000/internal/admission",
        )
    )
    if not values.get("instance"):
        raise RuntimeError("Missing Chat Write process identifier")
    return values


def measurement(start, end):
    if start["instance"] != end["instance"]:
        raise RuntimeError("Chat Write restarted during the window")
    counts = {key: end[key] - start[key] for key in _FIELDS}
    timings = {key: end["timings_us"][key] - value for key, value in start["timings_us"].items()}
    if any(v < 0 for v in (*counts.values(), *timings.values())):
        raise RuntimeError("Chat Write counters reset during the window")
    worker = {key: counts[key] for key in ("admitted", "waited", "rejected")}
    return {**counts, "workers": [worker], "timings_us": timings}
