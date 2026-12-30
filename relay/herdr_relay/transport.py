"""The two loops that produce frames, and the one function that sends them.

`broadcast` is the fan-out over `state.clients`; `poll_loop` asks herdr what
changed and `event_push` drains events the plugin hook pushed in. Both loops call
`broadcast` by plain name — they are the only callers, and a test that wants to
capture frames patches it here.
"""
import asyncio
import json
import time

from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

from . import catalogs, config, dialogs, herdr, hosts, operations, panes, projects, protocol, push, state, transcripts
from .config import log


def _merge_pushed_identity(mapping, key, identifier, label, field):
    """Merge one pushed ID/label pair without borrowing labels across IDs."""
    identifier = protocol.public_identifier(identifier, field)
    if not identifier:
        return
    existing = state.get(mapping, key, ("", ""))
    if not isinstance(existing, tuple) or len(existing) != 2:
        existing = ("", "")
    label = protocol.public_text(label)
    if identifier == existing[0]:
        label = label or protocol.public_text(existing[1])
    mapping[key] = (identifier, label or "")


async def broadcast(msg, *, refreshes=None):
    data = json.dumps(msg)
    dead = set()
    # Disconnect cleanup mutates state.clients while send() yields to the event loop.
    for ws in state.clients.copy():
        try:
            request = refreshes.get(ws) if refreshes else None
            if request and state.snapshot_requests.get(ws) is request:
                state.snapshot_requests.pop(ws)
                await ws.send(json.dumps({**msg, "request_id": request}))
            else:
                await ws.send(data)
        except (ConnectionClosedError, ConnectionClosedOK):
            dead.add(ws)
        except Exception:
            dead.add(ws)
    if dead:
        log.debug("Removed %d dead client(s)", len(dead))
    state.clients.difference_update(dead)


def poll_interval(idle_streak):
    """How long to wait before the next poll, given consecutive quiet cycles.

    Kept separate from the loop, and a pure function of the streak, because the
    interesting part is the curve: floor on the first quiet cycle, ceiling once
    the host has clearly gone to sleep, and nothing in between that a test
    cannot state exactly.
    """
    if idle_streak <= 0:
        return config.POLL_INTERVAL
    # The streak has no upper bound — a relay nobody connects to over a weekend
    # reaches five figures — and `1.5 ** 2000` raises OverflowError rather than
    # returning inf. Every overflow means "far past the ceiling", which is the
    # ceiling. Raising from here would kill poll_loop outright: this supplies
    # the timeout of the wait, outside the try that guards a failed cycle.
    try:
        interval = config.POLL_INTERVAL * (config.POLL_BACKOFF_FACTOR ** idle_streak)
    except OverflowError:
        return config.POLL_INTERVAL_MAX
    return min(interval, config.POLL_INTERVAL_MAX)


def wake_poll_loop():
    """Cut the current backoff short — something happened worth polling for.

    Safe to call from anywhere on the event loop, and cheap when the loop is
    already at its floor: setting a set Event is a no-op.
    """
    state.poll_wakeup.set()


async def poll_loop():
    while True:
        try:
            await _poll_once()
        except Exception:
            # A failed cycle tells us nothing about how busy the host is, so it
            # neither extends nor resets the streak — the previous pace stands.
            log.exception("poll cycle failed; retrying")
        try:
            await asyncio.wait_for(
                state.poll_wakeup.wait(), timeout=poll_interval(state.poll_idle_streak)
            )
        except asyncio.TimeoutError:
            pass
        # Cleared after the wait rather than before it: an edge that arrives
        # while _poll_once is still running must still be seen, and clearing
        # here means that set flag short-circuits the very next wait.
        state.poll_wakeup.clear()


async def catalog_loop():
    """Refresh model catalogs at most once per day and fan out the result."""
    while True:
        try:
            if catalogs.needs_refresh():
                frame = await asyncio.to_thread(catalogs.refresh_all)
                await broadcast({"type": "catalogs", **frame})
        except Exception:
            log.exception("catalog refresh failed; retaining last-successful catalogs")
        await asyncio.sleep(60)


def _woken_hosts(public_hosts):
    """Record each host's readiness; return the IDs that just became ready.

    Only a host last seen not ready counts as woken: one ready at first sight
    was caught by the startup refresh, and one ready all along needs nothing.
    """
    woken = []
    for host in public_hosts or []:
        host_id = host.get("host_id") if isinstance(host, dict) else None
        if not isinstance(host_id, str):
            continue
        ready = host.get("status") == "ready"
        if ready and state.host_ready.get(host_id) is False:
            woken.append(host_id)
        state.host_ready[host_id] = ready
    return woken


def _refresh_woken_catalogs(public_hosts, now=None):
    """Re-read the model catalog of each host that just woke (herdr-mobile#45).

    A host asleep during the daily refresh keeps a stale (or failed) catalog for
    up to a day. Whether the host woke through a relay wake operation or on its
    own, the poll loop sees the same offline -> ready edge here. One refresh per
    host at a time, and at most one per WAKE_REFRESH_INTERVAL_SECONDS.
    """
    now = time.monotonic() if now is None else now
    for host_id in _woken_hosts(public_hosts):
        running = state.catalog_refresh_tasks.get(host_id)
        if running is not None and not running.done():
            continue
        last = state.catalog_wake_refresh_at.get(host_id)
        if last is not None and now - last < catalogs.WAKE_REFRESH_INTERVAL_SECONDS:
            continue
        state.catalog_wake_refresh_at[host_id] = now
        state.catalog_refresh_tasks[host_id] = asyncio.create_task(
            _refresh_woken_catalog(host_id), name=f"catalog-wake-{host_id}"
        )


async def _refresh_woken_catalog(host_id):
    try:
        frame = await asyncio.to_thread(catalogs.refresh_stale_host, host_id)
        if frame is not None:
            await broadcast({"type": "catalogs", **frame})
    except Exception:
        log.exception("catalog refresh after wake failed for host=%s; retaining cached catalog", host_id)


async def _poll_once():
    # A request arriving during discovery belongs to the next poll.
    refreshes = state.snapshot_requests.copy()
    before = state.known_pane_keys.copy()
    agents, hosts = await herdr.get_all_agents()
    discovered = state.known_pane_keys - before
    if discovered:
        # A hook may have invalidated directory-based routing during the
        # gather. Re-probe those hosts once without paying for every slow
        # host again. Never publish over a discovery that remains unconfirmed.
        affected = {key[0] for key in discovered}
        records = [host for host in herdr.configured_host_records() if host["id"] in affected]
        fresh, probes = await herdr.gather_host_agents(records)
        confirmed = {(a["host_id"], a["pane_id"]) for a in fresh}
        if state.known_pane_keys - before != discovered or not discovered <= confirmed:
            wake_poll_loop()
            return
        agents = [a for a in agents if a.get("host_id") not in affected] + fresh
        updates = {host["host_id"]: host for host in probes}
        hosts = [updates.get(host["host_id"], host) for host in hosts]
    seen_keys = set()
    for agent in agents:
        if not isinstance(agent, dict) or not isinstance(agent.get("pane_id"), str):
            log.warning("Rejecting malformed pane observation atomically")
            return
        key = state.pane_key(agent.get("host_id") or agent.get("host", "local"), agent["pane_id"])
        if key in seen_keys:
            log.warning("Rejecting duplicate pane observation atomically for host=%s pane=%s", key[0], key[1])
            return
        seen_keys.add(key)
    changed = False
    current_pane_keys = {
        state.pane_key(a.get("host_id") or a.get("host", "local"), a["pane_id"])
        for a in agents
    }
    current_pane_ids = {key[1] for key in current_pane_keys}
    state.publish_pane_routes(agents)
    state.pane_remote_map.clear()
    state.session_target_map.clear()
    state.pane_host_map.clear()
    state.pane_project_map.clear()
    state.pane_workspace_map.clear()
    state.pane_tab_map.clear()
    state.pane_activity_titles.clear()
    state.pane_statuses.clear()
    state.known_panes.clear()
    state.known_panes.update(current_pane_ids)
    for a in agents:
        pid = a["pane_id"]
        host_id = a.get("host_id") or a.get("host", "local")
        key = state.pane_key(host_id, pid)
        state.pane_remote_map[key] = a.get("remote")
        state.session_target_map[protocol.session_id(host_id, pid)] = (host_id, pid, a.get("remote"))
        state.pane_host_map[key] = host_id
        state.pane_project_map[key] = a.get("project", "")
        status = a["status"]
        state.pane_statuses[key] = status
        workspace_id = protocol.public_identifier(a.get("workspace_id"), "workspace_id")
        workspace_name = protocol.public_text(a.get("workspace_name"))
        if workspace_id:
            existing = state.get(state.pane_workspace_map, key, ("", ""))
            state.pane_workspace_map[key] = (workspace_id, workspace_name or existing[1])
        tab_id = protocol.public_identifier(a.get("tab_id"), "tab_id")
        tab_name = protocol.public_text(a.get("tab_name"))
        if tab_id:
            existing = state.get(state.pane_tab_map, key, ("", ""))
            state.pane_tab_map[key] = (tab_id, tab_name or existing[1])
        title = a.get("activity_title")
        title = protocol.public_text(title, protocol.ACTIVITY_TITLE_MAX_CHARS)
        if title and status == "working":
            state.pane_activity_titles[key] = title
        # Snapshot broadcast precedes the `state.last_statuses` update below, so this
        # still reads the prior poll's status for the activity timestamp and for
        # "done" on a herdr too old to report `completion_seq`.
        previous_status = state.get(state.last_statuses, key)
        completion = protocol.completion_counter(a.get("completion_seq"))
        state.pane_completions[key] = completion
        attention = protocol.attention_state(
            status, completion,
            reports_completion=a.get("reports_completion", True),
            previous_status=previous_status,
            previous_state=state.get(state.pane_attention_states, key),
        )
        if attention is None:
            state.pop(state.pane_attention_states, key)
        else:
            state.pane_attention_states[key] = attention
        revision = a.get("output_revision")
        previous_revision = state.get(state.pane_revisions, key)
        if (
            key not in state.pane_activity
            or status != previous_status
            or revision != previous_revision
        ):
            state.pane_activity[key] = protocol.now_ms()
            changed = True
        state.pane_revisions[key] = revision
        protocol.add_pane_metadata(a, pid)

    # Always send a complete snapshot. In particular, an empty snapshot
    # removes stale agents after every remote host goes offline.
    project_frame = projects.public_snapshot()
    recovery = operations.public_recovery()
    snapshot = {
        "type": "agents", "agents": protocol.public_agents(agents),
        "hosts": hosts,
        "projects": project_frame["projects"],
        "project_roots": project_frame["roots"],
        "operations": recovery,
        **catalogs.public_frame(),
    }
    if refreshes:
        await broadcast(snapshot, refreshes=refreshes)
    else:
        await broadcast(snapshot)
    _refresh_woken_catalogs(hosts)
    # Pace the next cycle (#19). Any of these means the next two seconds could
    # carry something a client needs promptly; none of them means nobody is
    # watching and nothing is moving, so the loop may cost less. Filtered from
    # the recovery frame already in hand rather than queried again — the frame
    # carries terminal operations too, and only the active ones need reconciling.
    #
    # `state.clients`, not `state.subscriptions`: the agent list is the screen a
    # client sees before it subscribes to anything, and a status change there is
    # exactly what it opened the app for. Backing off behind a connected client
    # would trade a poll for up to POLL_INTERVAL_MAX of stale dashboard.
    busy = (
        changed
        or bool(state.clients)
        or any(a["status"] in ("working", "blocked") for a in agents)
        or any(op["stage"] in operations.ACTIVE_STAGES for op in recovery)
    )
    state.poll_idle_streak = 0 if busy else state.poll_idle_streak + 1
    # Read every blocked pane off the event loop, and all of them at once:
    # `herdr pane read` shells out (over ssh for remote hosts) with a 15s timeout,
    # and a herd of agents tends to block together. Done inline, one slow host
    # freezes every client on exactly the event they care about most.
    # Herdr's output revision is useful evidence, but not sufficient on its own:
    # a pane can redraw a changed prompt without changing that counter. Reading
    # each blocked pane lets `dialogs.ensure` compare the actual observation and
    # keeps an unchanged dialog stable.
    blocked_agents = [a for a in agents if a["status"] == "blocked"]
    blocked_content = dict(zip(
        (state.pane_key(a.get("host_id") or a.get("host", "local"), a["pane_id"]) for a in blocked_agents),
        await asyncio.gather(*(
            asyncio.to_thread(
                herdr.read_dialog,
                a["pane_id"],
                remote=a.get("remote"),
                host_id=a.get("host_id") or a.get("host", "local"),
            )
            for a in blocked_agents
        )),
    ))
    for a in agents:
        pid, status = a["pane_id"], a["status"]
        host_id = a.get("host_id") or a.get("host", "local")
        key = state.pane_key(host_id, pid)
        if status == "blocked":
            content = blocked_content.get(key, "")
            options = panes.detect_options(content)
            previous_dialog = state.get(state.pane_dialogs, key)
            previous_frame = dialogs.frame(previous_dialog) if previous_dialog is not None else None
            dialog = dialogs.ensure(
                pid,
                content,
                options,
                agent=a.get("agent", ""),
                project=a.get("project", ""),
                host=host_id,
                observation=a.get("output_revision"),
                workspace_id=a.get("workspace_id", ""),
                workspace_name=a.get("workspace_name", ""),
                tab_id=a.get("tab_id", ""),
                tab_name=a.get("tab_name", ""),
            )
            frame = dialogs.frame(dialog)
            if previous_frame != frame:
                await broadcast(frame)
            if state.get(state.last_statuses, key) != "blocked":
                await push.send_web_push(
                    title=f"🐑 {a['project']} blocked",
                    body=(dialog["prompt"] if dialog["form"] else content)[:120],
                    url=f"/?pane={pid}&host_id={host_id}",
                    tag=f"herdr-blocked:{host_id}:{pid}",
                )
        if status != "blocked" and state.get(state.last_statuses, key) == "blocked":
            dialogs.clear(key)
            await push.send_web_push(
                "", "", url=f"/?pane={pid}&host_id={host_id}",
                tag=f"herdr-blocked:{host_id}:{pid}", clear=True,
            )
        state.last_statuses[key] = status
    for key in set(state.last_statuses) - current_pane_keys:
        if isinstance(key, tuple):
            state.last_statuses.pop(key, None)
            dialogs.clear(key)
            state.pop(state.pane_activity, key)
            state.pop(state.pane_revisions, key)
            state.pop(state.pane_attention_states, key)
            state.pop(state.pane_completions, key)
            state.pop(state.pane_host_map, key)
            state.pop(state.pane_project_map, key)
            state.pop(state.pane_workspace_map, key)
            state.pop(state.pane_tab_map, key)
            state.pop(state.pane_activity_titles, key)
            state.pop(state.pane_statuses, key)

    # Live-stream structured transcript blocks to subscribed clients. Only
    # watched Claude panes are read; a changed signature (path or content)
    # triggers a push. Failures are swallowed so one bad host can't stall.
    watchers = {
        key: [ws for ws, subscribed_key in list(state.subscriptions.items()) if subscribed_key == key]
        for key in set(state.subscriptions.values()) if key in current_pane_keys
    }
    routes = {key: state.pane_cwd_map.get(key) for key in watchers}
    pane_results = await asyncio.gather(
        *(asyncio.to_thread(transcripts.blocks.pane_blocks, key[1], host_id=key[0]) for key in watchers),
        return_exceptions=True,
    )
    for key, result in zip(watchers, pane_results):
        if isinstance(result, Exception):
            continue
        payload = None
        for ws in watchers[key]:
            if state.subscriptions.get(ws) != key or not state.route_current(key, routes[key]):
                continue
            blocks, sig = state.live_window(ws, key, routes[key], *result)
            stream_key = (id(ws), key[0], key[1])
            if blocks is None or state.stream_sigs.get(stream_key) == sig:
                continue
            if payload is None:
                frame = {"type": "pane_content", "pane_id": key[1], "host_id": key[0], "output_blocks": blocks}
                transcripts.blocks.add_history_cursor(frame, sig)
                protocol.add_pane_metadata(frame, key[1], key[0])
                payload = json.dumps(frame)
            state.stream_sigs[stream_key] = sig
            try:
                await ws.send(payload)
            except Exception:
                pass


def _discover_pushed_pane(event, host_id, pane_id):
    """Register an explicitly host-qualified event before the next poll.

    A pushed event is safe to discover early only when its host ID is one of
    the relay's configured canonical identities.  Omitted host IDs retain the
    old lookup behavior and therefore cannot create a pane that might belong
    to an unknown or ambiguous host.
    """
    if not isinstance(host_id, str) or not host_id or not isinstance(pane_id, str) or not pane_id:
        return None
    configured = next(
        (record for record in herdr.configured_host_records() if record.get("id") == host_id),
        None,
    )
    if configured is None:
        return None
    key = state.resolve(host_id, pane_id)
    if key is not None:
        return key
    key = state.pane_key(host_id, pane_id)
    state.known_panes.add(pane_id)
    remote = hosts.ssh_target(configured)
    state.discover_pane(key, event.get("cwd", ""), event.get("agent", ""), remote)
    state.pane_remote_map[key] = remote
    state.pane_host_map[key] = host_id
    state.pane_project_map[key] = event.get("project", "")
    _merge_pushed_identity(
        state.pane_workspace_map, key,
        event.get("workspace_id"), event.get("workspace_name"), "workspace_id",
    )
    _merge_pushed_identity(
        state.pane_tab_map, key,
        event.get("tab_id"), event.get("tab_name"), "tab_id",
    )
    title = protocol.public_text(event.get("activity_title"), protocol.ACTIVITY_TITLE_MAX_CHARS)
    if title and event.get("status") == "working":
        state.pane_activity_titles[key] = title
    return key


async def _handle_pushed_event(event):
    pane_id = event.get("pane_id", "")
    # Pushed by a hook, not read from herdr: the same check a polled row gets.
    # A bad workspace or tab id is dropped where it is merged, below.
    if pane_id not in ("", None) and protocol.herdr_id(pane_id, "pane_id") is None:
        return
    status = event.get("status", "")
    host = event.get("host_id")
    # Old local hooks had no host_id; retain only the unambiguous local
    # compatibility case. A non-canonical host field is never accepted as a
    # routing authority.
    if host is None and event.get("host") == "local":
        host = "local"
    key = state.resolve(host, pane_id)
    # A canonical host-qualified hook event can safely add a pane before the
    # poll catches up. Never let an omitted or unknown host become a routing
    # authority: those events remain ignored until a snapshot proves identity.
    if key is None and event.get("host_id") is not None:
        key = _discover_pushed_pane(event, event.get("host_id"), pane_id)

    if key is not None and key is not state.AMBIGUOUS:
        # Pushes may carry richer Herdr metadata than the legacy hook did.
        # Merge only present values so an old event cannot erase a known label.
        _merge_pushed_identity(
            state.pane_workspace_map, key,
            event.get("workspace_id"), event.get("workspace_name"), "workspace_id",
        )
        _merge_pushed_identity(
            state.pane_tab_map, key,
            event.get("tab_id"), event.get("tab_name"), "tab_id",
        )
        title = protocol.public_text(event.get("activity_title"), protocol.ACTIVITY_TITLE_MAX_CHARS)
        if status == "working" and title:
            state.pane_activity_titles[key] = title
        elif status != "working":
            state.pop(state.pane_activity_titles, key)
        if status:
            state.pane_statuses[key] = status

    if status == "blocked" and pane_id:
        # A hook can race the next snapshot. Do not create an actionable
        # dialog for a pane the relay cannot currently route; the event loop
        # has already woken polling, which will publish it once observable.
        if key is None or key is state.AMBIGUOUS:
            return
        remote = state.get(state.pane_remote_map, key)
        if remote or host == "local":
            route = state.pane_cwd_map.get(key)
            # Same 15s ssh-backed call the poll loop offloads (#26). Handle it
            # in a child task so it cannot delay operation transitions behind it.
            content = await asyncio.to_thread(
                herdr.read_dialog,
                pane_id,
                remote=remote,
                host_id=key[0],
            )
            if not state.route_current(key, route):
                return
        else:
            content = event.get("prompt", "Agent is blocked")
        # Keep the exact detector result as the typed capability. `frame()`
        # supplies the legacy fallback in `options` only; an undetected prompt
        # must not become answerable through `choices`.
        options = panes.detect_options(content)
        current = state.get(state.pane_dialogs, key)
        event_host = key[0]
        observation = event.get("output_revision")
        if not isinstance(observation, int) or isinstance(observation, bool):
            observation = event.get("revision")
        if not isinstance(observation, int) or isinstance(observation, bool):
            observation = state.get(state.pane_revisions, key)
        if not isinstance(observation, int) or isinstance(observation, bool):
            observation = current.get("observation") if current else None
        workspace = state.get(state.pane_workspace_map, key)
        tab = state.get(state.pane_tab_map, key)
        dialog = dialogs.ensure(
            pane_id,
            content,
            options,
            # Push hooks may omit display metadata. Preserve the identity that
            # poll/read already established instead of replacing a remote host
            # with the event handler's local default.
            agent=event.get("agent") or (current["agent"] if current else ""),
            project=event.get("project") or (
                current["project"] if current else state.get(state.pane_project_map, key, "")
            ),
            host=event_host or (current["host"] if current else state.get(state.pane_host_map, key, host)),
            observation=observation,
            workspace_id=workspace[0] if workspace else "",
            workspace_name=workspace[1] if workspace else "",
            tab_id=tab[0] if tab else "",
            tab_name=tab[1] if tab else "",
        )
        await broadcast(dialogs.frame(dialog))
    elif pane_id and status:
        key = state.resolve(host, pane_id)
        if key is None or key is state.AMBIGUOUS:
            return
        dialogs.clear(key)

    if pane_id and event.get("type") == "agent_event" and key is not None and key is not state.AMBIGUOUS:
        agent = {
                "type": "agents", "agents": [{
                "pane_id": pane_id,
                "host_id": key[0] if key else host,
                "agent": event.get("agent", ""),
                "status": status,
                "cwd": event.get("cwd", ""),
                "project": event.get("project", ""),
                "host": key[0] if key else host,
            }]}
        protocol.add_pane_metadata(agent["agents"][0], pane_id, key[0], status=status)
        await broadcast({"type": agent["type"], "agents": protocol.public_agents(agent["agents"])})


async def event_push():
    tasks = set()

    def finished(task):
        tasks.discard(task)
        if not task.cancelled():
            task.exception()

    try:
        while True:
            event = await state.event_queue.get()
            if not isinstance(event, dict):
                continue
            # An event is the edge the backoff exists to be interrupted by: the
            # herdr hook reports a status change the next poll would otherwise
            # discover up to POLL_INTERVAL_MAX later.
            wake_poll_loop()
            if event.get("type") == "operation_event":
                await broadcast({"type": "operation", "operation": event.get("operation")})
                continue
            task = asyncio.create_task(_handle_pushed_event(event))
            tasks.add(task)
            task.add_done_callback(finished)
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
