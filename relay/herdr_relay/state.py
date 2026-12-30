"""Everything the relay remembers between polls, in one namespace.

A module, not a class: the read sites want stable module-level maps keyed by
`(host_id, pane_id)`, and an instance would buy nothing a module attribute does not already give — including
`patch.object(state, ...)` at a single address per name.

Nothing here is a configuration value and nothing here is derived from one; this
is live state, rebuilt from scratch on every start.
"""
import asyncio
import threading
from collections import Counter

clients = set()
last_statuses = {}
pane_activity = {}      # (host_id, pane_id) -> epoch milliseconds of the last change
pane_revisions = {}     # (host_id, pane_id) -> output revision, or None when unavailable
pane_attention_states = {}  # (host_id, pane_id) -> last emitted attention state
pane_completions = {}   # (host_id, pane_id) -> herdr completion_seq, or None when herdr reports none
event_queue = asyncio.Queue()
# Set by the asyncio server before any durable-operation worker can emit. A
# worker thread must schedule queue writes onto the loop; asyncio queues are
# intentionally not thread-safe.
event_loop = None
pane_remote_map = {}
session_target_map = {}
pane_session_refs = {}  # (host_id, pane_id) -> valid ref or None for an invalid supplied ref
pane_cwd_map = {}      # (host_id, pane_id) -> (cwd, agent, remote, ambiguous agent/cwd)
subscriptions = {}     # ws -> (host_id, pane_id) the client is currently viewing
stream_sigs = {}       # (id(ws), host_id, pane_id) -> signature of the last blocks pushed
window_routes = {}     # last nonempty OpenCode window delivered to each client and pane
known_panes = set()    # legacy pane-id index; authoritative keys live in known_pane_keys
known_pane_keys = set()
# Only confirmed SSH failures. None means eligible for another background check.
offline_checks = {}  # (host_id, target) -> Task or None, owned by the poll loop
offline_slots = asyncio.Semaphore(2)  # Leave workers for active discovery and reads.
pane_hosts = {}        # pane_id -> set of host IDs currently exposing it
pane_response_options = {}
# The current relay-owned blocked dialog per pane. Counters intentionally remain
# after `clear()` so a reused pane ID cannot recycle an old dialog identity.
pane_dialogs = {}      # (host_id, pane_id) -> dialog
pane_dialog_revisions = {}
pane_host_map = {}     # (host_id, pane_id) -> public host ID
pane_project_map = {}  # (host_id, pane_id) -> public project label
# Additive display metadata learned from Herdr.  These maps deliberately use
# the host-qualified pane identity so identical pane IDs on two hosts cannot
# borrow one another's labels.
pane_workspace_map = {}  # (host_id, pane_id) -> (workspace_id, workspace_name)
pane_tab_map = {}        # (host_id, pane_id) -> (tab_id, tab_name)
pane_activity_titles = {}  # (host_id, pane_id) -> bounded current activity title
pane_statuses = {}  # (host_id, pane_id) -> latest observed status for live metadata


# One outstanding read per socket. Coalesce repeated pulls before the next host discovery.
snapshot_requests = {}
AMBIGUOUS = object()

# The event loop publishes routing data. Transcript workers take a snapshot
# under this lock, then do all filesystem and SSH work outside it.
_route_lock = threading.Lock()
NO_REF = object()


def publish_pane_routes(agents):
    counts = Counter((a.get("remote"), a["cwd"], a["agent"]) for a in agents
                     if a.get("agent") == "claude" and a.get("cwd"))
    routes = {}
    refs = {}
    by_pane = {}
    for agent in agents:
        key = pane_key(agent.get("host_id") or agent.get("host"), agent["pane_id"])
        by_pane.setdefault(key[1], set()).add(key[0])
        cwd, harness, remote = agent.get("cwd", ""), agent.get("agent", ""), agent.get("remote")
        ambiguous = "_session_ref" not in agent and counts[remote, cwd, harness] > 1
        routes[key] = (cwd, harness, remote, ambiguous)
        if "_session_ref" in agent:
            refs[key] = agent["_session_ref"]

    with _route_lock:
        # Keep the same route object across unchanged polls. A replacement,
        # even removal followed by reuse of the same pane id, invalidates reads.
        for key, route in routes.items():
            if (pane_cwd_map.get(key) == route
                    and pane_session_refs.get(key, NO_REF) == refs.get(key, NO_REF)):
                routes[key] = pane_cwd_map[key]
        for stream in list(stream_sigs):
            key = stream[1:]
            if key not in routes or routes[key] is not pane_cwd_map.get(key):
                stream_sigs.pop(stream, None)
        known_pane_keys.clear()
        known_pane_keys.update(routes)
        pane_hosts.clear()
        pane_hosts.update(by_pane)
        pane_cwd_map.clear()
        pane_cwd_map.update(routes)
        pane_session_refs.clear()
        pane_session_refs.update(refs)


def discover_pane(key, cwd, harness, remote):
    # A hook cannot establish an exact session or unambiguous directory.
    # Withhold structured output until the next complete poll.
    with _route_lock:
        # Also retire any sibling relying on a now-ambiguous cwd.
        for other, route in pane_cwd_map.items():
            if harness == "claude" and other not in pane_session_refs and route == (cwd, harness, remote, False):
                pane_cwd_map[other] = (cwd, harness, remote, True)
        known_pane_keys.add(key)
        pane_hosts.setdefault(key[1], set()).add(key[0])
        pane_cwd_map[key] = (cwd, harness, remote, True)
        pane_session_refs[key] = None


def transcript_route(host_id, pane_id):
    with _route_lock:
        key = resolve(host_id, pane_id)
        return key, pane_cwd_map.get(key), pane_session_refs.get(key, NO_REF)


def route_current(key, route):
    with _route_lock:
        return key in known_pane_keys and pane_cwd_map.get(key) is route


def live_window(ws, key, route, blocks, signature):
    """Clear a superseded window once, even if the new lookup failed.

    Called on the event loop after route validation. A page is never a live
    window. A read failure on an unchanged route preserves the last good data.
    """
    stream = (id(ws), *key)
    if blocks is None:
        previous = window_routes.get(stream)
        if previous is not None and previous is not route:
            window_routes.pop(stream)
            return [], "opencode-reset"
    elif blocks and route is not None and route[1] == "opencode":
        window_routes[stream] = route
    else:
        window_routes.pop(stream, None)
    return blocks, signature


def pane_key(host_id, pane_id):
    """Return the canonical in-memory identity for a pane."""
    return (host_id or "local", pane_id)


def get(mapping, key, default=None):
    """Read state by its canonical key.

    Bare pane IDs are deliberately never aliases: a pane ID is only unique
    within a host, and retaining a stale alias after a host disappears can
    route a command to the wrong machine.
    """
    return mapping.get(key, default)


def pop(mapping, key, default=None):
    return mapping.pop(key, default)


def resolve(host_id, pane_id):
    """Resolve a wire pane reference, rejecting ambiguous legacy IDs."""
    if not isinstance(pane_id, str) or not pane_id:
        return None
    if host_id is not None:
        if not isinstance(host_id, str) or not host_id:
            return None
        key = pane_key(host_id, pane_id)
        return key if key in known_pane_keys else None
    hosts = pane_hosts.get(pane_id)
    if not hosts:
        return None
    if len(hosts) != 1:
        return AMBIGUOUS
    key = pane_key(next(iter(hosts)), pane_id)
    return key if key in known_pane_keys else None
# Poll pacing (#19). `poll_idle_streak` counts consecutive cycles that saw
# nothing worth staying fast for; `poll_wakeup` is how an edge — a client
# connecting or subscribing, an event pushed by the herdr hook — cuts the
# current backoff short instead of waiting it out.
poll_idle_streak = 0
poll_wakeup = asyncio.Event()
# Catalog refresh on wake (herdr-mobile#45). `host_ready` is the last observed
# readiness per host ID, so the poll loop can see an offline -> ready edge;
# the other two bound how often, and how many at once, a woken host is probed.
host_ready = {}               # host_id -> bool, as of the previous poll
catalog_wake_refresh_at = {}  # host_id -> monotonic seconds of the last wake refresh
catalog_refresh_tasks = {}    # host_id -> asyncio.Task of the running wake refresh
