"""What a "Needs you" card is called, and when it offers Done."""
import unittest

from synthetics import desk_feed

CODEX = "🟦 Codex · Synthetics"


def asks(body, approval=False):
    # Read with a default so a missing rule fails on behaviour, not on the name.
    return getattr(desk_feed, "asks_to_do", lambda body, approval: None)(body, approval)


class CardTitle(unittest.TestCase):
    def title(self, body, approval=False):
        return desk_feed.question_title(body, approval)

    def test_header_and_need_are_skipped(self):
        for body in (CODEX + "\nRenew the domain?",
                     CODEX + "\n\nRenew the domain?\nBy Friday.",
                     "🟩 Quill · Noteling\nRenew the domain?",
                     "🟩 Noteling · Quill\nNEED FROM YOU: Renew the domain?",
                     CODEX + "\n\nNEED FROM YOU:\n\nRenew the domain?",
                     "NEED FROM YOU: Renew the domain?",
                     "NEED FROM YOU: [do] Renew the domain?",
                     CODEX + "\nNEED FROM YOU:\n[do] Renew the domain?"):
            with self.subTest(body=body):
                self.assertEqual(self.title(body), ("needs_you", "Renew the domain?"))

    def test_an_ordinary_first_line_stays(self):
        for body in ("Codex · Synthetics", "🟦 Blue or green?", "🟦 a · b · c", "[do]No space",
                     "[do] ", "[do] [notice] Stack", "I NEED FROM YOU: a name"):
            with self.subTest(body=body):
                self.assertEqual(self.title(body + "\nMore"), ("needs_you", body.strip()))

    def test_only_a_header_still_has_a_title(self):
        self.assertEqual(self.title(CODEX), ("needs_you", CODEX))
        self.assertEqual(self.title(CODEX + "\nNEED FROM YOU:"), ("needs_you", CODEX))
        self.assertEqual(self.title(""), ("needs_you", ""))

    def test_suggestions_are_unchanged(self):
        self.assertEqual(self.title("[suggest] Faster?"), ("you_could", "Faster?"))
        self.assertEqual(self.title(CODEX + "\n[suggest] Faster?"), ("needs_you", "[suggest] Faster?"))

    def test_done_is_offered_only_when_asked(self):
        for body in ("[do] Renew", CODEX + "\n[do] Renew", CODEX + "\nNEED FROM YOU: [do] Renew"):
            with self.subTest(body=body):
                self.assertIs(asks(body), True)
                self.assertIs(asks(body, True), False)
                self.assertEqual(self.title(body, True)[1], "[do] Renew")
        for body in ("Renew?", "Renew?\n[do] Later", "[suggest] Renew", "[do] ", ""):
            with self.subTest(body=body):
                self.assertIs(asks(body), False)


if __name__ == "__main__":
    unittest.main()
