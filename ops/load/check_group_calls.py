"""Check Calls+chat benchmarks, standalone Web adapters, or SFU probe series."""

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

from check import violations

SIZES = (3, 4, 6, 8)
LIMITS = {"audio": 2000, "video": 3000, "reconnect": 5000}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def measurement(value, name):
    require(
        type(value) in (float, int) and math.isfinite(value) and value > 0,
        f"Нет корректного измерения {name}",
    )
    return value


def check_browser(row, times):
    clients, cameras = row["clients"], row["cameras"]
    require(clients in SIZES and 0 <= cameras <= clients, "Некорректный размер комнаты")
    require(len(row["measurements"]) == clients, "Не хватает клиентов")
    measurement(row["seconds"], "длительности")
    for index, sample in enumerate(row["measurements"]):
        expected = cameras - int(index < cameras)
        before, after = sample["before"], sample["after"]
        for phase in (before, after):
            require(phase["audio"] == clients - 1, "Не все звуковые дорожки приняты")
            require(phase["video"] == expected, "Не все видеодорожки декодированы")
        require(
            after["bytesReceived"] > before["bytesReceived"] >= 0,
            "Прекратился приём RTP",
        )
        require(
            after["bytesSent"] > before["bytesSent"] >= 0, "Прекратилась передача RTP"
        )
        times["audio"].append(measurement(sample["firstAudioMs"], "первого звука"))
        if expected:
            require(
                after["framesDecoded"] > before["framesDecoded"] >= 0,
                "Видео остановилось",
            )
            times["video"].append(measurement(sample["firstVideoMs"], "первого кадра"))


def check_probe(row, times):
    count, mode = row["size"], row["mode"]
    require(
        count in SIZES and mode in {"video", "audio", "one", "screen"},
        "Неизвестный профиль",
    )
    require(
        len(row["receivers"]) == len(row["firstMs"]) == count, "Не хватает измерений"
    )
    measurement(row["duration"], "длительности")
    measurement(row["receiveMbps"], "входящего трафика")
    measurement(row["publishMbps"], "исходящего трафика")
    for index, (rx, first) in enumerate(
        zip(row["receivers"], row["firstMs"], strict=True)
    ):
        expected = count - 1 if mode == "video" else int(mode != "audio" and index != 0)
        require(
            rx["audio"] == count - 1 and rx["minSamples"] > 0,
            "Не хватает звуковых дорожек",
        )
        require(rx["video"] == expected, "Неверное количество декодированных потоков")
        require(rx["recv"] > 0 and rx["sent"] > 0, "Не подтверждён двусторонний RTP")
        route = row.get("route", "auto")
        require(rx["paths"] and route in {"auto", "tcp", "turn"}, "Неизвестный маршрут")
        if route != "auto":
            require(set(rx["paths"]) == {route}, "Выбран неожиданный маршрут")
        times["audio"].append(measurement(first["audio"], "первого звука"))
        if expected:
            require(rx["minFrames"] > 0, "Видеопоток пуст")
            times["video"].append(measurement(first["video"], "первого кадра"))
    case = row["scenario"]
    require(case in {"leave", "revoke", "outage", "reconnect"}, "Неизвестный сценарий")
    if case == "revoke":
        require(
            row["blockedOriginalAndRefresh"] is True, "Не проверен отзыв обоих токенов"
        )
    if case in {"revoke", "outage"}:
        elapsed = measurement(row["disconnectMs"], "времени отключения")
        require(elapsed <= 30000, "Отключение заняло более 30 с")
    if case == "reconnect":
        times["reconnect"].append(measurement(row["reconnectMs"], "восстановления"))


def summary(reports, acceptance=False):
    """Report each route and media profile separately. Never pool users across profiles."""
    groups = defaultdict(lambda: defaultdict(list))
    for report in reports:
        if "group_call" in report:
            failures = list(violations(report))
            require(not failures, "\n".join(failures))
            row = report["group_call"]
            if not report["smoke"]:
                require(row["seconds"] >= 900, "Нет 15 минут совместной нагрузки")
            profile = (
                "smoke" if report["smoke"] else "full",
                row["clients"],
                row["cameras"],
            )
            check_browser(row, groups[profile])
        elif "measurements" in report:
            profile = ("adapter", report["clients"], report["cameras"])
            check_browser(report, groups[profile])
        else:
            profile = (
                "sfu",
                report["size"],
                report["mode"],
                report.get("route", "auto"),
                report["scenario"],
            )
            check_probe(report, groups[profile])
    require(groups, "Пустая выборка")
    result = []
    for profile, metrics in groups.items():
        for name, values in metrics.items():
            n = len(values)
            p95 = sorted(values)[math.ceil(n * 0.95) - 1]
            label = " ".join(map(str, (*profile, name)))
            if acceptance:
                require(n >= 30, f"{label} — меньше 30 наблюдений")
                require(p95 <= LIMITS[name], f"{label} — p95 выше {LIMITS[name]} мс")
            result.append(
                f"{label} — n={n}, медиана {median(values):.1f}, p95 {p95:.1f}, "
                f"максимум {max(values):.1f} мс"
            )
    return result


def compare(media, control):
    """Only compare complete runs with the same backend and chat profile."""
    for report in (media, control):
        require(not list(violations(report)), "Неполная проверка переписки")
    for name in ("smoke", "backend_sha256", "wss", "typing", "presence", "revision"):
        require(media[name] == control[name], f"Несовместимые прогоны — {name}")
    baseline, call = control["group_control"], media["group_call"]
    require(
        baseline["clients"] == baseline["cameras"] == 0
        and baseline["prepared"] == call["clients"],
        "Проверьте размер группы контрольного стенда",
    )
    before, after = baseline["cpu_percent"], call["cpu_percent"]
    require(before.keys() == after.keys(), "Разные наборы контейнеров")
    result = []
    for metric in (
        "steady.send",
        "steady.display",
        "steady.list",
        "steady.history",
        "catchup_100",
    ):
        a = control["milliseconds"][metric]["p95"]
        b = media["milliseconds"][metric]["p95"]
        result.append(f"{metric} p95 — {a:.2f} → {b:.2f} мс")
    for service in ("calls", "livekit", "chat", "realtime"):
        result.append(f"CPU {service} — {before[service]:.3f} → {after[service]:.3f}%")
    result.append(
        f"CPU всего — {sum(before.values()):.3f} → {sum(after.values()):.3f}%"
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument(
        "--control", type=Path, help="Compare one run with a no-call control"
    )
    parser.add_argument(
        "--acceptance", action="store_true", help="Enforce sample sizes and p95"
    )
    args = parser.parse_args()
    reports = []
    try:
        for path in args.reports:
            source = json.loads(path.read_text())
            reports.extend(source if isinstance(source, list) else [source])
        lines = summary(reports, args.acceptance)
        if args.control:
            require(len(reports) == 1, "Укажите один прогон со звонком для сравнения")
            lines.extend(compare(reports[0], json.loads(args.control.read_text())))
        print("\n".join(lines))
    except (OSError, KeyError, ValueError, TypeError) as error:
        raise SystemExit(f"Проверка группового звонка не пройдена — {error}") from None


if __name__ == "__main__":
    main()
