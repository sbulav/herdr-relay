# Native Relay Protocol

The herdr relay serves WebSocket and HTTP traffic on the same port. The default
port is `8375`; `HERDR_RELAY_PORT` overrides it. Clients normally use `ws://`
directly or `wss://` in production when a reverse proxy terminates TLS. Each
WebSocket message is a JSON frame with a `type` field.

Clients must ignore unknown fields for forward compatibility and drop frames
whose `type` they do not recognize. The relay likewise drops client frames with
an unknown `type`. It also silently drops malformed JSON.

Additive changes stay ignorable because it is convenient, not because the
protocol has to bear unknown clients forever. There is one client and both
deploys are the same person's; a change that cannot be made additively is
allowed, and `server_info.min_client` below is how it is announced.

This document describes the **native dialect**, and the native dialect is *the*
protocol. State and terminal operations use `agents`, `blocked`, and
`pane_content` frames keyed by `host_id` plus `pane_id`.

### Host-qualified pane identity

Every pane-bearing snapshot, event, response, and subscription frame includes
`host_id` alongside `pane_id`. The relay uses the pair `(host_id, pane_id)` for
all routing and transient state, because tmux pane IDs are only unique within a
host. New clients must send `host_id` on every pane command. For compatibility,
an omitted host is accepted only while exactly one currently observed host has
that pane ID; when two hosts expose the same ID the relay returns
`AMBIGUOUS_PANE` (or the legacy `error` form for unacknowledged commands) and
does not invoke Herdr. Supplying an unknown or wrong `host_id` never falls back
to another host.

There was once a second, unbuilt design — "protocol v1", based on `snapshot`,
opaque `session_id`, and `dialog_id` + `revision`. It was never deployed on
either side and has been deleted (#17, and sbulav/herdr-mobile#33); the
reasoning is recorded in `ROADMAP.md` Phase 5. Nothing in this document is
transitional, and there is no second dialect to migrate toward.

One consequence is worth stating plainly rather than leaving for a client author
to discover: `pane_id` is assigned by tmux and changes when tmux renumbers, so a
pane's identity is **not stable across a restart**. A client must treat a
`pane_id` as valid only for as long as it keeps appearing in `agents` snapshots,
and must not persist one as a durable session key. If that proves too weak in
practice, the fix is an opaque session-ID layer added to this dialect on its
own — announced through `server_info.min_client`, not through a new protocol.

## Authentication

Authentication is mandatory. `HERDR_RELAY_TOKEN` must be set to a non-empty
value or the relay refuses to start. Every HTTP request handled by the shared
port is authenticated before routing — the WebSocket upgrade, event submission,
static assets, CORS preflight, and `/api/vapid-public-key` alike.

The preferred credential is an HTTP header on the WebSocket handshake or other
request:

```text
Authorization: Bearer <token>
```

If that header does not supply a token, the relay accepts the `token` query
parameter as a fallback:

```text
wss://relay.example.test/?token=<token>
```

Only the first `Authorization` header is considered, and `Bearer ` is stripped
as a prefix only. The comparison is constant-time over UTF-8 bytes, so a
non-ASCII token is a plain rejection rather than an error.

An absent or unequal token produces this HTTP response before a WebSocket is
established:

```text
HTTP/1.1 401 Unauthorized
Content-Type: text/plain

Invalid token
```

There is no unauthenticated mode.

## Rate Limiting

Every command that reaches a host is metered per connection by a refilling token
bucket: a burst available at once, then a sustained rate. There are two tiers,
because the cost differs.

| Tier | Commands | Default burst | Default sustained |
| --- | --- | --- | --- |
| Terminal input | `respond`, `respond_dialog`, `send_keys`, `send_text`, `send_prompt` | 10 | 2/s |
| Host reads and writes | `connection_probe`, `refresh_dashboard`, `read_history`, `read_pane`, `subscribe_pane`, `catalog_refresh`, `create_tab`, `start_session`, `cancel_start`, `terminate_session`, `wake_host`, `shutdown_host`, and every `project_*` command | 30 | 10/s |

`agent_event`, `unsubscribe_pane`, `push_subscribe`, and `push_unsubscribe` are
not metered: none of them reaches a host. Replaying a `request_id` the relay
already answered is not metered either — the reply comes from the per-connection
result cache, so the work being limited has already happened.

A rejected command **does not run**. The rejection is returned in the dialect the
rejected command already speaks: a typed command gets `command_error` with code
`RATE_LIMITED`, and a pane command gets `error` with message
`rate limited, slow down`. A `send_keys`, `send_text`, or `create_tab` that
carries a `request_id` is a typed command for this purpose and gets
`RATE_LIMITED`.

Neither frame carries a retry hint. A client that has been told to slow down
knows the burst it just spent, and a backoff derived from the relay's clock
cannot be pinned by a golden frame. Back off and retry; the bucket refills at the
sustained rate whether or not the client keeps asking.

The limit is per *connection*, which is the most it can be while every client
shares one token. Per-device tokens are tracked in
[#18](https://github.com/sbulav/herdr-relay/issues/18). Operators tune the tiers
through the `HERDR_RATE_*` variables in [`deployment.md`](deployment.md).

## Server To Client

### `server_info`

The first frame on every connection, sent before the relay reads anything from
the client. Nothing else was sent at connect time previously: a client waited up
to one poll interval for the first `agents` broadcast.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"server_info"`. |
| `relay_version` | string | Required | The relay's own version, for display in a client's update prompt. |
| `min_client` | integer | Required | Oldest client protocol revision this relay works with. |
| `durable_start` | boolean | Required | Whether durable project starts, cancellation, recovery, and retry lineage are supported. |
| `max_prompt_chars` | integer | Optional | Longest `send_prompt.text` this relay accepts, in characters. Absent from relays before 0.8.8. |
| `priority_probe` | boolean | Optional | The receiver answers a small probe during a host command. |
| `connection_probe` | boolean | Optional | Answers a liveness probe without polling a host. |
| `dashboard_resync` | boolean | Optional | Accepts `refresh_dashboard` on this connection. |
| `history_only` | boolean | Optional | Accepts `read_history` with the generation supplied by a live window. |
| `acknowledged_input` | boolean | Optional | Whether `send_keys` and `send_text` answer a `request_id` with `command_ack` or `command_error`. Absent from relays before 0.8.9. |

```json
{
  "type": "server_info",
  "relay_version": "0.8.9",
  "min_client": 3,
  "durable_start": true,
  "max_prompt_chars": 16384,
  "acknowledged_input": true
}
```

`min_client` is a client **protocol revision**, not an app version. It changes
only when the wire changes, so a routine client release never touches it, and a
breaking change bumps it in exactly two places: `MIN_CLIENT` here and the
client's own declared revision. A client whose revision is below `min_client`
must tell the user to update and must not attempt to interpret later frames.
Clients must also keep durable-start controls disabled when `durable_start` is
absent or false, which protects a newer client connecting to an older relay.
A client caps its prompt composer at `max_prompt_chars`, and at 1,000 — the
limit older relays enforce — when it is absent. A client sends `request_id` on
`send_keys` and `send_text` only when `acknowledged_input` is true: an older
relay ignores the field and answers nothing, so a client waiting for an
acknowledgement from one would wait forever.

The relay advertises and does not enforce. It never learns the client's revision
and never refuses a connection over one: a rejected socket parks a client's
reconnect loop, which presents as an outage rather than as an instruction to
update. Blocking is the client's job.

Raising `min_client` is a release decision. For a breaking start-operation
change, deploy the relay that advertises the new minimum first, then release the
client that declares that revision. Older clients will show the update screen;
the new client will not send new frames to an older relay.

## Host Configuration

Host topology is loaded from the operator-owned JSON file named by
`HERDR_HOSTS_FILE`. The file has `schema_version: 1`; the complete schema and a
placeholder example live in `contract/host-config-v1.schema.json` and
`contract/host-config-v1.example.json`. It owns host IDs and display names,
private SSH routing, allowlisted project roots, fixed Herdr wrappers, configured
harnesses, power capabilities, and per-host readiness timeouts.

The relay validates this file at startup. A wrapper is an argv prefix, not a
shell string, and client frames can never replace it or add commands. SSH
targets, MAC addresses, wrapper paths, project roots, and power implementation
details are server-side and are never logged or broadcast. This file is the only
source of host topology: revision 3 retired the preset file that once supplied a
parallel one, so a host absent from here does not exist and has no power
capability.

### `agents`

Reports agent and host state. `_poll_once` broadcasts a complete snapshot every
poll, including an empty `agents` array when no agents remain. `event_push` can
also broadcast a partial, one-agent update after an `agent_event`; that form
omits `hosts`. Clients must distinguish a complete poll snapshot from a partial
event update by the presence of `hosts`.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"agents"`. |
| `agents` | array of agent objects | Required | Complete current list for a poll, or one partial agent for an event update. |
| `hosts` | array of host objects | Poll snapshots only | Public configured host state and capabilities. |

A complete poll agent contains all of these fields. A partial event agent
contains the identity fields it knows and carries the same additive metadata
when Herdr supplied it. That metadata, `completion_seq` and `attention_state`
included, is the last polled value, not something the event reported.

| Agent field | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `pane_id` | string | Required | Native pane identifier, unique only within `host_id`. |
| `host_id` | string | Required | Configured host identity used with `pane_id` for routing. `host` remains as a display-compatible alias. |
| `agent` | string | Required | Agent name reported by `herdr`, or the event's `agent`; may be empty in an event update. |
| `label` | string | Poll agents only | Pane label reported by `herdr`; defaults to an empty string. |
| `status` | string | Required | `agent_status` reported by `herdr`, defaulting to `"unknown"`, or the event's `status`, defaulting to an empty string. |
| `cwd` | string | Required | Pane working directory; defaults to an empty string. |
| `project` | string | Required | Basename of `cwd` in a poll, or the event's `project`; may be empty. |
| `host` | string | Required | Configured host ID or `"local"`; retained for display compatibility. |
| `workspace_id` | string | When Herdr reports it | Workspace identifier reported by `herdr`; omitted when unavailable. |
| `workspace_name` | string | When Herdr reports it | Workspace label from the `herdr api snapshot` workspace rows; never inferred from cwd or host. |
| `tab_id` | string | When Herdr reports it | Tab identifier reported by `herdr`; omitted when unavailable. |
| `tab_name` | string | When Herdr reports it | Tab label from the `herdr api snapshot` tab rows; never inferred from pane order. |
| `activity_title` | string | Working agents when Herdr reports it | The pane's terminal title (herdr's `terminal_title_stripped`), whitespace-normalized and bounded to 160 characters. It is omitted for blocked, done, idle, unknown, empty, or unavailable titles, and for a title that is only the harness's banner (`Claude Code`), only the cwd's basename, or that names a place on disk (`user@host:`, `~`, or an absolute path two segments deep). |
| `attention_state` | string | Optional | Additive explicit attention state: `"working"`, `"waiting"`, `"done"`, or `"idle"`. `"waiting"` means the agent is waiting on the user. An `idle` agent is `"done"` while herdr reports a `completion_seq` for it and `"idle"` while it reports none. A host on herdr older than 0.9.2 reports no counters; there an idle agent that was working or blocked at the previous poll is `"done"` until it leaves idle. Unknown statuses are omitted rather than guessed. |
| `updated_at` | integer | Optional | Additive epoch milliseconds when this pane's status or output revision last changed. |
| `output_revision` | integer | Optional | Additive monotonic per-pane output revision reported by `herdr`; omitted when unavailable or invalid. |
| `completion_seq` | integer | Optional | Additive non-negative counter herdr sets while an agent is idle after finishing work: the pane's state-change sequence at that idle transition. Omitted while the agent works, is blocked, or sits in an idle that completed nothing. A new value means a new finished turn; it is not a running total and restarts from zero when herdr restarts, so compare it for change, not for order. A partial event agent carries the last polled value. |

Herdr's ids reach the relay from every polled host and from pushed events, so
`pane_id`, `workspace_id` and `tab_id` are checked before the relay keeps them:
each is 1 to 128 characters from `A-Z`, `a-z`, `0-9` and `: _ . % -`, the set
herdr's own ids use. An id outside it is refused, never repaired. A pane row
whose `pane_id` is refused is dropped. A refused `workspace_id` or `tab_id` is
omitted, along with the name that goes with it, and the pane stays listed.

The relay's own SSH routing never appears here. A pane is addressed by `host` and
`pane_id`; the SSH target behind a host is server-side state, resolved from the
host configuration file and withheld by `public_agents()`.

| Host field | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `host_id` | string | Required | Configured host identifier. |
| `display_name` | string | Required | Operator-provided name safe to show in the UI. |
| `online` | boolean | Required | Compatibility projection; true only when the host is ready. |
| `status` | string | Required | `offline`, `herdr_unavailable`, or `ready`. |
| `ssh_reachable` | boolean | Required | Whether the relay reached the host's SSH endpoint. |
| `herdr_ready` | boolean | Required | Whether the configured Herdr command returned a valid pane snapshot. |
| `active_agent_count` | integer or null | Required | Number of active agents when Herdr is ready; null when the count is unknown. |
| `capabilities` | object | Required | Public booleans for `wake` and `shutdown`; private implementation values are omitted. |
| `harnesses` | array | Required | Public configured harness IDs and display names. |
| `message` | string | Optional | Safe readiness text such as `SSH unreachable` or `Herdr unavailable`. |

```json
{
  "type": "agents",
  "agents": [
    {
      "pane_id": "pane-7",
      "agent": "claude",
      "label": "api tests",
      "status": "working",
      "cwd": "/srv/herdr-remote",
      "project": "herdr-remote",
      "host": "buildbox",
      "workspace_id": "workspace-2",
      "workspace_name": "Relay",
      "tab_id": "tab-4",
      "tab_name": "API",
      "activity_title": "Run focused tests"
    },
    {
      "pane_id": "pane-8",
      "agent": "claude",
      "label": "docs pass",
      "status": "idle",
      "attention_state": "done",
      "completion_seq": 12,
      "cwd": "/srv/herdr-remote",
      "project": "herdr-remote",
      "host": "buildbox",
      "workspace_id": "workspace-2",
      "workspace_name": "Relay",
      "tab_id": "tab-5",
      "tab_name": "Docs"
    }
  ],
  "hosts": [{
    "host_id": "buildbox",
    "display_name": "Build box",
    "online": true,
    "status": "ready",
    "ssh_reachable": true,
    "herdr_ready": true,
    "active_agent_count": 2,
    "capabilities": {"wake": false, "shutdown": false},
    "harnesses": []
  }],
  "operations": []
}
```

This frame is fan-out: it is broadcast to every connected WebSocket.

### `catalogs`

The relay discovers configured harnesses independently of host polling. A
complete `agents` frame includes `catalogs` and `catalog_status`; a manual
`catalog_refresh` also produces this point-in-time frame. Catalog rows are
keyed by `host_id` plus `harness_id`, and contain only public display data,
exact model IDs, and friendly labels.

Each catalog includes `available`, `disabled`, `version`, `models`, `stale`,
`last_success_at`, `age_ms`, and a safe `error`. The `models` list always
contains the no-argument `default` choice for a healthy harness. OpenCode and
Codex use fixed machine-readable model adapters; Claude uses configured aliases
until it exposes stable discovery. Catalogs are refreshed at relay startup, at
most once every 24 hours, and by the typed `catalog_refresh` command. A host
seen going from `offline` or `herdr_unavailable` to `ready` — after a
`wake_host` or on its own — re-reads its catalog when any row is stale or
missing, at most once per host every five minutes; the result is broadcast as
a `catalogs` frame. A
transient failure retains the last-successful models and marks the row stale;
removed, disabled, or permanently missing harnesses have no selectable models.

```json
{
  "type": "catalogs",
  "catalog_status": {"state": "success", "last_refresh_at": 1700000000000, "next_refresh_at": 1700086400000, "error": null},
  "catalogs": [{
    "host_id": "buildbox", "harness_id": "opencode", "display_name": "OpenCode",
    "available": true, "disabled": false, "version": "1.2.3",
    "models": [{"id": "default", "label": "Default", "available": true}, {"id": "openai/gpt-5", "label": "GPT-5", "available": true}],
    "stale": false, "last_success_at": 1700000000000, "age_ms": 0, "error": null
  }]
}
```

The manual request is `{"type":"catalog_refresh","request_id":"req-catalog-1","host_id":"buildbox"}`;
`host_id` is optional and scopes discovery to one configured host.

### `projects`

The relay owns saved project metadata in a versioned SQLite database. A project is
identified by the host ID plus its canonical path; `project_id` is an opaque relay
identifier so clients never construct identities. `label` is editable, `archived`
is a non-destructive removal flag, and `last_launch_at` is epoch milliseconds or
`null`. Configuration changes set `available` to false and preserve the row with a
safe `unavailable_reason`; reconciliation never removes a row or its directory.

The `agents` frame carries these same two arrays when available:

```json
{
  "projects": [{
    "project_id": "0123456789abcdef0123456789abcdef",
    "host_id": "buildbox",
    "root_id": "root_95e8a4520dc48f2eacf6583c",
    "label": "Herdr relay",
    "path": "/srv/projects/herdr-relay",
    "canonical_path": "/srv/projects/herdr-relay",
    "archived": false,
    "available": true,
    "unavailable_reason": null,
    "last_launch_at": 1700000000000
  }],
  "project_roots": [{"host_id": "buildbox", "root_id": "root_95e8a4520dc48f2eacf6583c", "label": "projects"}]
}
```

`projects` is also sent after a project mutation and as the point-to-point result
of `project_list`. Root labels and opaque IDs are public; configured absolute root
paths, SSH targets, wrappers, and power data are not included in `project_roots`.

### `operations` and `operation`

`start_session` is owned by the relay after acknowledgement. The `operations`
array in each `agents` snapshot contains every non-terminal start operation plus
the 32 most recently updated terminal operations. This bounded recovery history
lets a client reconnecting after completion render the terminal result without
retaining an unbounded UI list. The relay also broadcasts an `operation` frame for
each transition, including the terminal `started`, `failed`, or `cancelled` state.
Terminal rows remain in SQLite for request-id replay and retry lineage.

Operation records contain only public IDs, the bounded harness/model selection,
the deterministic Herdr agent name, a stage, an optional session ID, and a
sanitized error. `revision` starts at zero when the row is queued and increments
for every state transition; clients must use it as the operation ordering key.
`attempt` starts at one, and `retry_of_operation_id` links later attempts to the
failed or cancelled source. They never contain SSH targets, command output, or
filesystem paths.

```json
{
  "type": "operation",
  "operation": {
    "operation_id": "op-1",
    "request_id": "req-start-1",
    "host_id": "buildbox",
    "project_id": "0123456789abcdef0123456789abcdef",
    "harness": "claude",
    "model": "default",
    "agent_name": "herdr-mobile-op-1",
    "stage": "starting_agent",
    "session_id": null,
    "error_code": null,
    "error_message": null,
    "created_at": 1700000000000,
    "updated_at": 1700000000100,
    "revision": 4,
    "retry_of_operation_id": null,
    "attempt": 1
  }
}
```

### `folder_entries`

`project_browse` accepts only a configured `host_id`, opaque `root_id`, and an
array of individual relative `path` components. An absolute path, slash-bearing
component, dot component, NUL, symlink, or traversal escape is rejected. The relay
opens each component relative to a directory descriptor with no-follow semantics,
checks containment after the open, and lists one level only. Remote hosts run the
same fixed helper over SSH; client text is JSON input, never shell text.

```json
{
  "type": "folder_entries",
  "request_id": "req-browse-1",
  "host_id": "buildbox",
  "root_id": "root_95e8a4520dc48f2eacf6583c",
  "path": ["herdr-relay"],
  "canonical_path": "/srv/projects/herdr-relay",
  "entries": [{"name": "app", "kind": "directory"}]
}
```

`project_create` takes the same parent descriptor plus one child `name`; the name
is never appended to `path`. It creates one empty directory and registers it only
after re-verifying descriptor containment. `project_save` records metadata only
after the host helper verifies an existing directory. `project_rename`,
`project_remove`, and `project_restore` take an opaque `project_id`; remove only
archives metadata and never deletes, moves, or empties the directory. All seven
operations require a request ID and return a typed `command_ack`, `command_error`,
`projects`, or `folder_entries` frame.

### `blocked`

Reports that a pane needs a response. Poll and `agent_event` paths broadcast a
full frame. A `read_pane` request sends the same dialog metadata as a broadcast
frame when the pane is blocked, including the public host, agent, and project
identity.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"blocked"`. |
| `pane_id` | string | Required | Blocked pane identifier within `host_id`. |
| `host_id` | string | Required | Configured host identity used with `pane_id`. |
| `agent` | string | Required | Agent name; may be empty for an event. |
| `project` | string | Required | Project name; may be empty for an event. |
| `host` | string | Required | Host name or ID; event frames default to `"local"`. |
| `prompt` | string | Required | The question to show above the answers, at most 500 characters. For a numbered menu, the [question block](#dialog-identity) above its first option row, without the rows themselves; for an [OpenCode question](#opencode-questions), the text above its rows; otherwise the end of the pane content. A longer text loses its beginning and starts with `…`. Relays before 0.9.8 send the first 500 characters of the pane content. |
| `options` | array of strings | Required | Detected choices, or the default tool choices when detection fails; retained for legacy clients. |
| `choices` | array of strings | Required | Exact detected choices bound to this dialog revision; empty when the relay cannot verify selectable choices. |
| `dialog_id` | string | Required | Stable identity while this question and choice set remain unchanged; see [Dialog identity](#dialog-identity). |
| `revision` | integer | Required | Monotonically increasing dialog revision for this pane. |
| `raw_input_allowed` | boolean | Required | Whether `respond_dialog` also takes text that is not one of `choices`. `true` only for a Claude Code question offering a `N. Type something.` row with its `Enter to select` footer line on screen, and for an [OpenCode question](#opencode-questions) offering a `N. Type your own answer` row; see [Free-text answers](#free-text-answers). A question first seen without its footer is re-sent with `true` once the footer is drawn; the flag is never withdrawn from a standing dialog. Otherwise `false`, and clients must use a listed choice. |
| `multi_select` | boolean | Optional | `true` when the question takes several answers; see [Questions with several answers](#questions-with-several-answers). Absent otherwise, and from relays before 0.9.10. |
| `checked` | array of strings | With `multi_select` | The `choices` that are ticked on the pane now, in their order. Changes without a new `dialog_id` or `revision`. |
| `workspace_id` | string | Optional | Workspace identifier reported by Herdr for this pane. |
| `workspace_name` | string | Optional | Workspace label reported by Herdr. |
| `tab_id` | string | Optional | Tab identifier reported by Herdr for this pane. |
| `tab_name` | string | Optional | Tab label reported by Herdr. |

```json
{
  "type": "blocked",
  "pane_id": "pane-7",
  "host_id": "buildbox",
  "agent": "claude",
  "project": "herdr-remote",
  "host": "buildbox",
  "prompt": "Do you want to proceed?",
  "options": ["1. Yes", "2. No"],
  "choices": ["1. Yes", "2. No"],
  "dialog_id": "dlg-d131846055fd02eba10d9bd",
  "revision": 1,
  "raw_input_allowed": false
}
```

Poll and event forms are fan-out. The reduced form produced by `read_pane` is
point-to-point to the requesting WebSocket.

A Claude Code question that takes free text sets `raw_input_allowed`
(`contract/native/blocked_raw_input.json`):

```json
{
  "type": "blocked",
  "pane_id": "pane-7",
  "host_id": "buildbox",
  "choices": ["1. Red a warm color", "2. Blue a cool color", "3. Type something.", "4. Chat about this"],
  "dialog_id": "dlg-d97e6addf7d5b33fcb21b5b0",
  "revision": 1,
  "raw_input_allowed": true
}
```

#### OpenCode questions

OpenCode draws a question as a block with a heavy `┃` border that ends in a key
hint line. The relay reads that block alone: a sidebar beside it, the title and
the row of tabs are neither question nor choices. `choices` are its numbered
rows, each joined with its description. A page of several questions is one
dialog per question; the review page that ends it offers `Submit answers`.

- A row is answered by sending its digit, without an Enter: the digit already
  answers, and an Enter would answer the question that follows.
- A question that takes several answers is answered as a whole; see
  [Questions with several answers](#questions-with-several-answers).
- A page without rows (a text field, a link to open) has empty `choices`.

How many lines a client asks `read_pane` for does not change the dialog: the
relay reads the question separately, always the same way.

#### Questions with several answers

A question whose rows are checkboxes, asked by Claude Code or OpenCode, carries
`multi_select` and `checked` (`contract/native/blocked_multi_select.json`):

```json
{
  "type": "blocked",
  "pane_id": "pane-7",
  "host_id": "buildbox",
  "prompt": "Which checks should run?",
  "options": ["1. [ ] Unit fast", "2. [✓] Lint style only", "3. [ ] Fixtures goldens", "Submit answers"],
  "choices": ["1. [ ] Unit fast", "2. [ ] Lint style only", "3. [ ] Fixtures goldens"],
  "multi_select": true,
  "checked": ["2. [ ] Lint style only"],
  "dialog_id": "dlg-dc692423ff93e867ccf434e9",
  "revision": 1,
  "raw_input_allowed": true
}
```

- `choices` are the rows, always with an empty box, so a row keeps its name
  whether it is ticked or not. A client draws its own checkbox and leaves the
  `N. [ ]` out of the label.
- `checked` says which of them the pane shows ticked. Somebody at the keyboard
  can change it; the relay then broadcasts the frame again with the same
  `dialog_id` and `revision`. That is no new question, and a client must not
  announce it as one.
- The row that takes a typed answer is not in `choices` while it is empty;
  `raw_input_allowed` stands for it. Once it holds text it is a row like the
  others, and `raw_input_allowed` is `false`.
- [`respond_dialog`](#respond_dialog) takes every answer at once, in its
  `choices`. Several questions on one page are one dialog each, in turn; the
  page that reviews them is a dialog of its own, except for a single OpenCode
  question, whose review the relay confirms itself.
- `options` serve the legacy `respond`: a row with its current mark, which is
  toggled, and `Submit answers`, which submits what is ticked. Toggling keeps
  the dialog open and re-sends the frame. Any other text is ignored.

#### Numbered menus

A numbered menu is offered whole, as the last complete `1`..`N` run of two or
more rows on screen:

- A row is a number followed by `.` or `)`, optionally after a cursor marker
  (`❯`, `>`, `›`, `»`, `▶`, `●`). A `N)` row is offered as `N. label`.
- A row drawn inside a box (`│` on its left, and on its right when it fits) is
  read without its borders, so a boxed menu offers what the same menu offers
  unboxed, once one of its rows carries a cursor marker; a boxed run with no
  cursor is numbered text, not a menu. A line with a `│` between its borders
  is a table row, not a box row, and is read as it stands.
- A line indented deeper than the row's number continues its label: a wrapped
  option, or a question's description under its answer, joins the label with
  one space.
- A horizontal rule inside the run is stepped over (Claude Code draws one
  between a question's answers and the rows it always appends). Any other line
  at or left of the numbers, such as the footer, ends the run.
- A numbered list printed above the menu is shadowed by it: the last run wins.

#### Dialog identity

`dialog_id` and `revision` identify the question a pane is asking, not the
screen it is drawn on. A TUI keeps redrawing while it waits — a spinner frame,
an elapsed timer, a banner, a rotating tip, the cursor moving between options —
and none of that makes a new dialog. Nor do the checkboxes of a [question with
several answers](#questions-with-several-answers), or the text typed into one
of its rows. Identity is the host, the pane, the
**question block** and `choices`:

- The block ends at the last line that offers one of `choices`, and reaches up
  to the nearest horizontal rule or box edge, two consecutive blank lines, or
  16 lines above the menu's first option row, whichever is closest. A rule
  drawn inside the menu — one with an option line directly above it — does
  not end the block. Lines below the last option (footer hints) are not part
  of it.
- Lines are read without their box borders, as menu rows are, so the edge
  of a box around the question ends the block.
- Within the block, indentation, cursor markers (`❯`, `›`, `>`, and `●` before
  a number), blank lines, UI chrome, and `Tip:` lines are ignored.
- A prompt with no line offering a choice — a pushed event, a bare question, or
  a one-letter `y`/`n` choice set, which never anchors a block — is identified
  by all of its text.

So a changed question, command, or option set is a new `dialog_id` and the next
`revision`; a redraw of the same one is not, and a `respond_dialog` built from
an earlier capture of it is still accepted. The `prompt` field is display text:
it keeps the text the dialog was first seen with, so a redraw leaves every
field of the frame unchanged and the poll loop does not re-send it.

Blocked and `pane_content` frames carry the same known `workspace_id`,
`workspace_name`, `tab_id`, and `tab_name` fields. `pane_content` also carries
`activity_title` only while the pane is working. A pushed event that lacks
metadata retains metadata already learned for that host-qualified pane; it
never derives a name from cwd, project, pane order, or SSH routing.

### `pane_content`

Returns recent terminal text, structured transcript blocks, or both. A
`read_pane` response always has `content` and includes `output_blocks` when the
relay can correlate a Claude, Codex or OpenCode transcript or explicitly clear
an OpenCode window. `subscribe_pane` and live
subscription updates contain `output_blocks` without `content`.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"pane_content"`. |
| `pane_id` | string | Required | Pane whose content is represented within `host_id`. |
| `host_id` | string | Required | Configured host identity used with `pane_id`. |
| `host_read_ms` | integer | Optional | Wall duration in milliseconds of the terminal read, including worker scheduling. |
| `source_generation` | string | Optional | Opaque token for the source and first block of a nonempty live window. |
| `content` | string | `read_pane` responses only | Output of `herdr pane read`. |
| `output_blocks` | array of output block objects | Optional | At most the requested bounded page of structured Claude, Codex or OpenCode transcript blocks. |
| `output_total` | integer | Optional | Number of parsed blocks available to the current bounded history window. |
| `output_has_more` | boolean | Optional | Whether older blocks can be requested with `before`. |
| `output_next_cursor` | string | Optional | ID of the oldest block in this page; send it as `before` to fetch older blocks. |
| `output_truncated` | boolean | Optional | The transcript source exceeded the configured history byte window. |
| `attention_state` | string | Optional | Additive explicit attention state: `"working"`, `"waiting"`, `"done"`, or `"idle"`. `"waiting"` means the agent is waiting on the user. An `idle` agent is `"done"` while herdr reports a `completion_seq` for it and `"idle"` while it reports none. A host on herdr older than 0.9.2 reports no counters; there an idle agent that was working or blocked at the previous poll is `"done"` until it leaves idle. Unknown statuses are omitted rather than guessed. |
| `updated_at` | integer | Optional | Additive epoch milliseconds when this pane's status or output revision last changed. |
| `output_revision` | integer | Optional | Additive monotonic per-pane output revision reported by `herdr`; omitted when unavailable or invalid. |
| `completion_seq` | integer | Optional | Additive non-negative counter herdr sets while an agent is idle after finishing work: the pane's state-change sequence at that idle transition. Omitted while the agent works, is blocked, or sits in an idle that completed nothing. A new value means a new finished turn; it is not a running total and restarts from zero when herdr restarts, so compare it for change, not for order. A partial event agent carries the last polled value. |
| `workspace_id` | string | Optional | Workspace identifier reported by Herdr for this pane. |
| `workspace_name` | string | Optional | Workspace label reported by Herdr. |
| `tab_id` | string | Optional | Tab identifier reported by Herdr for this pane. |
| `tab_name` | string | Optional | Tab label reported by Herdr. |
| `activity_title` | string | Optional | Bounded current activity title, present only while working and only when Herdr supplied one. |

These optional fields have the same values as the latest `agents` entry for the
pane. They are omitted rather than set to `null` when the relay cannot determine
them.

Every output block has `id` and `kind`. Fields after those depend on `kind`.

| Block field | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `id` | string | Required | Stable ID derived from the provider message and content/tool identifier when available; legacy `b0`/`o0` fallback otherwise. |
| `kind` | string | Required | `"assistant_text"`, `"status"`, `"tool"`, or `"diff"`. |
| `markdown` | string | `assistant_text` and `diff` | Assistant response text or bounded unified diff content. |
| `label` | string | `status`, `tool`, and `diff` | Status source such as `"You"` or `"Thought"`, tool name, or edit tool name. |
| `text` | string | `status`, `tool`, and `diff` | Status text, one-line tool summary, or edited path. |
| `role` | string | Optional | Provider role: `user`, `assistant`, `tool`, or `reasoning`. |
| `message_id` | string | Optional | Provider message identity, used by native clients to group blocks into turns. |
| `turn_id` | string | Optional | Coarser provider turn/request identity. |
| `timestamp` | integer | Optional | Provider event time as epoch milliseconds. |
| `result` | string | Optional | Bounded folded tool-result text. For OpenCode, only an explicit completion or failure produces a result. An empty string can indicate a successful call without text. |
| `result_truncated` | boolean | Optional | Tool text exceeded the preview limit (4,000 characters per OpenCode call, with 64 KiB of JSON-escaped preview text shared across the newest results). An empty result with this flag set means the preview did not fit. The budget is applied before pagination, so older calls can lose their preview as more results arrive. |
| `error` | boolean | Optional | An explicit tool failure, even when there is no result text. |
| `diff_revision` | string | Optional | Stable identity for the file-edit diff rendering. |
| `diff_clipped` | boolean | Optional | The diff body was clipped by the relay's block budget. |

```json
{
  "type": "pane_content",
  "pane_id": "pane-7",
  "content": "Running tests...",
  "output_blocks": [
    {"id": "b0", "kind": "status", "label": "You", "text": "Run tests"},
    {"id": "b1", "kind": "tool", "label": "Bash", "text": "pytest"},
    {"id": "b2", "kind": "assistant_text", "markdown": "All tests pass."}
  ]
}
```

This frame is point-to-point. Live updates are sent only to WebSockets that
subscribed to that `pane_id`, and only when the transcript signature changes.
Internal Herdr session references are never exposed. The relay binds them to the
pane harness, validates Claude and Codex session UUIDs, constrains explicit
transcript paths and Codex rollouts to the configured store root, and returns no
blocks when a supplied reference is invalid or its session cannot be found.
Codex and OpenCode require an exact session ID. A new OpenCode pane can send
terminal content before its first prompt. An absent or invalid OpenCode ID,
a confirmed missing session row or a session without messages produces
`output_blocks: []`. Clients should clear the previous live window and show
terminal content. On an unchanged route, a failed store read omits the field and preserves
the window. When the same socket last received nonempty OpenCode blocks on a
superseded route, a failed live lookup sends an empty window once to clear
that display. This applies to live reads and subscriptions, never to older pages.
Existing subscribers receive structured blocks as messages become available.
Only Claude can use an unambiguous working directory when no reference was supplied.

### `command_ack`

Acknowledges a successful `start_session`, `cancel_start`, `terminate_session`, `wake_host`,
`shutdown_host`, `project_create`, `project_save`, `project_rename`, `project_remove`, or
`project_restore` request, a delivered `send_prompt`, or a delivered `send_keys` or
`send_text` that carried a `request_id`. The frame is point-to-point. Responses are cached
by non-empty `request_id`; repeating a cached ID returns the cached frame before
the new frame's `type` is considered.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"command_ack"`. |
| `request_id` | string | Required | ID copied from the command. |
| `result` | object | Required | Command-specific result. |
| `result.host_id` | string | Launch, wake, shutdown, and terminal input acknowledgements | Host ID from the command; for terminal input, the host the pane resolved to. |
| `result.pane_id` | string | Terminal input acknowledgements | Pane the input was delivered to. |
| `result.output` | string | Terminate acknowledgement | Standard output from `herdr pane close`, stripped. |
| `result.created` | boolean | Create acknowledgement | `true` for the first completion; `false` for durable replay after reconnect. |
| `result.project` | object | Project acknowledgements | Relay-owned saved-project record, including its opaque ID. |

Launch acknowledgement:

```json
{
  "type": "command_ack",
  "request_id": "req-launch-17",
  "result": {"host_id": "buildbox"}
}
```

Start acknowledgement:

```json
{
  "type": "command_ack",
  "request_id": "req-start-1",
  "result": {"operation": {
    "operation_id": "op-1",
    "request_id": "req-start-1",
    "host_id": "buildbox",
    "project_id": "0123456789abcdef0123456789abcdef",
    "harness": "claude",
    "model": "default",
    "agent_name": "herdr-mobile-op-1",
    "stage": "queued",
    "session_id": null,
    "error_code": null,
    "error_message": null,
    "created_at": 1700000000000,
    "updated_at": 1700000000000
  }}
}
```

Terminate acknowledgement:

```json
{
  "type": "command_ack",
  "request_id": "req-stop-18",
  "result": {"output": "pane closed"}
}
```

Wake acknowledgement:

```json
{
  "type": "command_ack",
  "request_id": "req-wake-19",
  "result": {"host_id": "buildbox"}
}
```

Shutdown acknowledgement:

```json
{
  "type": "command_ack",
  "request_id": "req-poweroff-20",
  "result": {"host_id": "buildbox"}
}
```

Key acknowledgement (`send_keys` or `send_text` with a `request_id`):

```json
{
  "type": "command_ack",
  "request_id": "req-keys-1",
  "result": {"host_id": "buildbox", "pane_id": "pane-7"}
}
```

### `command_error`

Rejects one of the session, host, or project commands, a `send_prompt`, or a
`send_keys` or `send_text` that carried a `request_id`. It is point-to-point and is
cached under a truthy incoming `request_id` in the same way as `command_ack`.
For `INVALID_REQUEST`, the response's `request_id` is `null`. A missing or empty
incoming ID is not cached; a truthy non-string incoming ID can still cause this
response to be cached under that original value.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"command_error"`. |
| `request_id` | string or null | Required | Command ID, or `null` when it was missing or invalid. |
| `code` | string | Required | Machine-readable code listed in [Error codes](#error-codes). |
| `message` | string | Required | Exact human-readable error string. |

```json
{
  "type": "command_error",
  "request_id": "req-stale",
  "code": "STALE_SESSION",
  "message": "Session is no longer active"
}
```

### `error`

Reports validation failures for pane operations and `create_tab`. It is
point-to-point and is not correlated with `request_id`. A `send_keys` or
`send_text` that carries a `request_id` is answered with `command_error`
instead. `create_tab` keeps this frame only for a missing `workspace_id`; its
host and Herdr failures are `command_error` (see [`create_tab`](#create_tab)).

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"error"`. |
| `message` | string | Required | One of the literal validation messages below. |

| Message | Trigger |
| --- | --- |
| `pane changed during read` | A pane disappeared or its transcript route changed during a read. Retry against the latest snapshot. |
| `unknown pane_id` | A pane command names a pane absent from the latest poll or supplies a wrong `host_id`. |
| `host_id required for ambiguous pane_id` | A legacy pane command omitted `host_id` while multiple current hosts expose that pane ID; the command is not sent to Herdr. |
| `response not in allowlist` | Normalized `respond.text` is not globally safe or detected for that pane. |
| `keys contain disallowed values` | At least one `send_keys.keys` value fails the key allowlist. |
| `text empty or too long` | `send_text.text` is empty or longer than 1,000 characters. |
| `workspace_id required` | `create_tab.workspace_id` is absent, empty, or not a Herdr id (see [`agents`](#agents)). |
| `rate limited, slow down` | The connection exceeded its [rate limit](#rate-limiting) on a pane command. The command did not run. |

```json
{
  "type": "error",
  "message": "unknown pane_id"
}
```

### `tab_created`

Acknowledges a `create_tab` request once `herdr tab create` exited
successfully on the named host. A failed create is a `command_error` instead.
This frame is point-to-point.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"tab_created"`. |
| `ok` | boolean | Required | Always `true`. |
| `workspace_id` | string | Required | The request's `workspace_id`. |
| `host_id` | string | Optional | The request's `host_id`; absent when the request had none. |
| `request_id` | string | Optional | The request's `request_id`; absent when the request had none. |

```json
{
  "type": "tab_created",
  "ok": true,
  "workspace_id": "workspace-2",
  "host_id": "buildbox",
  "request_id": "req-tab-1"
}
```

### `push_subscribed`

Acknowledges `push_subscribe`, including when the subscription is absent or was
already stored. This frame is point-to-point.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"push_subscribed"`. |
| `ok` | boolean | Required | Always `true`. |

```json
{"type": "push_subscribed", "ok": true}
```

### `push_unsubscribed`

Acknowledges `push_unsubscribe`, including when the subscription is absent or
was not stored. This frame is point-to-point.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"push_unsubscribed"`. |
| `ok` | boolean | Required | Always `true`. |

```json
{"type": "push_unsubscribed", "ok": true}
```

## Client To Server

### `start_session`

Starts a saved project as a durable, idempotent operation, and is the only way
to start an agent. Revision 3 retired `launch_session`, which started an agent
immediately from a server-configured preset; a client that still sends it gets
no response beyond the relay ignoring an unknown command. The typed host,
project, harness, and model selection are supplied directly. `model` is optional
and defaults to `default`; clients send model IDs, never command text.

The request is acknowledged as soon as the operation is persisted. The relay
then checks for the operation's deterministic Herdr name before starting a
client. A repeated `request_id` returns the same operation. A retry sends only
`retry_of_operation_id` and the next `attempt`; the relay derives the original
selection, deduplicates the source/attempt pair, and records the lineage. On
relay restart, non-terminal rows are resumed and the same name is checked before
another start is attempted. The operation becomes `started` only after the named
pane is observable.

```json
{
  "type": "start_session",
  "request_id": "req-start-1",
  "project_id": "0123456789abcdef0123456789abcdef",
  "host_id": "buildbox",
  "harness": "claude",
  "model": "default"
}
```

Retry example:

```json
{
  "type": "start_session",
  "request_id": "req-retry-2",
  "retry_of_operation_id": "op-1",
  "attempt": 2
}
```

### `cancel_start`

Cancels an active durable start operation. The request is idempotent: cancelling
an already terminal operation returns its terminal record, while a worker that is
currently probing or launching observes the cancellation and terminates its
active local SSH subprocess. Cancellation never powers the host off, so a host
that was woken remains on.

```json
{
  "type": "cancel_start",
  "request_id": "req-cancel-2",
  "operation_id": "op-1"
}
```

### `project_list`

Returns a searchable `projects` frame. `query` is optional, literal, and bounded
to 128 characters; matching is against the editable label and canonical path.

```json
{"type":"project_list","request_id":"req-project-list-1","query":"relay"}
```

### `project_browse`

Lists one directory level below an opaque configured root. `path` is an array of
individual names, not a path string. The request is rejected if any component is
absolute, empty, dot-like, contains a separator or NUL, is a symlink, or leaves
the root under a concurrent filesystem change.

```json
{
  "type": "project_browse",
  "request_id": "req-browse-1",
  "host_id": "buildbox",
  "root_id": "root_95e8a4520dc48f2eacf6583c",
  "path": ["herdr-relay"]
}
```

### `project_save`

Verifies a directory with `project_browse` semantics and saves its canonical
host-scoped identity. An omitted label defaults to the selected folder name.

```json
{
  "type": "project_save",
  "request_id": "req-save-1",
  "host_id": "buildbox",
  "root_id": "root_95e8a4520dc48f2eacf6583c",
  "path": ["herdr-relay"],
  "label": "Herdr relay"
}
```

### `project_create`

Creates exactly one empty child below the selected allowlisted parent and saves
it as a project. `name` is a single field and is never joined into `path` by the
client. Empty or dot names, separators, controls, surrounding whitespace,
trailing dots, `<>:"|?*`, Windows-reserved stems, and names over 255 UTF-8 bytes
are rejected. `mkdir` is descriptor-relative and atomic; the helper re-opens the
new child with no-follow semantics and re-checks containment after creation.

The request ID is also stored in SQLite. Replaying a completed request after a
reconnect returns the same project with `created: false`; a concurrent duplicate
returns `REQUEST_IN_FLIGHT`.

```json
{
  "type": "project_create",
  "request_id": "req-create-1",
  "host_id": "buildbox",
  "root_id": "root_95e8a4520dc48f2eacf6583c",
  "path": [],
  "name": "new-service",
  "label": "New service"
}
```

### `project_rename`, `project_remove`, and `project_restore`

Each takes `request_id` and an opaque `project_id`; rename also takes a bounded,
non-empty `label`. Remove archives metadata only. Restore clears that archive
flag even when the project is currently unavailable because configuration changed.
The next `projects` frame carries the resulting state.

```json
{"type":"project_rename","request_id":"req-rename-1","project_id":"0123456789abcdef0123456789abcdef","label":"Relay"}
{"type":"project_remove","request_id":"req-remove-1","project_id":"0123456789abcdef0123456789abcdef"}
{"type":"project_restore","request_id":"req-restore-1","project_id":"0123456789abcdef0123456789abcdef"}
```

### `terminate_session`

Closes the pane mapped to an active native session key. The relay derives that
key as `legacy:<host_id>:<pane_id>` from the latest poll, so it inherits
`pane_id`'s instability: the key is not itself on the wire, so a client composes
it from the `host` and `pane_id` of the current snapshot rather than remembering
a key from an earlier one. The `legacy:` prefix is a fossil of the deleted v1 split and
carries no meaning; it stays on the wire only because renaming it would break
clients for nothing.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"terminate_session"`. |
| `request_id` | string | Required | Non-empty idempotency and response-correlation key. |
| `session_id` | string | Required | Current `legacy:<host_id>:<pane_id>` lookup key. |
| `confirmation_nonce` | string | Required | Any non-empty string; the relay checks presence but does not otherwise interpret it. |

```json
{
  "type": "terminate_session",
  "request_id": "req-stop-18",
  "session_id": "legacy:buildbox:pane-7",
  "confirmation_nonce": "confirm-stop-18"
}
```

### `wake_host`

Runs the relay's fixed Wake-on-LAN command for a configured host whose public
`capabilities.wake` value is true.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"wake_host"`. |
| `request_id` | string | Required | Non-empty idempotency and response-correlation key. |
| `host_id` | string | Required | Must name a configured host with wake capability. |

```json
{
  "type": "wake_host",
  "request_id": "req-wake-19",
  "host_id": "buildbox"
}
```

### `shutdown_host`

Runs the fixed remote command `sudo -n systemctl poweroff` for a configured host
with shutdown capability. The host must have a private SSH target.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"shutdown_host"`. |
| `request_id` | string | Required | Non-empty idempotency and response-correlation key. |
| `host_id` | string | Required | Must name a configured host with shutdown capability. |
| `confirmation_nonce` | string | Required | Any non-empty string; the relay checks presence but does not otherwise interpret it. |

```json
{
  "type": "shutdown_host",
  "request_id": "req-poweroff-20",
  "host_id": "buildbox",
  "confirmation_nonce": "confirm-poweroff-20"
}
```

### `respond`

Selects a response to a blocked agent prompt.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"respond"`. |
| `pane_id` | string | Required | Must identify a pane from the latest poll within `host_id`. |
| `host_id` | string | Required for new clients | Configured host identity. Omit only for an unambiguous legacy pane ID. |
| `text` | string | Required in practice | Response label. Missing input defaults to an empty string and fails the allowlist. |

The relay strips surrounding whitespace and lowercases `text` for validation.
It accepts globally safe responses or choices detected for that pane. The
global literal allowlist is `y`, `n`, `a`, `yes`, `no`, `trust`,
`yes, single permission`, `trust, always allow`, `no (tab to edit)`,
`approve all pending`, `configure individually`, and
`exit (cancel subagents)`. Detected option labels are also accepted. The relay
maps some accepted labels to key presses or shorter text before sending them.

```json
{
  "type": "respond",
  "pane_id": "pane-7",
  "text": "1. Yes"
}
```

### `send_prompt`

Submits free-form text to an agent through Herdr's `agent prompt` operation.
This is the native client's retry-safe alternative to sending `send_text` and
`send_keys Enter` as two separate frames. It does not expose a shell command to
the client and does not append a newline itself; Herdr owns submission.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"send_prompt"`. |
| `request_id` | string | Required | 1–128 characters matching `[A-Za-z0-9._:-]+`; used for response correlation and replay. |
| `pane_id` | string | Required | Must identify a pane from the latest poll within `host_id`. |
| `host_id` | string | Required for new clients | Configured host identity. Omit only for an unambiguous legacy pane ID. |
| `text` | string | Required | Non-empty text of at most `server_info.max_prompt_chars` (16,384) characters. Relays before 0.8.8 allow 1,000. |

The relay returns one point-to-point `command_ack` on success, or a
`command_error` on validation, host/pane, or Herdr failure. Both echo the
request ID when it is valid. Repeating a completed request ID on the same
connection replays the cached frame and never invokes Herdr again. The cache is
per connection, like the other typed commands. Reusing a request ID with
different command fields, including a different host/pane target, returns
`REQUEST_ID_REUSED` and never reaches Herdr.

When Herdr refuses the prompt, the relay names why:

- `AGENT_BLOCKED` — the agent is waiting on a dialog. Herdr refuses before
  typing anything, so the text was not delivered; answer the dialog
  (`respond_dialog`) and send the prompt again under a new request ID.
- `UNKNOWN_PANE` — Herdr found no agent in that pane, typically because it
  exited after the latest poll.
- `HERDR_FAILED` — anything else, including an unreachable host.

The limit is larger than `send_text`'s 1,000 because a prompt is one argument to
`herdr agent prompt`, not a paste. It is bounded by SSH: a remote host receives
the whole command as one shell string, which Linux caps at 131,072 bytes, and a
character can take 5 bytes once quoted. Text over the limit is refused with
`INVALID_REQUEST` `text empty or too long`.

```json
{
  "type": "send_prompt",
  "request_id": "req-prompt-1",
  "host_id": "buildbox",
  "pane_id": "pane-7",
  "text": "run the focused tests"
}
```

### `respond_dialog`

Answers a relay-owned blocked dialog. This is the acknowledged replacement for
the legacy `respond` command; `respond` remains available to older clients but
does not provide correlation or stale-dialog protection.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"respond_dialog"`. |
| `request_id` | string | Required | 1–128 characters matching `[A-Za-z0-9._:-]+`; used for acknowledgement and replay. |
| `pane_id` | string | Required | The pane named by the blocked frame. |
| `host_id` | string | Required for new clients | Configured host identity. Omit only for an unambiguous legacy pane ID. |
| `dialog_id` | string | Required | Must match the currently active blocked dialog. |
| `revision` | integer | Optional | When supplied, must match the dialog revision. |
| `text` | string | Required, except with `choices` | One of the choices in the current dialog revision, or free text when the dialog's `raw_input_allowed` is `true`. At most `server_info.max_prompt_chars` characters. |
| `choices` | array of strings | Required for `multi_select` | Every row that is to end up ticked; see [Several answers](#several-answers). Ignored for any other dialog. |

The relay accepts a response only while the pane is still blocked and the dialog
has not already been answered. A changed prompt or choice set creates a new
`dialog_id` and revision. A successful response is consumed atomically; a retry
with the same request ID replays its acknowledgement, while another request for
the consumed dialog receives `DIALOG_ALREADY_ANSWERED`. Stale or missing dialogs
return `STALE_DIALOG` or `DIALOG_NOT_ACTIVE`. Failed Herdr delivery does not
consume the dialog and returns `HERDR_FAILED`.

#### Free-text answers

When the dialog's `raw_input_allowed` is `true`, a `text` that is not one of
`choices` is typed into the question's `N. Type something.` field, or OpenCode's
`N. Type your own answer`. It must be
one line of printable characters — no newline and no control or escape
character — or it is refused with `RESPONSE_NOT_ALLOWED`, the same as any text
on a dialog whose flag is `false`.

That row is also one of `choices`, and answering with it is an ordinary listed choice: it opens the field empty and consumes the
dialog. A client should render that row as the entry point for a free-text
answer rather than as a button that submits.

The relay presses the row's digit to focus the field, sends the text, then
presses Enter, and acknowledges once all three succeed. While the field
already has focus a digit would be typed into it, so the relay leaves the
digit out; for the same reason a listed numbered choice answered while the
field has focus is preceded by an `Up` that moves off the field. Delivery
stops at the first failed step with `HERDR_FAILED` and the dialog stays
answerable; a retry does not press the digit again once it went through.

In Claude Code the typed text replaces the row's label on screen, so a question
left half-answered from the terminal redraws as a new dialog without the
free-text row and with `raw_input_allowed` `false`. An OpenCode question keeps
its dialog while text is typed into it.

```json
{
  "type": "respond_dialog",
  "request_id": "answer-7",
  "pane_id": "pane-7",
  "host_id": "buildbox",
  "dialog_id": "dlg-d131846055fd02eba10d9bd",
  "revision": 1,
  "text": "1. Yes"
}
```

#### Several answers

A dialog with `multi_select` is answered with `choices`: all of the dialog's
`choices` that are to end up ticked, whatever is ticked now. A row left out is
unticked. `text`, when the dialog's `raw_input_allowed` is `true`, is typed
into the row that takes one and is submitted beside them. At least one of the
two must hold an answer, and the rules for [free text](#free-text-answers)
apply to `text`.

```json
{
  "type": "respond_dialog",
  "request_id": "answer-8",
  "pane_id": "pane-7",
  "host_id": "buildbox",
  "dialog_id": "dlg-dc692423ff93e867ccf434e9",
  "revision": 1,
  "choices": ["1. [ ] Unit fast", "3. [ ] Fixtures goldens"],
  "text": "the slow ones at night"
}
```

The relay presses only the rows that have to change, reads the pane until it
shows exactly the wanted answer, submits it, and acknowledges once the question
has left the screen. This takes a second or two on a slow host, so a client
should wait longer for this answer than for others. When the pane does not come
to show the answer, nothing is submitted: the relay answers `HERDR_FAILED`, the
dialog stays answerable, and `checked` says what is ticked. Sending the same
answer again is safe.

### `agent_event`

Enqueues an agent status event. The event worker may fan out `blocked` and
partial `agents` frames. No acknowledgement is sent. The event carries no
completion counter: the partial `agents` frame takes `completion_seq` and
`attention_state` from the last poll.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"agent_event"`. |
| `pane_id` | string | Optional | Pane identifier. A non-empty value is required for either broadcast; an event whose `pane_id` is not a Herdr id is dropped. |
| `status` | string | Optional | Agent status; defaults to an empty string. `"blocked"` triggers a `blocked` frame. |
| `host` | string | Optional | Host label; defaults to `"local"`. |
| `prompt` | string | Optional | Fallback blocked prompt when the pane cannot be read locally or through a known remote; defaults to `"Agent is blocked"`. |
| `agent` | string | Optional | Agent name in emitted frames; defaults to an empty string. |
| `project` | string | Optional | Project name in emitted frames; defaults to an empty string. |
| `cwd` | string | Optional | Working directory in the partial `agents` frame; defaults to an empty string. |
| `workspace_id` | string | Optional | Herdr workspace identifier; emitted unchanged when it is a Herdr id, and dropped otherwise. |
| `workspace_name` | string | Optional | Herdr workspace label; whitespace-normalized and bounded to 160 characters, then omitted when empty, invalid, or when `workspace_id` is dropped. |
| `tab_id` | string | Optional | Herdr tab identifier; emitted unchanged when it is a Herdr id, and dropped otherwise. |
| `tab_name` | string | Optional | Herdr tab label; whitespace-normalized and bounded to 160 characters, then omitted when empty, invalid, or when `tab_id` is dropped. |
| `activity_title` | string | Optional | Current Herdr activity title; whitespace-normalized and bounded to 160 characters, and emitted only when `status` is `working`. |

Identity and display metadata is checked by the relay before it reaches any
frame. An identifier is never rewritten: one herdr could not have produced is
dropped, together with the label that names it. Display labels and titles are
whitespace-normalized and bounded to 160 characters. Missing metadata is
omitted. A title is working-only and is omitted for blocked, done,
idle, unknown, or empty statuses.

For a blocked event, the relay reads current pane content instead of `prompt`
when the pane maps to a remote or `host` is `"local"`.

```json
{
  "type": "agent_event",
  "pane_id": "pane-7",
  "host_id": "buildbox",
  "status": "blocked",
  "host": "buildbox",
  "agent": "claude",
  "project": "herdr-remote",
  "cwd": "/srv/herdr-remote",
  "prompt": "Approve this operation?"
}
```

### `connection_probe` and `connection_alive`

Only when the current handshake advertises `connection_probe: true`, a client
can send `{"type":"connection_probe"}` on a quiet connection. The relay
answers only that socket with `{"type":"connection_alive"}`. The probe uses
the host request rate limit but does no host work and wakes no poll. With
`priority_probe: true`, the receiver can answer a probe during a slow host
command. Send the compact form above, at most 256 bytes without a request ID.
Ordinary commands remain ordered. Read-ahead stops after eight queued messages
to bound memory, so a saturated socket may delay a reply. Without the priority
flag the probe is serialized behind earlier commands. Any inbound traffic
demonstrates liveness. A probe answer never acknowledges a command or
confirms dashboard, pane or transcript freshness.

### `refresh_dashboard`

Send only when this socket advertises `dashboard_resync: true`. The client sends
`{"type":"refresh_dashboard","request_id":"dashboard-1"}`. The relay wakes its
poll loop. The first complete `agents` snapshot from a poll started after the
request echoes its ID **to that client only**. Another pull supersedes the
previous one. A poll already in progress, a partial update, and other clients'
requests cannot confirm this refresh. Empty arrays retain their removal semantics.
Discovery waits for the first check of each host and for all hosts with
known panes. After SSH reports a host unreachable, polls retain its empty
offline entry while one background SSH check runs. Success wakes the poll
loop for fresh discovery before the host or any pane can become actionable.
A refresh therefore does not guarantee a new SSH attempt for a sleeping host.

The request expires on disconnect. A timeout may lead to one reconnect and
a fresh snapshot. Never replay a pending write to recover a read.

### `read_history` and `pane_history`

Use only with `history_only: true` and a matching `source_generation` from the
current window. Otherwise use legacy `read_pane` paging. Send a unique
`request_id`, `host_id`, `pane_id`, `before` (the first block ID), the token and
optional positive integer `block_limit` and `max_bytes`. The token binds the
host, pane, transcript source and cursor block, so an append can coexist with
the page. Budget-dependent tool previews do not participate in the anchor.
If a tail starts with an unpaired result the wider history read keeps that
result separate from its call at the boundary. It is not a durable history revision or a hash of the whole prefix.

A `pane_history` reply echoes those identities and carries `output_blocks`,
`output_total`, `output_has_more` and optionally `output_truncated`. When more
remains, use `output_next_cursor` and `next_source_generation` together for
the next request. The compact UTF-8 JSON block array, including delimiters, must fit
the smaller of the requested and configured page budgets. The envelope is extra.
The relay reads no terminal text or dialog and does not advance live signatures.
Clients must ignore unsolicited, mismatched and retired pages. A page is never
evidence of fresh terminal content.

Refusals use `command_error` and the request ID. `INVALID_CURSOR` means the
source changed or the anchor disappeared or changed. Fetch a fresh live window
before requesting more. `HISTORY_UNAVAILABLE` means the transcript could not
be read. `HISTORY_TOO_LARGE` means even one block does not fit. On an
explicit retry clients may use legacy `read_pane` paging with the same cursor,
which allows one oversized block. The common
`INVALID_REQUEST` and `RATE_LIMITED` errors apply as well. See the paired
`contract/native/read_history.json` and `contract/native/pane_history.json`
examples.

### `read_pane`

Cursor and limit syntax is checked even when the pane has no transcript.
A non-string cursor or a limit that cannot be parsed as an integer returns an
`error` frame without terminal content. An unknown, well-formed legacy cursor
returns an empty page.

Requests terminal output and, when available, structured blocks. The relay uses
the non-invasive `visible` source by default so automatic/mobile polling does
not make alternate-screen agents scroll. Clients that explicitly need a
history/recovery read may request `recent`.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"read_pane"`. |
| `pane_id` | string | Required | Must identify a pane from the latest poll. |
| `lines` | integer, or a string parseable as one | Optional | Line count for `herdr pane read --lines`. Defaults to `30`, floors at `1`, caps at `2000`. |
| `source` | string | Optional | Terminal source: `visible` (default, safe for live polling) or `recent` (explicit history/recovery). Other values receive an `error` response. |
| `before` | string | Optional | When present, return an older structured-output page ending before this block ID. |
| `block_limit` | integer | Optional | Maximum structured blocks in the page. Defaults to `200`, caps at `2000`. |
| `max_bytes` | integer | Optional | UTF-8 JSON byte budget for the structured page. Defaults to `65536`, capped by `HERDR_TRANSCRIPT_PAGE_MAX_BYTES`. |

Anything unparseable, zero, or negative falls back to the default instead of
reaching herdr, which reports a bad `--lines` as an error string on stdout with
exit code 0 — a client that sent `"lines": "abc"` used to get
`Error: Custom { kind: Other, error: "invalid value for --lines: abc" }`
delivered as `pane_content.content`. The relay requests `--source visible` by
default. A request with `source: "recent"` explicitly requests history/recovery
output. Both sources use the same line bound and terminal-chrome filtering.
Supplying `before`, `block_limit`, or `max_bytes` also makes the structured
output cursor-aware: the page is bounded by both block count and UTF-8 byte
budget, and `output_next_cursor` can be sent back as `before`.
An unknown or stale `before` cursor returns an empty page with
`output_has_more: false`; it never restarts at the newest page.

```json
{
  "type": "read_pane",
  "pane_id": "pane-7",
  "lines": 50
}
```

### `subscribe_pane`

Subscribes this WebSocket to structured transcript updates for one pane.
Subscribing replaces its previous pane subscription. If structured content is
already available, the relay sends it immediately.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"subscribe_pane"`. |
| `pane_id` | string | Required for an effect | Pane identifier from the latest poll with correlation metadata. |
| `host_id` | string | Required for new clients | Configured host identity. Omit only for an unambiguous legacy pane ID. |

An absent or unknown `pane_id` is silently ignored. There is no acknowledgement
other than a possible `pane_content` frame.

```json
{"type": "subscribe_pane", "pane_id": "pane-7"}
```

### `unsubscribe_pane`

Removes this WebSocket's current pane subscription and stream signature. It
does not read a `pane_id` and sends no acknowledgement.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"unsubscribe_pane"`. |

```json
{"type": "unsubscribe_pane"}
```

### `send_keys`

Sends an allowlisted key sequence to a current pane.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"send_keys"`. |
| `pane_id` | string | Required | Must identify a pane from the latest poll within `host_id`. |
| `host_id` | string | Required for new clients | Configured host identity. Omit only for an unambiguous legacy pane ID. |
| `keys` | array of strings | Optional | Key sequence; defaults to an empty array, which is accepted. With `request_id`, it must be a non-empty array. |
| `request_id` | string | Optional | 1–128 characters matching `[A-Za-z0-9._:-]+`. Opts into [acknowledged delivery](#acknowledged-delivery). |

The allowlist tracks the key grammar Herdr 0.8 accepts, so a key the relay
takes is a key the pane receives. Key *names* are matched
case-insensitively — `Enter`, `enter` and `ENTER` are one key. Literals are
not: a single character is delivered as that character, and `C-c` is accepted
only in that spelling.

| Form | Accepted values |
| --- | --- |
| Named keys | `Enter`, `Return`, `Tab`, `Escape`, `Esc`, `Space`, `Backspace`, `BS`, `Up`, `Down`, `Left`, `Right` |
| Characters | `y`, `n`, `a`, and the strings `0` through `9` |
| Function keys | `F1` through `F12` |
| Modifier chords | One or two distinct modifiers from `ctrl` and `shift`, joined by `+` to a letter, a digit, a named key, or a function key — `ctrl+c`, `Ctrl+D`, `shift+Tab`, `ctrl+shift+c`, `ctrl+F5` |
| Legacy chord | `C-c` exactly, the one `-` chord Herdr recognises. Prefer `ctrl+c`. |
| Navigation keys | `Home`, `End`, `PageUp`, `PageDown` |

Any other value rejects the whole frame, raw escape sequences included. The
relay is deliberately narrower than Herdr: Herdr also accepts `alt+` and
`meta+` chords, `F0` through `F255`, uppercase `Y`/`N`/`A`, and `c-c`
alongside `C-c` — the relay accepts none of those. A modifier cannot be
applied to a navigation key either: `ctrl+Home` is rejected, and so is
`Home` as a name, because Herdr 0.8 has no name for it at all.

Herdr 0.8 has no key name for the four navigation keys, so the relay sends
them as the xterm CSI sequence instead — `Home` as `ESC [ H`, `End` as
`ESC [ F`, `PageUp` as `ESC [ 5 ~`, `PageDown` as `ESC [ 6 ~`. A frame that
mixes them with ordinary keys is delivered in the order the client wrote it.
This is the relay's own translation; a client still cannot put escape bytes
into `keys`.

**Compatibility.** `BSpace` was previously listed here and is no longer
accepted: it is a tmux spelling that Herdr answers with `invalid_key`, so it
never reached a pane. Clients should send `Backspace` or `BS`.

#### Acknowledged delivery

Without `request_id`, `send_keys` and `send_text` are fire and forget: a
refusal is an [`error`](#error) frame, and a delivered or failed send produces
no frame at all. With a `request_id`, the relay answers every frame exactly
once, the way it answers `send_prompt`:

- `command_ack` with `result.host_id` and `result.pane_id` once every Herdr call
  exited successfully.
- `command_error` `HERDR_FAILED` when one did not. A `send_keys` frame can take
  several Herdr calls — navigation keys travel as separate `send-text` calls —
  and delivery stops at the first failure, so the keys before it may already
  have reached the pane.
- `command_error` for a refusal: `INVALID_REQUEST` (invalid `request_id`, with
  a `null` `request_id` in the reply; disallowed or empty `keys`; empty or
  over-long `text`), `UNKNOWN_HOST`, `AMBIGUOUS_PANE`, `UNKNOWN_PANE`, or
  `RATE_LIMITED`. None of these reaches Herdr.

Answers are cached per connection like every typed command's. Repeating a
request ID replays the cached frame, a `HERDR_FAILED` included, and never sends
again; to retry a failed send, use a new ID. Reusing an ID with different
fields returns `REQUEST_ID_REUSED`. Send `request_id` only to a relay whose
`server_info.acknowledged_input` is true.

```json
{
  "type": "send_keys",
  "pane_id": "pane-7",
  "keys": ["Ctrl+c"]
}
```

Acknowledged:

```json
{
  "type": "send_keys",
  "request_id": "req-keys-1",
  "host_id": "buildbox",
  "pane_id": "pane-7",
  "keys": ["ctrl+c"]
}
```

### `send_text`

Sends text verbatim to a current pane. It does not append a newline.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"send_text"`. |
| `pane_id` | string | Required | Must identify a pane from the latest poll. |
| `host_id` | string | Required for new clients | Configured host identity. Omit only for an unambiguous legacy pane ID. |
| `text` | string | Required | Non-empty text of at most 1,000 characters. |
| `request_id` | string | Optional | Opts into [acknowledged delivery](#acknowledged-delivery), as for `send_keys`. |

```json
{
  "type": "send_text",
  "host_id": "buildbox",
  "pane_id": "pane-7",
  "text": "pytest -q"
}
```

### `create_tab`

Creates and focuses a tab in a workspace on the host that owns it. Workspace
IDs are per host, so a client names the host it saw the workspace on; the relay
runs `herdr tab create` over that host's SSH target with its Herdr command.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"create_tab"`. |
| `workspace_id` | string | Required | Herdr workspace identifier passed to `herdr tab create --workspace`, as an `agents` entry carries it. |
| `host_id` | string | Optional | Configured host that owns the workspace. Absent means the relay's own Herdr, the meaning this frame had before `host_id` existed. |
| `request_id` | string | Optional | Correlates the answer. Echoed on `tab_created` and carried on `command_error`. |

The answer is exactly one frame:

- [`tab_created`](#tab_created) once Herdr reported success.
- `command_error` `HERDR_FAILED` when `herdr tab create` failed. No tab was
  made, so this answer is not cached: repeating the `request_id` runs the
  create again.
- `command_error` `UNKNOWN_HOST` when `host_id` names no configured host,
  `INVALID_REQUEST` for a malformed `request_id` (with a `null` `request_id`
  in the reply), or `RATE_LIMITED`. None of these reaches Herdr.
- [`error`](#error) `workspace_id required` when `workspace_id` is absent,
  empty, or not a Herdr id. Herdr is not called.

Every answer except `HERDR_FAILED` is cached per connection like any typed
answer: repeating a `request_id` replays it — a `tab_created` without making a
second tab, a refusal without re-checking — and reusing the ID with different
fields returns `REQUEST_ID_REUSED`. To retry a refusal after correcting the
frame, use a new ID. Without a `request_id` a failure
is still a `command_error`, with a `null` `request_id`.

```json
{"type": "create_tab", "request_id": "req-tab-1", "host_id": "buildbox", "workspace_id": "workspace-2"}
```

### `push_subscribe`

> **Browser client only.** Web Push exists for the web PWA, a supported client
> kept at parity with herdr-mobile (herdr-mobile#37). herdr-mobile monitors the
> WebSocket in a foreground service and never subscribes.

Stores a Web Push subscription if it is truthy and not already present. The
relay performs no schema validation and always acknowledges the frame.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"push_subscribe"`. |
| `subscription` | any JSON value | Optional | Usually a Push API subscription object; stored as supplied when truthy. The relay imposes no schema on it — it is handed to `pywebpush` as `subscription_info`. |

```json
{
  "type": "push_subscribe",
  "subscription": {
    "endpoint": "https://push.example.test/subscriptions/abc",
    "expirationTime": null,
    "keys": {"p256dh": "base64url-key", "auth": "base64url-secret"}
  }
}
```

### `push_unsubscribe`

Removes an equal stored Web Push subscription if present. The relay performs
no schema validation and always acknowledges the frame.

| Name | Type | Presence | Meaning |
| --- | --- | --- | --- |
| `type` | string | Required | Always `"push_unsubscribe"`. |
| `subscription` | any JSON value | Optional | Compared for equality against stored subscriptions, so it must be byte-identical to what was subscribed. |

```json
{
  "type": "push_unsubscribe",
  "subscription": {
    "endpoint": "https://push.example.test/subscriptions/abc",
    "expirationTime": null,
    "keys": {"p256dh": "base64url-key", "auth": "base64url-secret"}
  }
}
```

## Error Codes

These are all code and message pairs produced through `command_error`.

| Code | Exact message | Trigger |
| --- | --- | --- |
| `INVALID_REQUEST` | `request_id is required` | Any session, host, or project command has a `request_id` that is not a non-empty string, or a `send_keys`, `send_text`, or `create_tab` has a `request_id` that is not a valid one. The response's `request_id` is `null`. |
| `INVALID_REQUEST` | `text empty or too long` | A `send_prompt` or acknowledged `send_text` text is empty or over its limit. |
| `INVALID_REQUEST` | `keys must be a non-empty list` | An acknowledged `send_keys` has no keys, or `keys` is not an array. |
| `INVALID_REQUEST` | `keys contain disallowed values` | An acknowledged `send_keys` has a key outside the allowlist. |
| `INVALID_PATH` | `Invalid folder path` | A project browse or save path is not a bounded list of individual relative names. |
| `INVALID_NAME` | `Folder name is reserved on some platforms` | A create name violates the portable platform rules. Other invalid-name messages describe the same code more specifically. |
| `INVALID_LABEL` | `Project label must be 1-128 characters` | A project save or rename label is empty or too long. |
| `UNKNOWN_HOST` | `Unknown host` | A project operation, `send_prompt`, `create_tab`, or acknowledged `send_keys` or `send_text` names a host absent from the configured host file. |
| `UNKNOWN_PANE` | `Unknown pane` | A `send_prompt`, or an acknowledged `send_keys` or `send_text`, names a pane absent from the latest poll; or Herdr answered a `send_prompt` with `agent_not_found`. |
| `AGENT_BLOCKED` | `The agent is waiting on a dialog; answer it first` | Herdr refused a `send_prompt` with `agent_blocked`: the agent is blocked on a dialog and nothing was typed. |
| `AMBIGUOUS_PANE` | `host_id is required for this pane` | A typed pane command omitted `host_id` while multiple current hosts expose that pane ID. |
| `REQUEST_ID_REUSED` | `request_id was already used for another command` | A connection reuses a completed request ID with different command fields. |
| `DIALOG_NOT_ACTIVE` | `Dialog is no longer active` | A `respond_dialog` command names a pane with no current blocked dialog. |
| `STALE_DIALOG` | `Dialog is stale` or `Dialog revision is stale` | A `respond_dialog` command names a replaced dialog or mismatched revision. |
| `DIALOG_ALREADY_ANSWERED` | `Dialog was already answered` | A different request attempts to answer a consumed dialog. |
| `INVALID_REQUEST` | `text is required` | A `respond_dialog` has no `text`, or only whitespace. |
| `INVALID_REQUEST` | `choices is required: this question takes several answers` | A `respond_dialog` for a `multi_select` dialog has no `choices`, or not an array of strings. |
| `INVALID_REQUEST` | `choices or text is required` | A `respond_dialog` for a `multi_select` dialog holds no answer. |
| `INVALID_REQUEST` | `text must be a string` | The `text` beside `choices` is something else. |
| `INVALID_REQUEST` | `text is too long` | A `respond_dialog` `text` is longer than `server_info.max_prompt_chars`. |
| `RESPONSE_NOT_ALLOWED` | `Response is not an option for this dialog` | The response is not bound to the current dialog choices, and is not [free text](#free-text-answers) the dialog accepts. |
| `ROOT_NOT_ALLOWED` | `Folder root is not configured for this host` | A project operation names a root handle absent from the host configuration. |
| `FOLDER_NOT_FOUND` | `Folder is unavailable` | The requested directory disappeared before the descriptor-relative open. |
| `FOLDER_EXISTS` | `A folder with that name already exists` | Atomic create found any existing entry with the requested name. |
| `REQUEST_IN_FLIGHT` | `This folder is already being created` | Another worker owns the same durable create request. |
| `CREATE_FAILED` | `Folder could not be registered` | Filesystem creation succeeded but durable catalog registration did not. The relay attempts descriptor-relative rollback. |
| `PATH_NOT_ALLOWED` | `Folder left the configured root` | A path or symlink failed descriptor-relative containment validation. |
| `PROJECT_NOT_FOUND` | `Project not found` | A project mutation or project launch names an unknown opaque ID. |
| `PROJECT_ARCHIVED` | `Project is removed` | A launch names an archived project. |
| `PROJECT_UNAVAILABLE` | `Project configuration is unavailable` | A project launch is orphaned by host/root configuration or its folder changed. |
| `LAUNCH_FAILED` | `Herdr did not start the client` | Either half of the launch fails: `herdr tab create` does not return a pane, or `herdr agent start` fails or exits unsuccessfully. Since revision 3 this reaches a client as an operation error only, never as a `command_error`. |
| `CONFIGURATION_CHANGED` | `The selected project configuration is no longer available` | A durable start no longer has its saved host, root, folder, harness, or model configuration. |
| `HOST_OFFLINE` | `The selected host is offline` | A durable start cannot reach its configured host. |
| `HERDR_UNAVAILABLE` | `Herdr is unavailable on the selected host` | SSH responds but the configured Herdr command does not answer usably — no pane snapshot for polling, and no name-registry answer (including a `protocol_mismatch` from version skew) for a durable start. |
| `AGENT_NOT_OBSERVABLE` | `Herdr did not expose a recoverable agent identity` | Herdr accepted the launch, but neither the `agent start` reply nor `agent get` resolved the exact deterministic start name before the observation deadline. The relay does not guess from cwd, harness, timing, or pane order. |
| `DUPLICATE_AGENT` | `The host reported more than one matching agent` | Legacy terminal error retained for rows written by older relay versions. Herdr rejects a taken name at `agent start`, so a new operation can no longer observe two matching agents. |
| `READY_TIMEOUT` | `Host did not become ready before the timeout` | A waking host did not expose SSH or Herdr before its configured readiness timeout. Once launch begins, a missing exact agent identity is `AGENT_NOT_OBSERVABLE` instead. |
| `WAKE_FAILED` | `Wake-on-LAN command failed` | The durable operation's configured Wake-on-LAN process raises or exits unsuccessfully. |
| `OPERATION_NOT_FOUND` | `Start operation is no longer available` | `cancel_start.operation_id` or `start_session.retry_of_operation_id` does not identify a persisted start operation. |
| `CONFIRMATION_REQUIRED` | `confirmation_nonce is required` | `terminate_session` or `shutdown_host` lacks a non-empty string nonce. |
| `STALE_SESSION` | `Session is no longer active` | `terminate_session.session_id` is absent from the latest active session map. |
| `TERMINATE_FAILED` | `Herdr did not terminate the client` | The `herdr pane close` process fails or exits unsuccessfully. |
| `HOST_NOT_ALLOWED` | `Power control is not allowed for this host` | `wake_host.host_id` or `shutdown_host.host_id` names a host absent from the host configuration file, or one whose configuration grants no `wake` MAC or no `shutdown`. |
| `WAKE_FAILED` | `Wake-on-LAN command failed` | The configured Wake-on-LAN process raises or exits unsuccessfully. |
| `UNKNOWN_HOST` | `Power host has no SSH target` | A host configured for shutdown has no SSH target. `load_hosts` rejects that combination at startup, so this is a last-resort guard rather than a reachable configuration. |
| `SHUTDOWN_FAILED` | `Host shutdown command failed` | The fixed SSH shutdown process raises or exits unsuccessfully. |
| `RATE_LIMITED` | `Too many requests, slow down` | The connection exceeded its [rate limit](#rate-limiting) on a typed command. The command did not run. |
| `HERDR_FAILED` | `Herdr did not submit the prompt` | The Herdr `agent prompt` operation failed for `send_prompt` for a reason other than `agent_blocked` or `agent_not_found`. |
| `HERDR_FAILED` | `Herdr did not deliver the keys` | A Herdr call for an acknowledged `send_keys` failed; delivery stopped there. |
| `HERDR_FAILED` | `Herdr did not deliver the text` | The Herdr `pane send-text` call for an acknowledged `send_text` failed. |
| `HERDR_FAILED` | `Herdr did not submit the response` | A Herdr call delivering a `respond_dialog` answer failed; delivery stopped there and the dialog stays answerable. |
| `HERDR_FAILED` | `Herdr did not create the tab` | The Herdr `tab create` call for `create_tab` failed. Not cached; a repeated `request_id` tries again. |

## Source Of Truth

This reference was derived from `relay/herdr_relay/`, especially
`handle_client`, `_poll_once`, `event_push`, `broadcast`, `process_request`,
`public_agents`, `get_agents_from_host`, `get_all_agents`, `pane_blocks`,
`transcript_to_blocks`, `rollout_to_blocks`, `opencode_to_blocks`, `command_error`,
`start_session`, `terminate_session`, `wake_host`, `shutdown_host`, and the
project store/filesystem handlers. Re-read
those functions when changing or re-verifying the native contract.
