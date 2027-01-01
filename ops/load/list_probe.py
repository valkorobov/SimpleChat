"""Failure headers from Go Inbox and archived list probes on disposable workloads."""

HEADER = "X-Load-List-Failure"
OPERATIONS = {"resolve", "resolve_inbox", "preview", "snapshot"}
STAGES = {"pool", "dispatch", "connect", "send", "headers", "body", "complete"}
OUTCOMES = {"pending", "cancelled", "timeout", "transport", "response"}


def failure_header(rows):
    # No URL, body, request identifiers or arbitrary exception text.
    return (
        ",".join(
            "{op}/{stage}/{outcome}/{status}/{pool_us}/{total_us}".format(**r)
            for r in rows[-6:]
            if "total_us" in r
        )
        or "inbox"
    )


def decode(header):
    if not header:
        return {"source": "unknown"}
    if header == "inbox":
        return {"source": "inbox", "attempts": []}
    rows = []
    for value in header.split(",")[:6]:
        fields = value.split("/")
        if (
            len(fields) != 6
            or fields[0] not in OPERATIONS
            or fields[1] not in STAGES
            or fields[2] not in OUTCOMES
            or any(not f.isdecimal() or len(f) > 10 for f in fields[3:])
        ):
            return {"source": "unknown"}
        rows.append(
            dict(
                op=fields[0],
                stage=fields[1],
                outcome=fields[2],
                status=int(fields[3]),
                pool_us=int(fields[4]),
                total_us=int(fields[5]),
            )
        )
    return {"source": "inbox", "attempts": rows}
