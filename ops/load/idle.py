"""Measure SimpleChat containers, including short-lived probes (cgroup v2)."""

import argparse
import json
import os
import platform
import statistics
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "backend" / "compose.yaml"
CPU = ["cat", "/proc/self/cgroup", "/sys/fs/cgroup/cpu.stat"]
# One docker exec per sample. Optional controllers may be unavailable on a Pi.
DETAILS = [
    "sh",
    "-ec",
    """
    cd /sys/fs/cgroup
    for stat in memory.current memory.swap.current; do
        if [ -r "$stat" ] && read -r value < "$stat"; then
            echo "$stat $value"
        fi
    done
    set -- /proc/self/cgroup cpu.stat
    if [ -r memory.stat ]; then set -- "$@" memory.stat; fi
    if [ -r io.stat ]; then
        echo 'io_enabled 1'
        set -- "$@" io.stat
    fi
    exec cat "$@"
    """,
]
# Do not include names of unrelated databases, application data or credentials.
DB_QUERY = """
SELECT datname, xact_commit + xact_rollback, stats_reset
FROM pg_stat_database
WHERE datname IN ('identity_db', 'chat_db', 'media_db', 'notifications_db',
                  'profile_db', 'inbox_db', 'realtime_db')
UNION ALL SELECT 'wal_bytes', wal_bytes, stats_reset FROM pg_stat_wal
"""


def read_command(*command):
    try:
        return subprocess.check_output(
            command, stderr=subprocess.DEVNULL, text=True, timeout=15
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def containers():
    rows = read_command(
        "docker",
        "compose",
        "-f",
        str(COMPOSE),
        "ps",
        "--status",
        "running",
        "--format",
        "{{.Name}} {{.Service}} {{.ID}}",
    )
    if rows is None:
        raise SystemExit("Проверьте доступ к Docker Compose.")
    if not rows:
        raise SystemExit("Нет запущенных контейнеров SimpleChat.")
    running = sorted(line.split() for line in rows.splitlines())
    # Restarting can reset counters without changing the container ID.
    started = read_command(
        "docker",
        "inspect",
        "--type",
        "container",
        "--format",
        "{{.State.StartedAt}}",
        *(row[2] for row in running),
    )
    timestamps = started.splitlines() if started else []
    if len(timestamps) != len(running):
        raise SystemExit("Не удалось проверить время запуска контейнеров.")
    return [(name, service, cid, timestamps[i]) for i, (name, service, cid) in enumerate(running)]


def parse_cgroup(raw):
    if not raw or "0::/" not in raw.splitlines():
        return None
    data = {}
    devices = {}
    for line in raw.splitlines():
        key, _, value = line.partition(" ")
        if ":" in key and "rbytes=" in value:
            devices[key] = {
                k: int(v)
                for k, v in (pair.split("=", 1) for pair in value.split())
                if k in {"rbytes", "wbytes"}
            }
        elif value.isdecimal():
            data[key] = int(value)
    if "usage_usec" not in data:
        return None
    return {
        "at": time.monotonic(),
        "cpu": data["usage_usec"],
        "throttled": data.get("throttled_usec"),
        "io": devices if data.get("io_enabled") else None,
        "memory": {
            k: data.get(k) for k in ("memory.current", "anon", "file", "memory.swap.current")
        },
    }


def snapshot(running, detailed):
    return {
        name: parse_cgroup(read_command("docker", "exec", cid, *(DETAILS if detailed else CPU)))
        for name, _, cid, _ in running
    }


def delta(a, b):
    return b - a if a is not None and b is not None and b >= a else None


def io_delta(before, after):
    if before is None or after is None:
        return None
    return {
        dev: {
            k: delta(before.get(dev, {}).get(k), after.get(dev, {}).get(k))
            for k in ("rbytes", "wbytes")
        }
        for dev in sorted(before.keys() | after.keys())
    }


def metrics(samples):
    first, last = samples[0], samples[-1]
    if not first or not last:
        return None
    elapsed = last["at"] - first["at"]
    cpu = delta(first["cpu"], last["cpu"])
    if cpu is None or elapsed <= 0:
        raise SystemExit("Счётчики CPU сброшены. Повторите замер.")
    memory = [s["memory"]["memory.current"] for s in samples if s]
    return {
        "seconds": round(elapsed, 3),
        "cpu_percent": cpu / elapsed / 10_000,
        "throttled_usec": delta(first["throttled"], last["throttled"]),
        "io_bytes": io_delta(first["io"], last["io"]),
        "memory_bytes": {
            "start": first["memory"],
            "end": last["memory"],
            "sampled_max": max((v for v in memory if v is not None), default=None),
            "samples": sum(v is not None for v in memory),
        },
    }


def postgres(running):
    db = next((cid for _, role, cid, _ in running if role == "db"), None)
    if not db:
        return None
    rows = read_command(
        "docker",
        "exec",
        db,
        "psql",
        "-XAtw",
        "-U",
        "simplechat",
        "-d",
        "simplechat",
        "-c",
        DB_QUERY,
    )
    if not rows:
        return None
    return {
        key: (int(value), reset)
        for key, value, reset in (line.split("|") for line in rows.splitlines())
    }


def db_delta(first, last):
    if not first or not last:
        return None
    changes = {}
    for key in sorted(first.keys() | last.keys()):
        a, b = first.get(key), last.get(key)
        changes[key] = delta(a[0], b[0]) if a and b and a[1] == b[1] else None
    return {"wal_bytes": changes.pop("wal_bytes", None), "transactions": changes}


def host_memory():
    data = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            if key in {"MemAvailable", "MemTotal", "SwapFree", "SwapTotal"}:
                data[key] = int(value.split()[0]) * 1024
    except OSError:
        pass
    try:
        data["temperature_mC"] = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text())
    except (OSError, ValueError):
        pass
    return data


def host():
    data = host_memory()
    state = read_command("vcgencmd", "get_throttled")
    if state and state.startswith("throttled=0x"):
        data["pi_throttled_flags"] = int(state.split("=")[1], 16)
    return data


def print_details(result):
    rows = [row for row in result["containers"].values() if row is not None]
    parts = []
    for key in ("memory.current", "anon", "file", "memory.swap.current"):
        values = [row["memory_bytes"]["end"][key] for row in rows]
        if values and None not in values:
            parts.append(f"{key} {sum(values) / 2**20:.1f} МиБ")
    if parts:
        print("Память в конце окна — " + ", ".join(parts))
    if db := result.get("postgres"):
        transactions = ", ".join(
            f"{name} {count if count is not None else 'н/д'}"
            for name, count in db["transactions"].items()
        )
        print(f"Транзакции — {transactions}")
        if db["wal_bytes"] is not None:
            print(f"WAL — {db['wal_bytes']} байт")


def measure(running, args):
    details = args.output is not None
    result = {"started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if details:
        result["host_start"] = host()
    samples = [snapshot(running, details)]
    if not any(samples[0].values()):
        raise SystemExit("Для замера нужны cgroup v2 и cat в контейнерах.")
    if args.postgres:
        prior = postgres(running)
        if not prior:
            raise SystemExit("Нет доступа к статистике PostgreSQL.")
    print(f"Замер за {args.seconds} с. 100% соответствует одному ядру.", flush=True)
    start = time.monotonic()
    if args.sample_interval:
        for offset in range(args.sample_interval, args.seconds, args.sample_interval):
            remaining = start + offset - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
                samples.append(snapshot(running, details))
    time.sleep(max(0, start + args.seconds - time.monotonic()))
    if args.postgres:
        result["postgres"] = db_delta(prior, postgres(running))
        if not result["postgres"]:
            raise SystemExit("Нет доступа к статистике PostgreSQL.")
        result["postgres"]["seconds"] = round(time.monotonic() - start, 3)
    samples.append(snapshot(running, details))
    if details:
        result["host_end"] = host()
    if containers() != running:
        raise SystemExit("Состав контейнеров или время запуска изменились. Повторите замер.")
    total = 0.0
    values = {}
    for name in samples[0]:
        row = metrics([s[name] for s in samples])
        values[name] = row
        if row is None:
            print(f"{name:<36} нет данных")
            continue
        total += row["cpu_percent"]
        print(f"{name:<36} {row['cpu_percent']:7.2f}%")
    print(f"{'Всего по измеренным контейнерам':<36} {total:7.2f}%")
    result.update(cpu_percent=total, containers=values)
    if details:
        print_details(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=90)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--output", type=Path, help="Сохранить подробный JSON")
    parser.add_argument("--postgres", action="store_true", help="Добавить транзакции и WAL")
    parser.add_argument("--sample-interval", type=int, help="Интервал замеров памяти в секундах")
    context = parser.add_argument_group("Условия замера для JSON, указываются вручную")
    context.add_argument("--clients", type=int)
    context.add_argument("--wss", type=int)
    context.add_argument("--fetch-wait-ms", type=int, choices=(500, 1000, 2000))
    context.add_argument("--storage", choices=["sd", "ssd", "hdd", "other"])
    context.add_argument("--enabled", choices=["apns", "web-push", "telemetry"], nargs="*")
    args = parser.parse_args()
    if args.seconds < 1 or args.repeat < 1:
        parser.error("--seconds и --repeat должны быть положительными")
    labels = {
        k: v
        for k, v in vars(args).items()
        if k in {"wss", "clients", "storage", "enabled", "fetch_wait_ms"} and v is not None
    }
    if (args.postgres or args.sample_interval is not None or labels) and not args.output:
        parser.error("Для подробного отчёта нужен --output")
    if any(v is not None and v < 0 for v in (args.clients, args.wss)):
        parser.error("Число клиентов и подключений не может быть отрицательным")
    if args.sample_interval is not None and not 0 < args.sample_interval < args.seconds:
        parser.error("--sample-interval должен быть положительным и меньше --seconds")
    running = containers()
    runs = [measure(running, args) for _ in range(args.repeat)]
    sets = [{k for k, v in run["containers"].items() if v} for run in runs]
    if not sets[0] or any(s != sets[0] for s in sets):
        raise SystemExit("Изменился набор измеренных контейнеров. Повторите замер.")
    totals = [run["cpu_percent"] for run in runs]
    summary = {
        "median": statistics.median(totals),
        "min": min(totals),
        "max": max(totals),
    }
    if args.repeat > 1:
        print(f"Медиана {summary['median']:.2f}%, диапазон {min(totals):.2f}–{max(totals):.2f}%")
    if args.output:
        report = {
            "checkout": read_command("git", "-C", str(ROOT), "rev-parse", "HEAD"),
            "system": platform.system(),
            "release": platform.release(),
            "architecture": platform.machine(),
            "logical_cpus": os.cpu_count(),
            "docker_server": read_command("docker", "version", "--format", "{{.Server.Version}}"),
            "seconds": args.seconds,
            "sample_interval": args.sample_interval,
            "conditions": labels,
            "runs": runs,
            "summary": summary,
        }
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
