"""One persistent foreground client population per isolated Presence test stack."""

import asyncio
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic as clock
from time import process_time
from uuid import UUID

import websockets
from client_metrics import Traffic
from run import Load, summary
from websockets.exceptions import ConnectionClosed


@dataclass(eq=False)
class Tab:
    user: int
    ws: object
    requested: float
    refresh: asyncio.Event = field(default_factory=asyncio.Event)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    target: int = 0


def snapshot(page, user, chats, large):
    """Derive visibility from the fixture, independently of server membership queries."""
    if set(page) != {"items", "server_time"} or not isinstance(page["items"], list):
        raise ValueError
    if datetime.fromisoformat(page["server_time"]).tzinfo is None:
        raise ValueError
    items = {item["chat_id"]: item for item in page["items"]}
    if len(items) != len(page["items"]) or any(
        set(item) != {"chat_id", "online", "last_seen_at"} for item in page["items"]
    ):
        raise ValueError
    active = items.pop(chats[1 + (user - 200) // 2], None) if user >= 200 else None
    if items.keys() != (set(chats[51:]) if user == 200 and large else set()):
        raise ValueError
    for item in items.values():
        if (
            item["online"] is not False
            or datetime.fromisoformat(item["last_seen_at"]).tzinfo is None
        ):
            raise ValueError
    if not active:
        return "empty"
    if active["online"] is True and active["last_seen_at"] is None:
        return "online"
    if active["online"] is False and datetime.fromisoformat(active["last_seen_at"]).tzinfo:
        return "offline"
    raise ValueError


class PresenceTraffic(Load):
    def __init__(self, *params):
        super().__init__(*params, presence=True)
        self.tabs = {}
        self.primary = {}
        self.states = {}
        self.waiting = {}
        # Load.typing schedules an independent writer in every mixed phase.
        # Negotiate the capability here and emit only in the dedicated window.
        self.socket_typing = False
        self.pending_typing = {}
        self.message_arrived = asyncio.Event()
        self.read_reasons = Counter()
        self.signals = Counter()
        self.signal_received = {}
        self.large = False
        self.window = None
        # The 50 empty direct chats each get a real send before any WSS opens.
        self.cursor = {0: 100000, **dict.fromkeys(range(1, 51), 1)}

    async def read(self, user, reason, requested=None):
        if user == 200 and self.large is None:
            return
        self.read_reasons[reason] += 1
        large = self.large
        start = clock()
        page = await self.api(user, "/presence", label="presence")
        if page is None or (user == 200 and large != self.large):
            return
        if reason == "large":
            self.metrics["large"].append(clock() - start)
        try:
            state = snapshot(page, user, self.chats, large)
        except (KeyError, TypeError, ValueError):
            self.errors["unexpected_snapshot"] += 1
            return
        self.states[user] = state
        if requested is not None:
            self.metrics["first_snapshot"].append(clock() - requested)
        if user < 200:
            return
        if self.window in ("stable", "mixed", "large") and state != "online":
            self.errors["false_offline"] += 1
        pending = self.waiting.get(user)
        if pending and state == pending[0] and start >= pending[1]:
            self.metrics[state].append(clock() - pending[1])
            pending[2].set()
            del self.waiting[user]

    async def poll(self, tab):
        # Keep request work out of the WSS reader so even slow GETs cannot delay pong.
        due = clock() + 60
        await self.read(tab.user, "ready", tab.requested)
        while True:
            if clock() < due:
                try:
                    async with asyncio.timeout_at(due):
                        await tab.refresh.wait()
                except TimeoutError:
                    pass
            reason = "signal"
            if clock() >= due:
                self.metrics["periodic_lag"].append(clock() - due)
                due += 60
                reason = "periodic"
            tab.refresh.clear()
            await self.read(tab.user, reason)

    async def sync_messages(self, tab):
        # Only one active second screen per chat, as in run.Load.watch.
        i = 0 if tab.user < 200 else 1 + (tab.user - 200) // 2
        while True:
            await tab.changed.wait()
            tab.changed.clear()
            while self.cursor[i] < tab.target:
                page = await self.events(tab.user, i, self.cursor[i])
                if not page or int(page["next_after"]) <= self.cursor[i]:
                    self.errors["stalled_cursor"] += 1
                    break
                for msg in page["messages"]:
                    key = msg["message_id"]
                    if key in self.visible or msg["chat_id"] != self.chats[i]:
                        self.errors["invalid_delivery"] += 1
                    self.visible[key] = (clock(), msg["text"])
                    self.message_arrived.set()
                self.cursor[i] = int(page["next_after"])

    def received(self, tab, item):
        """Optional timing hook. Never retain a payload or credential."""

    def receive_typing(self, user, item):
        pending = self.pending_typing.get(user)
        if not pending or pending.done():
            self.errors["unexpected_typing"] += 1
            return
        pending.set_result(item)

    async def typing_pair(self, i):
        author, peer = self.users[i]
        command = {"v": 1, "type": "typing", "chat_id": self.chats[i]}
        source = None
        for active in (True, False):
            event = command | {"active": active}
            payload = event | {"membership_id": str(self.members[i, author])}
            reply = self.pending_typing[peer] = asyncio.get_running_loop().create_future()
            start = clock()
            try:
                async with asyncio.timeout(6):
                    await self.primary[author].ws.send(json.dumps(payload))
                    item = await reply
            finally:
                del self.pending_typing[peer]
            if active:
                source = str(UUID(item["source"]))
            if item != event | {"source": source} or item["active"] is not active:
                self.errors["invalid_typing"] += 1
                return
            self.metrics["typing_start" if active else "typing_stop"].append(clock() - start)
            if active:
                await asyncio.sleep(0.25)

    async def listen(self, tab):
        async with asyncio.TaskGroup() as jobs:
            workers = [jobs.create_task(self.sync_messages(tab))]
            if self.presence:
                workers.append(jobs.create_task(self.poll(tab)))
            try:
                async for frame in tab.ws:
                    item = json.loads(frame)
                    self.received(tab, item)
                    if item["type"] == "ping":
                        if not self.presence:
                            self.errors["unexpected_ping"] += 1
                            continue
                        await tab.ws.send('{"v":1,"type":"pong"}')
                        self.pulses[tab.user] += 1
                    elif item["type"] == "typing":
                        self.receive_typing(tab.user, item)
                    elif item["type"] == "presence.changed":
                        if (
                            not self.presence
                            or tab.user < 200
                            or item != {"v": 1, "type": "presence.changed"}
                        ):
                            self.errors["unexpected_signal"] += 1
                        self.signals[tab.user] += 1
                        if event := self.signal_received.get(tab.user):
                            event.set()
                        tab.refresh.set()
                    elif item["type"] == "chat.changed":
                        self.frames += 1
                        i = self.index[item["chat_id"]]
                        if (i, tab.user) not in self.members:
                            self.errors["unrelated_signal"] += 1
                        elif tab.user == self.users[i][1]:
                            tab.target = max(tab.target, int(item["last_event_seq"]))
                            tab.changed.set()
            finally:
                for task in workers:
                    task.cancel()

    async def watch_tab(self, tab):
        try:
            await self.listen(tab)
        except ExceptionGroup as group:
            for exc in group.exceptions:
                status = type(exc).__name__
                if tab not in self.tabs and isinstance(exc, ConnectionClosed):
                    continue
                if isinstance(exc, ConnectionClosed) and exc.rcvd:
                    status += "_" + str(exc.rcvd.code)
                self.errors[status] += 1
        finally:
            if tab in self.tabs:
                self.errors["disconnected"] += 1
                del self.tabs[tab]

    async def open_tab(self, user):
        start = clock()
        ticket = await self.api(user, "/sessions/ws-tickets", method="POST", label="ticket")
        if not ticket:
            raise RuntimeError("Missing ticket")
        handshake = clock()
        flags = []
        if self.presence:
            flags.append("presence=1")
        if self.socket_typing:
            flags.append("typing=1")
        ws = await websockets.connect(
            "wss://" + self.endpoint + "/v1/events" + ("?" + "&".join(flags) if flags else ""),
            ssl=self.tls,
            additional_headers={"X-SimpleChat-Client": "ios"},
            proxy=None,
        )
        self.metrics["upgrade"].append(clock() - handshake)
        try:
            await ws.send(json.dumps({"ticket": ticket["ticket"]}))
            async with asyncio.timeout(10):
                ready = json.loads(await ws.recv())
            if ready["type"] != "ready" or ready.get("presence", False) is not self.presence:
                raise RuntimeError("Presence negotiation failed")
            if ready.get("typing", False) is not self.socket_typing:
                raise RuntimeError("Typing negotiation failed")
        except BaseException:
            await ws.close()
            raise
        self.metrics["ready"].append(clock() - start)
        tab = Tab(user, ws, start)
        self.tabs[tab] = asyncio.create_task(self.watch_tab(tab))
        return tab

    async def close_tab(self, tab):
        task = self.tabs.pop(tab, None)
        if task:
            await tab.ws.close()
            await task

    async def close(self):
        await asyncio.gather(*(self.close_tab(tab) for tab in self.tabs))
        self.primary.clear()
        self.states.clear()
        self.waiting.clear()

    def expect(self, observer, state):
        event = asyncio.Event()
        self.waiting[observer] = state, clock(), event
        return event

    async def open_account(self, user):
        if self.presence and user >= 200 and user % 2:
            self.expect(user - 1, "online")
        self.primary[user] = await self.open_tab(user)

    async def transition(self, user):
        peer = user + 1
        first = self.primary[user]
        before = self.signals[peer]
        second = await self.open_tab(user)
        await self.close_tab(first)
        await self.read(peer, "second_tab")
        if self.states.get(peer) != "online" or self.signals[peer] != before:
            self.errors["early_offline"] += 1
        offline = self.expect(peer, "offline")
        # A periodic snapshot can show the new state before its WSS hint.
        # Measure the first correct read, but also check each expected hint.
        hint = self.signal_received[peer] = asyncio.Event()
        await self.close_tab(second)
        async with asyncio.timeout(8):
            await offline.wait()
            await hint.wait()
        hint.clear()
        online = self.expect(peer, "online")
        self.primary[user] = await self.open_tab(user)
        async with asyncio.timeout(8):
            await online.wait()
            await hint.wait()
        del self.signal_received[peer]
        if self.signals[peer] - before != 2:
            self.errors["transition_signals"] += 1

    async def spread(self, users, seconds, operation):
        begin = clock()

        async def run(user, due):
            self.metrics["schedule"].append(clock() - due)
            try:
                await operation(user)
            except Exception as exc:  # noqa: BLE001 - record each failed scheduled operation
                self.errors[type(exc).__name__] += 1

        async with asyncio.TaskGroup() as tasks:
            for n, user in enumerate(users):
                due = begin + n * seconds / len(users)
                await asyncio.sleep(max(0, due - clock()))
                tasks.create_task(run(user, due))
            await asyncio.sleep(max(0, begin + seconds - clock()))

    async def ramp(self, count, seconds, enabled):
        if self.tabs and self.presence != enabled:
            raise ValueError("Close sockets before changing presence mode")
        self.presence = enabled
        # Start observers before their partners; 50 and 100 WSS use complete pairs.
        paired = min(300, 200 + count)
        order = [*range(200, paired, 2), *range(201, paired, 2), *range(count - 100)]
        await self.spread([u for u in order if u not in self.primary], seconds, self.open_account)
        if enabled:
            deadline = clock() + 8
            while clock() < deadline:
                if not self.waiting and all(
                    self.states.get(u) == ("online" if u >= 200 else "empty") for u in order
                ):
                    break
                await asyncio.sleep(0.1)
            else:
                self.errors["incomplete_snapshots"] += 1
        if len(self.tabs) != count:
            self.errors["incomplete_ramp"] += 1

    async def mixed(self, seconds, rate, private_only):
        await self.phase("mixed", rate, seconds, private_only=private_only)
        try:
            async with asyncio.timeout(10):
                while self.accepted.keys() - self.visible.keys():
                    self.message_arrived.clear()
                    await self.message_arrived.wait()
        except TimeoutError:
            pass  # Count all missing messages below, preserving completed timings.
        for key, (_, start, text) in self.accepted.items():
            if key in self.visible and self.visible[key][1] == text:
                self.metrics["display"].append(self.visible[key][0] - start)
            else:
                self.errors["missing_delivery"] += 1
        if len(self.accepted) != rate * seconds or self.retries != seconds:
            self.errors["incomplete_writes"] += 1

    async def command(self, options):
        phase = options["phase"]
        if phase == "prepare_large":
            # A periodic read spanning the synthetic INSERT has no unique oracle.
            self.large = None
            return {}
        seconds = options.get("seconds")
        # Timings are local to each window. Report background errors between windows too.
        self.window = phase
        self.traffic = Traffic()
        self.metrics.clear()
        self.operations.clear()
        self.read_reasons.clear()
        self.pulses.clear()
        self.signals.clear()
        self.accepted.clear()
        self.visible.clear()
        self.sends.clear()
        self.retries = self.frames = 0
        start, cpu = clock(), process_time()
        if phase == "seed":

            async def seed(i):
                await self.send("seed", i, i, clock())

            await self.spread(range(1, 51), seconds or 10, seed)
            if len(self.accepted) != 50:
                self.errors["seed"] += 1
        elif phase == "connect":
            typing = options.get("typing", False)
            if self.tabs and self.socket_typing != typing:
                raise ValueError("Close sockets before changing typing mode")
            self.socket_typing = typing
            await self.ramp(options.get("count", 300), seconds or 60, options.get("presence", True))
        elif phase == "stable":
            await asyncio.sleep(seconds)
            if seconds >= 20 and self.presence:
                missing = self.primary.keys() - self.pulses.keys()
                if missing:
                    self.errors["missing_heartbeat"] += len(missing)
        elif phase == "mixed":
            await self.mixed(seconds, options.get("rate", 5), options.get("private_only", False))
        elif phase == "large":
            self.large = True
            await self.spread([200] * (seconds * 2), seconds, lambda user: self.read(user, "large"))
        elif phase == "transition":
            await self.spread(range(200, 300, 2), seconds or 20, self.transition)
        elif phase == "typing" and self.socket_typing:
            await self.spread(range(1, 51), seconds, self.typing_pair)
        elif phase == "close":
            await self.close()
        else:
            raise ValueError("Unknown Presence scenario")
        if phase in ("mixed", "stable", "large", "transition", "typing"):
            if not self.tabs or len(self.tabs) != len(self.primary):
                self.errors["missing_socket"] += 1
            if phase != "transition" and self.signals:
                self.errors["unexpected_transition"] += sum(self.signals.values())
        self.window = None
        reply = {
            "phase": phase,
            "bounds": [round(start * 1e6), round(clock() * 1e6)],
            "generator_seconds": round(process_time() - cpu, 6),
            "wss": len(self.tabs),
            "pongs": sum(self.pulses.values()),
            "distinct_ping": len(self.primary.keys() & self.pulses.keys()),
            "minimum_pongs": min((self.pulses[user] for user in self.primary), default=0),
            "signals": sum(self.signals.values()),
            "read_reasons": dict(self.read_reasons),
            "states": dict(Counter(self.states.values())),
            "accepted": len(self.accepted),
            "delivered": len(self.metrics["display"]),
            "retries": self.retries,
            "frames": self.frames,
            "operations": dict(self.operations),
            **self.traffic.report([]),
            "errors": dict(self.errors),
            "milliseconds": {
                key.removeprefix(phase + "."): summary(values)
                for key, values in self.metrics.items()
                if values
            },
        }
        self.errors.clear()
        return reply
