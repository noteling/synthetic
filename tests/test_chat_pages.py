"""Paired Desk history: paginate only a fresh, authorized projection."""
import unittest

from synthetics import chat_pages


class PagesTests(unittest.TestCase):
    def setUp(self):
        self.pages = chat_pages.Pages()
        self.rows = [dict(id=str(i), text="original") for i in range(203)]
        self.path = "/api/v1/chat/fern/threads/t"

    def get(self, older=None, rows=None, scope="one", path=None):
        return self.pages.page(scope, path or self.path, self.rows if rows is None else rows, older)

    def test_pages_stable_on_insert(self):
        first = self.get()
        self.assertEqual(first, dict(cursor=None, path=self.path, older=first["older"], rows=self.rows[:100]))
        token = first["older"]
        self.assertRegex(token, r"^[a-zA-Z0-9_-]{1,256}$")
        second = self.get(token, [dict(id="new")] + self.rows)
        self.assertEqual(second["rows"], self.rows[100:200])
        self.assertEqual(second["cursor"], token)
        self.assertNotEqual(second["older"], token)
        self.assertEqual(second, self.get(token))
        self.assertEqual(self.get(second["older"]), dict(path=self.path, rows=self.rows[200:],
                                                         older=None, cursor=second["older"]))

    def test_empty(self):
        self.assertEqual(self.get(rows=[]), dict(path=self.path, rows=[], older=None, cursor=None))

    def test_tamper(self):
        token = self.get()["older"]
        for value in ("", token + "a", token[:-1], "not-a-token"):
            with self.subTest(value=value), self.assertRaises(chat_pages.NotFound):
                self.get(value)

    def test_binding(self):
        token = self.get()["older"]
        for change in (dict(scope="two"), dict(path=self.path + "2")):
            with self.subTest(change=change), self.assertRaises(chat_pages.NotFound):
                self.get(token, **change)

    def test_missing_visible_row(self):
        with self.assertRaises(chat_pages.Restart):
            self.get(self.get()["older"], self.rows[:-1])

    def test_changed_visible_row(self):
        with self.assertRaises(chat_pages.Restart):
            self.get(self.get()["older"], self.rows[:-1] + [dict(self.rows[-1], text="edited")])

    def test_expired(self):
        token = self.get()["older"]
        for i in range(chat_pages.CAPACITY):
            self.get(rows=[dict(id="latest", text=str(i))] + self.rows)
        with self.assertRaises(chat_pages.Restart):
            self.get(token)

    def test_foreground_polling_preserves_older_cursor(self):
        token = self.get()["older"]
        for _ in range(chat_pages.CAPACITY):
            self.get()
        self.assertEqual(self.get(token)["rows"], self.rows[100:200])
