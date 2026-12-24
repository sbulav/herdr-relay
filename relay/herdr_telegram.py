#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["python-telegram-bot>=21.0", "websockets>=14.0"]
# ///
"""herdr-remote Telegram bot — monitor and approve agents from Telegram."""
import asyncio
import json
import os
import logging
import re
import secrets

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("herdr-tg")

TOKEN = os.environ.get("HERDR_TG_TOKEN", "")
CHAT_ID = os.environ.get("HERDR_TG_CHAT_ID", "")
RELAY_WS = os.environ.get("HERDR_RELAY", "ws://127.0.0.1:8375")

if not TOKEN:
    print("Set HERDR_TG_TOKEN (from @BotFather)")
    exit(1)

# State
pending: dict[int, tuple[str, str]] = {}  # message_id -> (host_id, pane_id)
# (host_id, pane_id) -> (dialog, message_id) of the question last shown for it
dialog_messages: dict[tuple[str, str], tuple[tuple, int]] = {}
agents: list[dict] = []       # current agent list from relay
prev_statuses: dict[tuple[str, str], str] = {}  # (host_id, pane_id) -> status
relay_connected = False
send_target: tuple[str, str] | None = None  # selected (host_id, pane_id)
daily_stats: dict[tuple[str, str], dict] = {}  # pane key -> stats
callback_targets: dict[str, dict] = {}  # compact Telegram callback token -> pane/action
MAX_CALLBACK_TARGETS = 4096


def pane_key(agent: dict) -> tuple[str, str]:
    return (agent.get("host_id") or agent.get("host", "local"), agent["pane_id"])


def pane_payload(agent: dict, action: str | None = None) -> dict:
    payload = {"pane_id": agent["pane_id"], "host_id": pane_key(agent)[0]}
    if action:
        payload["action"] = action
    return payload


def callback_data(agent: dict, action: str | None = None, response: str | None = None) -> str:
    """Store a callback target server-side; Telegram allows only 64 UTF-8 bytes."""
    while True:
        token = secrets.token_urlsafe(9)
        if token not in callback_targets:
            break
    target = pane_payload(agent, action)
    if response is not None:
        target["response"] = response
    callback_targets[token] = target
    while len(callback_targets) > MAX_CALLBACK_TARGETS:
        callback_targets.pop(next(iter(callback_targets)))
    return token


def decode_callback(raw: str | None) -> dict | None:
    """Decode a current token or safely upgrade an old hostless JSON callback."""
    if not isinstance(raw, str):
        return None
    target = callback_targets.get(raw)
    if target is not None:
        return dict(target)
    try:
        target = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(target, dict) or not isinstance(target.get("pane_id"), str):
        return None
    if "host_id" not in target:
        matches = [agent for agent in agents if agent.get("pane_id") == target["pane_id"]]
        if len(matches) != 1:
            return None
        target["host_id"] = pane_key(matches[0])[0]
    if not isinstance(target.get("host_id"), str) or not target["host_id"]:
        return None
    return target


# --- Relay communication ---

async def send_to_relay(host_id: str, pane_id: str, text: str):
    """Send a response to the relay via WebSocket."""
    import websockets
    try:
        async with websockets.connect(RELAY_WS) as ws:
            await ws.send(json.dumps({"type": "respond", "host_id": host_id, "pane_id": pane_id, "text": text}))
    except Exception as e:
        log.warning(f"Failed to send to relay: {e}")


async def read_pane(host_id: str, pane_id: str, lines: int = 15) -> str:
    """Read pane content from relay."""
    import websockets
    try:
        async with websockets.connect(RELAY_WS) as ws:
            # Telegram reads are explicit/manual history requests. Keep them
            # separate from the relay's visible-screen default used for polling.
            await ws.send(json.dumps({
                "type": "read_pane",
                "host_id": host_id,
                "pane_id": pane_id,
                "lines": lines,
                "source": "recent",
            }))
            raw = await asyncio.wait_for(ws.recv(), timeout=5)
            msg = json.loads(raw)
            # Might get an agents broadcast first, skip to pane_content
            for _ in range(5):
                if msg.get("type") == "pane_content":
                    return msg.get("content", "(empty)")
                raw = await asyncio.wait_for(ws.recv(), timeout=3)
                msg = json.loads(raw)
    except Exception as e:
        return f"(error reading pane: {e})"
    return "(no response)"


# --- Auth guard ---

def authorized(update: Update) -> bool:
    """Reject messages from unauthorized users."""
    if not CHAT_ID:
        return True  # No restriction if CHAT_ID not set (first-run discovery mode)
    return str(update.effective_chat.id) == CHAT_ID


# --- Bot commands ---

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /start command."""
    await update.message.reply_text(
        "herdr-remote bot\n\n"
        "Commands:\n"
        "/agents — list all agents\n"
        "/status — relay connection info\n"
        "/read — read last output from an agent\n"
        "/send — send text to an agent\n"
        "/trust — trust all tools for a blocked agent\n"
        "/interrupt — send Ctrl+C to an agent\n\n"
        "Pick an agent from the menu, then type — no reply needed.\n"
        "You'll get notified when agents block or finish.\n\n"
        f"Chat ID: {update.effective_chat.id}"
    )


async def cmd_agents(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /agents — list current agents with status."""
    if not agents:
        await update.message.reply_text("No agents connected." if relay_connected else "Not connected to relay.")
        return

    blocked = [a for a in agents if a.get("status") == "blocked"]
    working = [a for a in agents if a.get("status") == "working"]
    idle = [a for a in agents if a.get("status") in ("idle", "unknown")]

    lines = []
    if blocked:
        lines.append("BLOCKED:")
        for a in blocked:
            host = f" @{a['host']}" if a.get('host', 'local') != 'local' else ''
            lines.append(f"  {a['project']} ({a['agent']}){host}")
    if working:
        lines.append("WORKING:")
        for a in working:
            host = f" @{a['host']}" if a.get('host', 'local') != 'local' else ''
            lines.append(f"  {a['project']} ({a['agent']}){host}")
    if idle:
        lines.append("IDLE:")
        for a in idle:
            host = f" @{a['host']}" if a.get('host', 'local') != 'local' else ''
            lines.append(f"  {a['project']} ({a['agent']}){host}")

    await update.message.reply_text("\n".join(lines))


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /status — show connection info."""
    b = len([a for a in agents if a.get("status") == "blocked"])
    w = len([a for a in agents if a.get("status") == "working"])
    i = len([a for a in agents if a.get("status") in ("idle", "unknown")])

    status = "Connected" if relay_connected else "Disconnected"
    text = (
        f"Relay: {RELAY_WS}\n"
        f"Status: {status}\n"
        f"Agents: {len(agents)} ({b} blocked, {w} working, {i} idle)"
    )
    await update.message.reply_text(text)


async def cmd_read(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /read [project] — read pane output."""
    args = ctx.args
    if not args:
        # Show agent picker
        if not agents:
            await update.message.reply_text("No agents. Use /agents to check.")
            return
        keyboard = [[InlineKeyboardButton(
            f"{a['project']} ({a['agent']})",
            callback_data=callback_data(a, "read")
        )] for a in agents[:8]]
        await update.message.reply_text("Read which agent?", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    # Find agent by project name
    query = " ".join(args).lower()
    match = next((a for a in agents if query in a.get("project", "").lower() or query in a.get("agent", "").lower()), None)
    if not match:
        await update.message.reply_text(f"No agent matching '{query}'. Use /agents to see list.")
        return

    content = await read_pane(*pane_key(match))
    if len(content) > 3500:
        content = content[-3500:]
    msg = await update.message.reply_text(f"{match['project']}:\n\n{content}")
    # Store pane_id so user can reply to this message to send text
    pending[msg.message_id] = pane_key(match)


async def cmd_interrupt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /interrupt [project] — send Ctrl+C."""
    args = ctx.args
    if not args:
        if not agents:
            await update.message.reply_text("No agents.")
            return
        working = [a for a in agents if a.get("status") in ("working", "blocked")]
        if not working:
            await update.message.reply_text("No active agents to interrupt.")
            return
        keyboard = [[InlineKeyboardButton(
            f"{a['project']} ({a['agent']})",
            callback_data=callback_data(a, "interrupt")
        )] for a in working[:8]]
        await update.message.reply_text("Interrupt which agent?", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    query = " ".join(args).lower()
    match = next((a for a in agents if query in a.get("project", "").lower() or query in a.get("agent", "").lower()), None)
    if not match:
        await update.message.reply_text(f"No agent matching '{query}'.")
        return

    import websockets
    try:
        async with websockets.connect(RELAY_WS) as ws:
            await ws.send(json.dumps({"type": "send_keys", **pane_payload(match), "keys": ["Ctrl+c"]}))
        await update.message.reply_text(f"Sent Ctrl+C to {match['project']}")
    except Exception as e:
        await update.message.reply_text(f"Failed: {e}")


async def cmd_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /send [project] [text] — send text + Enter to a pane."""
    args = ctx.args
    if not args:
        if not agents:
            await update.message.reply_text("No agents.")
            return
        keyboard = [[InlineKeyboardButton(
            f"{a['project']} ({a['agent']})",
            callback_data=callback_data(a, "select_send")
        )] for a in agents[:8]]
        await update.message.reply_text("Send to which agent?\n(After selecting, reply with your text)", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    query = args[0].lower()
    match = next((a for a in agents if query in a.get("project", "").lower() or query in a.get("agent", "").lower()), None)
    if not match:
        await update.message.reply_text(f"No agent matching '{query}'. Use /agents to see list.")
        return

    text = " ".join(args[1:])
    if not text:
        msg = await update.message.reply_text(f"Selected {match['project']}. Reply to this message with text to send.")
        pending[msg.message_id] = pane_key(match)
        return

    import websockets
    try:
        async with websockets.connect(RELAY_WS) as ws:
            await ws.send(json.dumps({"type": "send_text", **pane_payload(match), "text": text}))
            await ws.send(json.dumps({"type": "send_keys", **pane_payload(match), "keys": ["Enter"]}))
        await update.message.reply_text(f"Sent to {match['project']}: {text}")
    except Exception as e:
        await update.message.reply_text(f"Failed: {e}")


async def cmd_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /reply [project] — show agent output then accept input."""
    global send_target
    args = ctx.args

    if not agents:
        await update.message.reply_text("No agents.")
        return

    if not args:
        keyboard = [[InlineKeyboardButton(
            f"{a['project']} ({a['agent']})",
            callback_data=callback_data(a, "select_reply")
        )] for a in agents[:8]]
        await update.message.reply_text("Reply to which agent?", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    query = " ".join(args).lower()
    match = next((a for a in agents if query in a.get("project", "").lower() or query in a.get("agent", "").lower()), None)
    if not match:
        await update.message.reply_text(f"No agent matching '{query}'.")
        return

    # Show output then set send target
    content = await read_pane(*pane_key(match))
    if len(content) > 3000:
        content = content[-3000:]
    send_target = pane_key(match)
    await update.message.reply_text(f"{match['project']}:\n\n{content}\n\n--- Type your response below ---")


async def cmd_trust(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /trust [project] — send 'trust, always allow' to a blocked agent."""
    args = ctx.args
    blocked = [a for a in agents if a.get("status") == "blocked"]

    if not blocked:
        await update.message.reply_text("No blocked agents.")
        return

    if not args:
        keyboard = [[InlineKeyboardButton(
            f"{a['project']} ({a['agent']})",
            callback_data=callback_data(a, "trust")
        )] for a in blocked[:8]]
        await update.message.reply_text("Trust which agent?", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    query = " ".join(args).lower()
    match = next((a for a in blocked if query in a.get("project", "").lower() or query in a.get("agent", "").lower()), None)
    if not match:
        await update.message.reply_text(f"No blocked agent matching '{query}'.")
        return

    await send_to_relay(*pane_key(match), "trust, always allow")
    await update.message.reply_text(f"Trusted {match['project']} (always allow)")


async def cmd_digest(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /digest — show today's agent activity summary."""
    if not daily_stats:
        await update.message.reply_text("No activity recorded yet today.")
        return

    lines = ["Today's activity:\n"]
    sorted_agents = sorted(daily_stats.values(), key=lambda x: x.get("working_mins", 0), reverse=True)
    for s in sorted_agents:
        blocked = f", blocked {s['blocked_count']}x" if s.get("blocked_count") else ""
        mins = s.get("working_mins", 0)
        time_str = f"{mins}m" if mins < 60 else f"{mins//60}h{mins%60}m"
        lines.append(f"  {s['project']} ({s['agent']}): {time_str} working{blocked}")

    await update.message.reply_text("\n".join(lines))


# --- Callback handler (buttons) ---

async def handle_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle inline keyboard button presses."""
    query = update.callback_query
    if CHAT_ID and str(update.effective_chat.id) != CHAT_ID:
        await query.answer("Unauthorized")
        return

    data = decode_callback(query.data)
    if data is None:
        await query.answer("Agent is no longer available")
        return
    await query.answer()
    action = data.get("action", "respond")

    if action == "read":
        content = await read_pane(data["host_id"], data["pane_id"])
        if len(content) > 3500:
            content = content[-3500:]
        msg = await query.message.reply_text(f"{content}")
        pending[msg.message_id] = (data["host_id"], data["pane_id"])
        return

    if action == "interrupt":
        import websockets
        try:
            async with websockets.connect(RELAY_WS) as ws:
                await ws.send(json.dumps({"type": "send_keys", "host_id": data["host_id"], "pane_id": data["pane_id"], "keys": ["Ctrl+c"]}))
            await query.message.reply_text("Sent Ctrl+C")
        except Exception as e:
            await query.message.reply_text(f"Failed: {e}")
        return

    if action == "select_send":
        global send_target
        send_target = (data["host_id"], data["pane_id"])
        agent_name = next((a['project'] for a in agents if pane_key(a) == send_target), '?')
        await query.message.reply_text(f"Ready. Type your message — it will be sent to {agent_name}.")
        return

    if action == "select_reply":
        send_target = (data["host_id"], data["pane_id"])
        agent_name = next((a['project'] for a in agents if pane_key(a) == send_target), '?')
        content = await read_pane(*send_target)
        if len(content) > 3000:
            content = content[-3000:]
        await query.message.reply_text(f"{agent_name}:\n\n{content}\n\n--- Type your response below ---")
        return

    if action == "trust":
        await send_to_relay(data["host_id"], data["pane_id"], "trust, always allow")
        agent_name = next((a['project'] for a in agents if pane_key(a) == (data["host_id"], data["pane_id"])), '?')
        await query.message.reply_text(f"Trusted {agent_name} (always allow)")
        return

    # Default: respond to blocked agent
    pane_id = data["pane_id"]
    host_id = data["host_id"]
    response = data["response"]
    await send_to_relay(host_id, pane_id, response)
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(f"Sent: `{response}`", parse_mode="Markdown")


# --- Free text reply ---

async def handle_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Send text to an agent. Uses send_target if set, or reply-to-message."""
    global send_target
    
    # Check if there's an active send target (from /send picker)
    target = None
    if send_target:
        target = send_target
        send_target = None  # one-shot
    elif update.message.reply_to_message:
        orig_id = update.message.reply_to_message.message_id
        target = pending.get(orig_id)
    
    if not target:
        return  # Not a reply and no send target — ignore

    import websockets
    try:
        async with websockets.connect(RELAY_WS) as ws:
            host_id, pane_id = target
            await ws.send(json.dumps({"type": "send_text", "host_id": host_id, "pane_id": pane_id, "text": update.message.text}))
            await ws.send(json.dumps({"type": "send_keys", "host_id": host_id, "pane_id": pane_id, "keys": ["Enter"]}))
        await update.message.reply_text("Sent")
    except Exception as e:
        await update.message.reply_text(f"Failed: {e}")


# --- Blocked notification ---

TOOL_BUTTONS = [
    ("Yes (once)", "yes, single permission"),
    ("Trust (always)", "trust, always allow"),
    ("No", "no (tab to edit)"),
]

SUBAGENT_BUTTONS = [
    ("Approve all", "approve all pending"),
    ("Configure", "configure individually"),
    ("Cancel", "exit (cancel subagents)"),
]


def _option_label(opt: str) -> str:
    if ", " in opt:
        return opt.split(",", 1)[0]
    m = re.match(r"^\d+\.\s+(.+)$", opt)
    return m.group(1) if m else opt


def make_keyboard(host_id: str, pane_id: str, options: list[str] | None) -> InlineKeyboardMarkup:
    joined = " ".join(options or []).lower()
    if options and "yes, single permission" in joined:
        buttons = TOOL_BUTTONS
    elif options and "approve all" in joined:
        buttons = SUBAGENT_BUTTONS
    else:
        buttons = [(_option_label(opt), opt) for opt in (options or ["1. Yes", "2. No"])]

    keyboard = [
        [InlineKeyboardButton(label, callback_data=callback_data(
            {"host_id": host_id, "pane_id": pane_id}, response=resp
        ))]
        for label, resp in buttons
    ]
    return InlineKeyboardMarkup(keyboard)


async def notify_blocked(app: Application, host_id: str, pane_id: str, agent: str, project: str, prompt: str, options: list[str] | None, dialog: tuple | None = None):
    if not CHAT_ID:
        return
    text = f"*{agent}* blocked in `{project}`\n\n```\n{prompt[:400]}\n```"
    keyboard = make_keyboard(host_id, pane_id, options)
    shown, message_id = dialog_messages.get((host_id, pane_id), (None, None))
    if dialog is not None and shown == dialog:
        # The same question with other marks: its buttons change, and nobody
        # needs a second message about it.
        try:
            await app.bot.edit_message_reply_markup(
                chat_id=int(CHAT_ID), message_id=message_id, reply_markup=keyboard
            )
            return
        except Exception as e:
            log.info(f"Could not update message {message_id}: {e}")
    msg = await app.bot.send_message(
        chat_id=int(CHAT_ID), text=text, parse_mode="Markdown", reply_markup=keyboard
    )
    pending[msg.message_id] = (host_id, pane_id)
    if dialog is not None:
        dialog_messages[(host_id, pane_id)] = (dialog, msg.message_id)


# --- Relay listener ---

async def relay_listener(app: Application):
    """Persistent WebSocket connection to relay."""
    import websockets
    global agents, relay_connected, prev_statuses

    while True:
        try:
            async with websockets.connect(RELAY_WS) as ws:
                relay_connected = True
                log.info(f"Connected to relay at {RELAY_WS}")
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    if msg.get("type") == "agents":
                        new_agents = msg.get("agents", [])
                        # Detect status transitions
                        if CHAT_ID:
                            import time
                            now = time.time()
                            for a in new_agents:
                                key = pane_key(a)
                                new_status = a.get("status", "unknown")
                                old_status = prev_statuses.get(key)

                                # Update daily stats
                                if key not in daily_stats:
                                    daily_stats[key] = {"agent": a.get("agent",""), "project": a.get("project",""), "blocked_count": 0, "working_mins": 0, "last_change": now}
                                ds = daily_stats[key]
                                if old_status == "working" and old_status != new_status:
                                    elapsed = (now - ds["last_change"]) / 60
                                    ds["working_mins"] += int(elapsed)
                                if new_status == "blocked" and old_status != "blocked":
                                    ds["blocked_count"] += 1
                                if old_status != new_status:
                                    ds["last_change"] = now

                                if old_status and old_status != new_status:
                                    if new_status == "idle" and old_status in ("working", "blocked"):
                                        try:
                                            await app.bot.send_message(
                                                chat_id=int(CHAT_ID),
                                                text=f"{a['project']} ({a['agent']}) finished."
                                            )
                                        except Exception:
                                            pass
                                prev_statuses[key] = new_status
                        agents = new_agents

                    elif msg.get("type") == "blocked":
                        await notify_blocked(
                            app,
                            host_id=msg.get("host_id") or msg.get("host", "local"),
                            pane_id=msg["pane_id"],
                            agent=msg.get("agent", "unknown"),
                            project=msg.get("project", ""),
                            prompt=msg.get("prompt", ""),
                            options=msg.get("options"),
                            dialog=(msg["dialog_id"], msg.get("revision")) if msg.get("dialog_id") else None,
                        )
        except Exception as e:
            relay_connected = False
            log.warning(f"Relay connection lost: {e}, reconnecting in 5s...")
            await asyncio.sleep(5)


# --- Main ---

def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    if CHAT_ID:
        auth_filter = filters.Chat(chat_id=int(CHAT_ID))
    else:
        auth_filter = filters.ALL  # No restriction in discovery mode

    app.add_handler(CommandHandler("agents", cmd_agents, filters=auth_filter))
    app.add_handler(CommandHandler("status", cmd_status, filters=auth_filter))
    app.add_handler(CommandHandler("read", cmd_read, filters=auth_filter))
    app.add_handler(CommandHandler("reply", cmd_reply, filters=auth_filter))
    app.add_handler(CommandHandler("send", cmd_send, filters=auth_filter))
    app.add_handler(CommandHandler("trust", cmd_trust, filters=auth_filter))
    app.add_handler(CommandHandler("digest", cmd_digest, filters=auth_filter))
    app.add_handler(CommandHandler("interrupt", cmd_interrupt, filters=auth_filter))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & auth_filter, handle_text))

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def run():
        async with app:
            await app.start()
            await app.updater.start_polling()
            await relay_listener(app)

    loop.run_until_complete(run())


if __name__ == "__main__":
    main()
