"""Profile Realtime batching on synthetic data, with no network or application secrets.

From the repository root: backend/.venv/bin/python ops/load/realtime_diagnostics.py
Run CPU profiling separately from timing.
"""

import json
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

ROUNDS, CLIENTS = 500, 300


def report(label, samples_ns):
    if not samples_ns:
        raise RuntimeError(f"No {label} samples")
    samples_ns.sort()
    percentiles = [
        samples_ns[math.ceil(q * len(samples_ns)) - 1] / 1000 for q in (0.5, 0.95, 0.99, 1)
    ]
    print(label, len(samples_ns), "p50/p95/p99/max µs", *(round(t, 3) for t in percentiles))


# Overlay a test so it can access the private batcher without changing the source tree.
GO = """
package server
import (
    "context"
    "sync"
    "testing"
    "github.com/google/uuid"
)
func TestSyntheticBroadcast(t *testing.T) {
    var grants []grant
    readers := set[uuid.UUID]{}
    for range CLIENTS {
        g := grant{uuid.New(), uuid.New(), 1}
        grants = append(grants, g)
        readers[g.Account] = true
    }
    active := newBatches(func(_ context.Context, _ uuid.UUID, ids set[grant]) (set[grant], error) {
        return ids, nil
    }, nil, "active", 0)
    members := newBatches(func(context.Context, uuid.UUID, set[uuid.UUID]) (set[uuid.UUID], error) {
        return readers, nil
    }, nil, "readers", 0)
    ctx, room := t.Context(), uuid.New()
    for range ROUNDS {
        var wg sync.WaitGroup
        for _, g := range grants {
            wg.Go(func() {
                ok, err := active.check(ctx, uuid.Nil, g)
                if !ok || err != nil { t.Error("not active"); return }
                ok, err = members.check(ctx, room, g.Account)
                if !ok || err != nil { t.Error("not a reader") }
            })
        }
        wg.Wait()
    }
    active.work.Wait()
    members.work.Wait()
}
"""


def trace_timing(trace):
    # Go 1.27 parsed trace timestamps are monotonic nanoseconds.
    ready, waits, pauses = {}, [], []
    stop = None
    transition = re.compile(r"StateTransition Time=(\d+) GoID=(\d+) (\w+)->(\w+)")
    gc_stop = re.compile(r'Range(Begin|End) Time=(\d+) Name="stop-the-world \(GC ')
    with subprocess.Popen(
        ["go", "tool", "trace", "-d=parsed", trace], stdout=subprocess.PIPE, text=True
    ) as proc:
        for line in proc.stdout:
            if "StateTransition" in line and (event := transition.search(line)):
                ns, gid, before, after = event.groups()
                if after == "Runnable":
                    ready[gid] = int(ns)
                elif before == "Runnable" and gid in ready:
                    start = ready.pop(gid)
                    if after == "Running":
                        waits.append(int(ns) - start)
            elif "stop-the-world" in line and (event := gc_stop.search(line)):
                kind, ns = event.groups()
                if kind == "Begin":
                    stop = int(ns)
                elif stop is not None:
                    pauses.append(int(ns) - stop)
                    stop = None
        if proc.wait():
            raise RuntimeError("go tool trace failed")
    report("Go runnable to running", waits)
    report("Go GC stop-the-world", pauses)


def go_profiles(tmp):
    module = Path(__file__).resolve().parents[2] / "backend/realtime-go"
    src, overlay = tmp / "diagnostic_test.go", tmp / "overlay.json"
    src.write_text(GO.replace("CLIENTS", str(CLIENTS)).replace("ROUNDS", str(ROUNDS)))
    test = module / "internal/server" / src.name
    overlay.write_text(json.dumps({"Replace": {str(test): str(src)}}))
    binary, cpu, trace = tmp / "server.test", tmp / "cpu", tmp / "trace"
    subprocess.run(
        [
            "go",
            "test",
            "-mod=readonly",
            "-c",
            "-overlay",
            overlay,
            "-o",
            binary,
            "./internal/server",
        ],
        cwd=module,
        check=True,
    )
    env = dict(os.environ, GOMAXPROCS="4")
    for option in (f"-test.trace={trace}", f"-test.cpuprofile={cpu}"):
        subprocess.run(
            [binary, "-test.run=^TestSyntheticBroadcast$", option], cwd=tmp, env=env, check=True
        )
    trace_timing(trace)
    subprocess.run(["go", "tool", "pprof", "-top", "-nodecount=8", binary, cpu], check=True)


if __name__ == "__main__":
    print(ROUNDS, "broadcasts,", CLIENTS, "concurrent checks each, local replies")
    with tempfile.TemporaryDirectory() as directory:
        go_profiles(Path(directory))
