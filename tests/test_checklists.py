"""Questions that take several answers, from the pane to the submit.

`OpenCode` and `ClaudeCode` stand in for the two menus. How each reacts to a
key was taken from live sessions of OpenCode 2.5.1 and Claude Code 2.1.347; the
wording is made up.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from relay import herdr_relay
from tests.test_dialog_identity import isolated_state
from tests.test_opencode_forms import Socket, form_screen, run_herdr_of
from tests.test_structured_output import after_handshake

checklists = herdr_relay.checklists
panes = herdr_relay.panes

FRUIT = ("Which fruit goes in the basket?", (("Mango", "sweet"), ("Lime", "sour"), ("Plum", "dark")))
LABEL = ("Which label colours?", (("Red", "warm"), ("Blue", "cool")))
MANGO, LIME, PLUM = CHOICES = ["1. [ ] Mango sweet", "2. [ ] Lime sour", "3. [ ] Plum dark"]


class Agent:
    """One menu: its pages of questions, the marks, and the row for own text."""

    def __init__(self, *questions):
        self.questions = questions
        self.page = 0
        self.cursor = 1
        self.editing = False
        self.ticked = [set() for _ in questions]
        self.typed = ["" for _ in questions]
        self.submitted = False
        self.sent = []

    @property
    def rows(self):
        return self.questions[self.page][1]

    @property
    def own(self):
        return len(self.rows) + 1

    def toggle(self, row):
        self.ticked[self.page] ^= {row}

    def run(self, *args, **_kwargs):
        """`herdr pane send-keys` and `send-text`."""
        _pane, action, _pane_id, value = args
        self.sent.append(value)
        if action == "send-text":
            for character in value:
                self.type(character)
        else:
            self.key(value)
        return True, ""

    def answers(self):
        return [
            [label for row, (label, _detail) in enumerate(rows, 1) if row in ticked]
            + ([typed] if len(rows) + 1 in ticked else [])
            for (_question, rows), ticked, typed in zip(self.questions, self.ticked, self.typed)
        ]


class OpenCode(Agent):
    def type(self, character):
        # The row takes what is typed while the cursor rests on it, field open
        # or not.
        self.editing = True
        self.ticked[self.page].add(self.own)
        self.typed[self.page] += character

    def leave(self):
        self.editing = False
        if not self.typed[self.page]:
            self.ticked[self.page].discard(self.own)

    def key(self, key):
        if self.page == len(self.questions):
            self.submitted = key == "Enter"
        elif key.isdigit() and self.cursor == self.own:
            self.type(key)
        elif key.isdigit():
            self.cursor = int(key)
            if self.cursor == self.own and self.own not in self.ticked[self.page]:
                self.ticked[self.page].add(self.own)
                self.editing = True
            else:
                self.toggle(self.cursor)
        elif key == "Backspace":
            self.typed[self.page] = self.typed[self.page][:-1]
        elif key == "Up":
            self.leave()
            self.cursor -= 1
        elif key == "Tab":
            self.leave()
            self.page, self.cursor = self.page + 1, 1

    def screen(self):
        if self.submitted:
            return "Thinking it over."
        tabs = ("Fruit  Submit",) if len(self.questions) == 1 else ("Fruit  Label  Submit",)
        if self.page == len(self.questions):
            return form_screen(
                tabs=tabs, question=("Fruit: Mango",), rows=(), footer="⇆ tab  enter submit  esc dismiss",
            )
        question, answers = self.questions[self.page]
        rows = []
        for row, (label, detail) in enumerate([*answers, (self.typed[self.page], "")], 1):
            mark = "✓" if row in self.ticked[self.page] else " "
            rows.append(f"{row}. [{mark}] {label or 'Type your own answer'}")
            if detail:
                rows.append(f"       {detail}")
        return form_screen(
            tabs=tabs, question=(question,), rows=tuple(rows),
            footer="⇆ tab  enter done  esc close" if self.editing
            else "⇆ tab  ↑↓ select  enter toggle  esc dismiss",
        )


class ClaudeCode(Agent):
    @property
    def on_button(self):
        return self.cursor > self.own

    def type(self, character):
        assert self.editing
        self.typed[self.page] += character
        self.ticked[self.page].add(self.own)

    def key(self, key):
        if self.page == len(self.questions):
            self.submitted = key == "1"
        elif key.isdigit() and self.editing:
            self.type(key)
        elif key.isdigit():
            if int(key) < self.own or self.typed[self.page]:
                self.toggle(int(key))
        elif key in ("Up", "Down"):
            self.cursor += 1 if key == "Down" else -1
            self.editing = self.cursor == self.own
        elif key == "Tab" and len(self.questions) > 1:
            self.page, self.cursor, self.editing = self.page + 1, 1, False
        elif key == "Tab":
            self.cursor, self.editing = self.own + 1, False
        elif key == "Enter" and self.on_button:
            self.submitted = True

    def screen(self):
        rule = "─" * 100
        if self.submitted:
            return "● Mango it is"
        several = len(self.questions) > 1
        header = "  Ask  Fruit   Label   Submit" if several else "  Ask · Fruit"
        if self.page == len(self.questions):
            return "\n".join([
                rule, header, "", "  Fruit:  Mango", "", "  ❯ 1. Submit answers", "    2. Cancel", "",
                "  ↑/↓ to navigate · ←/→ to switch · enter to select · esc to cancel",
            ])
        question, answers = self.questions[self.page]
        lines = [rule, header, "", f"  {question}"]
        for row, (label, detail) in enumerate([*answers, (self.typed[self.page], "")], 1):
            mark = "✔" if row in self.ticked[self.page] else " "
            cursor = "❯" if row == self.cursor else " "
            lines.append(f"  {cursor} {row}. [{mark}] {label or 'Type something else'}")
            if detail:
                lines.append(f"           {detail}")
        lines += [
            f"  {'❯' if self.on_button else ' '}    {'Next' if several else 'Submit'}", "",
            "  ↑/↓ to navigate · enter to confirm · ctrl+g to edit in Nvim · esc to cancel" if self.editing
            else "  ↑/↓ to navigate · enter to confirm · esc to cancel" if self.on_button
            else "  ↑/↓ to navigate · space to toggle · esc to cancel",
        ]
        return "\n".join(lines)


AGENTS = (OpenCode, ClaudeCode)


def asked(agent):
    """The screen as `herdr.read_dialog` hands it on."""
    screen = agent.screen()
    return panes.claude_question(screen) or screen


class ParsingTests(unittest.TestCase):
    def test_both_menus_read_the_same(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                agent = kind(FRUIT)
                agent.key("2")
                read = panes.checklist(asked(agent))

                self.assertEqual("Which fruit goes in the basket?", read.question)
                self.assertEqual(CHOICES, list(read.choices.values()))
                self.assertEqual({2}, read.ticked)
                self.assertEqual((4, "", False), (read.text_row, read.typed, read.editing))
                self.assertEqual([MANGO, "2. [✓] Lime sour", PLUM, "Submit answers"], read.options)

    def test_a_question_of_one_answer_and_the_review_page_are_no_checklist(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                agent = kind(FRUIT, LABEL)
                agent.page = 2
                self.assertIsNone(panes.checklist(asked(agent)))
        self.assertIsNone(panes.checklist(form_screen()))
        self.assertIsNone(panes.checklist(""))

    def test_other_rows_with_boxes_stay_plain_choices(self):
        self.assertIsNone(panes.checklist("Pick\n1. [ ] Mango\n2. [ ] Lime"))


class DialogTests(unittest.TestCase):
    def ensure(self, agent, observation=None):
        screen = asked(agent)
        return herdr_relay.dialogs.ensure(
            "pane-1", screen, panes.detect_options(screen), observation=observation
        )

    def test_the_answer_being_given_does_not_change_the_dialog(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__), isolated_state():
                agent = kind(FRUIT)
                first = self.ensure(agent, 1)["dialog_id"]
                keys = ["1", "4", "f", "Up"] if kind is OpenCode else ["1", "Down", "Down", "Down", "f", "Up"]
                for observation, key in enumerate(keys, 2):
                    (agent.type if key == "f" else agent.key)(key)
                    self.assertEqual(first, self.ensure(agent, observation)["dialog_id"], key)

                frame = herdr_relay.dialogs.frame(self.ensure(agent))
                self.assertEqual([*CHOICES, "4. [ ] f"], frame["choices"])
                self.assertEqual([MANGO, "4. [ ] f"], frame["checked"])
                self.assertFalse(frame["raw_input_allowed"])

    def test_another_question_is_another_dialog(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__), isolated_state():
                first = self.ensure(kind(FRUIT), 1)["dialog_id"]
                self.assertNotEqual(first, self.ensure(kind(LABEL), 2)["dialog_id"])

    def test_an_answered_question_asked_again_is_a_new_dialog(self):
        with isolated_state():
            dialog = self.ensure(OpenCode(FRUIT), 1)
            dialog["consumed"] = True
            self.assertIs(dialog, self.ensure(OpenCode(FRUIT), 1))
            self.assertNotEqual(dialog["dialog_id"], self.ensure(OpenCode(FRUIT), 2)["dialog_id"])

    def test_a_poll_leaves_a_dialog_being_answered_alone(self):
        with isolated_state():
            dialog = self.ensure(OpenCode(FRUIT, LABEL), 1)
            dialog["response_in_flight"] = True
            later = OpenCode(FRUIT, LABEL)
            later.page = 2
            self.assertIs(dialog, self.ensure(later, 2))

    def test_a_plain_dialog_says_nothing_of_several_answers(self):
        with isolated_state():
            screen = form_screen()
            frame = herdr_relay.dialogs.frame(
                herdr_relay.dialogs.ensure("pane-1", screen, panes.detect_options(screen))
            )
        self.assertNotIn("multi_select", frame)
        self.assertNotIn("checked", frame)


class AnswerTests(unittest.TestCase):
    def answer(self, agent, *answers, checked=None):
        """Send each of `answers`, a dict of fields, to the dialog `agent` shows.

        Returns the frames sent back, and the dialogs broadcast.
        """
        broadcast = AsyncMock()

        async def run():
            frames = []
            for index, fields in enumerate(answers):
                screen = asked(agent)
                dialog = herdr_relay.dialogs.ensure(
                    "pane-1", screen, panes.detect_options(screen), observation=index
                )
                socket = Socket([{
                    "type": "respond_dialog", "request_id": f"answer-{index}", "pane_id": "pane-1",
                    "dialog_id": dialog["dialog_id"], "revision": dialog["revision"], **fields,
                }])
                await herdr_relay.handle_client(socket)
                frames += after_handshake(socket.sent)
            return frames

        with (
            isolated_state(),
            patch.object(checklists, "SETTLE_SECONDS", 0),
            patch.object(herdr_relay.state, "known_panes", {"pane-1"}),
            patch.object(herdr_relay.state, "known_pane_keys", {("local", "pane-1")}),
            patch.dict(herdr_relay.state.pane_hosts, {"pane-1": {"local"}}, clear=True),
            patch.object(herdr_relay.herdr, "run_herdr", side_effect=run_herdr_of(agent.screen)),
            patch.object(herdr_relay.herdr, "run_herdr_checked", side_effect=checked or agent.run),
            patch.object(herdr_relay.transport, "broadcast", broadcast),
        ):
            frames = asyncio.run(run())
        return frames, [item.args[0] for item in broadcast.call_args_list]

    def assert_submitted(self, agent, expected, fields):
        frames, _ = self.answer(agent, fields)
        self.assertEqual("command_ack", frames[-1]["type"], frames[-1])
        self.assertTrue(agent.submitted)
        self.assertEqual([expected], agent.answers())

    def test_exactly_the_chosen_rows_are_submitted(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                agent = kind(FRUIT)
                agent.key("2")  # ticked by someone at the terminal
                self.assert_submitted(agent, ["Mango", "Plum"], {"choices": [PLUM, MANGO]})

    def test_own_text_goes_with_the_chosen_rows(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                self.assert_submitted(
                    kind(FRUIT), ["Mango", "2 kg of figs"], {"choices": [MANGO], "text": "2 kg of figs"}
                )

    def test_own_text_is_an_answer_by_itself(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                self.assert_submitted(kind(FRUIT), ["figs"], {"choices": [], "text": "figs"})

    def test_text_typed_at_the_terminal_is_a_row_like_any_other(self):
        for kind in AGENTS:
            for choices, expected in (([LIME], ["Lime"]), ([LIME, "4. [ ] figs"], ["Lime", "figs"])):
                with self.subTest(kind.__name__, choices=choices):
                    agent = kind(FRUIT)
                    agent.typed[0], agent.ticked[0] = "figs", {1, 4}
                    self.assert_submitted(agent, expected, {"choices": choices})

    def test_a_digit_that_lands_in_the_text_row_is_taken_out(self):
        for typed in ("", "figs"):
            with self.subTest(typed=typed):
                agent = OpenCode(FRUIT)
                agent.typed[0], agent.ticked[0] = typed, {4} if typed else set()
                agent.cursor = 4
                self.assert_submitted(agent, ["Mango"], {"choices": [MANGO]})
                self.assertEqual([typed], agent.typed)

    def test_an_open_field_is_left_first(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                agent = kind(FRUIT)
                agent.cursor, agent.editing = 4, True
                if kind is OpenCode:
                    agent.ticked[0] = {4}
                self.assert_submitted(agent, ["Lime"], {"choices": [LIME]})

    def test_one_of_several_questions_moves_on_and_leaves_the_review_to_the_user(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                agent = kind(FRUIT, LABEL)
                frames, _ = self.answer(
                    agent, {"choices": [LIME]}, {"choices": ["1. [ ] Red warm"], "text": "matte"}
                )

                self.assertEqual(["command_ack"] * 2, [frame["type"] for frame in frames])
                self.assertEqual([["Lime"], ["Red", "matte"]], agent.answers())
                self.assertEqual(2, agent.page)
                self.assertFalse(agent.submitted)

    def test_an_answer_the_question_does_not_offer_presses_nothing(self):
        too_long = "x" * (herdr_relay.config.MAX_PROMPT_CHARS + 1)
        for fields, code in (
            ({"text": MANGO}, "INVALID_REQUEST"),
            ({"choices": MANGO}, "INVALID_REQUEST"),
            ({"choices": [1]}, "INVALID_REQUEST"),
            ({"choices": []}, "INVALID_REQUEST"),
            ({"choices": [], "text": "  "}, "INVALID_REQUEST"),
            ({"choices": [MANGO], "text": 7}, "INVALID_REQUEST"),
            ({"choices": [], "text": too_long}, "INVALID_REQUEST"),
            ({"choices": [MANGO, "9. [ ] Fig"]}, "RESPONSE_NOT_ALLOWED"),
            ({"choices": [], "text": "two\nlines"}, "RESPONSE_NOT_ALLOWED"),
        ):
            with self.subTest(fields=str(fields)[:60]):
                agent = OpenCode(FRUIT)
                frames, _ = self.answer(agent, fields)
                self.assertEqual(("command_error", code), (frames[0]["type"], frames[0]["code"]))
                self.assertEqual([], agent.sent)

    def test_other_text_is_refused_while_the_row_holds_one(self):
        agent = ClaudeCode(FRUIT)
        agent.typed[0], agent.ticked[0] = "figs", {4}
        frames, _ = self.answer(agent, {"choices": [], "text": "dates"})

        self.assertEqual("RESPONSE_NOT_ALLOWED", frames[0]["code"])

    def test_an_attempt_that_stopped_half_way_is_finished_by_the_next(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                agent = kind(FRUIT)

                def refuses_the_first_tab(*args, agent=agent, **kwargs):
                    if args[-1] == "Tab" and "Tab" not in agent.sent:
                        agent.sent.append("Tab")
                        return False, ""
                    return agent.run(*args, **kwargs)

                fields = {"choices": [MANGO, PLUM], "text": "figs"}
                frames, _ = self.answer(agent, fields, fields, checked=refuses_the_first_tab)

                self.assertEqual("HERDR_FAILED", frames[0]["code"])
                self.assertEqual("command_ack", frames[1]["type"])
                self.assertEqual([["Mango", "Plum", "figs"]], agent.answers())
                self.assertTrue(agent.submitted)

    def test_a_menu_that_does_not_react_is_not_reported_as_answered(self):
        frames, _ = self.answer(
            OpenCode(FRUIT), {"choices": [MANGO]}, checked=lambda *_args, **_kwargs: (True, "")
        )

        self.assertEqual("HERDR_FAILED", frames[0]["code"])

    def test_a_legacy_client_toggles_row_by_row_and_then_submits(self):
        for kind in AGENTS:
            with self.subTest(kind.__name__):
                agent = kind(FRUIT)
                frames, broadcast = self.answer(
                    agent, *({"type": "respond", "text": text} for text in (
                        MANGO, PLUM, "1. [✓] Mango sweet", "yes", "Submit answers",
                    ))
                )

                self.assertEqual([], frames)
                self.assertEqual([[MANGO], [MANGO, PLUM], [PLUM]], [frame["checked"] for frame in broadcast])
                self.assertEqual(1, len({frame["dialog_id"] for frame in broadcast}))
                self.assertEqual([["Plum"]], agent.answers())
                self.assertTrue(agent.submitted)


if __name__ == "__main__":
    unittest.main()
