"""The `prompt` a client shows is the question, not the top of the screen."""
import unittest

from relay import herdr_relay

from tests.test_claude_menus import CLAUDE_MENU, CLAUDE_QUESTION_MENU
from tests.test_dialog_identity import claude_screen, codex_screen, isolated_state, observe
from tests.test_gemini_menus import GEMINI_BOXED_APPROVAL

panes = herdr_relay.panes


def shown(screen):
    with isolated_state():
        return herdr_relay.dialogs.frame(observe(screen))["prompt"]


class DisplayPromptTests(unittest.TestCase):
    def test_claude_permission_keeps_its_layout_and_drops_the_menu(self):
        self.assertEqual(
            "Bash command\n"
            "  touch /tmp/herdr-perm-test.txt\n"
            "  Create empty test file\n"
            "Do you want to proceed?",
            shown(CLAUDE_MENU),
        )

    def test_claude_question(self):
        self.assertEqual("☐ Way\n\nWhich way?", shown(CLAUDE_QUESTION_MENU))

    def test_a_long_transcript_does_not_push_the_question_out(self):
        screen = "\n".join(f"  transcript line {n}" for n in range(200)) + "\n" + claude_screen()
        prompt = shown(screen)
        self.assertNotIn("transcript line", prompt)
        self.assertNotIn("Tip:", prompt)
        self.assertIn("touch screen-a", prompt)
        self.assertTrue(prompt.endswith("Do you want to proceed?"))

    def test_codex_question(self):
        self.assertEqual(
            "Would you like to run the following command?\n\nEnvironment: local\n\n$ touch screen-a",
            shown(codex_screen()),
        )

    def test_boxed_question_loses_its_borders(self):
        prompt = shown(GEMINI_BOXED_APPROVAL)
        self.assertIn("Apply this change?", prompt)
        self.assertNotIn("│", prompt)
        self.assertNotIn("Allow once", prompt)

    def test_an_unnumbered_prompt_shows_the_end_of_the_screen(self):
        screen = "\n".join(f"Now on step {n}" for n in range(200)) + "\nOverwrite notes.txt? [y/n]"
        prompt = shown(screen)
        self.assertTrue(prompt.startswith("…"))
        self.assertTrue(prompt.endswith("Overwrite notes.txt? [y/n]"))
        self.assertEqual(panes.DISPLAY_PROMPT_CHARS, len(prompt))

    def test_a_long_question_keeps_its_end(self):
        prompt = shown(claude_screen(command="echo " + "x" * 900))
        self.assertTrue(prompt.startswith("…"))
        self.assertTrue(prompt.endswith("Do you want to proceed?"))
        self.assertLessEqual(len(prompt), panes.DISPLAY_PROMPT_CHARS)

    def test_a_menu_without_a_question_still_shows_something(self):
        self.assertIn("1. Yes", panes.display_prompt("❯ 1. Yes\n  2. No", ["1. Yes", "2. No"]))

    def test_plain_and_empty_text(self):
        self.assertEqual("Agent is blocked", panes.display_prompt("Agent is blocked", []))
        self.assertEqual("", panes.display_prompt(None, None))


if __name__ == "__main__":
    unittest.main()
