import asyncio
import contextlib
import json
import os
import pathlib
import unittest
from unittest.mock import patch

from relay import herdr_relay


CONTRACT_DIR = pathlib.Path(__file__).resolve().parent.parent / "contract" / "native"


class NativeContractTests(unittest.TestCase):
    def assert_contract(self, name, frame):
        """Compare an emitted frame against its committed golden.

        Set UPDATE_CONTRACT=1 to rewrite the goldens after an intentional
        protocol change; the diff is then reviewed like any other change.
        """
        path = CONTRACT_DIR / f"{name}.json"
        actual = json.dumps(frame, indent=2, sort_keys=True) + "\n"
        if os.environ.get("UPDATE_CONTRACT"):
            CONTRACT_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(actual)
            return
        if not path.exists():
            self.fail(f"Missing contract golden {path}; set UPDATE_CONTRACT=1 to create it")
        expected = path.read_text()
        self.assertEqual(expected, actual)

    def test_server_info(self):
        # The first frame on every connection, pinned like any other.
        self.assert_contract("server_info", herdr_relay.protocol.server_info())

    def test_history_only(self):
        blocks = herdr_relay.transcripts.blocks
        rows = [{"id": name, "kind": "assistant_text", "markdown": name} for name in ("b-2", "b-1", "b0")]
        with patch.object(blocks, "_GENERATION_KEY", b"fixture"), patch.object(
            blocks, "_transcript", return_value=(rows, None, {"source": "fixture"})
        ):
            token = blocks.generation("buildbox", "pane-7", "fixture", rows[-1])
            msg = {"type": "read_history", "request_id": "history-1", "host_id": "buildbox",
                   "pane_id": "pane-7", "before": "b0", "source_generation": token, "block_limit": 1}
            self.assert_contract("read_history", msg)
            self.assert_contract("pane_history", blocks.history_response(msg))
            self.assert_contract("command_error_invalid_cursor", blocks.history_response({**msg, "before": "missing"}))

    def test_connection_probe(self):
        self.assert_contract("connection_probe", {"type": "connection_probe"})
        self.assert_contract("connection_alive", herdr_relay.protocol.connection_alive())

    def test_dashboard_resync(self):
        class Socket:
            async def send(self, raw):
                self.frame = json.loads(raw)

        socket = Socket()
        msg = {"type": "refresh_dashboard", "request_id": "dashboard-1"}
        self.assert_contract("refresh_dashboard", msg)
        with patch.object(herdr_relay.state, "clients", {socket}), patch.object(
            herdr_relay.state, "snapshot_requests", {socket: msg["request_id"]}
        ):
            asyncio.run(herdr_relay.transport.broadcast(
                {"type": "agents", "agents": [], "hosts": [], "projects": [], "project_roots": [],
                 "catalogs": [], "operations": []}, refreshes=herdr_relay.state.snapshot_requests.copy()
            ))
        self.assert_contract("agents_resync", socket.frame)

    def test_agents_snapshot(self):
        agents = [{
            "pane_id": "pane-7",
            "host_id": "buildbox",
            "agent": "claude",
            "label": "api tests",
            "status": "working",
            "cwd": "/srv/herdr-remote",
            "project": "herdr-remote",
            "host": "buildbox",
            "remote": "deploy@buildbox",
            "workspace_id": "workspace-2",
            "workspace_name": "Relay",
            "tab_id": "tab-4",
            "tab_name": "API",
            "activity_title": "Run focused tests",
            "output_revision": 7,
        }, {
            # Finished: herdr's completion counter is what makes it "done".
            "pane_id": "pane-8",
            "host_id": "buildbox",
            "agent": "claude",
            "label": "docs pass",
            "status": "idle",
            "cwd": "/srv/herdr-remote",
            "project": "herdr-remote",
            "host": "buildbox",
            "remote": "deploy@buildbox",
            "workspace_id": "workspace-2",
            "workspace_name": "Relay",
            "tab_id": "tab-5",
            "tab_name": "Docs",
            "output_revision": 3,
            "completion_seq": 12,
        }]
        hosts = [{
            "host_id": "buildbox",
            "display_name": "Build box",
            "status": "ready",
            "online": True,
            "ssh_reachable": True,
            "herdr_ready": True,
            "active_agent_count": 2,
            "capabilities": {"wake": False, "shutdown": False},
            "harnesses": [],
        }]
        sent = []

        async def broadcast(frame):
            sent.append(frame)

        with (
            patch.object(herdr_relay.herdr, "get_all_agents", return_value=(agents, hosts)),
            patch.object(herdr_relay.transport, "broadcast", side_effect=broadcast),
            patch.dict(herdr_relay.state.last_statuses, {}, clear=True),
            patch.dict(herdr_relay.state.pane_activity, {}, clear=True),
            patch.dict(herdr_relay.state.pane_revisions, {}, clear=True),
            patch.dict(herdr_relay.state.pane_attention_states, {}, clear=True),
            patch.dict(herdr_relay.state.pane_completions, {}, clear=True),
            patch.object(herdr_relay.protocol, "now_ms", return_value=1700000000000),
            patch.dict(herdr_relay.state.pane_remote_map, {}, clear=True),
            patch.dict(herdr_relay.state.session_target_map, {}, clear=True),
            patch.dict(herdr_relay.state.pane_cwd_map, {}, clear=True),
            patch.dict(herdr_relay.state.known_panes, set(), clear=True),
            patch.object(herdr_relay.state, "known_pane_keys", set()),
            patch.dict(herdr_relay.state.pane_hosts, {}, clear=True),
        ):
            asyncio.run(herdr_relay._poll_once())
            # Read inside the patch: patch.dict restores the map on exit.
            routed_target = herdr_relay.state.pane_remote_map.get(("buildbox", "pane-7"))

        self.assert_contract("agents", sent[0])
        # `hosts` and `projects` drive the whole composer; a snapshot without
        # them looks valid and silently empties the picker.
        self.assertIn("hosts", sent[0])
        self.assertIn("projects", sent[0])
        # `presets` was the third such key until #45 retired preset launching.
        # A client on revision 2 keys "is this a full snapshot?" off its presence,
        # which is why its removal raised min_client rather than riding along.
        self.assertNotIn("presets", sent[0])
        # The SSH target must not escape on the agent entries, as "remote".
        self.assertNotIn("deploy@buildbox", json.dumps(sent[0]))
        self.assertNotIn("remote", sent[0]["agents"][0])
        # Routing still works internally; only the wire is cleaned.
        self.assertEqual(routed_target, "deploy@buildbox")

    def test_start_operation_transition(self):
        row = {
            "operation_id": "op-1",
            "request_id": "req-start-1",
            "host_id": "buildbox",
            "project_id": "0123456789abcdef0123456789abcdef",
            "harness": "claude",
            "model": "default",
            "agent_name": "herdr-mobile-op-1",
            "stage": "starting_agent",
            "session_id": None,
            "error_code": None,
            "error_message": None,
            "created_at": 1700000000000,
            "updated_at": 1700000000100,
            "revision": 4,
            "retry_of_operation_id": None,
            "attempt": 1,
        }
        self.assert_contract(
            "operation",
            {"type": "operation", "operation": herdr_relay.operations.public_operation(row)},
        )

    def test_waking_operation_transition(self):
        row = {
            "operation_id": "op-1",
            "request_id": "req-start-1",
            "host_id": "buildbox",
            "project_id": "0123456789abcdef0123456789abcdef",
            "harness": "claude",
            "model": "default",
            "agent_name": "herdr-mobile-op-1",
            "stage": "sending_wake",
            "session_id": None,
            "error_code": None,
            "error_message": None,
            "created_at": 1700000000000,
            "updated_at": 1700000000050,
            "revision": 2,
            "retry_of_operation_id": None,
            "attempt": 1,
        }
        self.assert_contract(
            "operation_waking",
            {"type": "operation", "operation": herdr_relay.operations.public_operation(row)},
        )

    def test_cancelled_operation_transition(self):
        row = {
            "operation_id": "op-1",
            "request_id": "req-start-1",
            "host_id": "buildbox",
            "project_id": "0123456789abcdef0123456789abcdef",
            "harness": "claude",
            "model": "default",
            "agent_name": "herdr-mobile-op-1",
            "stage": "cancelled",
            "session_id": None,
            "error_code": None,
            "error_message": None,
            "created_at": 1700000000000,
            "updated_at": 1700000000200,
            "revision": 5,
            "retry_of_operation_id": None,
            "attempt": 1,
        }
        self.assert_contract(
            "operation_cancelled",
            {"type": "operation", "operation": herdr_relay.operations.public_operation(row)},
        )

    def test_readiness_timeout_operation_transition(self):
        row = {
            "operation_id": "op-1",
            "request_id": "req-start-1",
            "host_id": "buildbox",
            "project_id": "0123456789abcdef0123456789abcdef",
            "harness": "claude",
            "model": "default",
            "agent_name": "herdr-mobile-op-1",
            "stage": "failed",
            "session_id": None,
            "error_code": "READY_TIMEOUT",
            "error_message": "Host did not become ready before the timeout",
            "created_at": 1700000000000,
            "updated_at": 1700000000200,
            "revision": 5,
            "retry_of_operation_id": None,
            "attempt": 1,
        }
        self.assert_contract(
            "operation_timeout",
            {"type": "operation", "operation": herdr_relay.operations.public_operation(row)},
        )

    def test_projects_snapshot(self):
        row = {
            "project_id": "0123456789abcdef0123456789abcdef",
            "host_id": "buildbox",
            "root_id": "root_95e8a4520dc48f2eacf6583c",
            "label": "Herdr relay",
            "canonical_path": "/srv/projects/herdr-relay",
            "archived": 0,
            "available": 1,
            "unavailable_reason": None,
            "last_launch_at": 1700000000000,
        }

        class Store:
            def reconcile(self, _hosts, _roots):
                pass

            def list(self, _query):
                return [row]

        with (
            patch.object(herdr_relay.projects, "store", return_value=Store()),
            patch.object(
                herdr_relay.projects,
                "_configured_roots",
                return_value=(
                    {"buildbox"},
                    {("buildbox", "root_95e8a4520dc48f2eacf6583c")},
                    [{"host_id": "buildbox", "id": "root_95e8a4520dc48f2eacf6583c", "label": "projects"}],
                ),
            ),
        ):
            self.assert_contract("projects", herdr_relay.projects.public_snapshot())

    def test_folder_entries_frame(self):
        host = {
            "id": "buildbox",
            "ssh": {},
            "project_roots": ["/srv/projects"],
        }
        with (
            patch.object(herdr_relay.hosts, "HOSTS_BY_ID", {"buildbox": host}),
            patch.object(
                herdr_relay.project_fs,
                "browse",
                return_value={"canonical_path": "/srv/projects/herdr-relay", "entries": [{"name": "app", "kind": "directory"}]},
            ),
        ):
            root_id = herdr_relay.hosts.project_roots(host)[0]["id"]
            self.assert_contract(
                "folder_entries",
                herdr_relay.projects.browse({
                    "type": "project_browse",
                    "request_id": "req-browse-1",
                    "host_id": "buildbox",
                    "root_id": root_id,
                    "path": ["herdr-relay"],
                }),
            )

    def test_project_create_ack(self):
        host = {"id": "buildbox", "ssh": {}, "project_roots": ["/srv/projects"]}
        row = {
            "project_id": "0123456789abcdef0123456789abcdef",
            "host_id": "buildbox",
            "root_id": "root_95e8a4520dc48f2eacf6583c",
            "label": "New service",
            "canonical_path": "/srv/projects/new-service",
            "archived": 0,
            "available": 1,
            "unavailable_reason": None,
            "last_launch_at": None,
        }

        class Store:
            def begin_create(self, _request_id):
                return None

            def complete_create(self, *_args):
                return row

        with (
            patch.object(herdr_relay.hosts, "HOSTS_BY_ID", {"buildbox": host}),
            patch.object(herdr_relay.projects, "store", return_value=Store()),
            patch.object(
                herdr_relay.project_fs,
                "create",
                return_value={"canonical_path": "/srv/projects/new-service"},
            ),
        ):
            self.assert_contract(
                "command_ack_project_create",
                herdr_relay.projects.create({
                    "type": "project_create",
                    "request_id": "req-create-1",
                    "host_id": "buildbox",
                    "root_id": "root_95e8a4520dc48f2eacf6583c",
                    "path": [],
                    "name": "new-service",
                    "label": "New service",
                }),
            )

    def test_project_create_errors(self):
        host = {"id": "buildbox", "ssh": {}, "project_roots": ["/srv/projects"]}

        class Store:
            def begin_create(self, _request_id):
                return None

            def cancel_create(self, _request_id):
                pass

        class BusyStore:
            def begin_create(self, _request_id):
                raise herdr_relay.projects.ProjectError(
                    "REQUEST_IN_FLIGHT", "This folder is already being created"
                )

        base = {
            "type": "project_create",
            "request_id": "req-create-1",
            "host_id": "buildbox",
            "root_id": "root_95e8a4520dc48f2eacf6583c",
            "path": [],
        }
        with patch.object(herdr_relay.hosts, "HOSTS_BY_ID", {"buildbox": host}):
            self.assert_contract(
                "command_error_invalid_name",
                herdr_relay.projects.handle_command({**base, "name": "CON"}),
            )
            with (
                patch.object(herdr_relay.projects, "store", return_value=Store()),
                patch.object(
                    herdr_relay.project_fs,
                    "create",
                    side_effect=herdr_relay.project_fs.FilesystemError(
                        "FOLDER_EXISTS", "A folder with that name already exists"
                    ),
                ),
            ):
                self.assert_contract(
                    "command_error_folder_exists",
                    herdr_relay.projects.handle_command({**base, "name": "new-service"}),
                )
            with patch.object(herdr_relay.projects, "store", return_value=BusyStore()):
                self.assert_contract(
                    "command_error_request_in_flight",
                    herdr_relay.projects.handle_command({**base, "name": "new-service"}),
                )

    def test_blocked_transition(self):
        self.assert_contract("blocked", self.blocked_frame("Do you want to proceed?\n1. Yes\n2. No"))

    def test_blocked_raw_input(self):
        # A Claude Code question whose "Type something." row takes free text (#72).
        prompt = (
            " Which color do you prefer?\n\n"
            " ❯ 1. Red\n     a warm color\n"
            "   2. Blue\n     a cool color\n"
            "   3. Type something.\n"
            "────────────────────────────────────────\n"
            "   4. Chat about this\n\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel"
        )
        self.assert_contract("blocked_raw_input", self.blocked_frame(prompt))

    def test_blocked_multi_select(self):
        prompt = (
            "──────────────────────────────\n"
            "  Ask · Checks\n\n"
            "  Which checks should run?\n\n"
            "  ❯ 1. [ ] Unit\n           fast\n"
            "    2. [✔] Lint\n           style only\n"
            "    3. [ ] Fixtures\n           goldens\n"
            "    4. [ ] Type something else\n"
            "       Submit\n\n"
            "  ↑/↓ to navigate · space to toggle · esc to cancel"
        )
        self.assert_contract("blocked_multi_select", self.blocked_frame(prompt))

    def blocked_frame(self, prompt):
        """The `blocked` frame one poll broadcasts for a pane showing `prompt`."""
        agents = [{
            "pane_id": "pane-7",
            "host_id": "buildbox",
            "agent": "claude",
            "label": "api tests",
            "status": "blocked",
            "cwd": "/srv/herdr-remote",
            "project": "herdr-remote",
            "host": "buildbox",
            "remote": "deploy@buildbox",
            "workspace_id": "workspace-2",
            "workspace_name": "Relay",
            "tab_id": "tab-4",
            "tab_name": "API",
        }]
        sent = []

        async def broadcast(frame):
            sent.append(frame)

        async def send_web_push(*_args, **_kwargs):
            pass

        with (
            patch.object(herdr_relay.herdr, "get_all_agents", return_value=(agents, [])),
            patch.object(herdr_relay.transport, "broadcast", side_effect=broadcast),
            patch.object(herdr_relay.herdr, "read_pane", return_value=prompt),
            patch.object(herdr_relay.push, "send_web_push", side_effect=send_web_push),
            patch.dict(herdr_relay.state.last_statuses, {}, clear=True),
            patch.dict(herdr_relay.state.pane_activity, {}, clear=True),
            patch.dict(herdr_relay.state.pane_revisions, {}, clear=True),
            patch.dict(herdr_relay.state.pane_attention_states, {}, clear=True),
            patch.dict(herdr_relay.state.pane_completions, {}, clear=True),
            patch.object(herdr_relay.protocol, "now_ms", return_value=1700000000000),
            patch.dict(herdr_relay.state.pane_response_options, {}, clear=True),
            patch.dict(herdr_relay.state.pane_dialogs, {}, clear=True),
            patch.dict(herdr_relay.state.pane_dialog_revisions, {}, clear=True),
            patch.object(herdr_relay.state, "known_pane_keys", set()),
            patch.dict(herdr_relay.state.pane_hosts, {}, clear=True),
        ):
            asyncio.run(herdr_relay._poll_once())

        return sent[1]

    def test_pane_content_stream(self):
        class Socket:
            def __init__(self):
                self.sent = []

            async def send(self, message):
                self.sent.append(json.loads(message))

        socket = Socket()
        agents = [{
            "pane_id": "pane-7",
            "agent": "claude",
            "label": "api tests",
            # The turn has finished: the frame carries herdr's completion counter.
            "status": "idle",
            "cwd": "/srv/herdr-remote",
            "project": "herdr-remote",
            "host": "buildbox",
            "remote": "deploy@buildbox",
            "workspace_id": "workspace-2",
            "workspace_name": "Relay",
            "tab_id": "tab-4",
            "tab_name": "API",
            "activity_title": "Run focused tests",
            "output_revision": 8,
            "completion_seq": 9,
        }]
        blocks = [
            {"id": "b0", "kind": "status", "label": "You", "text": "Run tests",
             "message_id": "user-1", "role": "user", "timestamp": 1700000000000},
            {"id": "b1", "kind": "tool", "label": "Bash", "text": "pytest",
             "message_id": "assistant-1", "role": "tool", "turn_id": "turn-1",
             "timestamp": 1700000001000, "result": "3 passed"},
            {"id": "b2", "kind": "assistant_text", "markdown": "All tests pass.",
             "message_id": "assistant-1", "role": "assistant", "timestamp": 1700000002000},
            {"id": "b3", "kind": "diff", "label": "Edit", "text": "app.py",
             "markdown": "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new",
             "message_id": "assistant-1", "role": "tool", "turn_id": "turn-1",
             "timestamp": 1700000003000, "diff_revision": "tool-1"},
        ]

        async def broadcast(_frame):
            pass

        with (
            patch.object(herdr_relay.herdr, "get_all_agents", return_value=(agents, [])),
            patch.object(herdr_relay.transport, "broadcast", side_effect=broadcast),
            patch.object(herdr_relay.transcripts.blocks, "pane_blocks", return_value=(blocks, "stable-signature")),
            patch.dict(herdr_relay.state.subscriptions, {socket: ("buildbox", "pane-7")}, clear=True),
            patch.object(herdr_relay.state, "known_pane_keys", set()),
            patch.dict(herdr_relay.state.pane_hosts, {}, clear=True),
            patch.dict(herdr_relay.state.stream_sigs, {}, clear=True),
            patch.dict(herdr_relay.state.last_statuses, {}, clear=True),
            patch.dict(herdr_relay.state.pane_activity, {}, clear=True),
            patch.dict(herdr_relay.state.pane_revisions, {}, clear=True),
            patch.dict(herdr_relay.state.pane_attention_states, {}, clear=True),
            patch.dict(herdr_relay.state.pane_completions, {}, clear=True),
            patch.object(herdr_relay.protocol, "now_ms", return_value=1700000000000),
        ):
            asyncio.run(herdr_relay._poll_once())

        self.assert_contract("pane_content", socket.sent[0])

    def test_terminate_session_ack(self):
        session = "legacy:buildbox:pane-7"
        with (
            patch.dict(
                herdr_relay.state.session_target_map,
                {session: ("buildbox", "pane-7", "deploy@buildbox")},
                clear=True,
            ),
            patch.object(herdr_relay.herdr, "run_herdr_checked", return_value=(True, "pane closed")),
        ):
            frame = herdr_relay.terminate_session({
                "request_id": "req-stop-18",
                "session_id": session,
                "confirmation_nonce": "confirm-stop-18",
            })

        self.assert_contract("command_ack_terminate_session", frame)

    def test_send_prompt_ack(self):
        self.assert_contract(
            "command_ack_send_prompt",
            herdr_relay.protocol.command_ack("req-prompt-1", {"pane_id": "pane-7"}),
        )

    def test_send_prompt_error(self):
        self.assert_contract(
            "command_error_send_prompt",
            herdr_relay.protocol.command_error(
                "req-prompt-1", "HERDR_FAILED", "Herdr did not submit the prompt"
            ),
        )

    def test_send_prompt_blocked(self):
        self.assert_contract(
            "command_error_send_prompt_blocked",
            herdr_relay.server._prompt_refusal("req-prompt-1", "agent_blocked"),
        )

    def _acknowledged_keys(self, checked_return):
        """One `send_keys` with a `request_id`, through the real dispatch loop (#70)."""
        class Socket:
            request_headers = {}

            def __init__(self):
                self.requests = iter([json.dumps({
                    "type": "send_keys", "request_id": "req-keys-1",
                    "host_id": "buildbox", "pane_id": "pane-7", "keys": ["ctrl+c"],
                })])
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.requests)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        socket = Socket()
        with (
            patch.object(herdr_relay.state, "known_pane_keys", {("buildbox", "pane-7")}),
            patch.dict(herdr_relay.state.pane_hosts, {"pane-7": {"buildbox"}}, clear=True),
            patch.dict(
                herdr_relay.state.pane_remote_map, {("buildbox", "pane-7"): "deploy@buildbox"}, clear=True
            ),
            patch.object(herdr_relay.herdr, "configured_host_records", return_value=[{"id": "buildbox"}]),
            patch.object(herdr_relay.herdr, "command_for_host", return_value=["herdr"]),
            patch.object(herdr_relay.herdr, "run_herdr_checked", return_value=checked_return),
        ):
            asyncio.run(herdr_relay.handle_client(socket))
        return socket.sent[1]

    def test_send_keys_ack(self):
        # The routing target stays on the server: the ack names host and pane only.
        self.assert_contract("command_ack_send_keys", self._acknowledged_keys((True, "")))

    def test_send_keys_error(self):
        self.assert_contract("command_error_send_keys", self._acknowledged_keys((False, "")))

    def _create_tab(self, checked_return):
        """One `create_tab` for a remote host, through the real dispatch loop (#67)."""
        class Socket:
            request_headers = {}

            def __init__(self):
                self.requests = iter([json.dumps({
                    "type": "create_tab", "request_id": "req-tab-1",
                    "host_id": "buildbox", "workspace_id": "workspace-2",
                })])
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.requests)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        socket = Socket()
        host = {"id": "buildbox", "ssh": {"target": "deploy@buildbox"}, "herdr": {"wrapper": []}}
        with (
            patch.object(herdr_relay.herdr, "configured_host_records", return_value=[host]),
            patch.object(herdr_relay.herdr, "run_herdr_checked", return_value=checked_return),
        ):
            asyncio.run(herdr_relay.handle_client(socket))
        return socket.sent[1]

    def test_tab_created(self):
        # The SSH target it ran over stays on the server.
        self.assert_contract("tab_created", self._create_tab((True, "")))

    def test_create_tab_error(self):
        self.assert_contract("command_error_create_tab", self._create_tab((False, "")))

    def test_rate_limited_command_error(self):
        """RATE_LIMITED goes on the wire like any other code, so it is pinned too.

        It carries no retry hint on purpose: a backoff computed from a monotonic
        clock is exactly the kind of value a golden cannot hold. The pane commands
        are rejected in the other dialect, pinned by `test_bare_error` below.
        """
        self.assert_contract(
            "command_error_rate_limited",
            herdr_relay.ratelimit.rejection("start_session", "req-flood"),
        )

    def test_bare_error(self):
        """The second refusal dialect, pinned through the helper every site now uses.

        `respond`, `read_pane`, `send_keys` and `send_text` have no `request_id` to
        answer with, so their refusals carry a message and nothing else. Generated
        through `ratelimit.rejection` because that is a real emission site rather
        than a frame written for the test; the message is the only part that varies
        between the nine of them, and `protocol.error` is what fixes the rest (#63).
        """
        self.assert_contract(
            "error_bare",
            herdr_relay.ratelimit.rejection("send_keys", None),
        )

    def test_command_errors(self):
        """One golden per code that can reach a client, from a live emission site."""
        failed_process = type("Process", (), {"returncode": 1})()
        powered = {
            "id": "buildbox",
            "display_name": "Build box",
            "ssh": {"target": "deploy@buildbox"},
            "project_roots": ["/srv"],
            "herdr": {},
            "harnesses": [],
            "power": {"wake": {"mac": "00:11:22:33:44:55"}, "shutdown": True},
            "readiness_timeout_seconds": 180,
        }

        @contextlib.contextmanager
        def configured(host=powered):
            """Patch both host lookups — they must never disagree."""
            with (
                patch.object(herdr_relay.hosts, "HOSTS", [host]),
                patch.object(herdr_relay.hosts, "HOSTS_BY_ID", {host["id"]: host}),
            ):
                yield

        self.assert_contract(
            "command_error_invalid_request", herdr_relay.terminate_session({})
        )
        self.assert_contract(
            "command_error_confirmation_required",
            herdr_relay.terminate_session({"request_id": "req-confirm"}),
        )
        with patch.dict(herdr_relay.state.session_target_map, {}, clear=True):
            self.assert_contract(
                "command_error_stale_session",
                herdr_relay.terminate_session({
                    "request_id": "req-stale", "session_id": "legacy:buildbox:pane-7",
                    "confirmation_nonce": "confirm",
                }),
            )
        with (
            patch.dict(
                herdr_relay.state.session_target_map,
                {"legacy:buildbox:pane-7": ("buildbox", "pane-7", "deploy@buildbox")},
                clear=True,
            ),
            patch.object(herdr_relay.herdr, "run_herdr_checked", return_value=(False, "")),
        ):
            self.assert_contract(
                "command_error_terminate_failed",
                herdr_relay.terminate_session({
                    "request_id": "req-terminate", "session_id": "legacy:buildbox:pane-7",
                    "confirmation_nonce": "confirm",
                }),
            )

        with (
            configured(),
            patch.object(herdr_relay.lifecycle.subprocess, "run", return_value=failed_process),
        ):
            self.assert_contract(
                "command_error_wake_failed",
                herdr_relay.wake_host({"request_id": "req-wake", "host_id": "buildbox"}),
            )
        with configured():
            self.assert_contract(
                "command_error_host_not_allowed_power",
                herdr_relay.wake_host({"request_id": "req-wake", "host_id": "laptop"}),
            )
        # A host file cannot declare `shutdown` without an SSH target — load_hosts
        # refuses it. This pins what the power path does if that ever stops being
        # true, which is the only way this code reaches a client.
        unreachable = {**powered, "ssh": {}}
        with configured(unreachable):
            self.assert_contract(
                "command_error_unknown_host",
                herdr_relay.shutdown_host({
                    "request_id": "req-host", "host_id": "buildbox", "confirmation_nonce": "confirm"
                }),
            )
        with (
            configured(),
            patch.object(herdr_relay.lifecycle.subprocess, "run", return_value=failed_process),
        ):
            self.assert_contract(
                "command_error_shutdown_failed",
                herdr_relay.shutdown_host({
                    "request_id": "req-shutdown", "host_id": "buildbox", "confirmation_nonce": "confirm"
                }),
            )


if __name__ == "__main__":
    unittest.main()
