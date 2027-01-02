"""Realtime pilot generator. Only aggregate measurements cross the SSH report boundary."""

import asyncio
from collections import Counter, defaultdict
from time import monotonic as clock

from presence_traffic import PresenceTraffic
from run import summary
from websockets.exceptions import ConnectionClosed, InvalidStatus


def first_hint(frames, seq, start):
    """A later coalesced cursor also covers all earlier messages in that chat."""
    return next((at for cursor, at in frames if cursor >= seq and at >= start), None)


class RealtimeTraffic(PresenceTraffic):
    def __init__(self, *params):
        super().__init__(*params)
        self.live = {}
        self.heartbeat = {}
        self.interrupt = asyncio.Event()
        self.reset_window()

    def reset_window(self):
        self.begin = clock()
        self.seconds_open = 0
        self.minimum = len(self.tabs)
        self.starts = Counter()
        # The disposable topology enables Inbox's bounded failure header.
        # Load.api decodes only whitelisted operations, stages and timings.
        self.list_failures = []
        self.frames_by_peer = defaultdict(list)
        self.messages = {}
        self.read_times = {}
        self.distinct = set()
        self.first_loss = None
        self.interrupt.clear()

    def received(self, tab, item):
        now = clock()
        if item["type"] == "ping":
            if tab in self.heartbeat:
                self.metrics["heartbeat_interval"].append(now - self.heartbeat[tab])
            self.heartbeat[tab] = now
            self.distinct.add(tab)
        if item["type"] == "chat.changed":
            i = self.index[item["chat_id"]]
            self.frames_by_peer[i, tab.user].append((int(item["last_event_seq"]), now))
            self.wakeup.set()

    async def api(self, user, path, **kwargs):
        begin = clock()
        response = await super().api(user, path, **kwargs)
        if response and kwargs.get("submission"):
            send = kwargs["submission"]
            self.messages[response["message_id"]] = (
                send.chat,
                int(response["created_seq"]),
            )
        if response and kwargs.get("operation") == "events":
            end = clock()
            for msg in response["messages"]:
                self.read_times[msg["message_id"]] = (begin, end)
        return response

    def loss(self, phase, code):
        self.starts[f"{phase}_{code}"] += 1
        if self.first_loss is None:
            self.first_loss = round(clock() - self.begin, 3)
        self.interrupt.set()

    async def open_tab(self, user):
        self.starts["attempted"] += 1
        try:
            tab = await super().open_tab(user)
        except InvalidStatus as exc:
            self.loss("pre101", exc.response.status_code)
            raise
        except ConnectionClosed as exc:
            self.loss("before_ready", exc.rcvd.code if exc.rcvd else 1006)
            raise
        except Exception as exc:
            self.loss("open", type(exc).__name__)
            raise
        self.live[tab] = clock()
        self.starts["ready"] += 1
        return tab

    def finish(self, tab):
        if (opened := self.live.pop(tab, None)) is not None:
            self.seconds_open += clock() - max(opened, self.begin)
        self.heartbeat.pop(tab, None)
        self.minimum = min(self.minimum, len(self.tabs))

    async def watch_tab(self, tab):
        await super().watch_tab(tab)
        if tab in self.live:
            self.loss("after_ready", tab.ws.close_code or 1006)
            self.finish(tab)

    async def close_tab(self, tab):
        self.finish(tab)
        await super().close_tab(tab)

    async def send(self, phase, seq, i, deadline, retry=False):
        if phase == "mixed":
            if self.interrupt.is_set():
                return
            # At 50/100 WSS only complete private pairs are connected.
            if self.count <= 100:
                i = 1 + seq % (self.count // 2)
        await super().send(phase, seq, i, deadline, retry)

    async def samples(self, phase, second):
        if not self.interrupt.is_set():
            await super().samples(phase, second)

    async def mixed(self, seconds, rate, private_only):
        connected = set(self.primary)
        await super().mixed(seconds, rate, private_only)
        expected = []
        for key, (_, start, _) in self.accepted.items():
            i, seq = self.messages[key]
            for user in self.users[i]:
                if user in connected:
                    expected.append((i, user, seq, start, key))
        # The second screen may finish before the last authorized peer receives its hint.
        deadline = clock() + 5
        pending = expected
        while pending:
            self.wakeup.clear()
            missing = []
            for item in pending:
                i, user, seq, start, key = item
                t = first_hint(self.frames_by_peer[i, user], seq, start)
                if t is None:
                    missing.append(item)
                    continue
                self.metrics["hint_all"].append(t - start)
                if user == self.users[i][1]:
                    self.metrics["hint"].append(t - start)
                    if key in self.read_times:
                        begin, end = self.read_times[key]
                        # A read for an earlier cursor can already contain this message.
                        self.metrics["read_wait"].append(max(0, begin - t))
                        self.metrics["read_http"].append(end - begin)
            pending = missing
            if not missing or self.interrupt.is_set():
                break
            try:
                async with asyncio.timeout_at(deadline):
                    await self.wakeup.wait()
            except TimeoutError:
                break
        self.starts.update(hints_expected=len(expected), hints_covered=len(expected) - len(pending))
        if pending:
            self.errors["missing_hint"] += len(pending)

    async def command(self, options):
        self.reset_window()
        self.count = options.get("count", 300)
        self.wakeup = asyncio.Event()
        phase = options["phase"]
        if phase == "reconnect":
            # Simulate transport loss, then obtain fresh tickets concurrently.
            for tab in list(self.tabs):
                tab.ws.transport.abort()
            await self.close()
            options = options | {"phase": "connect", "seconds": 0.001}
        reply = await super().command(options)
        end = clock()
        live = sum(end - max(start, self.begin) for start in self.live.values())
        reply.update(
            phase=phase,
            sockets=dict(self.starts),
            list_failures=self.list_failures,
            first_loss_s=self.first_loss,
            minimum_live=self.minimum,
            wss_seconds=round(self.seconds_open + live, 3),
            distinct_ping=len(self.distinct),
            pulse_counts=summary([self.pulses[u] for u in self.primary], scale=1),
        )
        return reply
