"""A message waits for one process, not three. The write itself repeats every access check."""
import json
import unittest
from unittest.mock import patch

from synthetics import answer_desk as desk
from synthetics.store import Store
from tests import test_enrolled_http as fixture  # the module: an imported test class runs again here

RID = "de4728a9-7937-4518-8015-be2350338255"


class OneRead(fixture.EnrolledHTTP):
    # Only the shared fixture is wanted here, not its tests again.
    for _name in [n for n in dir(fixture.EnrolledHTTP) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def calls(self, before=None):
        real, seen = desk.ChatBinding.call, []

        def call(binding, key, name, *args, **kwargs):
            seen.append(name)
            if before:
                before()
            return real(binding, key, name, *args, **kwargs)
        return seen, patch.object(desk.ChatBinding, "call", call)

    def message(self, **changes):
        return dict(self.api(self.send), **dict(dict(text="hi", thread=None, request_id=RID), **changes))

    def assertNothingArrived(self):
        with Store(self.home) as store:
            self.assertFalse(store.event_pending())

    def test_a_message_starts_one_process(self):
        seen, patched = self.calls()
        with patched:
            self.assertEqual(self.api(self.send, self.message())["receipt"], "accepted")
        self.assertEqual(seen, ["send"])

    def test_typing_starts_one_process(self):
        path = self.index + "/" + self.members[0]["employee"] + "/typing"
        seen, patched = self.calls()
        with patched:
            auth = self.api(path)
            status, _, _ = self.request("POST", path, cookie=self.cookie, raw=b'{"typing":true}', headers={
                "Content-Type": "application/json", "X-Desk-Nonce": auth["nonce"], "X-Desk-Token": auth["token"]})
        self.assertEqual((status, seen), (204, ["typing"]))

    def set_policy(self, **changes):
        path = self.home / "desk-chat.json"
        desk._write_private(path, dict(json.loads(path.read_text()), **changes))

    def test_turned_off_is_refused_before_and_during_the_write(self):
        data = self.message()
        # Turned off after the service looked, before the write's own check.
        seen, patched = self.calls(before=lambda: self.set_policy(compose=False))
        with patched:
            self.api(self.send, data, 403)
        self.assertEqual(seen, ["send"])
        seen, patched = self.calls()
        with patched:
            self.api(self.send, status=403)
            self.api(self.send, data, 403)
        self.assertEqual(seen, [])
        self.assertNothingArrived()

    def test_an_ended_login_sends_nothing(self):
        data = self.message()
        seen, patched = self.calls()
        with patched:
            desk.logout_all(self.root)
            self.api(self.send, data, 401)
        self.assertEqual(seen, [])
        self.assertNothingArrived()

    def test_someone_not_enrolled_or_with_chat_removed_is_unknown(self):
        self.api("/api/v1/chat/" + self.excluded + "/send", status=404)
        data = self.message()
        (self.home / "desk-chat.json").unlink()
        self.api(self.send, status=404)
        self.api(self.send, data, 404)
        self.assertNothingArrived()


if __name__ == "__main__":
    unittest.main()
