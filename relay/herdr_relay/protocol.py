"""The frames themselves: what the relay puts on the wire, and what it withholds."""
import re
import time

from . import config, state


ACTIVITY_TITLE_MAX_CHARS = 160
DISPLAY_NAME_MAX_CHARS = 160

# Fields deliberately safe for native clients. Keep this list closed so a new
# Herdr/internal field cannot become public merely by passing through here.
PUBLIC_AGENT_FIELDS = frozenset({
    "pane_id", "host_id", "host", "agent", "label", "status", "cwd", "project",
    "workspace_id", "workspace_name", "tab_id", "tab_name", "activity_title",
    "attention_state", "updated_at", "output_revision", "completion_seq",
})


def public_text(value, maximum=DISPLAY_NAME_MAX_CHARS):
    """Normalize bounded public display text, omitting empty/non-text values."""
    if not isinstance(value, str):
        return None
    text = " ".join(part for part in value.split() if part)
    text = "".join(char for char in text if char.isprintable())
    text = text[:maximum].rstrip()
    return text or None


# What herdr itself produces as a pane, workspace or tab id: `w1-p2`, and the
# `%22` a tmux-style pane carries. Matched whole with fullmatch, never `$`,
# which would accept a trailing newline.
HERDR_ID_RE = re.compile(r"[A-Za-z0-9:_.%-]{1,128}")
# Each refused value is logged once. The set is cleared when full, so a host
# that keeps sending new junk costs bounded memory and an occasional repeat.
REFUSED_ID_MEMORY = 512
_refused_ids = set()


def herdr_id(value, field="id"):
    """`value` when herdr could have produced it as an id, else None.

    An id is checked, never rewritten: one stripped of a bad character would
    be a different id, and could name another pane. Absent and empty values
    are None without comment; anything else refused is logged once.
    """
    if value is None or value == "":
        return None
    if isinstance(value, str) and HERDR_ID_RE.fullmatch(value):
        return value
    refused = (field, repr(value)[:160])
    if refused not in _refused_ids:
        if len(_refused_ids) >= REFUSED_ID_MEMORY:
            _refused_ids.clear()
        _refused_ids.add(refused)
        config.log.warning("Refused a malformed herdr %s: %s", field, refused[1])
    return None


def public_identifier(value, field="id"):
    """A herdr id fit for the wire, or None (see herdr_id)."""
    return herdr_id(value, field)


def server_info():
    """The first frame on every connection: who this relay is and what it requires.

    Per-connection rather than a field on the broadcast `agents` frame, so a client
    that is too old can block before it renders a single agent, and so these
    handshake values do not ride on every fan-out frame for the life of the protocol.
    """
    return {
        "type": "server_info",
        "relay_version": config.RELAY_VERSION,
        "min_client": config.MIN_CLIENT,
        "durable_start": True,
        "max_prompt_chars": config.MAX_PROMPT_CHARS,
        "acknowledged_input": True,
        "history_only": True,
        "dashboard_resync": True,
        "connection_probe": True,
        "priority_probe": True,
    }


def connection_alive():
    return {"type": "connection_alive"}


def public_agents(agents):
    """Strip server-side routing state from agent entries before broadcasting.

    `remote` is the SSH `target` from the host configuration, which the relay
    resolves through `hosts.ssh_target()` and never broadcasts. No client addresses
    a pane by it (they use `host` and `pane_id`); the relay does, through
    `state.pane_remote_map`. Sending it would hand every connected phone, and every
    proxy log, a login string for the host.
    """
    result = []
    for agent in agents:
        # Keep this projection explicit: Herdr data and future internal
        # routing fields must not accidentally become public just because a
        # caller passed them through an event or test double.
        public = {
            key: value for key, value in agent.items() if key in PUBLIC_AGENT_FIELDS
        }
        for field in ("workspace_name", "tab_name", "activity_title"):
            if field in public:
                maximum = (
                    ACTIVITY_TITLE_MAX_CHARS
                    if field == "activity_title"
                    else DISPLAY_NAME_MAX_CHARS
                )
                value = public_text(public[field], maximum)
                if value is None:
                    public.pop(field, None)
                else:
                    public[field] = value
        for field in ("workspace_id", "tab_id"):
            if field in public:
                value = public_identifier(public[field], field)
                if value is None:
                    # A label never outlives the id it names.
                    public.pop(field, None)
                    public.pop(field.removesuffix("_id") + "_name", None)
                else:
                    public[field] = value
        if "completion_seq" in public and completion_counter(public["completion_seq"]) is None:
            public.pop("completion_seq")
        host_id = public.get("host_id") or public.get("host", "local")
        public["host_id"] = host_id
        result.append(public)
    return result


def session_id(host_id, pane_id):
    return f"legacy:{host_id}:{pane_id}"


def now_ms():
    return int(time.time() * 1000)


def completion_counter(value):
    """Herdr's `completion_seq` when it is one, else None (null, absent, or malformed)."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def attention_state(
    status, completion_seq=None, *, reports_completion=True,
    previous_status=None, previous_state=None,
):
    """Map herdr's agent_status to the client's attention vocabulary.

    Returns None for anything outside that vocabulary, including "unknown": the
    client treats an unrecognised value as no value and reads `status`
    conservatively, so omitting the key is better than guessing.
    """
    if status == "blocked":
        return "waiting"
    if status == "working":
        return "working"
    if status == "done":
        return "done"
    if status == "idle":
        # Herdr states the finished turn itself: `completion_seq` is set for as
        # long as the pane stays idle after completing work, and null in an
        # idle that completed nothing. Nothing is inferred from the previous
        # poll, so a turn that started and finished between two polls is still
        # "done", and a client that connects later sees the same thing.
        if reports_completion:
            return "done" if completion_counter(completion_seq) is not None else "idle"
        # Herdr before 0.9.2 has no counter. There an agent that was working
        # or blocked at the last poll finished a turn, and the state stays
        # "done" for as long as the pane stays idle.
        if previous_status in ("working", "blocked") or previous_state == "done":
            return "done"
        return "idle"
    return None


def add_pane_metadata(entry, pane_id, host_id=None, status=None):
    host_id = host_id or entry.get("host_id") or entry.get("host")
    key = state.pane_key(host_id, pane_id)
    attention = state.get(state.pane_attention_states, key)
    if attention is not None:
        entry["attention_state"] = attention
    activity = state.get(state.pane_activity, key)
    if activity is not None:
        entry["updated_at"] = activity
    revision = state.get(state.pane_revisions, key)
    if isinstance(revision, int) and not isinstance(revision, bool):
        entry["output_revision"] = revision
    completion = completion_counter(state.get(state.pane_completions, key))
    if completion is not None:
        entry["completion_seq"] = completion

    workspace = state.get(state.pane_workspace_map, key)
    if isinstance(workspace, tuple) and len(workspace) == 2:
        workspace_id, workspace_name = workspace
        workspace_id = public_identifier(workspace_id, "workspace_id")
        if workspace_id:
            entry["workspace_id"] = workspace_id
            if isinstance(workspace_name, str) and workspace_name:
                entry["workspace_name"] = workspace_name
    tab = state.get(state.pane_tab_map, key)
    if isinstance(tab, tuple) and len(tab) == 2:
        tab_id, tab_name = tab
        tab_id = public_identifier(tab_id, "tab_id")
        if tab_id:
            entry["tab_id"] = tab_id
            if isinstance(tab_name, str) and tab_name:
                entry["tab_name"] = tab_name

    effective_status = status if isinstance(status, str) else entry.get("status")
    if not isinstance(effective_status, str):
        effective_status = state.get(state.pane_statuses, key)
    if not isinstance(effective_status, str):
        effective_status = state.get(state.last_statuses, key)
    title = state.get(state.pane_activity_titles, key)
    if effective_status == "working" and isinstance(title, str) and title:
        normalized = public_text(title, ACTIVITY_TITLE_MAX_CHARS)
        if normalized:
            entry["activity_title"] = normalized


def command_error(request_id, code, message):
    return {"type": "command_error", "request_id": request_id, "code": code, "message": message}


def command_ack(request_id, result=None):
    """Build a point-to-point acknowledgement for a typed command."""
    return {"type": "command_ack", "request_id": request_id, "result": result or {}}


def error(message):
    """A refusal in the dialect the pane commands speak.

    `respond`, `read_pane`, and legacy `send_keys` and `send_text` carry no
    `request_id`, so their refusals cannot name what they are refusing: all a
    client gets is a message. (With a `request_id`, the two send commands answer
    in the typed dialect instead, #70.) Kept here beside [command_error] so both dialects have one source
    and the contract golden pins the shape rather than one caller's wording (#63).
    """
    return {"type": "error", "message": message}
