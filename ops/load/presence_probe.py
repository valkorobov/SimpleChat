"""Count completed RPCs on the same side of the wire for both Presence builds."""

import os
from collections import Counter, defaultdict
from secrets import compare_digest
from time import perf_counter


def install(app, realtime):
    from fastapi import Header, HTTPException

    token = os.environ["LOAD_PROBE_TOKEN"]
    remote = realtime.RemotePresence
    original = remote._request
    renew = remote.renew
    post = realtime.post
    samples = defaultdict(list)
    counts = Counter()
    leases = Counter()

    async def timed(self, method, body):
        start = perf_counter()
        if self._active >= 512:
            counts["queue_full"] += 1
        try:
            result = await original(self, method, body)
        finally:
            samples[method].append(round(1e6 * (perf_counter() - start)))
        if method == "connect" and result is not True:
            counts["refused"] += 1
        return result

    async def confirmed(self, connections):
        # Count only UUIDs validated by Realtime and intersected with this batch.
        ids = await renew(self, connections)
        counts["requested"] += len(connections)
        counts["renewed"] += len(ids)
        leases.update(ids)
        counts["max_batch"] = max(counts["max_batch"], len(connections))
        return ids

    async def checked(service, *args, **kwargs):
        if service != "presence":
            return await post(service, *args, **kwargs)
        success = False
        try:
            result = await post(service, *args, **kwargs)
            success = True
            return result
        finally:
            # Includes cancellation before ready and failed disconnects (204
            # and transport errors both become None in RemotePresence).
            if not success:
                counts["failed"] += 1

    realtime.post = checked
    remote._request = timed
    remote.renew = confirmed

    @app.post("/internal/load/presence", include_in_schema=False)
    async def drain(x_probe: str = Header("")):
        if not compare_digest(x_probe.encode(), token.encode()):
            raise HTTPException(403)
        result = {"us": dict(samples), "counts": dict(counts)}
        if leases:
            result["counts"].update(distinct=len(leases), minimum_per_id=min(leases.values()))
        samples.clear()
        counts.clear()
        leases.clear()
        return result


if __name__ == "__main__":
    import uvicorn
    from simplechat.bootstrap import realtime
    from simplechat.main import create_service

    app = create_service()
    install(app, realtime)
    uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False)
