"""Run against synthetic and public speech fixtures inside the offline container."""

import argparse
import http.client
import json
import re
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

LOG = Path("/tmp/asr.log")
CLOCK = time.monotonic
WORDS = "SimpleChat, Docker, Redis, GitHub, Python"


def emit(**row):
    print(json.dumps(row, ensure_ascii=False), flush=True)


def cpu():
    return (
        int(
            dict(line.split() for line in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines())[
                "usage_usec"
            ]
        )
        / 1e6
    )


def pss(pid):
    data = Path(f"/proc/{pid}/smaps_rollup").read_text()
    return round(int(re.search(r"^Pss:\s+(\d+)", data, re.MULTILINE)[1]) / 1024, 2)


def request(name=None, prompt=False):
    conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=480 if name else 1)
    try:
        if not name:
            conn.request("GET", "/health")
        else:
            boundary = "SC-ASR-SYNTHETIC"
            body = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="voice.m4a"\r\n'
                "Content-Type: audio/mp4\r\n\r\n"
            ).encode() + Path("voices", name + ".m4a").read_bytes()
            if prompt:
                body += f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="prompt"\r\n\r\n{WORDS}'.encode()
            conn.request(
                "POST",
                "/v1/audio/transcriptions",
                body + f"\r\n--{boundary}--\r\n".encode(),
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        result = conn.getresponse()
        if result.status != 200:
            raise RuntimeError(f"ASR HTTP {result.status}")
        return json.load(result)
    finally:
        conn.close()


def measure(pid, name, prompt=False):
    samples = [pss(pid)]
    end = threading.Event()

    def sample():
        while not end.wait(0.25):
            samples.append(pss(pid))

    thread = threading.Thread(target=sample)
    thread.start()
    start, used = CLOCK(), cpu()
    try:
        transcript = request(name, prompt)["text"]
        seconds, cost = CLOCK() - start, cpu() - used
    finally:
        end.set()
        thread.join()
    samples.append(pss(pid))
    line = LOG.read_text().splitlines()[-1]
    fields = dict(re.findall(r"(\w+)=([^\s]+)", line))
    emit(
        file=name,
        prompt=prompt,
        seconds=round(seconds, 4),
        cpu_s=round(cost, 4),
        peak_mib=max(samples),
        end_mib=samples[-1],
        text=transcript,
        **{k: float(fields[k]) for k in ("audio_s", "audio_ms", "decode_ms", "wait_ms", "req_ms")},
    )


def idle(pid):
    start, used = CLOCK(), cpu()
    time.sleep(20)
    seconds, cost = CLOCK() - start, cpu() - used
    emit(idle_s=round(seconds, 4), cpu_s=round(cost, 6), pss_mib=pss(pid))


def run(args, p):
    start = CLOCK()
    while p.poll() is None and CLOCK() - start < 45:
        try:
            if request()["status"] == "ok":
                break
        except OSError:
            pass
        time.sleep(0.1)
    else:
        raise RuntimeError(f"ASR startup failed, status {p.poll()}")
    if args.mode == "busy":
        emit(ready=True)
        while CLOCK() - start < 120 and not select.select([sys.stdin], [], [], 0)[0]:
            begin = CLOCK()
            ok = bool(request("voice-30")["text"])
            emit(ok=ok, seconds=round(CLOCK() - begin, 4))
        return
    emit(
        threads=args.threads,
        beam=args.beam,
        ready_s=round(CLOCK() - start, 3),
        pss_mib=pss(p.pid),
    )
    if args.mode == "bench":
        idle(p.pid)
    if args.mode == "golos":
        for group in ("crowd", "farfield"):
            for index in range(12):
                measure(p.pid, f"{group}-{index:02}")
    elif args.mode == "quality":
        measure(p.pid, "noisy-30")
        measure(p.pid, "tech")
        measure(p.pid, "tech", True)
    else:
        for length in args.lengths:
            measure(p.pid, "voice-" + str(length))
    if args.mode == "bench":
        idle(p.pid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("busy", "bench", "quality", "probe", "golos"))
    parser.add_argument("--threads", type=int, choices=(1, 2, 4), required=True)
    parser.add_argument("--beam", type=int, choices=(1, 4), default=4)
    parser.add_argument(
        "--lengths",
        type=int,
        nargs="+",
        choices=(5, 15, 30, 60, 300),
        default=[5, 15, 30, 60, 30, 30, 300],
    )
    args = parser.parse_args()
    with subprocess.Popen(
        [
            "./tinyasr-generic",
            "--threads",
            str(args.threads),
            "--beam",
            str(args.beam),
            "--vad",
            "models/silero_vad.onnx.gz",
            "--log",
            str(LOG),
            "--max-body-mb",
            "5",
        ]
    ) as server:
        try:
            run(args, server)
        finally:
            server.terminate()
