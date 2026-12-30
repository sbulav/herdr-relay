"""The listening socket: one port serving both HTTP and WebSocket, and `main`."""
import asyncio
import hmac
import json
import os
import signal
import time

try:
    from websockets.asyncio.server import serve
except ImportError:
    from websockets.server import serve
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

from . import catalogs, checklists, config, dialogs, herdr, hosts, lifecycle, panes, projects, protocol, push, ratelimit, state, transcripts, transport
from .audit import audit
from .config import log


def fail_on_background_exit(task, stop):
    if stop.done():
        return
    if task.cancelled():
        stop.set_exception(RuntimeError(f"{task.get_name()} was cancelled"))
        return
    exception = task.exception()
    if exception is None:
        exception = RuntimeError(f"{task.get_name()} exited unexpectedly")
    stop.set_exception(exception)


# The browser client's page holds the relay token, so it runs no script from
# another origin. web/_headers sends this same policy from Cloudflare Pages, and
# web/index.html repeats it as a <meta> tag for any other static host — a <meta>
# cannot cover a script placed ahead of it, nor set frame-ancestors. Keep all
# three in sync; tests/test_relay_hygiene.py compares them.
WEB_APP_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
    "manifest-src 'self' data:; connect-src 'self' ws: wss: http: https:; "
    "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


async def process_request(connection, request):
    """Serve plain HTTP on the same port as WebSocket.

    Everything here is a GET: the websockets library's request parser accepts no
    other method and rejects any request carrying a body, so an event arrives as
    a `?d=<url-encoded JSON>` query rather than a POST payload.
    """
    from websockets.http11 import Response
    from websockets.datastructures import Headers

    # Token auth
    token = None
    for key, value in request.headers.raw_items():
        if key.lower() == "authorization":
            token = value.removeprefix("Bearer ").strip()
            break
    # Query-param auth exists because a browser cannot set headers on a WebSocket
    # handshake, and the browser client is supported (#14 was superseded by
    # herdr-mobile#37). It leaks the token into every proxy access log, so it stays
    # a fallback: native clients send Authorization and must keep doing so.
    # Also check query param ?token=
    if not token and "token=" in (request.path or ""):
        import urllib.parse
        _, qs = request.path.split("?", 1) if "?" in request.path else (request.path, "")
        params = urllib.parse.parse_qs(qs)
        token = params.get("token", [None])[0]
    # compare_digest raises TypeError on non-ASCII str, so compare encoded bytes.
    if not token or not hmac.compare_digest(token.encode("utf-8", "replace"), config.AUTH_TOKEN.encode("utf-8", "replace")):
        headers = Headers([("Content-Type", "text/plain")])
        return Response(401, "Unauthorized", headers, b"Invalid token\n")

    # Check if this is a WebSocket upgrade
    upgrade = None
    for key, value in request.headers.raw_items():
        if key.lower() == "upgrade":
            upgrade = value.lower()
    if upgrade == "websocket":
        return None  # proceed with WebSocket handshake

    # Event push — checked before the static routes below, because those match on
    # path and the plugin hook's relay URL is usually just the host, i.e. "/".
    # A `d=` query is unambiguous: nothing that serves web/ carries one.
    import urllib.parse
    if "?" in (request.path or ""):
        _, qs = request.path.split("?", 1)
        params = urllib.parse.parse_qs(qs)
        if "d" in params:
            try:
                # parse_qs has already decoded this. Decoding it a second time
                # would eat any pane id that looks like an escape: tmux pane 22
                # is "%22", which unquote turns into a bare double quote.
                event = json.loads(params["d"][0])
                state.event_queue.put_nowait(event)
            except Exception:
                log.warning("Discarded malformed pushed event")
            headers = Headers([("Access-Control-Allow-Origin", "*")])
            return Response(200, "OK", headers, b"ok\n")

    # For CORS preflight
    if request.path and "OPTIONS" in str(request.headers):
        headers = Headers([
            ("Access-Control-Allow-Origin", "*"),
            ("Access-Control-Allow-Methods", "POST, OPTIONS"),
            ("Access-Control-Allow-Headers", "Content-Type"),
        ])
        return Response(204, "No Content", headers, b"")

    # The four static routes below (/, /index.html, /sw.js, /logo.svg) and
    # /api/vapid-public-key serve the browser client out of web/. It is a
    # supported second client, not a transitional one — herdr-mobile#37 replaced
    # the plan to retire it (#14) with keeping the two at parity.
    # Serve web app for GET / or GET /index.html
    path = (request.path or "/").split("?")[0]
    if path in ("/", "/index.html"):
        index_path = os.path.join(config.WEB_DIR, "index.html")
        if os.path.isfile(index_path):
            with open(index_path, "rb") as f:
                body = f.read()
            headers = Headers([
                ("Content-Type", "text/html; charset=utf-8"),
                ("Cache-Control", "no-cache"),
                ("Content-Security-Policy", WEB_APP_CSP),
            ])
            return Response(200, "OK", headers, body)

    # Serve service worker
    if path == "/sw.js":
        sw_path = os.path.join(config.WEB_DIR, "sw.js")
        if os.path.isfile(sw_path):
            with open(sw_path, "rb") as f:
                body = f.read()
            headers = Headers([
                ("Content-Type", "application/javascript"),
                ("Cache-Control", "no-cache"),
                ("Service-Worker-Allowed", "/"),
            ])
            return Response(200, "OK", headers, body)

    # Serve VAPID public key
    if path == "/api/vapid-public-key":
        body = json.dumps({"publicKey": config.VAPID_PUBLIC_KEY}).encode()
        headers = Headers([
            ("Content-Type", "application/json"),
            ("Access-Control-Allow-Origin", "*"),
        ])
        return Response(200, "OK", headers, body)

    # Serve logo.svg
    if path == "/logo.svg":
        svg_path = os.path.join(config.WEB_DIR, "logo.svg")
        if os.path.isfile(svg_path):
            with open(svg_path, "rb") as f:
                body = f.read()
            headers = Headers([("Content-Type", "image/svg+xml")])
            return Response(200, "OK", headers, body)

    headers = Headers([("Access-Control-Allow-Origin", "*")])
    return Response(200, "OK", headers, b"ok\n")


def _prompt_refusal(request_id, herdr_code):
    """The `command_error` for an `agent prompt` Herdr refused.

    Herdr refuses a blocked or missing agent before it types anything, so
    those two are safe for a client to restore the draft from; anything
    else is a plain Herdr failure.
    """
    if herdr_code == "agent_blocked":
        return protocol.command_error(
            request_id, "AGENT_BLOCKED", "The agent is waiting on a dialog; answer it first"
        )
    if herdr_code == "agent_not_found":
        return protocol.command_error(request_id, "UNKNOWN_PANE", "Unknown pane")
    return protocol.command_error(request_id, "HERDR_FAILED", "Herdr did not submit the prompt")


async def _receive_requests(ws, inbox, limits, ip, device):
    """Respond to liveness checks even while the command worker awaits a host.

    All other messages still have one ordered consumer. Bound read-ahead so a
    client cannot allocate an unbounded queue while a host is unresponsive.
    """
    try:
        async for raw in ws:
            # Keep large queued commands in their original wire representation.
            # Only small frames can take the fast path.
            if len(raw) <= 256:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "connection_probe" and "request_id" not in msg:
                    if limits.allows("connection_probe"):
                        await ws.send(json.dumps(protocol.connection_alive()))
                    else:
                        audit("rate_limited", ip, device, "", "type=connection_probe")
                        await ws.send(json.dumps(ratelimit.rejection("connection_probe", None)))
                    continue
            await inbox.put(raw)
    except Exception as error:
        await inbox.put(error)
    else:
        await inbox.put(_END)


_END = object()


async def handle_client(ws):
    remote_addr = getattr(ws, "remote_address", None)
    ip = remote_addr[0] if remote_addr else "unknown"
    request = getattr(ws, "request", None)
    headers = request.headers if request else getattr(ws, "request_headers", {})
    ua = headers.get("User-Agent", "unknown")
    origin = headers.get("Origin", "")

    device = "unknown"
    ua_lower = ua.lower()
    if "iphone" in ua_lower or "ipad" in ua_lower:
        device = "iOS"
    elif "android" in ua_lower:
        device = "Android"
    elif "macintosh" in ua_lower or "mac os" in ua_lower:
        device = "macOS"
    elif "windows" in ua_lower:
        device = "Windows"
    elif "linux" in ua_lower:
        device = "Linux"
    elif "telegram" in ua_lower or "bot" in ua_lower:
        device = "bot"
    elif "python" in ua_lower:
        device = "script"

    log.info("Client connected: ip=%s device=%s origin=%s", ip, device, origin or "-")
    connected_at = time.monotonic()
    request_results = {}
    # Per connection, and local for the same reason `request_results` is: the
    # buckets die with the socket, so there is nothing to evict in the finally.
    limits = ratelimit.ConnectionLimits()
    receiver = None
    try:
        # Handshake before registering, so the ordering this frame exists to
        # guarantee is a property of this function rather than of the library.
        # `broadcast` fans out to everything in `state.clients`; a socket in that set
        # before its `server_info` is written is one an `agents` frame could
        # reach first. Today it cannot — websockets writes a str frame to the
        # transport before its first await, so there is no suspension point
        # between the two lines below — but that is an internal detail.
        #
        # Still inside the try: a client that dies during the handshake is a
        # closed connection like any other, and the finally below discards, so
        # cleaning up a socket that was never registered is a no-op.
        await ws.send(json.dumps(protocol.server_info()))
        state.clients.add(ws)
        # A client that just connected wants a current snapshot, not whatever
        # the backoff was in the middle of waiting out (#19).
        transport.wake_poll_loop()
        inbox = asyncio.Queue(maxsize=8)
        receiver = asyncio.create_task(_receive_requests(ws, inbox, limits, ip, device))
        while True:
            raw = await inbox.get()
            if isinstance(raw, Exception):
                raise raw
            # The close handshake can finish while a host call is pending.
            # Drain frames received before EOF, including a queued Enter.
            if raw is _END:
                break
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                await ws.send(json.dumps(protocol.command_error(None, "INVALID_REQUEST", "Request must be an object")))
                continue
            msg_type = msg.get("type")
            request_id = msg.get("request_id")
            if isinstance(request_id, str) and request_id in request_results:
                # Replaying a remembered answer reaches no host, so it is not
                # metered: the work this would rate-limit already happened once.
                fingerprint, remembered = request_results[request_id]
                if fingerprint != _request_fingerprint(msg):
                    response = protocol.command_error(
                        request_id, "REQUEST_ID_REUSED", "request_id was already used for another command"
                    )
                    await ws.send(json.dumps(response))
                else:
                    await ws.send(json.dumps(remembered))
            elif not limits.allows(msg_type):
                # Audited, not just logged. One shared token means a flood is
                # indistinguishable from a compromised client until the audit
                # trail says which device and address it came from.
                limited_pane = msg.get("pane_id")
                pane_id = limited_pane if isinstance(limited_pane, str) else ""
                log.warning("Rate limited %s from %s (%s)", msg_type, ip, device)
                audit("rate_limited", ip, device, pane_id, f"type={msg_type}")
                await ws.send(json.dumps(ratelimit.rejection(msg_type, request_id)))
            elif msg_type == "connection_probe":
                # Larger or ID-bearing legacy probes retain normal ordering.
                await ws.send(json.dumps(protocol.connection_alive()))
            elif msg_type in ("refresh_dashboard", "read_history"):
                if not isinstance(request_id, str) or not projects.REQUEST_ID_RE.fullmatch(request_id):
                    await ws.send(json.dumps(protocol.command_error(None, "INVALID_REQUEST", "request_id is required")))
                elif msg_type == "refresh_dashboard":
                    state.snapshot_requests[ws] = request_id
                    transport.wake_poll_loop()
                else:
                    key = state.resolve(msg.get("host_id"), msg.get("pane_id"))
                    route = state.pane_cwd_map.get(key)
                    try:
                        response = await asyncio.to_thread(transcripts.blocks.history_response, msg)
                        if response["type"] == "pane_history" and not state.route_current(key, route):
                            response = protocol.command_error(request_id, "INVALID_CURSOR", "Transcript changed. Refresh the pane.")
                    except Exception:
                        response = protocol.command_error(request_id, "HISTORY_UNAVAILABLE", "Transcript unavailable")
                    await ws.send(json.dumps(response, ensure_ascii=False, separators=(",", ":")))
            elif msg_type in projects.COMMANDS:
                response = await asyncio.to_thread(projects.handle_command, msg)
                if response is None:
                    continue
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
                if msg_type in {"project_create", "project_save", "project_rename", "project_remove", "project_restore"} and response.get("type") == "command_ack":
                    audit(msg_type, ip, device, "", f"project_id={msg.get('project_id', '')}")
                    await transport.broadcast(projects.public_snapshot())
            elif msg_type == "catalog_refresh":
                if not isinstance(request_id, str) or not projects.REQUEST_ID_RE.fullmatch(request_id):
                    response = protocol.command_error(request_id, "INVALID_REQUEST", "request_id is required")
                else:
                    requested_host = msg.get("host_id")
                    if requested_host is not None and (
                        not isinstance(requested_host, str)
                        or not projects.HOST_ID_RE.fullmatch(requested_host)
                        or requested_host not in {host["id"] for host in herdr.configured_host_records()}
                    ):
                        response = protocol.command_error(request_id, "UNKNOWN_HOST", "Unknown host")
                    else:
                        response = {
                            "type": "command_ack",
                            "request_id": request_id,
                            "result": {"catalog_status": (await asyncio.to_thread(catalogs.refresh_all, host_id=requested_host))["catalog_status"]},
                        }
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
                if response.get("type") == "command_ack":
                    await transport.broadcast({"type": "catalogs", **catalogs.public_frame()})
            elif msg_type == "start_session":
                response = await asyncio.to_thread(lifecycle.start_session, msg)
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "cancel_start":
                response = await asyncio.to_thread(lifecycle.cancel_start, msg)
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "terminate_session":
                response = await asyncio.to_thread(lifecycle.terminate_session, msg)
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "wake_host":
                response = await asyncio.to_thread(lifecycle.wake_host, msg)
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "shutdown_host":
                response = await asyncio.to_thread(lifecycle.shutdown_host, msg)
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "respond_dialog":
                if not isinstance(request_id, str) or not projects.REQUEST_ID_RE.fullmatch(request_id):
                    response = protocol.command_error(None, "INVALID_REQUEST", "request_id is required")
                else:
                    pane_id = msg.get("pane_id")
                    pane_key = state.resolve(msg.get("host_id"), pane_id)
                    dialog_id = msg.get("dialog_id")
                    text = msg.get("text")
                    dialog = state.get(state.pane_dialogs, pane_key) if isinstance(pane_key, tuple) else None
                    if pane_key is state.AMBIGUOUS:
                        response = protocol.command_error(request_id, "AMBIGUOUS_PANE", "host_id is required for this pane")
                    elif pane_key is None:
                        response = protocol.command_error(request_id, "UNKNOWN_PANE", "Unknown pane")
                    elif not isinstance(dialog_id, str) or dialog is None:
                        response = protocol.command_error(request_id, "DIALOG_NOT_ACTIVE", "Dialog is no longer active")
                    elif dialog_id != dialog["dialog_id"]:
                        response = protocol.command_error(request_id, "STALE_DIALOG", "Dialog is stale")
                    elif "revision" in msg and (
                        not isinstance(msg["revision"], int)
                        or isinstance(msg["revision"], bool)
                        or msg["revision"] != dialog["revision"]
                    ):
                        response = protocol.command_error(request_id, "STALE_DIALOG", "Dialog revision is stale")
                    elif dialog["consumed"] or dialog["response_in_flight"]:
                        response = protocol.command_error(request_id, "DIALOG_ALREADY_ANSWERED", "Dialog was already answered")
                    elif dialog["checklist"] is not None:
                        response = await _checklist_answer(request_id, pane_key, dialog, msg, ip, device)
                    elif not isinstance(text, str) or not text.strip():
                        response = protocol.command_error(request_id, "INVALID_REQUEST", "text is required")
                    elif len(text) > config.MAX_PROMPT_CHARS:
                        response = protocol.command_error(request_id, "INVALID_REQUEST", "text is too long")
                    elif dialogs.free_text_allowed(dialog, text):
                        dialog["response_in_flight"] = True
                        log.info("Dialog free text from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                        audit("respond_dialog", ip, device, pane_id, f"free_text={text!r}")
                        response = await _free_text_answer(request_id, pane_key, dialog, text)
                    elif not dialogs.response_allowed(dialog, text):
                        response = protocol.command_error(request_id, "RESPONSE_NOT_ALLOWED", "Response is not an option for this dialog")
                    else:
                        # Claim before yielding to the subprocess so two
                        # WebSocket connections cannot both answer one dialog.
                        dialog["response_in_flight"] = True
                        remote = state.get(state.pane_remote_map, pane_key)
                        log.info("Dialog response from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                        audit("respond_dialog", ip, device, pane_id, f"text={text!r}")
                        kind, payload = panes.respond_action(text, form=dialog["form"])
                        try:
                            success = True
                            if dialog["text_field_focused"] and "".join(payload).isdigit():
                                # A digit would be typed into the focused
                                # free text field; Up leaves it (#72).
                                success, _output = await asyncio.to_thread(
                                    herdr.run_herdr_checked,
                                    "pane", "send-keys", pane_id, "Up",
                                    remote=remote, host_id=pane_key[0],
                                    command=herdr.command_for_host(pane_key[0]),
                                )
                                if success:
                                    dialog["text_field_focused"] = False
                            if success and kind == "keys":
                                success, _output = await asyncio.to_thread(
                                    herdr.run_herdr_checked,
                                    "pane", "send-keys", pane_id, *payload,
                                    remote=remote, host_id=pane_key[0],
                                    command=herdr.command_for_host(pane_key[0]),
                                )
                            elif success:
                                success, _output = await asyncio.to_thread(
                                    herdr.run_herdr_checked,
                                    "pane", "send-text", pane_id, payload + "\n",
                                    remote=remote, host_id=pane_key[0],
                                    command=herdr.command_for_host(pane_key[0]),
                                )
                        except Exception:
                            log.exception("Dialog response delivery failed: pane=%s", pane_id)
                            success = False
                        if not success:
                            dialog["response_in_flight"] = False
                            response = protocol.command_error(
                                request_id, "HERDR_FAILED", "Herdr did not submit the response"
                            )
                        else:
                            dialog["consumed"] = True
                            response = protocol.command_ack(request_id, {
                                "pane_id": pane_id,
                                "host_id": pane_key[0],
                                "dialog_id": dialog["dialog_id"],
                                "revision": dialog["revision"],
                            })
                # A delivery failure is retryable. Do not replay a transient
                # Herdr failure for the same request ID; the next attempt must
                # be allowed to submit again.
                if response.get("code") != "HERDR_FAILED":
                    _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "respond":
                pane_id = msg["pane_id"]
                pane_key = state.resolve(msg.get("host_id"), pane_id)
                if pane_key is state.AMBIGUOUS:
                    await ws.send(json.dumps(protocol.error("host_id required for ambiguous pane_id")))
                    continue
                if pane_key is None:
                    await ws.send(json.dumps(protocol.error("unknown pane_id")))
                    continue
                text = msg.get("text", "")
                normalized_text = text.strip().lower()
                allowed_responses = panes.SAFE_RESPONSES | state.get(state.pane_response_options, pane_key, set())
                if normalized_text not in allowed_responses:
                    await ws.send(json.dumps(protocol.error("response not in allowlist")))
                    continue
                dialog = state.get(state.pane_dialogs, pane_key)
                if dialog is not None and (dialog["consumed"] or dialog["response_in_flight"]):
                    # Legacy responses remain unacknowledged, but must still
                    # participate in the same one-winner guard as typed ones.
                    continue
                if dialog is not None and dialog["checklist"] is not None:
                    log.info("Response from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                    audit("respond", ip, device, pane_id, f"text={text!r}")
                    await _legacy_checklist_response(pane_key, dialog, text.strip())
                    continue
                if dialog is not None:
                    dialog["response_in_flight"] = True
                remote = state.get(state.pane_remote_map, pane_key)
                log.info("Response from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                audit("respond", ip, device, pane_id, f"text={text!r}")
                kind, payload = panes.respond_action(
                    text, form=dialog is not None and dialog["form"],
                )
                try:
                    if kind == "keys":
                        success, _output = await asyncio.to_thread(
                            herdr.run_herdr_checked,
                            "pane", "send-keys", pane_id, *payload,
                            remote=remote, host_id=pane_key[0],
                            command=herdr.command_for_host(pane_key[0]),
                        )
                    else:
                        success, _output = await asyncio.to_thread(
                            herdr.run_herdr_checked,
                            "pane", "send-text", pane_id, payload + "\n",
                            remote=remote, host_id=pane_key[0],
                            command=herdr.command_for_host(pane_key[0]),
                        )
                except Exception:
                    log.exception("Legacy response delivery failed: pane=%s", pane_id)
                    success = False
                if dialog is not None:
                    # Only consume the exact dialog claimed above. A poll may
                    # replace it while Herdr is running; that newer prompt must
                    # remain answerable.
                    if success and state.get(state.pane_dialogs, pane_key) is dialog:
                        dialog["consumed"] = True
                    dialog["response_in_flight"] = False
            elif msg_type == "agent_event":
                state.event_queue.put_nowait(msg)
            elif msg_type == "read_pane":
                pane_id = msg["pane_id"]
                pane_key = state.resolve(msg.get("host_id"), pane_id)
                if pane_key is state.AMBIGUOUS:
                    await ws.send(json.dumps(protocol.error("host_id required for ambiguous pane_id")))
                    continue
                if pane_key is None:
                    await ws.send(json.dumps(protocol.error("unknown pane_id")))
                    continue
                try:
                    source = herdr._read_pane_source(msg.get("source"))
                except ValueError:
                    await ws.send(json.dumps(protocol.error("invalid pane source")))
                    continue
                # herdr rejects a non-numeric --lines by printing an error and
                # exiting 0, which would reach the client as pane content.
                lines = herdr._read_pane_lines(msg.get("lines"))
                remote = state.get(state.pane_remote_map, pane_key)
                route = state.pane_cwd_map.get(pane_key)
                started = time.monotonic()
                content = await asyncio.to_thread(
                    herdr.read_pane, pane_id, remote=remote, lines=lines, source=source, host_id=pane_key[0],
                )
                if not state.route_current(pane_key, route):
                    await ws.send(json.dumps(protocol.error("pane changed during read")))
                    continue
                payload = {"type": "pane_content", "pane_id": pane_id, "host_id": pane_key[0], "content": content}
                payload["host_read_ms"] = int((time.monotonic() - started) * 1000)
                protocol.add_pane_metadata(payload, pane_id, pane_key[0])
                # Read either the page or the live tail once. A page is not
                # evidence that this subscriber has received the current tail.
                paged = any(key in msg for key in ("before", "block_limit", "max_bytes"))
                if paged:
                    before = msg.get("before")
                    if before is not None and not isinstance(before, str):
                        await ws.send(json.dumps(protocol.error("invalid transcript cursor")))
                        continue
                    try:
                        block_limit = int(msg.get("block_limit", config.TRANSCRIPT_BLOCK_LIMIT))
                        max_bytes = int(msg.get("max_bytes", config.TRANSCRIPT_PAGE_MAX_BYTES))
                    except (TypeError, ValueError, OverflowError):
                        await ws.send(json.dumps(protocol.error("invalid transcript page limits")))
                        continue
                try:
                    if paged:
                        blocks, sig, page_meta = await asyncio.to_thread(
                            transcripts.blocks.pane_block_page, pane_id, limit=block_limit, before=before,
                            max_bytes=max_bytes, host_id=pane_key[0],
                        )
                    else:
                        blocks, sig = await asyncio.to_thread(transcripts.blocks.pane_blocks, pane_id, host_id=pane_key[0])
                except Exception:
                    blocks, sig = None, None
                if not state.route_current(pane_key, route):
                    await ws.send(json.dumps(protocol.error("pane changed during read")))
                    continue
                if not paged:
                    blocks, sig = state.live_window(ws, pane_key, route, blocks, sig)
                if blocks is not None:
                    payload["output_blocks"] = blocks
                    if paged:
                        payload["output_total"] = page_meta["total"]
                        payload["output_has_more"] = page_meta["has_more"]
                        if page_meta.get("next_cursor") is not None:
                            payload["output_next_cursor"] = page_meta["next_cursor"]
                        if page_meta.get("truncated"):
                            payload["output_truncated"] = True
                    else:
                        transcripts.blocks.add_history_cursor(payload, sig)
                        if state.subscriptions.get(ws) == pane_key:
                            state.stream_sigs[(id(ws), pane_key[0], pane_key[1])] = sig
                await ws.send(json.dumps(payload))
                current = state.get(state.pane_dialogs, pane_key)
                if current is not None or state.get(state.last_statuses, pane_key) == "blocked":
                    # `choices` must remain the exact detector result. The
                    # legacy `options` field can still display TOOL_OPTIONS when
                    # detection fails, but that fallback is not actionable.
                    # Read apart from `content`: how much output the client
                    # asked for must not decide which question this is.
                    question = await asyncio.to_thread(
                        herdr.read_dialog, pane_id,
                        remote=state.get(state.pane_remote_map, pane_key), host_id=pane_key[0],
                    )
                    if not state.route_current(pane_key, route):
                        continue
                    current = state.get(state.pane_dialogs, pane_key)
                    options = panes.detect_options(question)
                    _cwd, agent, _remote, _ambiguous = state.get(state.pane_cwd_map, pane_key, (
                        "", "", state.get(state.pane_remote_map, pane_key), False
                    ))
                    agent = current["agent"] if current and not agent else agent
                    project = current["project"] if current else state.get(state.pane_project_map, pane_key, "")
                    host = current["host"] if current else state.get(state.pane_host_map, pane_key, "local")
                    observation = current.get("observation") if current else state.get(state.pane_revisions, pane_key)
                    dialog = dialogs.ensure(
                        pane_id,
                        question,
                        options,
                        agent=agent,
                        project=project,
                        host=host,
                        observation=observation,
                        workspace_id=(state.get(state.pane_workspace_map, pane_key) or ("", ""))[0],
                        workspace_name=(state.get(state.pane_workspace_map, pane_key) or ("", ""))[1],
                        tab_id=(state.get(state.pane_tab_map, pane_key) or ("", ""))[0],
                        tab_name=(state.get(state.pane_tab_map, pane_key) or ("", ""))[1],
                    )
                    await ws.send(json.dumps(dialogs.frame(dialog)))
                else:
                    dialogs.clear(pane_key)
            elif msg_type == "subscribe_pane":
                pane_id = msg.get("pane_id")
                pane_key = state.resolve(msg.get("host_id"), pane_id)
                if pane_key is state.AMBIGUOUS:
                    await ws.send(json.dumps(protocol.error("host_id required for ambiguous pane_id")))
                elif pane_key is not None:
                    previous = state.subscriptions.get(ws)
                    route = state.pane_cwd_map.get(pane_key)
                    state.subscriptions[ws] = pane_key
                    # Someone is now watching this pane live, so the poll loop
                    # returns to its floor without waiting out a backoff (#19).
                    transport.wake_poll_loop()
                    if previous is not None:
                        state.stream_sigs.pop((id(ws), previous[0], previous[1]), None)
                    try:
                        blocks, sig = await asyncio.to_thread(transcripts.blocks.pane_blocks, pane_id, host_id=pane_key[0])
                    except Exception:
                        blocks, sig = None, None
                    if not state.route_current(pane_key, route):
                        continue
                    blocks, sig = state.live_window(ws, pane_key, route, blocks, sig)
                    if blocks is not None:
                        state.stream_sigs[(id(ws), pane_key[0], pane_id)] = sig
                        payload = {"type": "pane_content", "pane_id": pane_id, "host_id": pane_key[0], "output_blocks": blocks}
                        transcripts.blocks.add_history_cursor(payload, sig)
                        protocol.add_pane_metadata(payload, pane_id, pane_key[0])
                        await ws.send(json.dumps(payload))
            elif msg_type == "unsubscribe_pane":
                previous = state.subscriptions.pop(ws, None)
                if previous is not None:
                    state.stream_sigs.pop((id(ws), previous[0], previous[1]), None)
            elif msg_type in {"send_keys", "send_text"} and request_id is not None:
                # A request_id opts into acknowledged delivery (#70); without
                # one the legacy branches below stay fire and forget.
                response = await _acknowledged_input(msg, ip, device)
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "send_keys":
                pane_id = msg["pane_id"]
                pane_key = state.resolve(msg.get("host_id"), pane_id)
                if pane_key is state.AMBIGUOUS:
                    await ws.send(json.dumps(protocol.error("host_id required for ambiguous pane_id")))
                    continue
                if pane_key is None:
                    await ws.send(json.dumps(protocol.error("unknown pane_id")))
                    continue
                keys = msg.get("keys", [])
                if not all(panes.is_safe_key(k) for k in keys):
                    await ws.send(json.dumps(protocol.error("keys contain disallowed values")))
                    continue
                remote = state.get(state.pane_remote_map, pane_key)
                log.info("Keys from %s (%s): pane=%s keys=%s", ip, device, pane_id, keys)
                audit("send_keys", ip, device, pane_id, f"keys={keys}")
                # Herdr 0.8 has no key name for Home, End, PageUp or PageDown,
                # so those travel as CSI text while everything else stays a
                # batched send-keys call. key_runs keeps the client's order.
                for kind, payload in panes.key_runs(keys):
                    if kind == "keys":
                        await asyncio.to_thread(
                            herdr.run_herdr, "pane", "send-keys", pane_id, *payload,
                            remote=remote, host_id=pane_key[0],
                        )
                    else:
                        await asyncio.to_thread(
                            herdr.run_herdr, "pane", "send-text", pane_id, payload[0],
                            remote=remote, host_id=pane_key[0],
                        )
            elif msg_type == "send_text":
                pane_id = msg["pane_id"]
                pane_key = state.resolve(msg.get("host_id"), pane_id)
                if pane_key is state.AMBIGUOUS:
                    await ws.send(json.dumps(protocol.error("host_id required for ambiguous pane_id")))
                    continue
                if pane_key is None:
                    await ws.send(json.dumps(protocol.error("unknown pane_id")))
                    continue
                text = msg.get("text", "")
                if not text or len(text) > config.MAX_SEND_TEXT_CHARS:
                    await ws.send(json.dumps(protocol.error("text empty or too long")))
                    continue
                remote = state.get(state.pane_remote_map, pane_key)
                log.info("Text from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                audit("send_text", ip, device, pane_id, f"text={text!r}")
                await asyncio.to_thread(
                    herdr.run_herdr, "pane", "send-text", pane_id, text,
                    remote=remote, host_id=pane_key[0],
                )
            elif msg_type == "send_prompt":
                # Unlike the legacy send_text/send_keys pair, this is one Herdr
                # operation: `agent prompt` owns both typing and submission.
                # Keep this additive so existing clients retain their exact
                # legacy semantics.
                if not isinstance(request_id, str) or not projects.REQUEST_ID_RE.fullmatch(request_id):
                    response = protocol.command_error(None, "INVALID_REQUEST", "request_id is required")
                else:
                    host_id = msg.get("host_id")
                    configured_host_ids = {host["id"] for host in herdr.configured_host_records()}
                    if host_id is not None and (
                        not isinstance(host_id, str)
                        or not projects.HOST_ID_RE.fullmatch(host_id)
                        or host_id not in configured_host_ids
                    ):
                        response = protocol.command_error(request_id, "UNKNOWN_HOST", "Unknown host")
                    else:
                        pane_id = msg.get("pane_id")
                        pane_key = state.resolve(host_id, pane_id)
                        if pane_key is state.AMBIGUOUS:
                            response = protocol.command_error(request_id, "AMBIGUOUS_PANE", "host_id is required for this pane")
                        elif pane_key is None:
                            response = protocol.command_error(request_id, "UNKNOWN_PANE", "Unknown pane")
                        else:
                            text = msg.get("text", "")
                            if not isinstance(text, str) or not text or len(text) > config.MAX_PROMPT_CHARS:
                                response = protocol.command_error(
                                    request_id, "INVALID_REQUEST", "text empty or too long"
                                )
                            else:
                                remote = state.get(state.pane_remote_map, pane_key)
                                log.info("Prompt from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                                audit("send_prompt", ip, device, pane_id, f"text={text!r}")
                                success, output = await asyncio.to_thread(
                                    herdr.run_herdr_checked,
                                    "agent", "prompt", pane_id, text,
                                    remote=remote,
                                    host_id=pane_key[0],
                                    command=herdr.command_for_host(pane_key[0]),
                                )
                                if success:
                                    response = protocol.command_ack(
                                        request_id, {"pane_id": pane_id, "host_id": pane_key[0]}
                                    )
                                else:
                                    response = _prompt_refusal(request_id, herdr.response_error_code(output))
                _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            elif msg_type == "create_tab":
                response = await _create_tab(msg, ip, device)
                # A failed create made no tab, so a retry must be allowed to
                # make one; a remembered success keeps a retry from making two.
                if response.get("code") != "HERDR_FAILED":
                    _remember_response(request_results, request_id, response, msg)
                await ws.send(json.dumps(response))
            # Browser client only: herdr-mobile watches the socket in a
            # foreground service and never subscribes.
            elif msg_type == "push_subscribe":
                if push.subscribe(msg.get("subscription")):
                    log.info("Push subscription added from %s (%s)", ip, device)
                await ws.send(json.dumps({"type": "push_subscribed", "ok": True}))
            elif msg_type == "push_unsubscribe":
                push.unsubscribe(msg.get("subscription"))
                await ws.send(json.dumps({"type": "push_unsubscribed", "ok": True}))
    except (ConnectionClosedError, ConnectionClosedOK):
        pass
    finally:
        if receiver is not None:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        duration = int(time.monotonic() - connected_at)
        log.info("Client disconnected: ip=%s device=%s duration=%ds", ip, device, duration)
        state.clients.discard(ws)
        state.snapshot_requests.pop(ws, None)
        state.subscriptions.pop(ws, None)
        for windows in (state.stream_sigs, state.window_routes):
            for key in [k for k in windows if k[0] == id(ws)]:
                windows.pop(key, None)


def require_auth_token():
    if not config.AUTH_TOKEN:
        raise SystemExit("HERDR_RELAY_TOKEN is required; set it before starting the relay")


async def _free_text_answer(request_id, pane_key, dialog, text):
    """Type `text` into the free text field of a question (#72).

    The row's digit focuses the field, the text fills it, and Enter submits
    it. A digit pressed while the field already has focus is typed into it,
    so the digit is left out then. Delivery stops at the first failed call;
    once the digit has gone through, the field is focused whatever happens
    next, and a retry must not press it again.
    """
    host_id, pane_id = pane_key
    remote = state.get(state.pane_remote_map, pane_key)
    steps = [("send-text", text), ("send-keys", "Enter")]
    if not dialog["text_field_focused"]:
        steps.insert(0, ("send-keys", str(dialog["free_text_row"])))
    for index, (action, value) in enumerate(steps):
        try:
            success, _output = await asyncio.to_thread(
                herdr.run_herdr_checked,
                "pane", action, pane_id, value,
                remote=remote, host_id=host_id, command=herdr.command_for_host(host_id),
            )
        except Exception:
            log.exception("Dialog free text delivery failed: pane=%s", pane_id)
            success = False
        if not success:
            dialog["response_in_flight"] = False
            return protocol.command_error(request_id, "HERDR_FAILED", "Herdr did not submit the response")
        if index == 0 and len(steps) == 3:
            dialog["text_field_focused"] = True
    dialog["consumed"] = True
    return protocol.command_ack(request_id, {
        "pane_id": pane_id,
        "host_id": host_id,
        "dialog_id": dialog["dialog_id"],
        "revision": dialog["revision"],
    })


async def _checklist_answer(request_id, pane_key, dialog, msg, ip, device):
    """Answer a question that takes several answers with all of them at once."""
    choices = msg.get("choices")
    text = msg.get("text", "")
    if not isinstance(choices, list) or not all(isinstance(choice, str) for choice in choices):
        return protocol.command_error(
            request_id, "INVALID_REQUEST", "choices is required: this question takes several answers"
        )
    if not isinstance(text, str):
        return protocol.command_error(request_id, "INVALID_REQUEST", "text must be a string")
    if len(text) > config.MAX_PROMPT_CHARS:
        return protocol.command_error(request_id, "INVALID_REQUEST", "text is too long")
    if not choices and not text.strip():
        return protocol.command_error(request_id, "INVALID_REQUEST", "choices or text is required")
    answer = dialogs.checklist_answer(dialog, choices, text)
    if answer is None:
        return protocol.command_error(request_id, "RESPONSE_NOT_ALLOWED", "Response is not an option for this dialog")
    log.info("Dialog answers from %s (%s): pane=%s choices=%r text=%r", ip, device, pane_key[1], choices, text)
    audit("respond_dialog", ip, device, pane_key[1], f"choices={choices!r} text={text!r}")
    if not await _deliver_checklist(pane_key, dialog, *answer):
        return protocol.command_error(request_id, "HERDR_FAILED", "Herdr did not submit the response")
    return protocol.command_ack(request_id, {
        "pane_id": pane_key[1],
        "host_id": pane_key[0],
        "dialog_id": dialog["dialog_id"],
        "revision": dialog["revision"],
    })


async def _legacy_checklist_response(pane_key, dialog, text):
    """Toggle one row, or submit what is ticked, for a client without choices."""
    checklist = dialog["checklist"]
    if text.lower() == panes.FORM_SUBMIT.lower():
        await _deliver_checklist(pane_key, dialog, checklist.ticked)
        return
    row = next((
        int(option.split(".", 1)[0]) for option in checklist.options[:-1]
        if option.lower() == text.lower()
    ), None)
    if row is None:
        # A globally safe response such as "yes" is no answer to this question.
        return
    if await _deliver_checklist(pane_key, dialog, checklist.ticked ^ {row}, submit=False):
        # The buttons carry the marks, and the dialog stays open for the next.
        await transport.broadcast(dialogs.frame(dialog))


async def _deliver_checklist(pane_key, dialog, ticked, text="", *, submit=True):
    """Claim the dialog, answer it, and say whether the agent took it."""
    dialog["response_in_flight"] = True
    try:
        left = await asyncio.to_thread(
            checklists.answer, pane_key, state.get(state.pane_remote_map, pane_key),
            dialog["checklist"], ticked, text, submit=submit,
        )
    except checklists.Undelivered as error:
        log.warning("Checklist answer not delivered: pane=%s: %s", pane_key[1], error)
        return False
    except Exception:
        log.exception("Checklist answer delivery failed: pane=%s", pane_key[1])
        return False
    finally:
        dialog["response_in_flight"] = False
    if submit:
        dialog["consumed"] = True
    else:
        dialogs.show_checklist(pane_key, dialog, left)
    return True


async def _acknowledged_input(msg, ip, device):
    """Deliver a `send_keys` or `send_text` that carries a `request_id` (#70).

    Validation mirrors `send_prompt`, and every Herdr call is checked: the
    answer is `command_ack` only when each call exited cleanly. A `send_keys`
    frame can take several calls (`panes.key_runs`), and delivery stops at the
    first failure, so on `HERDR_FAILED` the runs before it may have reached the
    pane.
    """
    msg_type = msg["type"]
    request_id = msg["request_id"]
    if not isinstance(request_id, str) or not projects.REQUEST_ID_RE.fullmatch(request_id):
        return protocol.command_error(None, "INVALID_REQUEST", "request_id is required")
    host_id = msg.get("host_id")
    configured_host_ids = {host["id"] for host in herdr.configured_host_records()}
    if host_id is not None and (
        not isinstance(host_id, str)
        or not projects.HOST_ID_RE.fullmatch(host_id)
        or host_id not in configured_host_ids
    ):
        return protocol.command_error(request_id, "UNKNOWN_HOST", "Unknown host")
    pane_id = msg.get("pane_id")
    pane_key = state.resolve(host_id, pane_id)
    if pane_key is state.AMBIGUOUS:
        return protocol.command_error(request_id, "AMBIGUOUS_PANE", "host_id is required for this pane")
    if pane_key is None:
        return protocol.command_error(request_id, "UNKNOWN_PANE", "Unknown pane")

    if msg_type == "send_keys":
        keys = msg.get("keys")
        # Legacy send_keys accepts an empty list as a no-op; an acknowledgement
        # would then report a delivery that never happened.
        if not isinstance(keys, list) or not keys:
            return protocol.command_error(request_id, "INVALID_REQUEST", "keys must be a non-empty list")
        if not all(panes.is_safe_key(k) for k in keys):
            return protocol.command_error(request_id, "INVALID_REQUEST", "keys contain disallowed values")
        calls = [
            ("pane", "send-keys", pane_id, *payload) if kind == "keys"
            else ("pane", "send-text", pane_id, payload[0])
            for kind, payload in panes.key_runs(keys)
        ]
        log.info("Keys from %s (%s): pane=%s keys=%s", ip, device, pane_id, keys)
        audit("send_keys", ip, device, pane_id, f"keys={keys}")
        failure = "Herdr did not deliver the keys"
    else:
        text = msg.get("text", "")
        if not isinstance(text, str) or not text or len(text) > config.MAX_SEND_TEXT_CHARS:
            return protocol.command_error(request_id, "INVALID_REQUEST", "text empty or too long")
        calls = [("pane", "send-text", pane_id, text)]
        log.info("Text from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
        audit("send_text", ip, device, pane_id, f"text={text!r}")
        failure = "Herdr did not deliver the text"

    remote = state.get(state.pane_remote_map, pane_key)
    command = herdr.command_for_host(pane_key[0])
    for args in calls:
        success, _output = await asyncio.to_thread(
            herdr.run_herdr_checked, *args, remote=remote, host_id=pane_key[0], command=command,
        )
        if not success:
            return protocol.command_error(request_id, "HERDR_FAILED", failure)
    return protocol.command_ack(request_id, {"pane_id": pane_id, "host_id": pane_key[0]})


async def _create_tab(msg, ip, device):
    """Create a tab in `workspace_id` on the host `host_id` names (#67).

    Workspace IDs are per host, so the tab is made where the client saw the
    workspace: over that host's SSH target, with its Herdr command. A frame
    without `host_id` (older clients) keeps the old meaning, the relay's own
    Herdr. The reply is `tab_created` only once Herdr reports success.
    """
    request_id = msg.get("request_id")
    if request_id is not None and (
        not isinstance(request_id, str) or not projects.REQUEST_ID_RE.fullmatch(request_id)
    ):
        return protocol.command_error(None, "INVALID_REQUEST", "request_id is required")
    # Handed to herdr as an argument, echoed in the reply and logged, so it
    # must be an id herdr could have produced, not merely present.
    workspace_id = protocol.herdr_id(msg.get("workspace_id"), "workspace_id")
    if workspace_id is None:
        return protocol.error("workspace_id required")
    host_id = msg.get("host_id")
    if host_id is None:
        remote, command = None, [config.HERDR]
    else:
        # Matched by exact id against the configured records, without the
        # HOST_ID_RE shape check the pane commands add: with no host file the
        # fallback records are named by their `HERDR_REMOTES` targets, which
        # that shape rejects, and those hosts own workspaces too.
        host = next((
            record for record in herdr.configured_host_records()
            if isinstance(host_id, str) and record["id"] == host_id
        ), None)
        if host is None:
            return protocol.command_error(request_id, "UNKNOWN_HOST", "Unknown host")
        remote, command = hosts.ssh_target(host), hosts.herdr_command(host)
    log.info("Create tab from %s (%s): host=%s workspace=%s", ip, device, host_id, workspace_id)
    audit("create_tab", ip, device, "", f"host={host_id} workspace={workspace_id}")
    success, _output = await asyncio.to_thread(
        herdr.run_herdr_checked,
        "tab", "create", "--workspace", workspace_id, "--focus",
        remote=remote, host_id=host_id, command=command,
    )
    if not success:
        return protocol.command_error(request_id, "HERDR_FAILED", "Herdr did not create the tab")
    response = {"type": "tab_created", "ok": True, "workspace_id": workspace_id}
    if host_id is not None:
        response["host_id"] = host_id
    if request_id is not None:
        response["request_id"] = request_id
    return response


def _request_fingerprint(msg):
    return json.dumps(
        {key: value for key, value in msg.items() if key != "request_id"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _remember_response(request_results, request_id, response, msg):
    if not isinstance(request_id, str) or not request_id:
        return
    request_results[request_id] = (_request_fingerprint(msg), response)
    if len(request_results) > 512:
        request_results.pop(next(iter(request_results)))


async def main():
    require_auth_token()
    loop = asyncio.get_running_loop()
    state.event_loop = loop
    # Reconcile before accepting clients so an orphaned bookmark is never briefly
    # presented as available after a host configuration change.
    await asyncio.to_thread(projects.public_snapshot)
    await asyncio.to_thread(catalogs.refresh_all)
    await asyncio.to_thread(lifecycle.recover_start_operations)
    server = await serve(
        handle_client,
        "0.0.0.0",
        config.WS_PORT,
        process_request=process_request,
        ping_interval=config.WS_PING_INTERVAL,
        ping_timeout=config.WS_PING_TIMEOUT,
    )
    background_tasks = [
        asyncio.create_task(transport.poll_loop(), name="poll-loop"),
        asyncio.create_task(transport.event_push(), name="event-push"),
        asyncio.create_task(transport.catalog_loop(), name="catalog-loop"),
    ]
    host_ids = [host["id"] for host in herdr.configured_host_records()]
    log.info("herdr-remote relay on :%d (WebSocket + HTTP)", config.WS_PORT)
    log.info("Polling configured hosts: %s", ", ".join(host_ids))
    stop = loop.create_future()
    for task in background_tasks:
        task.add_done_callback(lambda completed: fail_on_background_exit(completed, stop))
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set_result, None)
    try:
        await stop
    finally:
        server.close()
        await server.wait_closed()
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
