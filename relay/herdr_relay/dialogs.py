"""Relay-owned identity and capabilities for blocked-agent dialogs.

The terminal text is only an observation.  A response must be tied to the
particular observed prompt that produced it, otherwise a delayed phone tap can
answer a different question after the agent has redrawn its screen.
"""
import hashlib
import json

from . import panes, protocol, state


def _prompt_key(prompt, choices, *, agent, project, host):
    # The prompt is a whole captured screen, and a TUI redraws spinners,
    # timers, banners and its cursor while one question stands. Only the
    # question block (see panes.question_block) is identity; a prompt with no
    # option line to anchor on is keyed on all of its text.
    question = panes.question_block(prompt, choices)
    return json.dumps(
        # Agent/project labels are display metadata and may be absent on a
        # pushed hook event. Host plus pane identity (used by the caller) and
        # the question/choices define the answerable observation.
        [host, prompt if question is None else question, choices],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _valid_observation(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _metadata_value(value, *, identifier=None):
    """Normalize one optional Herdr identity/display value for wire use.

    `identifier` names the id field the value is, for the refusal log.
    """
    return protocol.public_identifier(value, identifier) if identifier else protocol.public_text(value)


def ensure(
    pane_id, prompt, choices, *, agent="", project="", host="local", observation=None,
    workspace_id=None, workspace_name=None, tab_id=None, tab_name=None,
):
    """Return the current dialog, creating a new revision when it changed.

    Dialog IDs remain stable while the observed question and choices remain
    the same, however the rest of the screen is redrawn.  Counters survive pane cleanup so a pane ID reused by a later agent
    cannot accidentally receive an old dialog ID.
    """
    # An undetected prompt has no relay-verified answer.  The legacy wire can
    # still display its historical fallback, but typed responses must not turn
    # that fallback into a claimed capability.
    normalized_choices = list(choices or [])
    observation = _valid_observation(observation)
    workspace_id = _metadata_value(workspace_id, identifier="workspace_id")
    tab_id = _metadata_value(tab_id, identifier="tab_id")
    # A label names its id, so one whose id was refused goes with it.
    metadata = {
        "workspace_id": workspace_id,
        "workspace_name": _metadata_value(workspace_name) if workspace_id else None,
        "tab_id": tab_id,
        "tab_name": _metadata_value(tab_name) if tab_id else None,
    }
    prompt_key = _prompt_key(
        prompt or "", normalized_choices, agent=agent, project=project, host=host
    )
    key = state.pane_key(host, pane_id)
    current = state.get(state.pane_dialogs, key)
    if current is not None and not (prompt or "").strip():
        # A read that failed or came back empty says nothing about the question.
        return current
    if current is not None and current["prompt_key"] == prompt_key:
        current_observation = _valid_observation(current.get("observation"))
        observation_changed = (
            current_observation is not None
            and observation is not None
            and current_observation != observation
        )
        if not observation_changed or not current["consumed"]:
            # Do not treat a missing output revision as evidence that a new
            # prompt appeared. In particular, a consumed dialog remains
            # consumed until a concrete revision proves a new observation.
            if not current["consumed"] and observation is not None:
                current["observation"] = observation
            # Focus moves while the question stands still; delivery reads it.
            # While a delivery runs it owns focus, and a capture taken before
            # its first step would otherwise undo what that step did.
            if not current["response_in_flight"]:
                current["text_field_focused"] = panes.text_field_focused(prompt)
            # The footer is outside the identity, so it can arrive after the
            # question did. The capability is only ever gained here: a capture
            # that misses the footer does not take it back from a client.
            if not current["raw_input_allowed"] and not current["consumed"]:
                row = panes.free_text_row(prompt, current["choices"])
                if row is not None:
                    current["raw_input_allowed"] = True
                    current["free_text_row"] = row
            if not current["agent"] and agent:
                current["agent"] = agent
            if not current["project"] and project:
                current["project"] = project
            for field, value in ((
                ("workspace_id", workspace_id), ("workspace_name", workspace_name),
                ("tab_id", tab_id), ("tab_name", tab_name),
            )):
                if value is not None:
                    current[field] = metadata[field] or ""
            return current

    free_text_row = panes.free_text_row(prompt, normalized_choices)
    revision = state.get(state.pane_dialog_revisions, key, 0) + 1
    state.pane_dialog_revisions[key] = revision
    digest = hashlib.sha256(f"{pane_id}\0{revision}\0{prompt_key}".encode("utf-8")).hexdigest()[:24]
    dialog = {
        "dialog_id": f"dlg-{digest}",
        "revision": revision,
        "pane_id": pane_id,
        "prompt": panes.display_prompt(prompt, normalized_choices),
        "prompt_key": prompt_key,
        "observation": observation,
        "choices": normalized_choices,
        # Arbitrary text is claimed only where the relay knows how to deliver
        # it: the free text row of a Claude Code (#72) or OpenCode question.
        "raw_input_allowed": free_text_row is not None,
        "free_text_row": free_text_row,
        "text_field_focused": panes.text_field_focused(prompt),
        # How an answer is delivered (see panes.respond_action).
        "form": panes.opencode_form(prompt) is not None,
        "agent": agent,
        "project": project,
        "host": host,
        **metadata,
        "consumed": False,
        "response_in_flight": False,
    }
    state.pane_dialogs[key] = dialog
    legacy_choices = normalized_choices or panes.TOOL_OPTIONS
    state.pane_response_options[key] = {choice.lower() for choice in legacy_choices}
    return dialog


def frame(dialog, *, reduced=False):
    """Build a wire frame from one dialog state for every emission path."""
    result = {
        "type": "blocked",
        "pane_id": dialog["pane_id"],
        "prompt": dialog["prompt"],
        # `options` is the existing native field; `choices` is the explicit
        # dialog-owned name used by new clients.
        "options": list(dialog["choices"] or panes.TOOL_OPTIONS),
        "choices": list(dialog["choices"]),
        "dialog_id": dialog["dialog_id"],
        "revision": dialog["revision"],
        "raw_input_allowed": dialog["raw_input_allowed"],
        "host_id": dialog.get("host", "local"),
    }
    if not reduced:
        result.update({
            "agent": dialog["agent"],
            "project": dialog["project"],
            "host": dialog["host"],
        })
    for prefix in ("workspace", "tab"):
        identifier = _metadata_value(dialog.get(f"{prefix}_id"), identifier=f"{prefix}_id")
        if not identifier:
            continue
        result[f"{prefix}_id"] = identifier
        label = _metadata_value(dialog.get(f"{prefix}_name"))
        if label:
            result[f"{prefix}_name"] = label
    # Activity titles are meaningful only while the agent is working. Blocked
    # dialogs are waiting-state frames, so deliberately omit this field.
    return result


def clear(pane_id):
    """Forget active dialog and choices when a pane is no longer blocked."""
    if isinstance(pane_id, tuple):
        key = pane_id
        pane_id = key[1]
    else:
        key = pane_id
    state.pop(state.pane_dialogs, key)
    state.pop(state.pane_response_options, key)


def free_text_allowed(dialog, text):
    """True when `text` is a free-text answer this dialog can take.

    A listed choice is never free text, so the two delivery paths cannot
    overlap. The text is typed into a one-line field of a live TUI, so it must
    be printable: a newline would submit early, and an escape sequence would
    drive the TUI instead of filling the field.
    """
    return (
        dialog["raw_input_allowed"]
        and not response_allowed(dialog, text)
        and text.isprintable()
    )


def response_allowed(dialog, text):
    """Check a response against this exact dialog's choices.

    Legacy ``respond`` retains its global safe-response fallback. The typed
    command deliberately does not: even a globally safe ``yes`` is stale when
    the current dialog only offers a different choice set.
    """
    normalized = text.strip().lower()
    return normalized in {
        choice.lower() for choice in dialog["choices"]
    }
