"""Now v2 S6c: employee.seen carries the company roster's name and role (official profile), not the home's
identity row, which can be stale (Quill's home still says "Noteling Manager"). The identity row is the fallback."""
import unittest
from unittest import mock

from synthetics import lantern
from tests.test_lantern import Base


class SeenName(Base):
    def seen_with(self, people):
        store, emp = self.make_home("quillhome")  # identity row: name "Quillhome", role "Maintainer"
        company = {"people": {emp: dict(people, id=emp)} if people is not None else {}, "aliases": {}}
        with mock.patch.object(lantern, "company_people", return_value=company):
            self.write_config()
            self.once()
        return [e["data"] for e in self.ingest.of_type("employee.seen")][-1]

    def test_roster_name_and_role_win(self):
        got = self.seen_with({"kind": "employee", "name": "Quill", "role": "Noteling and Stand manager",
                              "retired": None})
        self.assertEqual((got["name"], got["role"]), ("Quill", "Noteling and Stand manager"))

    def test_no_roster_entry_keeps_identity_row(self):
        got = self.seen_with(None)
        self.assertEqual((got["name"], got["role"]), ("Quillhome", "Maintainer"))

    def test_empty_roster_name_falls_back_alone(self):
        got = self.seen_with({"kind": "employee", "name": "", "role": "Manager", "retired": None})
        self.assertEqual((got["name"], got["role"]), ("Quillhome", "Manager"))

    def test_missing_roster_role_falls_back_alone(self):
        got = self.seen_with({"kind": "employee", "name": "Quill", "role": None, "retired": None})
        self.assertEqual((got["name"], got["role"]), ("Quill", "Maintainer"))

    def test_retired_roster_entry_is_ignored(self):
        got = self.seen_with({"kind": "employee", "name": "Quill", "role": "Manager",
                              "retired": {"at": "2026-12-01T00:00:00Z"}})
        self.assertEqual((got["name"], got["role"]), ("Quillhome", "Maintainer"))

    def test_roster_name_is_still_bounded_text(self):
        got = self.seen_with({"kind": "employee", "name": "Q" * 500, "role": None, "retired": None})
        self.assertLessEqual(len(got["name"]), lantern.NAME_MAX)


if __name__ == "__main__":
    unittest.main()
