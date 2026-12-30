import asyncio
import threading
import json
import unittest
from unittest.mock import patch

from relay.herdr_relay import herdr, server, state, transcripts, transport


class Socket:
    def __init__(self, events=()):
        self.sent = []
        self.events = events

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def __aiter__(self):
        for event in self.events:
            yield json.dumps(event)


class NetworkReadsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in vars(state).items():
            if isinstance(value, (dict, set)) and not name.startswith("_"):
                self.enterContext(patch.object(state, name, type(value)()))

    async def test_history_only_reads_the_transcript_without_advancing_the_live_stream(self):
        blocks = transcripts.blocks
        rows = [{"id": str(i), "kind": "assistant_text", "markdown": "λ" * 10} for i in range(4)]
        token = blocks.generation("lab", "x", "private-path", rows[-1])
        request = {"type": "read_history", "host_id": "lab", "pane_id": "x", "request_id": "history-1",
                   "before": "3", "source_generation": token, "block_limit": 1}
        ws = Socket([request, {**request, "before": "old"}, {**request, "max_bytes": 4}])
        state.known_pane_keys.add(("lab", "x"))
        state.pane_cwd_map["lab", "x"] = ("cwd", "codex", None, False)
        with patch.object(blocks, "_transcript", return_value=(rows, None, {"source": "private-path"})), \
                patch.object(herdr, "read_pane") as terminal, patch.object(herdr, "read_dialog") as dialog:
            await server.handle_client(ws)
            self.assertEqual(ws.sent[1]["output_blocks"], [rows[2]])
            self.assertEqual(ws.sent[1]["source_generation"], token)
            self.assertNotIn("private-path", json.dumps(ws.sent))
            self.assertNotIn("content", ws.sent[1])
            self.assertEqual(ws.sent[2]["code"], "INVALID_CURSOR")
            self.assertEqual(ws.sent[3]["code"], "HISTORY_TOO_LARGE")
            terminal.assert_not_called()
            dialog.assert_not_called()
            rows.append({"id": "4", "markdown": "live"})
            self.assertEqual(blocks.history_response(request)["output_blocks"], [rows[2]])
            rows[3]["markdown"] = "rewritten"
            self.assertEqual(blocks.history_response(request)["code"], "INVALID_CURSOR")

    async def test_history_budget_counts_array_separators_and_rejects_another_source(self):
        blocks = transcripts.blocks
        rows = [{"id": str(i), "kind": "assistant_text", "markdown": "λ"} for i in range(3)]
        budget = len(json.dumps(rows[:2], ensure_ascii=False, separators=(",", ":")).encode()) - 1
        request = {"request_id": "history-1", "host_id": "lab", "pane_id": "x", "before": "2",
                   "max_bytes": budget, "source_generation": blocks.generation("lab", "x", "source", rows[2])}
        with patch.object(blocks, "_transcript", return_value=(rows, None, {"source": "source"})):
            result = blocks.history_response(request)
            self.assertEqual(result["output_blocks"], [rows[1]])
            self.assertEqual(result["output_next_cursor"], "1")
            self.assertEqual(result["next_source_generation"], blocks.generation("lab", "x", "source", rows[1]))
        with patch.object(blocks, "_transcript", return_value=(rows, None, {"source": "other"})):
            self.assertEqual(blocks.history_response(request)["code"], "INVALID_CURSOR")

    async def test_refresh_waits_for_discovery_started_after_the_request(self):
        ws = Socket()
        observer = Socket()
        state.clients.update((ws, observer))

        async def first_poll():
            state.snapshot_requests[ws] = "later"
            return [], [{"host_id": "gone", "online": False}]

        with patch.object(herdr, "get_all_agents", side_effect=first_poll):
            await transport._poll_once()
        self.assertNotIn("request_id", ws.sent[0])
        with patch.object(herdr, "get_all_agents", return_value=([], [])):
            await transport._poll_once()
            await transport._poll_once()
        self.assertEqual(ws.sent[1]["request_id"], "later")
        self.assertEqual(ws.sent[1]["hosts"], [])
        self.assertEqual(ws.sent[1]["agents"], [])
        self.assertNotIn("request_id", observer.sent[1])
        self.assertNotIn("request_id", ws.sent[2])

    async def test_probe_does_not_trigger_discovery_or_echo_untrusted_data(self):
        ws = Socket([{"type": "connection_probe", "extra": "ignored"}])
        with patch.object(transport, "wake_poll_loop") as wake:
            await server.handle_client(ws)
            self.assertEqual(wake.call_count, 1)
        self.assertTrue(ws.sent[0]["connection_probe"])
        self.assertEqual(ws.sent[1:], [{"type": "connection_alive"}])

    async def test_probe_bypasses_blocked_host_work_without_reordering_commands(self):
        entered = asyncio.Event()
        release = threading.Event()
        answered = asyncio.Event()
        loop = asyncio.get_running_loop()
        order = []

        def read(msg):
            order.append(msg["request_id"])
            loop.call_soon_threadsafe(entered.set)
            release.wait(3)
            return {"type": "command_error", "request_id": msg["request_id"]}

        class Busy(Socket):
            async def __aiter__(self):
                yield json.dumps({"type": "read_history", "request_id": "first"})
                await entered.wait()
                yield json.dumps({"type": "read_history", "request_id": "second"})
                yield json.dumps({"type": "connection_probe"})

            async def send(self, raw):
                await super().send(raw)
                if self.sent[-1]["type"] == "connection_alive":
                    answered.set()

        ws = Busy()
        with patch.object(transcripts.blocks, "history_response", side_effect=read):
            handler = asyncio.create_task(server.handle_client(ws))
            try:
                await asyncio.wait_for(answered.wait(), 1)
                self.assertEqual(order, ["first"])
            finally:
                release.set()
                await asyncio.wait_for(handler, 1)
        self.assertEqual(order, ["first", "second"])
        self.assertEqual([frame.get("request_id") for frame in ws.sent], [None, None, "first", "second"])

    async def test_close_after_text_and_enter_drains_both_in_order(self):
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        calls = []

        def run(*args, **kwargs):
            calls.append(args[1])
            loop.call_soon_threadsafe(entered.set)
            release.wait(2)

        class Closing(Socket):
            close_code = None

            async def __aiter__(self):
                yield json.dumps(dict(type="send_text", host_id="lab", pane_id="x", text="test"))
                await entered.wait()
                yield json.dumps(dict(type="send_keys", host_id="lab", pane_id="x", keys=["Enter"]))
                self.close_code = 1000
                release.set()

        state.known_pane_keys.add(("lab", "x"))
        with patch.object(herdr, "run_herdr", side_effect=run):
            await asyncio.wait_for(server.handle_client(Closing()), 3)
        self.assertEqual(calls, ["send-text", "send-keys"])

    async def test_refresh_disconnect_releases_request(self):
        ws = Socket([{"type": "refresh_dashboard", "request_id": "dash"}])
        with patch.object(transport, "wake_poll_loop") as wake:
            await server.handle_client(ws)
            self.assertEqual(wake.call_count, 2)
        self.assertNotIn(ws, state.snapshot_requests)

    def test_preview_eviction_and_repaired_unicode_preserve_the_anchor(self):
        token = transcripts.blocks.generation
        for anchor, updated in [
            (dict(id="o:call", kind="tool", text="ls", result="done"),
             dict(id="o:call", kind="tool", text="ls", result="", result_truncated=True)),
            (dict(id="t", markdown=chr(0xd83d)), dict(id="t", markdown="�")),
        ]:
            self.assertEqual(token("lab", "x", "s", anchor), token("lab", "x", "s", updated))
