"""Poll and read the same pane concurrently, using an isolated OpenCode store."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from relay.herdr_relay import config, herdr, server, state, transcripts, transport


class TranscriptIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(directory, "store.db")
        self.enterContext(patch.object(config, "OPENCODE_DB", path))
        db = sqlite3.connect(path)
        self.db = db
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE session_v2(id TEXT, directory TEXT, parent_id TEXT, time_updated INT);
            CREATE TABLE session_message(id TEXT, session_id TEXT, type TEXT, time_created INT, data TEXT, seq INT);
        """)
        self.rows = []
        for i, session in enumerate(["first", "second", "original", "recent"]):
            folder = "/lab/shared" if i < 2 else "/lab/solo"
            db.execute("INSERT INTO session_v2 VALUES (?, ?, NULL, ?)", (session, folder, i+1))
            data = json.dumps({"content": [{"type": "text", "text": session}]})
            db.execute("INSERT INTO session_message VALUES (?, ?, 'assistant', 1, ?, 1)", ("m"+session, session, data))
            if session != "recent":
                self.rows.append(dict(pane_id=session, cwd=folder, agent="opencode", agent_status="idle",
                                      agent_session=dict(kind="id", value=session)))
        db.commit()
        for name, value in vars(state).copy().items():
            if isinstance(value, (dict, set)) and not name.startswith("_"):
                self.enterContext(patch.object(state, name, type(value)()))
        self.enterContext(patch.object(herdr, "configured_host_records", return_value=[
            dict(id="lab", display_name="Lab", power={}, ssh={}, herdr={}, readiness_timeout_seconds=10),
        ]))
        self.enterContext(patch.object(herdr, "run_herdr_checked", side_effect=self.snapshot))
        await transport._poll_once()

    def snapshot(self, *args, **kwargs):
        return True, json.dumps({"result": {"snapshot": {"panes": self.rows}}})

    def read(self, pane):
        blocks, _ = transcripts.blocks.pane_blocks(pane, host_id="lab")
        return blocks[0]["markdown"] if blocks else None

    async def test_poll_in_progress_and_failed_poll_keep_the_previous_routes(self):
        waiting = asyncio.Event()
        resume = asyncio.Event()

        async def hold():
            waiting.set()
            await resume.wait()
            raise TimeoutError

        async def read_all():
            return [await asyncio.to_thread(self.read, p) for p in ("first", "second", "original")]

        expected = ["first", "second", "original"]
        self.assertEqual(await read_all(), expected)
        with patch.object(herdr, "get_all_agents", hold):
            poll = asyncio.create_task(transport._poll_once())
            await asyncio.wait_for(waiting.wait(), timeout=3)
            during = await read_all()
            resume.set()
            with self.assertRaises(TimeoutError):
                await poll
        self.assertEqual(during, expected)
        self.assertEqual(await read_all(), expected)

    async def test_rejected_duplicate_keeps_exact_session(self):
        self.rows.append(self.rows[0])
        await transport._poll_once()
        self.assertEqual(self.read("original"), "original")

    async def test_invalid_ref_cannot_use_directory_fallback(self):
        self.rows[2]["agent_session"]["value"] = "../bad"
        await transport._poll_once()
        self.assertEqual(transcripts.blocks.pane_blocks("original", host_id="lab")[0], [])

    async def test_same_id_replaced_while_raw_read_is_in_flight(self):
        import threading

        started, resume = threading.Event(), threading.Event()

        def wait_for_poll(*args, **kwargs):
            started.set()
            resume.wait(4)
            return "old pane"

        class Socket:
            sent = []

            async def __aiter__(self):
                yield json.dumps(dict(type="read_pane", pane_id="original", host_id="lab"))

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        ws = Socket()
        with patch.object(herdr, "read_pane", wait_for_poll):
            task = asyncio.create_task(server.handle_client(ws))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                self.rows[2]["agent_session"]["value"] = "recent"
                await transport._poll_once()
            finally:
                resume.set()
                await task
        self.assertEqual(self.read("original"), "recent")
        self.assertNotIn("pane_content", [frame["type"] for frame in ws.sent])
        self.assertNotIn("_session_ref", json.dumps(ws.sent))

    async def test_reuse_during_store_lookup_discards_even_identical_route(self):
        original = transcripts.opencode.read_opencode

        def replace_then_read(*args, **kwargs):
            state.publish_pane_routes([])
            state.publish_pane_routes(agents)
            return original(*args, **kwargs)

        agents, _ = await herdr.get_all_agents()
        with patch.object(transcripts.opencode, "read_opencode", replace_then_read):
            self.assertIsNone(self.read("original"))
        self.assertEqual(self.read("original"), "original")

    async def test_paged_read_uses_one_store_snapshot(self):
        class Socket:
            sent = []

            async def __aiter__(self):
                yield json.dumps(dict(type="read_pane", pane_id="original", host_id="lab", block_limit=8))

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        ws = Socket()
        with (patch.object(herdr, "read_pane", return_value="raw"),
              patch.object(transcripts.opencode, "read_opencode", wraps=transcripts.opencode.read_opencode) as store):
            await server.handle_client(ws)
        self.assertEqual(ws.sent[-1]["output_blocks"][0]["markdown"], "original")
        self.assertEqual(store.call_count, 1)

    async def test_new_opencode_pane_waits_for_its_own_session(self):
        # A previous session still fills a whole page, even with no sibling pane.
        self.db.executemany(
            "INSERT INTO session_message VALUES (?, 'recent', 'assistant', ?, ?, ?)",
            [(f"m{i}", i, '{"content":[{"type":"text","text":"old"}]}', i) for i in range(2, 201)],
        )
        self.db.commit()
        self.rows[2] = dict(pane_id="new", agent="opencode", cwd="/lab/solo", agent_status="idle")
        await transport._poll_once()
        blocks, signature = transcripts.blocks.pane_blocks("new", host_id="lab")
        self.assertEqual(blocks, [])
        self.assertIsNotNone(signature)
        page, _, meta = transcripts.blocks.pane_block_page("new", host_id="lab")
        self.assertEqual(page, [])
        self.assertEqual(meta["total"], 0)

        self.rows[2]["agent_session"] = dict(kind="id", value="fresh")
        await transport._poll_once()
        self.assertEqual(transcripts.blocks.pane_blocks("new", host_id="lab")[0], [])
        self.db.execute("INSERT INTO session_v2 VALUES ('fresh', '/lab/solo', NULL, 5)")
        self.db.execute(
            "INSERT INTO session_message VALUES ('mnew', 'fresh', 'user', 1, ?, 1)",
            (json.dumps({"text": "first prompt"}),),
        )
        self.db.commit()
        blocks, _ = transcripts.blocks.pane_blocks("new", host_id="lab")
        self.assertEqual([block["text"] for block in blocks], ["first prompt"])

    async def test_unbound_remote_opencode_serves_only_terminal_output(self):
        del self.rows[2]["agent_session"]
        agents, _ = await herdr.get_all_agents()
        for agent in agents:
            agent["remote"] = "buildbox"
        state.publish_pane_routes(agents)

        class Socket:
            sent = []

            async def __aiter__(self):
                for command in ("subscribe_pane", "read_pane"):
                    yield json.dumps(dict(type=command, pane_id="original", host_id="lab"))

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        ws = Socket()
        with (patch.object(herdr, "read_pane", return_value="terminal"),
              patch.object(transcripts.opencode, "read_opencode") as store):
            await server.handle_client(ws)
        store.assert_not_called()
        frames = [frame for frame in ws.sent if frame["type"] == "pane_content"]
        self.assertEqual([frame.get("content") for frame in frames], [None, "terminal"])
        self.assertEqual([frame["output_blocks"] for frame in frames], [[], []])

    async def test_opencode_subscription_clears_once_and_resumes_after_id_change(self):
        class Socket:
            windows = []

            async def send(self, raw):
                frame = json.loads(raw)
                if frame["type"] == "pane_content":
                    self.windows.append([block["markdown"] for block in frame["output_blocks"]])

        ws = Socket()
        state.subscriptions[ws] = ("lab", "original")
        await transport._poll_once()
        del self.rows[2]["agent_session"]
        await transport._poll_once()
        await transport._poll_once()
        self.rows[2]["agent_session"] = dict(kind="id", value="recent")
        with patch.object(transcripts.opencode, "read_opencode", return_value=None):
            await transport._poll_once()
        self.assertEqual(ws.windows, [["original"], []])  # A failed read is not a new window.
        await transport._poll_once()
        self.assertEqual(ws.windows, [["original"], [], ["recent"]])

    async def unpinned_claude(self):
        self.rows[2]["agent"] = "claude"
        del self.rows[2]["agent_session"]
        self.enterContext(patch.object(transcripts.claude, "read_transcript", return_value=("path", "body")))
        self.enterContext(patch.object(transcripts.claude, "cached_transcript_to_blocks",
                                       return_value=[{"markdown": "recent"}]))
        await transport._poll_once()
        self.assertEqual(self.read("original"), "recent")

    async def test_pushed_sibling_invalidates_unpinned_directory_only(self):
        await self.unpinned_claude()
        key = ("lab", "original")
        previous = state.pane_cwd_map[key]
        state.discover_pane(("lab", "new"), "/lab/solo", "claude", None)
        self.assertFalse(state.route_current(key, previous))
        self.assertIsNone(self.read("original"))
        self.assertIsNone(self.read("new"))

    async def test_exact_ref_survives_sibling_and_failed_publication(self):
        key = ("lab", "original")
        route = state.pane_cwd_map[key]
        self.rows.append(dict(self.rows[2], pane_id="new", agent_session=None))
        await transport._poll_once()
        self.assertTrue(state.route_current(key, route))
        state.pane_remote_map[key] = "remote"
        with patch.object(state, "publish_pane_routes", side_effect=ValueError):
            with self.assertRaises(ValueError):
                await transport._poll_once()
        self.assertEqual(state.pane_remote_map[key], "remote")
        self.assertTrue(state.route_current(key, route))

    async def test_non_string_harness_has_no_transcript(self):
        self.rows.append(dict(self.rows[0], pane_id="bad", agent=["opencode"]))
        await transport._poll_once()
        self.assertIsNone(self.read("bad"))
        self.assertEqual(self.read("first"), "first")

    async def test_pushed_dialog_rejected_after_route_change(self):
        key = ("lab", "original")
        state.pane_remote_map[key] = "remote"

        def stale(*args, **kwargs):
            state.publish_pane_routes([])
            return "old prompt"

        with patch.object(herdr, "read_dialog", stale):
            await transport._handle_pushed_event(dict(host_id="lab", pane_id="original", status="blocked"))
        self.assertNotIn(key, state.pane_dialogs)

    async def test_stale_subscription_cannot_send_blocks(self):
        class Socket:
            sent = []

            async def __aiter__(self):
                yield json.dumps(dict(type="subscribe_pane", pane_id="original", host_id="lab"))

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        def stale(*args, **kwargs):
            state.publish_pane_routes([])
            return [{"markdown": "old transcript"}], 123

        ws = Socket()
        with patch.object(transcripts.blocks, "pane_blocks", stale):
            await server.handle_client(ws)
        self.assertNotIn("pane_content", [frame["type"] for frame in ws.sent])

    async def test_poll_cannot_undo_a_sibling_discovered_during_gather(self):
        await self.unpinned_claude()
        stale = await herdr.get_all_agents()

        async def gather():
            state.discover_pane(("lab", "new"), "/lab/solo", "claude", None)
            return stale

        with patch.object(herdr, "get_all_agents", gather):
            await transport._poll_once()
        self.assertIsNone(self.read("original"))
        self.assertEqual(state.resolve("lab", "new"), ("lab", "new"))
    async def test_switch_during_store_failure_clears_old_window_once(self):
        class Socket:
            windows = []

            async def send(self, raw):
                frame = json.loads(raw)
                if frame["type"] == "pane_content":
                    self.windows.append([block["markdown"] for block in frame["output_blocks"]])

        ws = Socket()
        state.subscriptions[ws] = ("lab", "original")
        await transport._poll_once()
        with patch.object(config, "OPENCODE_DB", config.OPENCODE_DB + ".missing"):
            await transport._poll_once()
            self.assertEqual(ws.windows, [["original"]])
            # A transient offline poll must not forget the window held by this socket.
            row = self.rows.pop()
            await transport._poll_once()
            self.rows.append(row)
            self.rows[2]["agent_session"]["value"] = "recent"
            await transport._poll_once()
            await transport._poll_once()
            self.assertEqual(ws.windows, [["original"], []])
        await transport._poll_once()
        self.assertEqual(ws.windows, [["original"], [], ["recent"]])

    async def test_read_without_subscription_clears_on_session_switch_during_outage(self):
        # The socket reader can read ahead. Change the store only after the
        # corresponding response, exactly as an interactive client would.
        answered = asyncio.Queue()
        class Socket:
            frames = []

            async def __aiter__(socket):
                read = json.dumps(dict(type="read_pane", pane_id="original", host_id="lab"))
                yield read
                await asyncio.wait_for(answered.get(), 1)
                with patch.object(config, "OPENCODE_DB", config.OPENCODE_DB + ".missing"):
                    yield read
                    await asyncio.wait_for(answered.get(), 1)
                    self.rows[2]["agent_session"]["value"] = "recent"
                    await transport._poll_once()
                    yield read
                    await asyncio.wait_for(answered.get(), 1)
                yield read

            async def send(socket, raw):
                frame = json.loads(raw)
                if frame["type"] == "pane_content":
                    socket.frames.append(frame.get("output_blocks"))
                    answered.put_nowait(True)

        ws = Socket()
        with patch.object(herdr, "read_pane", return_value="terminal"):
            await server.handle_client(ws)
        self.assertEqual(ws.frames[0][0]["markdown"], "original")
        self.assertEqual(ws.frames[1:3], [None, []])
        self.assertEqual(ws.frames[3][0]["markdown"], "recent")

    async def test_poll_retries_only_the_host_with_a_new_pane(self):
        lab = herdr.configured_host_records()[0]
        other = dict(lab, id="other")
        calls = []

        def observe(**kwargs):
            host = kwargs["host_id"]
            calls.append(host)
            return ([dict(host_id=host, pane_id="new", agent="opencode", status="idle")]
                    if host == "lab" and calls.count("lab") > 1 else []), {}

        original = asyncio.to_thread
        pushed = False

        async def thread(fn, *args, **kwargs):
            nonlocal pushed
            result = await original(fn, *args, **kwargs)
            if fn == observe and kwargs["host_id"] == "lab" and not pushed:
                pushed = True
                state.discover_pane(("lab", "new"), "", "opencode", None)
            return result

        with (patch.object(herdr, "configured_host_records", return_value=[lab, other]),
              patch.object(herdr, "get_agents_from_host", observe), patch.object(asyncio, "to_thread", thread)):
            await transport._poll_once()
        self.assertEqual(calls.count("lab"), 2)
        self.assertEqual(calls.count("other"), 1)
        self.assertEqual(state.pane_statuses[("lab", "new")], "idle")

    async def test_opencode_directory_sibling_cannot_invalidate_raw_reads(self):
        del self.rows[2]["agent_session"]
        await transport._poll_once()
        key = ("lab", "original")
        route = state.pane_cwd_map[key]
        state.discover_pane(("lab", "new"), "/lab/solo", "opencode", None)
        self.assertTrue(state.route_current(key, route))
        self.rows.append(dict(self.rows[2], pane_id="new"))
        await transport._poll_once()
        self.assertTrue(state.route_current(key, route))

    async def test_invalid_unicode_in_history_does_not_hide_other_blocks(self):
        blocks = [{"id": "early", "markdown": "ok"}, {"id": "t", "result": chr(0xd83d)},
                  {"id": "a", "markdown": "answer " + chr(0xdc00)}]
        page, total, _, _ = transcripts.blocks.paginate_blocks(blocks)
        self.assertEqual(total, 3)
        self.assertEqual(page[0], blocks[0])
        self.assertEqual(page[1]["result"], "�")
        self.assertEqual(page[2]["markdown"], "answer �")
        json.dumps(page, ensure_ascii=False).encode("utf-8")

    async def test_invalid_page_requests_have_errors_with_or_without_a_ref(self):
        class Socket:
            sent = []

            async def __aiter__(socket):
                for invalid in (dict(before=42), dict(max_bytes="invalid"), dict(block_limit=[])):
                    yield json.dumps(dict(type="read_pane", host_id="lab", pane_id="original", **invalid))

            async def send(socket, raw):
                socket.sent.append(json.loads(raw))

        for ref in (dict(kind="id", value="original"), None):
            self.rows[2]["agent_session"] = ref
            await transport._poll_once()
            ws = Socket()
            ws.sent = []
            with patch.object(herdr, "read_pane", return_value="raw"):
                await server.handle_client(ws)
            self.assertEqual([f["type"] for f in ws.sent if f["type"] in ("error", "pane_content")],
                             ["error"] * 3)

    async def test_invalid_session_clears_and_ssh_failure_omits(self):
        class Socket:
            sent = []

            async def send(socket, raw):
                frame = json.loads(raw)
                if frame["type"] == "pane_content":
                    socket.sent.append(frame["output_blocks"])

        ws = Socket()
        state.subscriptions[ws] = ("lab", "original")
        await transport._poll_once()
        self.rows[2]["agent_session"]["value"] = "../unsafe"
        with patch.object(transcripts.opencode, "read_opencode") as store:
            await transport._poll_once()
            await transport._poll_once()
            store.assert_not_called()
        self.assertEqual(ws.sent[1:], [[]])
        self.rows[2]["agent_session"]["value"] = "original"
        await transport._poll_once()
        self.assertEqual(ws.sent[2][0]["markdown"], "original")
        with patch.object(transcripts.opencode.subprocess, "run") as ssh:
            ssh.return_value.returncode = 1
            self.assertIsNone(transcripts.opencode.read_opencode("original", remote="buildbox"))
            ssh.assert_called_once()

    async def test_real_jsonl_cut_between_tool_call_and_result_is_pageable(self):
        for agent, name in (("claude", "shell"), ("claude", "Write"), ("codex", "shell")):
            session_id = "00000000-0000-4000-8000-000000000001"
            args = {"file_path": "a.py", "content": "x"} if name == "Write" else {"command": "pwd"}
            use = dict(type="tool_use", name=name, id="call", input=args)
            result = dict(type="tool_result", tool_use_id="call", content="answer")
            rows = [
                dict(type="assistant", uuid="first", message=dict(content="earlier")),
                dict(type="assistant", uuid="call", message=dict(content=[use]), padding="x" * 2048),
                dict(type="user", uuid="reply", message=dict(content=[result])),
            ]
            if agent == "codex":
                rows = [dict(type="response_item", payload=item) for item in [
                    dict(type="message", role="assistant", id="first", content=[dict(type="output_text", text="earlier")]),
                    dict(type="function_call", id="cmd", call_id="call", name="shell", arguments="{}", padding="x" * 2048),
                    dict(type="function_call_output", id="reply", call_id="call", output="answer"),
                ]]
            directory = os.path.dirname(config.OPENCODE_DB)
            path = os.path.join(directory, "rollout-now-" + session_id + ".jsonl")
            with open(path, "w") as out:
                out.write("\n".join(map(json.dumps, rows)) + "\n")
            self.rows[2].update(agent=agent, agent_session=dict(kind="id", value=session_id))
            await transport._poll_once()
            if agent == "claude":
                self.rows[2]["agent_session"] = dict(kind="path", value=path)
                await transport._poll_once()
            with (patch.object(config, "CLAUDE_PROJECTS", directory),
                  patch.object(config, "TRANSCRIPT_MAX_BYTES", 512),
                  patch.object(config, "CODEX_SESSIONS", directory)):
                tail, sig = transcripts.blocks.pane_blocks("original", host_id="lab")
                self.assertEqual(tail[0]["label"], "Tool result")
                request = dict(host_id="lab", pane_id="original", request_id="page", before=tail[0]["id"],
                               source_generation=sig.generation, block_limit=1)
                page = transcripts.blocks.history_response(request)
                self.assertEqual(page["type"], "pane_history", agent)
                self.assertEqual(page["output_blocks"][0]["kind"], "diff" if name == "Write" else "tool")
                request.update(before=page["output_next_cursor"], source_generation=page["next_source_generation"])
                page = transcripts.blocks.history_response(request)
                self.assertEqual(page["output_blocks"][0]["markdown"], "earlier")
                legacy, _, _ = transcripts.blocks.pane_block_page(
                    "original", host_id="lab", before=tail[0]["id"], max_bytes=1,
                )
                self.assertEqual(len(legacy), 1)
