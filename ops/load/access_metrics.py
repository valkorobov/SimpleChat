"""Loopback counters for disposable Chat access pilots."""

import asyncio

import httpx
import storage_guard

ROLES = ("chat", "chat-read", "realtime", "presence")
CLIENTS = {"readers": "realtime", "typing_peer": "realtime", "peers": "presence"}
CLIENT_FIELDS = ("", "_checks", "_retries", "_failures", "_pool_us", "_rpc_us")
SERVER_FIELDS = ("", "_results", "_failures", "_pool_us", "_sql_us", "_rpc_us")


def fields(role):
    if role in CLIENTS.values():
        methods = [method for method, client in CLIENTS.items() if client == role]
        suffixes = CLIENT_FIELDS
    else:
        methods = list(CLIENTS)
        suffixes = SERVER_FIELDS
    return [method + suffix for method in methods for suffix in suffixes]


async def counters(stack):
    storage_guard.verify_project(stack)
    if not stack.realtime_probe or not stack.access_probe:
        raise RuntimeError("Access counters require an isolated Realtime probe")
    roles = [r for r in ROLES if r != "chat-read" or stack.reader_enabled]
    cached = getattr(stack, "_access_stats_ports", None)
    if cached is None or cached[0] is not stack.realtime_metadata:
        ports = await asyncio.gather(*(stack.port(role, 8000) for role in roles))
        stack._access_stats_ports = stack.realtime_metadata, dict(zip(roles, ports, strict=True))
    _, targets = stack._access_stats_ports

    async def sample(role):
        key = "CHAT_ACCESS_STATS_KEY" if role in CLIENTS.values() else "INBOX_RPC_KEY"
        response = await http.get(
            f"http://127.0.0.1:{targets[role]}/internal/access-stats",
            headers={"X-Internal-Token": stack.env["SIMPLECHAT_" + key]},
        )
        row = response.raise_for_status().json()
        expected = fields(role)
        if not isinstance(row, dict) or any(
            type(row.get(k)) is not int or row[k] < 0 for k in expected
        ):
            raise RuntimeError(f"Invalid {role} access counters")
        return {f"{role}_{k}": row[k] for k in expected}

    async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
        results = await asyncio.gather(*(sample(role) for role in roles))
    return {key: value for result in results for key, value in result.items()}


def routing(counts, owner, phase):
    """Compare calls after drain. Individual windows may cut an RPC in half."""
    if owner not in ("chat", "chat-read"):
        raise ValueError("Invalid access owner")
    other = "chat-read" if owner == "chat" else "chat"
    errors = {key: n for key, n in counts.items() if key.endswith("_failures") and n}
    differences = {}
    for method, client in CLIENTS.items():
        sent = counts[f"{client}_{method}"]
        received = counts[f"{owner}_{method}"]
        differences[method] = sent - received
        if n := counts.get(f"{other}_{method}", 0):
            errors[f"unexpected_{other}_{method}"] = n
        if phase == "final" and sent != received:
            errors[f"unmatched_{method}"] = sent - received
        required = {
            "mixed": "readers",
            "typing": "typing_peer",
            "large": "peers",
            "transition": "peers",
            "connect": "peers",
        }
        if required.get(phase) == method and (not sent or not received):
            errors[f"missing_{method}"] = 1
    return differences, errors
