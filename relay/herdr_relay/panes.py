"""Reading a terminal pane's prompt and turning a chosen label into keystrokes.

`detect_options` decides what a client is offered when an agent blocks;
`respond_action` decides what actually reaches the TUI. The allowlists here are
the reason a client cannot send arbitrary text or keys to a pane.
"""
import re
import textwrap
import unicodedata
from dataclasses import dataclass, replace

# Kiro CLI free-text permission menus
TOOL_OPTIONS = ["yes, single permission", "trust, always allow", "no (tab to edit)"]
SUBAGENT_OPTIONS = ["approve all pending", "configure individually", "exit (cancel subagents)"]
# OpenCode's permission dialog draws its choices as one row of buttons, chosen
# with left/right + enter from the first (Allow once). The row is read off the
# screen rather than assumed, because the two majors differ:
#   * 1.x: `Allow once  Allow always  Reject`, and Allow always opens a second
#     Confirm/Cancel step;
#   * 2.x: `Allow once  Always allow  Reject` with no second step, and Always
#     allow only when the request carries save patterns -- otherwise the row is
#     `Allow once  Reject`, and the keys for Always allow would land on Reject.
# Labels are case-sensitive here: the 2.x body under a focused Always allow
# reads "This will always allow ...", which must not count as a button.
OPENCODE_LABELS = ("Allow once", "Allow always", "Always allow", "Reject")
OPENCODE_ROW_RE = re.compile(r"(?<!\w)(" + "|".join(OPENCODE_LABELS) + r")(?!\w)")
# Both majors draw this key hint on the button row, or on a line below it when
# the terminal is narrow; the rejection-reason step draws it too. A row without
# it is someone else's text that happens to read like one.
OPENCODE_HINT = "enter confirm"
# The two labels whose keys are the same in both majors: what is offered when
# the dialog's title is on screen but its button row is not.
OPENCODE_SAFE_OPTIONS = ["Allow once", "Reject"]
# Rejecting a subagent's request opens a second step for a rejection reason
# (1.x and 2.x alike): enter confirms with an empty reason, esc goes back. The
# labels are the ones OpenCode itself gives the two buttons.
OPENCODE_REJECT_STEP = "Tell OpenCode what to do differently"
OPENCODE_REJECT_OPTIONS = ["Confirm rejection", "Cancel rejection"]
# Claude Code numbered selection menus: "❯ 1. Yes" / "  2. No"
CLAUDE_YES_NO = ["1. Yes", "2. No"]
# The highlighted row carries a cursor marker: `❯` in Claude Code, `›` in Codex,
# `●` in gemini-cli.
# One row of a numbered menu: an optional cursor marker, then `N.` or `N)`.
# Group 1 is everything before the number, whose width is the menu's number
# column; a deeper-indented line that follows continues the row's label.
NUMBERED_OPTION_RE = re.compile(r"^(\s*(?:[❯>›»▶●]\s*)?)(\d{1,2})[.)]\s+(\S.*?)\s*$")
# gemini-cli often draws its menu inside a box, a border on each side of a row:
#
#   │ ● 1. Allow once                │
#   │   2. Allow for this session    │
#
# A row with a border inside it is a table's, not a box's, and is left alone.
BOX_ROW_RE = re.compile(r"^\s*│([^│]*?)(?:│\s*)?$")
# A horizontal rule drawn inside a menu: box-drawing or ASCII dashes only.
MENU_RULE_RE = re.compile(r"^[\u2500-\u257f\u2014\u2013\-=_]{3,}$")
# The row Claude Code appends to every AskUserQuestion menu. Choosing it turns
# the row into an inline text field; the menu itself stays on screen.
FREE_TEXT_ROW_RE = re.compile(r"^(\d{1,2})\. type something(?: else)?\.?$", re.IGNORECASE)
# The footer of a Claude Code 2.1.3xx question. A narrow terminal drops hints
# from the front; what the current row takes and the way out always stay.
CLAUDE_FOOTER_RE = re.compile(
    r"^(?:[^·]+ · )*(?:space to toggle|enter to (?:select|confirm|submit)) · (?:[^·]+ · )*esc to cancel$"
)
# The line above such a question: "Ask · Name", or "Ask  Name   Name ✔   Submit".
CLAUDE_HEADER_RE = re.compile(r"^\s*Ask(?: · \S.*| {2,}\S.* {2,}Submit)\s*$")
# The unnumbered row that ends a question of several answers.
CLAUDE_BUTTON_RE = re.compile(r"^\s*(❯)?\s*(?:Submit|Next)\s*$")
CLAUDE_CHECKBOX_CURSOR_RE = re.compile(r"^\s*❯\s*(\d{1,2})\.\s+\[")
# A row of a question that takes several answers, without its number.
CHECKBOX_LABEL_RE = re.compile(r"^\[([ ✓✔])\]\s*(.*)$")
# Bullet-style free-text options: "> yes, single permission" or "• Allow once".
# Not one drawn far to the right: that is a sidebar (OpenCode lists its MCP
# servers there), and it stays on screen whatever the agent is waiting on.
BULLET_OPT_RE = re.compile(
    r"(?:^|\n)[ \t]{0,39}(?:[❯>•*-]|\[\s?\])[ \t]+([A-Za-z][^\n]{0,80})"
)
CHROME_RE = re.compile(
    r"^[\s\u2500-\u259f⬝_—|◔◑◕●]+$"
    r"|^[\s\u2500-\u259f⬝]*(?i:esc\s+interrupt)\s*$"
    r"|Kiro\s[·•]"
    r"|esc to cancel"
    r"|type to queue"
    r"|^\s*[◔◑◕●]\s+(Shell|Bash)"
)


SAFE_RESPONSES = {"y", "n", "a", "yes", "no", "trust", "yes, single permission", "trust, always allow", "no (tab to edit)", "approve all pending", "configure individually", "exit (cancel subagents)"}
# --- Herdr 0.8 key grammar -------------------------------------------------
#
# Pinned by probing herdr 0.8.0 itself, not inferred from tmux or crossterm:
#   * names match case-insensitively, so `Ctrl+d` and `ctrl+d` both reach it;
#   * `BSpace` is not a Herdr key name at all -- `Backspace` and `BS` are;
#   * `C-c` is special-cased, and is the only `-` chord Herdr knows (`C-a` and
#     `C-x` are rejected), so every other chord must use the `+` form;
#   * Herdr has no name for Home, End, PageUp or PageDown -- it rejects those
#     names, and rejects `ctrl+Home` too, which is why NAV_SEQUENCES exists:
#     those four reach a pane as CSI text instead.
# Herdr is wider than this allowlist in four ways, all deliberately withheld:
# it accepts `alt+`/`meta+` chords, F0-F255, uppercase `Y`/`N`/`A`, and `c-c`
# alongside `C-c` (`C-C` it rejects). The allowlist stays at the spellings
# clients are actually offered, because it is a security boundary and nothing
# here needs widening.

# Named keys Herdr accepts as `pane send-keys` arguments, lowercase to match.
SAFE_KEY_NAMES = frozenset({
    "enter", "return", "tab", "escape", "esc", "space",
    "backspace", "bs", "up", "down", "left", "right",
})
# Single characters a blocked-prompt answer needs: y/n/a and menu digits.
SAFE_KEY_CHARS = frozenset("yna0123456789")
# The one tmux-style chord Herdr special-cases; kept for existing clients.
# Herdr takes `C-c` and `c-c` but not `C-C`, so its `-` chord is not simply
# case-insensitive; rather than model that, the relay allows the one spelling
# clients send. `ctrl+c` is the case-insensitive route to the same key.
SAFE_KEY_CHORDS = frozenset({"C-c"})
SAFE_MODIFIERS = frozenset({"ctrl", "shift"})
FUNCTION_KEY_RE = re.compile(r"f(?:[1-9]|1[0-2])")
# A modifier may be applied to any ASCII letter or digit, not just y/n/a.
CHORD_BASE_RE = re.compile(r"[a-z0-9]")

# Keys Herdr 0.8 has no name for. The relay generates the xterm CSI sequence
# and delivers it with `pane send-text`; a client still cannot put escape
# bytes of its own into `send_keys`.
NAV_SEQUENCES = {
    "home": "\x1b[H",
    "end": "\x1b[F",
    "pageup": "\x1b[5~",
    "pagedown": "\x1b[6~",
}


def _is_bare_key(key):
    """True for a key a client may send on its own.

    Names are matched case-insensitively because Herdr matches them that way.
    A literal -- a single character, or the `C-c` special case -- is matched
    exactly. Herdr would take `Y` and `c-c` as well; the allowlist keeps the
    spellings clients are offered rather than every spelling Herdr tolerates.
    """
    lowered = key.lower()
    return (
        key in SAFE_KEY_CHARS
        or key in SAFE_KEY_CHORDS
        or lowered in SAFE_KEY_NAMES
        or lowered in NAV_SEQUENCES
        or bool(FUNCTION_KEY_RE.fullmatch(lowered))
    )


def _is_chord_base(lowered):
    """True for a key a modifier may be applied to."""
    return (
        lowered in SAFE_KEY_NAMES
        or bool(CHORD_BASE_RE.fullmatch(lowered))
        or bool(FUNCTION_KEY_RE.fullmatch(lowered))
    )


def is_safe_key(key):
    """True when a client may send `key` to a pane.

    Accepts what Herdr 0.8 accepts, minus the chords and function keys the
    relay withholds, plus the four navigation keys the relay turns into CSI
    text. Anything else -- a raw escape sequence included -- is rejected,
    which rejects the whole frame.
    """
    if not isinstance(key, str) or not key:
        return False
    if _is_bare_key(key):
        return True
    *modifiers, base = key.lower().split("+")
    if not modifiers or len(set(modifiers)) != len(modifiers):
        return False
    if any(modifier not in SAFE_MODIFIERS for modifier in modifiers):
        return False
    return _is_chord_base(base)


def key_action(key):
    """Map one client key to how it reaches the pane.

    Returns ("keys", argument) for a name Herdr 0.8 takes as a send-keys
    argument, or ("text", sequence) for a navigation key it has no name for.
    """
    sequence = NAV_SEQUENCES.get(key.lower())
    if sequence is None:
        return "keys", key
    return "text", sequence


def key_runs(keys):
    """Group `keys` into the ordered Herdr calls that deliver them.

    Adjacent send-keys arguments share one call; each navigation key becomes
    its own send-text call, because `pane send-text` carries one payload.
    The client's order is preserved, so Home followed by Enter still arrives
    in that order.
    """
    runs = []
    for key in keys:
        kind, payload = key_action(key)
        if kind == "keys" and runs and runs[-1][0] == "keys":
            runs[-1][1].append(payload)
        else:
            runs.append((kind, [payload]))
    return runs


def unboxed(line):
    """`line` without the box borders around it, or unchanged when it has none.

    The borders go before a row is read, so the number column, and with it the
    test for a wrapped label, is the same inside a box as outside one.
    """
    match = BOX_ROW_RE.match(line)
    return match.group(1) if match else line


def numbered_menu(text):
    """The last complete `1.`..`N.` menu on screen, as (number, label) pairs.

    A run starts at 1 and counts up by one per row. A line indented deeper
    than the number column continues the previous label (Claude wraps long
    options, and draws a question's descriptions, that way), even when it
    reads like a numbered row itself; a rule is stepped over, because Claude
    draws one between a question's answers and the rows it always appends.
    Any other non-blank line -- the footer, which sits left of the numbers,
    and is recognized however it is indented -- ends the run. The last run of
    two or more wins: a blocked pane draws its menu under whatever the agent
    printed, and that may be a numbered list too. A run drawn inside a box
    counts only once one of its rows carries a cursor: a box of numbered prose
    is transcript, and gemini-cli always marks the selected row of its menus.
    """
    best = []
    current = []
    number_col = None
    selectable = False
    lines = text.splitlines()
    button = _button_row(lines)
    for index, raw in enumerate(lines):
        if index == button:
            continue
        line = unboxed(raw)
        match = NUMBERED_OPTION_RE.match(line)
        if match and current and number_col is not None and len(match.group(1)) > number_col:
            match = None
        if match:
            number = int(match.group(2))
            cursor = bool(match.group(1).strip())
            if number == 1:
                current = [match.group(3)]
                number_col = len(match.group(1))
                selectable = line is raw or cursor
            elif current and number == len(current) + 1:
                current.append(match.group(3))
                selectable = selectable or cursor
            else:
                current = []
                number_col = None
            if len(current) >= 2 and selectable:
                best = list(current)
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if current and MENU_RULE_RE.match(stripped):
            continue
        if is_question_footer(stripped):
            current = []
            number_col = None
            continue
        indent = len(line) - len(line.lstrip())
        if current and number_col is not None and indent > number_col:
            current[-1] = f"{current[-1]} {stripped}"
            if len(current) >= 2 and selectable:
                best = list(current)
            continue
        current = []
        number_col = None
    return list(enumerate(best, 1))


def _numbered_options(text):
    # A `N)` row is offered as `N. label`, the form respond_action maps to N.
    options = [f"{number}. {label}" for number, label in numbered_menu(text)]
    return options or None


def is_question_footer(line):
    stripped = line.strip()
    return (
        stripped.lower().startswith("enter to select")
        or CLAUDE_FOOTER_RE.match(stripped) is not None
    )


def _button_row(lines):
    """The index of a Claude Code question's `Submit` / `Next` row, or None.

    Only directly above the footer: the same word under an answer describes it.
    """
    drawn = [index for index, line in enumerate(lines) if line.strip()]
    for above, below in zip(reversed(drawn[:-1]), reversed(drawn[1:])):
        if CLAUDE_FOOTER_RE.match(lines[below].strip()):
            return above if CLAUDE_BUTTON_RE.match(lines[above]) else None
    return None


def claude_question(text):
    """A Claude Code question from under its header to its footer, or None.

    The transcript above it is drawn with no more than a rule in between, and
    the header gains a mark per answered question, so neither belongs to what
    is being asked.
    """
    lines = (text or "").splitlines()
    end = next((
        index for index in range(len(lines) - 1, -1, -1)
        if CLAUDE_FOOTER_RE.match(lines[index].strip())
    ), None)
    if end is None:
        return None
    start = next((
        index for index in range(end - 1, -1, -1) if CLAUDE_HEADER_RE.match(lines[index])
    ), None)
    return None if start is None else "\n".join(lines[start + 1:end + 1])


def _question_footer(text):
    """The footer line under a Claude Code menu, lowercased, or None.

    Only a line that starts with the hint counts, so transcript prose that
    merely quotes it cannot stand in for the footer.
    """
    return next((
        line.strip().lower() for line in reversed((text or "").splitlines())
        if is_question_footer(line)
    ), None)


def free_text_row(text, choices):
    """The row number of a question's free text field, or None.

    Claude Code calls it "Type something.", OpenCode "Type your own answer".

    Claude Code offers the field only on the question menu itself: the row must be
    one of the detected `choices` and the menu's own footer must be on screen. Once
    text is typed into the field the row shows that text instead, so a half-typed
    answer is not offered as free text again.
    """
    form = opencode_form(text)
    if form is not None:
        return form.custom_row
    if _question_footer(text) is None:
        return None
    for choice in choices or ():
        match = FREE_TEXT_ROW_RE.match(choice.strip())
        if match:
            return int(match.group(1))
    return None


def text_field_focused(text):
    """True while a question's text field has focus.

    Claude Code's footer gains "ctrl+g to edit in <editor>" exactly then; the editor
    name is the reader's $EDITOR, so only the invariant half is matched, and
    only on the footer line itself. With the field focused a digit is typed
    into it instead of picking a row.
    """
    form = opencode_form(text)
    if form is not None:
        return form.editing
    footer = _question_footer(text)
    return footer is not None and ("ctrl+g to edit in" in footer or "enter to submit" in footer)


def _bullet_options(text):
    labels = []
    seen = set()
    for label in BULLET_OPT_RE.findall(text):
        cleaned = label.strip().rstrip(".,;")
        key = cleaned.lower()
        if key in seen or len(cleaned) < 2:
            continue
        # Skip chrome / prose that looks like a bullet but isn't a choice.
        if any(x in key for x in ("esc to", "tab to", "ctrl+", "type to", "press ")):
            continue
        seen.add(key)
        labels.append(cleaned)
    return labels if len(labels) >= 2 else None


def _opencode_options(text):
    """The choices of an OpenCode permission dialog on screen, or None.

    Whichever of the button row and the rejection-reason step is drawn lowest
    is the one the TUI is showing; an older one can still sit above it. Each
    counts only with OpenCode's key hint at or below it. OpenCode draws nothing
    numbered under its dialog, so a numbered row lower down means the screen
    belongs to another agent's menu, whatever OpenCode text it shows above.
    """
    hint = False
    for line in reversed(text.splitlines()):
        if NUMBERED_OPTION_RE.match(unboxed(line)):
            return None
        hint = hint or OPENCODE_HINT in line
        if not hint:
            continue
        if OPENCODE_REJECT_STEP in line:
            return list(OPENCODE_REJECT_OPTIONS)
        labels = OPENCODE_ROW_RE.findall(line)
        if (
            labels
            and labels[0] == "Allow once"
            and labels[-1] == "Reject"
            and len(labels) == len(set(labels))
        ):
            return labels
    if "permission required" in text.lower():
        return list(OPENCODE_SAFE_OPTIONS)
    return None


# OpenCode's question form (`packages/tui/.../session/form.tsx`): a block with a
# heavy left border holding a title, the question, its rows and this footer.
# `↑↓ select` is there only while a row can be picked, and `esc close` only
# while the custom answer is being typed.
FORM_BORDER_RE = re.compile(r"^\s*┃(.*)$")
FORM_FOOTER_RE = re.compile(
    r"^(?P<tab>⇆ tab\s+)?(?P<arrows>↑↓ (?:select|scroll)\s+)?enter (?P<action>\S+).*\besc (?P<esc>dismiss|close)\b"
)
FORM_ROW_RE = re.compile(r"^(\d{1,2})\.\s+(.*)$")
FORM_CHECKBOX_RE = re.compile(r"^\[[ ✓]\]")
FORM_TAB_GAP_RE = re.compile(r" {2,}")
FORM_TAB_ROW_RE = re.compile(r"\S {2,}Submit$")
FORM_TITLE_RE = re.compile(r"^Questions?$")
FORM_CUSTOM_LABEL = "Type your own answer"
FORM_SUBMIT = "Submit answers"
# The sidebar is drawn to the right of the form, on the same screen rows.
FORM_SIDEBAR_COLUMN = 40
# Rows are answered by their digit, so OpenCode itself binds only these.
FORM_LAST_DIGIT = 9


@dataclass(frozen=True)
class OpenCodeForm:
    """One page of an OpenCode question form, without its border or sidebar."""

    question: tuple  # lines above the rows, blank ones included
    choices: tuple  # `N. label description`, or the review page's submit
    custom_row: int | None  # the row that takes typed text
    editing: bool  # the custom answer is being typed
    source: str  # the screen lines the form was read from
    draft: str  # what has been typed into the row being edited
    questions: int  # how many questions the form asks, 0 when it does not say


def _columns(text):
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _without_sidebar(line, column):
    """`line` cut where the sidebar starts, measured in terminal columns."""
    if column is None:
        return line.rstrip()
    for gap in re.finditer(r"\s+(?=\S)", line):
        if _columns(line[:gap.end()]) >= column:
            return line[:gap.start()].rstrip()
    return line.rstrip()


def opencode_form(text):
    """The OpenCode question form that ends the screen, or None.

    The form is the bordered block above its own footer. Nothing else on the
    screen belongs to it: not the sidebar, whose bullets otherwise read as a
    menu, and not a transcript block that quotes a form further up.
    """
    if "┃" not in (text or ""):
        return None
    lines = text.splitlines()
    end = footer = None
    for index in range(len(lines) - 1, -1, -1):
        match = FORM_BORDER_RE.match(lines[index])
        if match is None:
            continue
        inner = match.group(1)
        indent = len(inner) - len(inner.lstrip())
        if not inner.strip() or indent >= FORM_SIDEBAR_COLUMN:
            continue
        end, footer = index, FORM_FOOTER_RE.match(inner.strip())
        break
    if footer is None:
        return None
    # The row under the footer is empty but for the sidebar's last line, so it
    # is the one place that shows which column the sidebar starts in.
    column = None
    if end + 1 < len(lines):
        below = FORM_BORDER_RE.match(lines[end + 1])
        if below and below.group(1).strip():
            column = len(below.group(1)) - len(below.group(1).lstrip())
    top = end
    while top > 0 and FORM_BORDER_RE.match(lines[top - 1]):
        top -= 1
    body = [
        _without_sidebar(FORM_BORDER_RE.match(line).group(1), column) for line in lines[top:end]
    ]
    body = [line[indent:] if not line[:indent].strip() else line.strip() for line in body]

    editing = footer["esc"] == "close"
    selecting = editing or (footer["arrows"] or "").startswith("↑↓ select")
    rows, first, draft = _form_rows(body, editing) if selecting else ([], len(body), "")
    question = body[:first]
    if question and FORM_TITLE_RE.match(next((line for line in question if line), "")):
        question = question[next(i for i, line in enumerate(question) if line) + 1:]
    questions = 0
    if footer["tab"]:
        tabs = next((line for line in question if FORM_TAB_ROW_RE.search(line)), None)
        # The last tab is the review page.
        questions = len(FORM_TAB_GAP_RE.split(tabs.strip())) - 1 if tabs else 0
        question = [line for line in question if not FORM_TAB_ROW_RE.search(line)]
    custom_row = None
    if rows and rows[-1] == FORM_CUSTOM_LABEL and len(rows) <= FORM_LAST_DIGIT:
        custom_row = len(rows)
    numbered = [f"{number}. {label}" for number, label in enumerate(rows, 1)]
    # A row without a key cannot be offered, but it is still part of the question.
    question += numbered[FORM_LAST_DIGIT:]
    choices = numbered[:FORM_LAST_DIGIT]
    if not selecting and footer["tab"] and footer["action"] == "submit":
        # The review page that ends a form of several questions.
        choices = [FORM_SUBMIT]
    return OpenCodeForm(
        tuple(question), tuple(choices), custom_row, editing, "\n".join(lines[top:]),
        draft, questions,
    )


def _form_rows(body, editing):
    """The form's row labels and the index of the first, read bottom-up.

    Rows sit in the footer's own column and their descriptions deeper, so a
    numbered list inside the question or a description is not one of them.
    Returns no rows when the first ones are off the screen. The third value is
    the text typed so far into the row being edited.
    """
    draft = ""
    found = []
    detail = []
    for index in range(len(body) - 1, -1, -1):
        line = body[index]
        if not line:
            continue
        if line[0].isspace():
            detail.insert(0, line.strip())
            continue
        match = FORM_ROW_RE.match(line)
        if match is None or (found and int(match.group(1)) != found[0][0] - 1):
            break
        # A picked row is marked after its label; the mark is not the label.
        label = re.sub(r"\s*✓$", "", match.group(2))
        if editing and not found:
            # The row shows what is typed so far. It is the same row.
            box = FORM_CHECKBOX_RE.match(label)
            draft = " ".join([label[box.end():] if box else label, *detail]).strip()
            if draft == FORM_CUSTOM_LABEL:
                draft = ""
            label, detail = f"{box.group(0)} {FORM_CUSTOM_LABEL}" if box else FORM_CUSTOM_LABEL, []
        found.insert(0, (int(match.group(1)), " ".join([label, *detail])))
        detail = []
        if found[0][0] == 1:
            return [label for _number, label in found], index, draft
    return [], len(body), ""


@dataclass(frozen=True)
class Checklist:
    """A question that takes several answers, as it stands on the screen.

    The marks, the cursor and the text typed into the last row change while
    one question stands, so they are kept apart from what it asks.
    """
    question: str
    rows: tuple  # labels without number or box; row N is rows[N - 1]
    ticked: frozenset  # row numbers
    text_row: int | None  # the row that takes typed text
    typed: str  # what that row holds
    editing: bool  # that row's field has focus: a digit is typed into it
    on_button: bool  # Claude Code: the cursor is on `Submit` / `Next`
    cursor: int | None  # Claude Code: the row the cursor is on
    form: bool  # drawn by OpenCode
    questions: int  # OpenCode: how many questions the form asks, 0 if unknown

    def _numbered(self):
        for number, label in enumerate(self.rows, 1):
            if number != self.text_row:
                yield number, label
            elif self.typed:
                yield number, self.typed

    @property
    def choices(self):
        """The rows a client can tick, by number, with an empty box."""
        return {number: f"{number}. [ ] {label}" for number, label in self._numbered()}

    @property
    def options(self):
        """The same rows as drawn, and the way to submit them."""
        return [
            f"{number}. [{'✓' if number in self.ticked else ' '}] {label}"
            for number, label in self._numbered()
        ] + [FORM_SUBMIT]

    @property
    def key(self):
        """What is asked: the part that no toggle, cursor or typing changes."""
        return [self.question, [
            label for number, label in enumerate(self.rows, 1) if number != self.text_row
        ]]

    def asks_the_same(self, other):
        """True when `other` is this question later on.

        OpenCode does not tell a typed answer from an offered one, so a row
        that takes text on either side is not compared.
        """
        text_rows = (self.text_row, other.text_row) if other is not None else ()
        return (
            other is not None
            and other.question == self.question
            and len(other.rows) == len(self.rows)
            and all(
                other.rows[index] == label
                for index, label in enumerate(self.rows) if index + 1 not in text_rows
            )
        )

    def seen_after(self, earlier):
        """This checklist, with its text row known from an earlier look.

        Once text stands in OpenCode's row, nothing on the screen tells it from
        an offered answer any more.
        """
        if self.text_row is not None or earlier.text_row is None:
            return self
        return replace(self, text_row=earlier.text_row, typed=self.rows[earlier.text_row - 1])


def checklist(text):
    """The question of several answers that a blocked pane asks, or None.

    Only the two menus whose keys are known are read this way. Any other
    `[ ]` rows stay plain choices.
    """
    form = opencode_form(text)
    if form is not None:
        labels = [NUMBERED_CHOICE_RE.sub("", choice) for choice in form.choices]
    elif _button_row((text or "").splitlines()) is not None:
        labels = [label for _number, label in numbered_menu(text)]
    else:
        return None
    boxes = [CHECKBOX_LABEL_RE.match(label) for label in labels]
    if not boxes or not all(boxes):
        return None
    rows = tuple(box.group(2) for box in boxes)
    ticked = frozenset(number for number, box in enumerate(boxes, 1) if box.group(1) != " ")
    question = " ".join(
        display_prompt(text, detect_options(text)).replace("[✓]", "[ ]").split()
    )
    if form is not None:
        own = rows[-1] == FORM_CUSTOM_LABEL
        return Checklist(
            question, rows, ticked, len(rows) if own else None, form.draft,
            form.editing, False, None, True, form.questions,
        )
    # Claude Code always ends the answers with the row for typed text.
    last = len(rows)
    typed = "" if FREE_TEXT_ROW_RE.match(f"{last}. {rows[-1]}") else rows[-1]
    lines = text.splitlines()
    on_button = CLAUDE_BUTTON_RE.match(lines[_button_row(lines)]).group(1) is not None
    cursor = None if on_button else next((
        int(match.group(1)) for match in map(CLAUDE_CHECKBOX_CURSOR_RE.match, reversed(lines)) if match
    ), None)
    return Checklist(
        question, rows, ticked, last, typed, cursor == last, on_button, cursor, False, 0,
    )


def menu_is_cut(text):
    """True when a Claude Code question shows its footer but not all of itself."""
    footer = _question_footer(text)
    if footer is None:
        return False
    return not numbered_menu(text) or (
        CLAUDE_FOOTER_RE.match(footer) is not None and claude_question(text) is None
    )


def detect_options(text):
    """Return selectable response labels for a blocked-agent prompt, or None.

    Labels are what clients display. respond_action() maps a chosen label to
    either free-text (send-text) or a key sequence (send-keys) for the agent TUI.
    """
    if not text:
        return None
    form = opencode_form(text)
    if form is not None:
        return list(form.choices) or None
    lower = text.lower()

    # --- Known free-text menus (exact option strings the agent reads) ---
    if "yes, single permission" in lower:
        return TOOL_OPTIONS
    if "approve all pending" in lower or "pending from subagents" in lower:
        return SUBAGENT_OPTIONS

    opencode = _opencode_options(text)
    if opencode:
        return opencode

    # --- Numbered menus (Claude Code and similar) ---
    numbered = _numbered_options(text)
    if numbered:
        return numbered

    # Bullet-style free-text options (> / • / -)
    bullets = _bullet_options(text)
    if bullets:
        return bullets

    # Claude "Do you want to proceed?" without captured numbers
    if (
        "do you want to proceed" in lower
        or "do you want to allow" in lower
        or "ask rule" in lower
        or "/permissions to let auto mode decide" in lower
    ):
        return list(CLAUDE_YES_NO)

    # Codex / simple y/n
    if "[y/n]" in lower or "yes (y)" in lower or "proceed (y)" in lower:
        return ["y", "n"]

    # Cursor-style write approval
    if "write to this file?" in lower and "proceed (y)" in lower:
        return ["y", "n"]

    # Hermes / generic allow once | session | deny
    if "allow once" in lower and ("deny" in lower or "allow for this session" in lower):
        return ["allow once", "allow for this session", "deny"]

    return None


# How far above the last option a question block may reach, in lines.
QUESTION_BLOCK_LINES = 16
# gemini-cli's `●` is a cursor only on a numbered row; elsewhere it is a
# transcript bullet.
CURSOR_PREFIX_RE = re.compile(r"^(?:[❯›>]|●(?=[ \t]*\d{1,2}[.)]))[ \t]*")
# A box-drawing line (a rule, or a box's edge) ends the region a TUI draws its
# question in: Claude Code rules its permission prompt off from the transcript.
BOX_LINE_RE = re.compile(r"^[\u2500-\u257f]")


def _block_line(line):
    """One screen line with its indentation and cursor marker removed."""
    return CURSOR_PREFIX_RE.sub("", line.strip())


def _offers(line, labels):
    """True when one screen line draws one of `labels`.

    A numbered row is compared in its `N. label` form, and matches when it is
    the start of a label too: a label joined from wrapped or described rows
    is longer than its first screen line.
    """
    cleaned = _block_line(line).lower()
    row = NUMBERED_OPTION_RE.match(line)
    if row:
        cleaned = f"{row.group(2)}. {row.group(3)}".lower()
    return any(
        cleaned.startswith(label) or (row is not None and label.startswith(cleaned))
        for label in labels
    )


def question_block(text, choices):
    """Return the part of a blocked screen that states the question, or None.

    Anchored on the last line that offers one of `choices`, it reaches upward
    to the nearest rule or box edge, a run of two blank lines, or
    QUESTION_BLOCK_LINES above the menu's first row, whichever is closest. A
    rule drawn inside the menu, directly under one of its rows, does not end
    it. Everything a TUI redraws while the question stands still -- the
    transcript and its spinners and timers above, footer hints below, the
    moving cursor marker, rotating tips, blank lines -- is left out.

    None when no line offers a choice (a pushed prompt, a bare question): the
    caller then has nothing narrower than the whole text.
    """
    form = opencode_form(text)
    if form is not None:
        # Joined, so that a resized terminal does not ask a new question.
        return " ".join(" ".join([*form.question, *form.choices]).split())
    # Inside a box the edge above the question ends the block, as a rule does.
    lines = [unboxed(line) for line in text.split("\n")]
    span = _question_span(lines, choices)
    if span is None:
        return None
    start, _, anchor = span
    return "\n".join(
        _block_line(line) for line in lines[start:anchor + 1] if not _is_noise(line)
    )


def _is_noise(line):
    """True for a blank, chrome or rotating-tip line inside a question block."""
    cleaned = _block_line(line)
    return (
        not cleaned
        or CHROME_RE.search(cleaned) is not None
        or cleaned.lower().startswith("tip:")
    )


def _question_span(lines, choices):
    """(first line, first menu row, last menu row) of the question, or None.

    See question_block for where it ends.
    """
    labels = [choice.lower() for choice in choices or () if len(choice) >= 2]
    anchor = next((
        index for index in range(len(lines) - 1, -1, -1)
        if _offers(lines[index], labels)
    ), None)
    if anchor is None:
        return None
    start = top = anchor
    while start > 0 and top - start < QUESTION_BLOCK_LINES:
        above = lines[start - 1].strip()
        if BOX_LINE_RE.match(above):
            nearest = next((
                lines[index] for index in range(start - 2, -1, -1) if lines[index].strip()
            ), None)
            if nearest is None or not _offers(nearest, labels):
                break
        elif _offers(lines[start - 1], labels):
            top = start - 1
        if not above and start > 1 and not lines[start - 2].strip():
            break
        start -= 1
    return start, top, anchor


# Longest `prompt` a `blocked` frame carries, in characters.
DISPLAY_PROMPT_CHARS = 500
NUMBERED_CHOICE_RE = re.compile(r"^\d{1,2}\. ")


def display_prompt(text, choices):
    """What a client shows above the answers: the question, without its menu.

    The menu rows are left out because a client draws `choices` itself. Only a
    numbered menu says for certain where the question ends (a bare "no" also
    starts ordinary prose), so any other prompt shows the end of the screen,
    where a TUI draws what it is waiting on. A text over the limit loses its
    beginning, and says so with a leading ellipsis.
    """
    form = opencode_form(text)
    if form is not None:
        lines = list(form.question)
    else:
        lines = [unboxed(line).rstrip() for line in (text or "").split("\n")]
    shown = ""
    if choices and all(NUMBERED_CHOICE_RE.match(choice) for choice in choices):
        span = _question_span(lines, choices)
        if span is not None:
            shown = _display_lines(lines[span[0]:span[1]])
    shown = shown or _display_lines(lines) or (text or "").strip()
    if len(shown) > DISPLAY_PROMPT_CHARS:
        shown = "…" + shown[-(DISPLAY_PROMPT_CHARS - 1):].lstrip()
    return shown


def _display_lines(lines):
    """`lines` without noise, common indentation, or repeated blank lines."""
    kept = []
    for line in lines:
        if not line.strip():
            if kept and kept[-1]:
                kept.append("")
        elif not _is_noise(line):
            kept.append(line)
    return textwrap.dedent("\n".join(kept)).strip()


def respond_action(text, *, form=False):
    """Map a client option label to a send action.

    Returns ("text", payload) for pane send-text, or ("keys", [key...]) for
    pane send-keys. OpenCode uses left/right + enter; Claude uses digits.
    `form` is an OpenCode question form: a digit there answers at once, so the
    Enter that follows sent text would answer the next question too.
    """
    if not text:
        return "text", text
    raw = text.strip()
    lower = raw.lower()

    # Numbered menu label -> digit
    m = re.match(r"^(\d+)\.\s+", raw)
    if m:
        return ("keys", [m.group(1)]) if form else ("text", m.group(1))
    if form and raw == FORM_SUBMIT:
        return "keys", ["Enter"]

    # OpenCode permission dialog (default selection = first = Allow once).
    # Only exact OpenCode labels map to keys — free-text "deny"/"always" stay text.
    # Which of the two "always" spellings a client may send is decided by
    # detect_options from the row on screen; each maps to its own major's keys.
    if lower == "allow once":
        return "keys", ["Enter"]
    if lower == "allow always":
        # 1.x: move right to "Allow always", enter, then its Confirm step
        return "keys", ["Right", "Enter", "Enter"]
    if lower == "always allow":
        # 2.x: move right to "Always allow", enter; there is no second step
        return "keys", ["Right", "Enter"]
    if lower == "reject":
        return "keys", ["Escape"]
    if lower == "confirm rejection":
        return "keys", ["Enter"]
    if lower == "cancel rejection":
        return "keys", ["Escape"]

    # y/n style
    if lower in ("y", "yes"):
        return "text", "y"
    if lower in ("n", "no"):
        return "text", "n"

    return "text", raw


def respond_text(text):
    """Backward-compatible: return free-text payload only (no key sequences)."""
    kind, payload = respond_action(text)
    if kind == "text":
        return payload
    # Callers that only support text fall back to first meaningful token.
    return text
