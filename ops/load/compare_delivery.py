"""Compare paired reads.py runs from a single host. Adjacent files form a pair."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median

from read_metrics import READER

ROLES = ("python", "go")


def pair_runs(reports, *, smoke=False):
    if len(reports) % 2 or len(reports) < (2 if smoke else 6):
        raise ValueError("Нужны полные пары Python и Go, минимум три пары без --smoke")
    common = (
        "host",
        "backend_sha256",
        "parallel_downloads",
        "phase_seconds",
        "idle_seconds",
        "messages_per_second",
        "searches_per_second",
        "rss_sample_ms",
    )
    common_settings = {key: reports[0][key] for key in common}
    platform = reports[0]["file_delivery"]["platform"]
    services = reports[0]["phases"]["baseline"]["cpu"]["seconds"].keys()
    seen = set()
    sources = {}
    pairs = []
    for i in range(0, len(reports), 2):
        pair = {}
        for report in reports[i : i + 2]:
            if not report["checks"] or not all(report["checks"].values()):
                raise ValueError("В отчёте есть непройденные проверки")
            reader = report["file_delivery"]
            impl = reader["implementation"]
            if impl not in ROLES or impl in pair:
                raise ValueError("В каждой паре нужны Python и Go")
            if sources.setdefault(impl, reader["source_sha256"]) != reader["source_sha256"]:
                raise ValueError("Исходники сервиса изменились внутри серии")
            run = (impl, report["finished_utc"])
            if run in seen:
                raise ValueError("Один замер передан повторно")
            seen.add(run)
            if reader["platform"] != platform or any(
                report[key] != value for key, value in common_settings.items()
            ):
                raise ValueError(
                    "Различаются хост, платформа образов, код Python или параметры теста"
                )
            phases = report["phases"]
            for name in ("baseline", "10_mib", "100_mib") + (
                ("idle",) if report["idle_seconds"] else ()
            ):
                phase = phases[name]
                if READER not in services or services != phase["cpu"]["seconds"].keys():
                    raise ValueError("Разный состав контейнеров")
                if name in ("10_mib", "100_mib") and phase["verified_downloads"] < 1:
                    raise ValueError("Нет проверенных скачиваний")
            pair[impl] = phases
        pairs.append(tuple(pair[role] for role in ROLES))
    return pairs


def row(label, pairs, measure, divisor=1):
    values = [(measure(python), measure(go)) for python, go in pairs]
    if any(p is None or g is None for p, g in values):
        return f"{label:<24} н/д"

    def stats(series):
        series = [value / divisor for value in series]
        return f"{median(series):.2f} [{min(series):.2f}–{max(series):.2f}]"

    before, after = zip(*values, strict=True)
    delta = "н/д"
    if all(before):
        delta = f"{median(100 * (g - p) / p for p, g in values):+.1f}%"
    return f"{label:<24} {stats(before):>26} {stats(after):>26} {delta:>9}"


def comparison(reports, *, smoke=False):
    pairs = pair_runs(reports, smoke=smoke)
    yield f"Парных замеров — {len(pairs)}. Медиана [мин–макс], Δ — медиана изменений Go к Python в парах."
    yield f"{'Фаза и показатель':<24} {'Python':>26} {'Go':>26} {'Δ':>9}"
    for name in ("idle", "baseline", "10_mib", "100_mib"):
        if name == "idle" and not reports[0]["idle_seconds"]:
            continue
        phases = [(p[name], g[name]) for p, g in pairs]
        yield name
        yield row("PSS до, МиБ", phases, lambda x: x["rss"][READER]["pss_start_mib"])
        yield row("PSS после, МиБ", phases, lambda x: x["rss"][READER]["pss_end_mib"])
        yield row("Пик RSS, МиБ", phases, lambda x: x["rss"][READER]["peak_mib"])
        yield row(
            "Мин. MemAvailable, МиБ",
            phases,
            lambda x: x["host_metrics"]["mem_available_min_bytes"],
            1024**2,
        )
        yield row(
            "Макс. температура, °C", phases, lambda x: x["host_metrics"]["temperature_max_mC"], 1000
        )
        yield row("Swap in, страниц", phases, lambda x: x["host_metrics"]["pswpin_pages"])
        yield row("Swap out, страниц", phases, lambda x: x["host_metrics"]["pswpout_pages"])
        if name == "idle":
            yield row(
                "CPU сервиса, % ядра",
                phases,
                lambda x: x["cpu"]["seconds"][READER] * 100 / x["seconds"],
            )
            yield row(
                "CPU стека, % ядра",
                phases,
                lambda x: x["cpu"]["stack_seconds"] * 100 / x["seconds"],
            )
            continue
        yield row("p95 текста, мс", phases, lambda x: x["milliseconds"]["send"]["p95"])
        if name != "baseline":
            yield row("Скачивания", phases, lambda x: x["verified_downloads"])
            yield row("МиБ/с", phases, lambda x: x["download_mib_per_second"])
            yield row("CPU сервиса, с/ГиБ", phases, lambda x: x["cpu"]["seconds_per_gib"][READER])
            yield row("CPU стека, с/ГиБ", phases, lambda x: x["cpu"]["seconds_per_gib"]["stack"])
            yield row(
                "p95 первого байта, мс", phases, lambda x: x["milliseconds"]["first_byte"]["p95"]
            )
            yield row("p95 скачивания, мс", phases, lambda x: x["milliseconds"]["download"]["p95"])


def collect(directory, smoke, seconds):
    """Keep raw reports even if a later phase fails. Each run owns a new project."""
    reports = []
    for pair in range(1, 2 if smoke else 4):
        for impl in ROLES if pair % 2 else reversed(ROLES):
            path = directory / f"{pair}-{impl}.json"
            print(f"Пара {pair}, {impl}", flush=True)
            with path.with_suffix(".log").open("w") as log:
                subprocess.run(
                    [
                        sys.executable,
                        str(Path(__file__).with_name("reads.py")),
                        "--file-delivery-impl",
                        impl,
                        "--parallel",
                        "3",
                        "--idle-seconds",
                        "5" if smoke else "90",
                        "--seconds",
                        str(seconds),
                        "--list-samples",
                        "2",
                        "--output",
                        str(path),
                    ],
                    stdout=log,
                    check=True,
                )
            reports.append(path)
    return reports


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="*")
    parser.add_argument("--run", action="store_true", help="Run the isolated benchmark first")
    parser.add_argument("--smoke", action="store_true", help="Allow fewer than three pairs")
    parser.add_argument(
        "--seconds", type=int, help="Load phase length, 1–60 s (default 15, smoke 5)"
    )
    options = parser.parse_args()
    if options.run == bool(options.reports):
        parser.error("Укажите --run или пути к отчётам")
    if options.seconds is not None and (not options.run or not 1 <= options.seconds <= 60):
        parser.error("--seconds от 1 до 60 допустим только с --run")
    try:
        if options.run:
            directory = Path(tempfile.mkdtemp(prefix="simplechat-delivery-"))
            print(f"Каталог с результатами — {directory}", flush=True)
            seconds = options.seconds or (5 if options.smoke else 15)
            options.reports = collect(directory, options.smoke, seconds)
        runs = [json.loads(path.read_text()) for path in options.reports]
        output = "\n".join(comparison(runs, smoke=options.smoke))
        if options.run:
            (directory / "summary.txt").write_text(output + "\n")
        print(output)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"Прогон прерван, код {error.returncode}") from None
    except (OSError, KeyError, ValueError, TypeError, ZeroDivisionError) as error:
        parser.error(str(error))
