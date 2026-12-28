"""Verify completeness and the steady-state service objectives in ADR-009.6."""

import json
import sys
from pathlib import Path


def violations(report):
    smoke = report["smoke"]
    expected = 380 if smoke else 21700
    if report.get("architecture") == "compose":
        queues = report.get("queues", {})
        groups = {"chat-media", "media", "chat.profiles.v1", "realtime.v1", "notifications.v1"}
        if "profile" in report.get("revision", {}):
            groups.add("profile.directory.v1")
        if queues.get("lag") != dict.fromkeys(groups, 0) or queues.get("outbox") != 0:
            yield "Не все группы Kafka и outbox завершили доставку"
        # All 100 warmup sends and every twentieth later send have 199 recipients.
        group_sends = 100 + (expected - 100) // 20
        if queues.get("inbox") != expected + 198 * group_sends:
            yield "Число обработанных команд push не совпадает с числом получателей"
    if report.get("typing") and (report.get("typing_pairs") != 50 or not report.get("presence")):
        yield "Индикатор набора не прошёл проверку всех 50 пар"
    if report["errors"]:
        yield f"Ошибки сценария: {report['errors']}"
    if not (report["accepted"] == report["delivered"] == report["rows"] - 100199 == expected):
        yield "Не совпадают объёмы отправки, выдачи и записи в БД"
    if report["wss"] != 300 or not report["frames"]:
        yield "Недостаточно активных WSS"
    if report["denied"] != (6 if smoke else 386) or report["retries"] != (13 if smoke else 965):
        yield "Неполная проверка прав или повторных отправок"
    statuses = report["http"]
    failures = sum(n for code, n in statuses.items() if str(code).startswith("5"))
    if failures * 200 >= sum(statuses.values()):
        yield "Доля ответов HTTP 5xx достигла 0,5%"
    timing = report["milliseconds"]
    if report.get("idle_seconds"):
        for key in ("after_idle.send", "after_idle.display"):
            if timing.get(key, {}).get("n") != 1:
                yield f"{key} — нет результата для первого сообщения после простоя"
    if report.get("presence") and (
        report["pongs"] < 280 or timing.get("presence", {}).get("n") != 300
    ):
        yield "Неполная проверка статусов подключённых пользователей"
    for phase, rate, duration in (
        ("warmup", 20, 5),
        ("steady", 20, 5 if smoke else 900),
        ("burst", 60, 3 if smoke else 60),
    ):
        for label in ("send", "display", "list", "history"):
            key = phase + "." + label
            n = duration * (rate if label in ("send", "display") else 1)
            if timing.get(key, {}).get("n") != n:
                yield f"{key} — ожидалось {n} измерений"
    if timing.get("catchup_100", {}).get("n") != 20:
        yield "Не все клиенты получили пропущенные изменения"
    if not smoke:
        for key, limit in {
            "steady.send": 300,
            "steady.list": 500,
            "steady.history": 500,
            "steady.display": 1000,
            "catchup_100": 3000,
        }.items():
            if timing.get(key, {}).get("p95", float("inf")) > limit:
                yield f"{key} — p95 выше {limit} мс"
        if timing.get("reconciliation", {}).get("n") != 1:
            yield "Отсутствует контрольная сверка по HTTP"


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Использование: python check.py <файл.json>")
    data = json.loads(Path(sys.argv[1]).read_text())
    issues = list(violations(data))
    if issues:
        raise SystemExit("\n".join(issues))
    print("Короткий прогон прошёл" if data["smoke"] else "Полный прогон прошёл")
