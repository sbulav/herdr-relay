"""OpenCode's question form: what is asked, what is offered, how it is answered.

The screens copy the layout OpenCode 2.5.1 draws (a heavy left border, the rows
in the footer's column, a sidebar on the same screen rows) with made-up wording.
"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from relay import herdr_relay
from tests.test_dialog_identity import isolated_state
from tests.test_structured_output import after_handshake

panes = herdr_relay.panes

SIDEBAR_COLUMN = 134
SIDEBAR = ("", "MCP", "• tracker   Connected", "• wiki      Connected", "• search    Disabled", "", "LSP")
WAITING = "⇆ tab  ↑↓ select  enter confirm  esc dismiss"
SINGLE_FOOTER = "↑↓ select  enter submit  esc dismiss"
ROWS = (
    "1. Small batches (Recommended)",
    "   Ship each fruit on its own; a late mango does not",
    "   hold the others back.",
    "2. One big batch",
    "   Ship everything together.",
    "3. Type your own answer",
)
CHOICES = [
    "1. Small batches (Recommended) Ship each fruit on its own; a late mango does not hold the others back.",
    "2. One big batch Ship everything together.",
    "3. Type your own answer",
]


def form_screen(
    *, title=("Questions",), tabs=(), question=("How should the fruit ship?",), rows=ROWS,
    footer=SINGLE_FOOTER, above=(), height=60, sidebar=True,
):
    """A whole OpenCode screen of `height` rows that ends with a question form."""
    body = ["", *title, ""]
    for block in (tabs, question, rows):
        if block:
            body += [*block, ""]
    body.append(footer)
    left = [*above, *(f"  ┃  {line}".rstrip() for line in body), "  ┃"]
    left = [""] * (height - len(left)) + left
    if not sidebar:
        return "\n".join(left)
    right = [*SIDEBAR, *[""] * (height - len(SIDEBAR) - 1), "~/orchard:main"]
    return "\n".join(
        a.ljust(SIDEBAR_COLUMN) + b if b else a for a, b in zip(left, right)
    )


def run_herdr_of(screen):
    """A `pane read` that returns the last `--lines` rows, as Herdr does."""
    def run(*args, **_kwargs):
        count = int(args[args.index("--lines") + 1])
        return "\n".join(screen().split("\n")[-count:])
    return run


class ParsingTests(unittest.TestCase):
    def test_the_rows_are_the_choices_and_the_text_above_is_the_question(self):
        screen = form_screen()

        self.assertEqual(CHOICES, panes.detect_options(screen))
        self.assertEqual("How should the fruit ship?", panes.display_prompt(screen, CHOICES))
        self.assertEqual(3, panes.free_text_row(screen, CHOICES))
        self.assertFalse(panes.text_field_focused(screen))

    def test_a_tabbed_form_drops_the_tab_row(self):
        screen = form_screen(tabs=("Batches  Label colour  Submit",), footer=WAITING)

        self.assertEqual(CHOICES, panes.detect_options(screen))
        self.assertEqual("How should the fruit ship?", panes.display_prompt(screen, CHOICES))

    def test_the_sidebar_is_cut_off_a_form_as_tall_as_the_screen(self):
        self.assertEqual(CHOICES, panes.detect_options(form_screen(height=15)))
        self.assertEqual(
            "How should the fruit ship?", panes.display_prompt(form_screen(height=15), CHOICES)
        )

    def test_wide_characters_do_not_move_the_sidebar_into_the_question(self):
        question = "果物はどうしますか " * 4
        screen = form_screen(question=(question,), height=15)

        self.assertEqual(question.strip(), panes.display_prompt(screen, CHOICES))

    def test_a_numbered_list_in_the_question_is_not_a_choice(self):
        screen = form_screen(question=("Two facts:", "1. Mangoes bruise.", "2. Limes do not.", "", "Ship how?"))

        self.assertEqual(CHOICES, panes.detect_options(screen))
        self.assertIn("1. Mangoes bruise.\n2. Limes do not.", panes.display_prompt(screen, CHOICES))

    def test_a_bordered_message_above_is_not_the_question(self):
        screen = form_screen(above=("  ┃  Please plan the harvest", "", "  Thinking it over."))

        self.assertNotIn("harvest", panes.display_prompt(screen, CHOICES))
        self.assertNotIn("harvest", panes.question_block(screen, CHOICES))

    def test_the_mark_of_a_picked_row_is_not_part_of_its_label(self):
        rows = (ROWS[0] + " ✓", *ROWS[1:])

        self.assertEqual(CHOICES, panes.detect_options(form_screen(rows=rows, footer=WAITING)))

    def test_multiselect_rows_keep_their_checkboxes_and_take_no_text(self):
        rows = ("1. [✓] Mango", "2. [ ] Lime", "3. [ ] Type your own answer")
        screen = form_screen(rows=rows, footer="⇆ tab  ↑↓ select  enter toggle  esc dismiss")

        choices = panes.detect_options(screen)
        self.assertEqual(list(rows), choices)
        self.assertIsNone(panes.free_text_row(screen, choices))

    def test_a_custom_answer_being_typed_is_the_same_question(self):
        rows = (*ROWS[:-1], "3. Whatever the wea")
        typing = form_screen(rows=rows, footer="enter submit  esc close")

        self.assertEqual(CHOICES, panes.detect_options(typing))
        self.assertTrue(panes.text_field_focused(typing))
        self.assertEqual(
            panes.question_block(form_screen(), CHOICES), panes.question_block(typing, CHOICES)
        )

    def test_the_review_page_offers_to_submit(self):
        screen = form_screen(
            tabs=("Batches  Label colour  Submit",), question=("Review",),
            rows=("Batches: Small batches", "Label colour: Green"), footer="⇆ tab  enter submit  esc dismiss",
        )

        self.assertEqual(["Submit answers"], panes.detect_options(screen))
        self.assertIn("Label colour: Green", panes.display_prompt(screen, ["Submit answers"]))

    def test_a_page_without_rows_offers_nothing(self):
        for footer in ("enter submit  esc dismiss", "enter open link  c copy  esc dismiss"):
            with self.subTest(footer=footer):
                self.assertIsNone(panes.detect_options(form_screen(rows=("Name",), footer=footer)))

    def test_rows_past_the_ninth_are_shown_but_not_offered(self):
        rows = tuple(f"{number}. Crate {number}" for number in range(1, 12))
        screen = form_screen(rows=rows)

        choices = panes.detect_options(screen)
        self.assertEqual(list(rows[:9]), choices)
        self.assertIn("11. Crate 11", panes.display_prompt(screen, choices))

    def test_a_menu_whose_first_rows_are_off_screen_offers_nothing(self):
        self.assertIsNone(panes.detect_options("\n".join(form_screen().split("\n")[-6:])))

    def test_a_form_quoted_further_up_is_not_asked_any_more(self):
        screen = form_screen(sidebar=False) + "\n\n  ┃\n  ┃  Ask anything...\n  ┃"

        self.assertIsNone(panes.opencode_form(screen))

    def test_the_sidebar_alone_is_not_a_menu(self):
        screen = "\n".join(" " * SIDEBAR_COLUMN + line for line in SIDEBAR)

        self.assertIsNone(panes.detect_options(screen))


class IdentityTests(unittest.TestCase):
    AGENT = {
        "pane_id": "pane-1", "agent": "opencode", "label": "", "project": "repo", "status": "blocked",
        "cwd": "/srv/repo", "host": "local", "remote": None, "output_revision": 1,
    }

    def frames(self, *steps):
        """The dialog frames of polls ("poll") and client reads of N lines, in order.

        A step may also be a screen, which replaces the one on the terminal.
        """
        shown = [form_screen()]
        frames = []

        async def broadcast(frame):
            frames.append(frame)

        async def run():
            for step in steps:
                if step == "poll":
                    await herdr_relay.transport._poll_once()
                elif isinstance(step, str):
                    shown[0] = step
                else:
                    socket = Socket([{
                        "type": "read_pane", "request_id": f"read-{step}", "pane_id": "pane-1",
                        "lines": step, "source": "visible",
                    }])
                    await herdr_relay.handle_client(socket)
                    frames.extend(after_handshake(socket.sent))

        with (
            isolated_state(),
            patch.object(herdr_relay.state, "known_panes", {"pane-1"}),
            patch.object(herdr_relay.state, "known_pane_keys", {("local", "pane-1")}),
            patch.object(herdr_relay.herdr, "get_all_agents", return_value=([dict(self.AGENT)], [])),
            patch.object(herdr_relay.herdr, "run_herdr", side_effect=run_herdr_of(lambda: shown[0])),
            patch.object(herdr_relay.transport, "broadcast", side_effect=broadcast),
            patch.object(herdr_relay.push, "send_web_push", new_callable=AsyncMock),
        ):
            asyncio.run(run())
        return [frame for frame in frames if frame.get("dialog_id")]

    def test_a_refresh_of_any_size_keeps_the_dialog(self):
        frames = self.frames("poll", 15, "poll", 80, "poll", 200, "poll")

        self.assertGreaterEqual(len(frames), 4)
        self.assertEqual(1, len({(frame["dialog_id"], frame["revision"]) for frame in frames}))
        for frame in frames:
            self.assertEqual(CHOICES, frame["choices"])

    def test_an_empty_read_keeps_the_dialog(self):
        frames = self.frames("poll", "", "poll", 80, form_screen(), "poll", 80)

        self.assertEqual(1, len({(frame["dialog_id"], frame["revision"]) for frame in frames}))

    def test_a_form_taller_than_the_usual_read_is_read_whole(self):
        rows = tuple(
            line for number in range(1, 9)
            for line in (f"{number}. Crate {number}", "   first line", "   second line", "   third line")
        )
        frames = self.frames(form_screen(rows=rows), "poll", 80)

        self.assertEqual(8, len(frames[0]["choices"]))
        self.assertEqual(1, len({frame["dialog_id"] for frame in frames}))

    def test_the_next_question_is_a_new_dialog(self):
        frames = self.frames("poll", form_screen(question=("Which label?",)), "poll")

        self.assertEqual(2, len({frame["dialog_id"] for frame in frames}))


class Socket:
    request_headers = {}

    def __init__(self, messages):
        self.requests = iter([json.dumps(message) for message in messages])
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


class AnswerTests(unittest.TestCase):
    def answer(self, screen, text, *, legacy=False):
        """The frame that answers `text`, and the pane commands it caused."""
        with (
            isolated_state(),
            patch.object(herdr_relay.state, "known_panes", {"pane-1"}),
            patch.object(herdr_relay.state, "known_pane_keys", {("local", "pane-1")}),
            patch.dict(herdr_relay.state.pane_hosts, {"pane-1": {"local"}}, clear=True),
            patch.object(herdr_relay.herdr, "run_herdr_checked", return_value=(True, "")) as checked,
        ):
            dialog = herdr_relay.dialogs.ensure("pane-1", screen, panes.detect_options(screen))
            message = {"type": "respond", "pane_id": "pane-1", "text": text}
            if not legacy:
                message |= {
                    "type": "respond_dialog", "request_id": "answer-1",
                    "dialog_id": dialog["dialog_id"], "revision": dialog["revision"],
                }
            socket = Socket([message])
            asyncio.run(herdr_relay.handle_client(socket))
        return after_handshake(socket.sent), [item.args[1:] for item in checked.call_args_list]

    def test_a_row_is_answered_by_its_digit_alone(self):
        # The digit answers at once: an Enter would answer the next question.
        frames, calls = self.answer(form_screen(), CHOICES[1])

        self.assertEqual("command_ack", frames[0]["type"])
        self.assertEqual([("send-keys", "pane-1", "2")], calls)

    def test_a_legacy_client_answers_the_same_way(self):
        _frames, calls = self.answer(form_screen(), CHOICES[1], legacy=True)

        self.assertEqual([("send-keys", "pane-1", "2")], calls)

    def test_a_row_picked_while_text_is_typed_leaves_the_field_first(self):
        _frames, calls = self.answer(form_screen(footer="enter submit  esc close"), CHOICES[0])

        self.assertEqual([("send-keys", "pane-1", "Up"), ("send-keys", "pane-1", "1")], calls)

    def test_own_words_go_through_the_custom_row(self):
        frames, calls = self.answer(form_screen(), "By weight")

        self.assertEqual("command_ack", frames[0]["type"])
        self.assertEqual([
            ("send-keys", "pane-1", "3"),
            ("send-text", "pane-1", "By weight"),
            ("send-keys", "pane-1", "Enter"),
        ], calls)

    def test_the_review_page_is_submitted_with_enter(self):
        screen = form_screen(
            tabs=("Batches  Submit",), rows=("Batches: Small",), footer="⇆ tab  enter submit  esc dismiss",
        )
        _frames, calls = self.answer(screen, "Submit answers")

        self.assertEqual([("send-keys", "pane-1", "Enter")], calls)


if __name__ == "__main__":
    unittest.main()
