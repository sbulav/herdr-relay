"""Answering a question that takes several answers.

A row is toggled, never set, and neither agent says when it has redrawn its
menu. So every key is followed by a read of the pane: what is sent next comes
from what the screen shows, and an attempt that stopped half-way is picked up
where it stopped instead of toggling its rows back.
"""
import time

from . import herdr, panes

# How long one key may take to show on the screen, and how often to look.
SETTLE_SECONDS = 3.0
READ_INTERVAL_SECONDS = 0.1
# A row can need a second key: ticking a row that holds text opens its field in
# OpenCode, and leaving that field ticks the row whatever was wanted of it.
TOGGLE_ROUNDS = 4
_MAX_ROWS = 99


class Undelivered(Exception):
    """The answer did not reach the agent, or cannot be shown to have."""


def answer(pane_key, remote, asked, ticked, text="", *, submit=True):
    """Tick exactly the rows `ticked`, type `text`, and confirm the question.

    `asked` is the checklist the client answered. Blocks while it reads and
    writes the pane, and raises Undelivered. Returns the checklist as it was
    left, before it was confirmed.
    """
    pane = _Pane(pane_key, remote, asked)
    now = _leave_field(pane, pane.settle(lambda _screen, current: current is not None))
    now = _tick(pane, now, frozenset(ticked), keep=asked.text_row if text else None)
    if text:
        now = _type(pane, now, asked.text_row, text)
    if submit:
        _confirm(pane, now)
    return now


class _Pane:
    def __init__(self, pane_key, remote, asked):
        self.host_id, self.pane_id = pane_key
        self.remote = remote
        self.asked = asked

    def send(self, action, value):
        success, _output = herdr.run_herdr_checked(
            "pane", action, self.pane_id, value,
            remote=self.remote, host_id=self.host_id,
            command=herdr.command_for_host(self.host_id),
        )
        if not success:
            raise Undelivered(f"Herdr refused {action}")

    def settle(self, reached):
        """Read until `reached(screen, checklist)`, and return that checklist.

        `checklist` is None once the pane asks something else. An empty read
        says nothing about the question, so it is not shown to `reached`.
        """
        deadline = time.monotonic() + SETTLE_SECONDS
        while True:
            screen = herdr.read_dialog(self.pane_id, self.remote, self.host_id)
            if (screen or "").strip():
                current = panes.checklist(screen)
                if self.asked.asks_the_same(current):
                    self.asked = current = current.seen_after(self.asked)
                else:
                    current = None
                if reached(screen, current):
                    return current
            if time.monotonic() >= deadline:
                raise Undelivered("the screen did not change as expected")
            time.sleep(READ_INTERVAL_SECONDS)

    def press(self, key, reached):
        self.send("send-keys", key)
        return self.settle(reached)


def _leave_field(pane, now):
    """Bring the cursor to a row where a digit toggles instead of being typed."""
    while now.editing or now.on_button:
        before = (now.editing, now.on_button)
        now = pane.press("Up", lambda _screen, current, before=before: (
            current is not None and (current.editing, current.on_button) != before
        ))
    return now


def _digit(pane, now, row):
    """Press the digit of `row`, and see it toggle that row or open its field.

    OpenCode types a digit into the row that takes text for as long as its
    cursor rests there, field open or not, and the screen does not show where
    the cursor is. Such a digit is taken out again. The field is open by then,
    and leaving it takes the cursor away from the row.
    """
    before = now
    now = pane.press(str(row), lambda _screen, current: (
        current is not None and (current.editing or current.ticked != before.ticked)
    ))
    held = _packed(before.rows[-1] if before.text_row is None else before.typed)
    if now.editing and _packed(now.typed) != held:
        now = pane.press("Backspace", lambda _screen, current: (
            current is not None and _packed(current.typed) == held
        ))
    return now


def _packed(text):
    """Text as compared between reads, where a narrow pane may wrap it."""
    return "".join(text.split())


def _tick(pane, now, wanted, keep):
    """Toggle the rows that differ from `wanted`, all but the row `keep`."""
    for _round in range(TOGGLE_ROUNDS):
        rows = sorted((now.ticked ^ wanted) - {keep})
        if not rows:
            return now
        for row in rows:
            # One key per call: Claude Code drops two that arrive together.
            now = _digit(pane, now, row)
            if now.editing:
                now = _leave_field(pane, now)
                break
    raise Undelivered("the rows did not take the requested marks")


def _type(pane, now, row, text):
    if now.form:
        now = _digit(pane, now, row)
    else:
        for _step in range(_MAX_ROWS):
            if now.editing:
                break
            cursor = now.cursor
            now = pane.press("Down", lambda _screen, current, cursor=cursor: (
                current is not None and (current.editing or current.cursor != cursor)
            ))
    if not now.editing or now.typed:
        raise Undelivered("the text field did not open empty")
    pane.send("send-text", text)
    pane.settle(lambda _screen, current: (
        current is not None and _packed(current.typed) == _packed(text)
        and row in current.ticked
    ))
    # Enter would confirm the whole question in Claude Code, and in OpenCode it
    # leaves the cursor on the row, where its digit opens the field again.
    return pane.press("Up", lambda _screen, current: (
        current is not None and not current.editing
    ))


def _confirm(pane, now):
    """Go on to the next question, or submit when this is the only one.

    A form of several questions ends in a review page, which is a question of
    its own and is left to the user.
    """
    if now.form:
        if now.questions != 1:
            pane.press("Tab", lambda _screen, current: current is None)
            return
        pane.press("Tab", lambda screen, _current: _is_review(screen))
        pane.press("Enter", lambda screen, _current: not _is_review(screen))
        return
    now = pane.press("Tab", lambda _screen, current: current is None or current.on_button)
    if now is not None:
        pane.press("Enter", lambda _screen, current: current is None)


def _is_review(screen):
    form = panes.opencode_form(screen)
    return form is not None and form.choices == (panes.FORM_SUBMIT,)
