"""`channel pending` leaves messages out before it cuts the list (feature pending.filter), and the several-homes Telegram
adapter uses it: messages it never sends (older than the start time, in another conversation, to someone else) must not
keep newer ones from going out. Real channel commands on temporary homes, fake Bot API client."""
import json
import unittest

from synthetics.store import ChannelError, Store
from tests import test_i100_p2_adapter as p2


class PendingFilterTest(unittest.TestCase):
    setUp = p2.HomesAdapterTest.setUp
    tearDown = p2.HomesAdapterTest.tearDown
    adapter = p2.HomesAdapterTest.adapter

    def old(self, key, count, to="david", **kwargs):
        for i in range(count):
            last = self.stores[key].message_send(to, "old %d" % i, key="old%d" % i, **kwargs)
        return last

    def sent_bodies(self):
        return [text.split("\n", 1)[1] for _chat, text in self.client.sent]

    def test_many_messages_before_the_start_time_dont_block_a_new_one(self):
        last = self.old("noteling", 60)
        config = json.loads(json.dumps(self.config))
        config["homes"][1]["not_before"] = last["created_at"]
        a = self.adapter(config=config)
        new = self.stores["noteling"].message_send("david", "new", key="new")
        self.assertEqual(a.process_outbox(), [new["id"]])
        self.assertEqual(self.sent_bodies(), ["new"])

    def test_many_messages_in_another_conversation_dont_block_a_new_one(self):
        a = self.adapter()
        self.old("synthetics", 60, thread="desk:1")
        self.old("noteling", 60, thread="desk:1")
        self.stores["synthetics"].message_send("david", "codex", key="new", thread="codex:1")
        self.stores["noteling"].message_send("david", "quill, no thread", key="new")
        a.process_outbox()
        self.assertEqual(self.sent_bodies(), ["codex", "quill, no thread"])

    def test_many_messages_to_someone_else_dont_block_a_new_one(self):
        self.stores["noteling"].channel_register("telegram", Store.credential_hash(p2.KEY), ["telegram:"], "test",
                                                 routes=["david", "alex"])
        a = self.adapter()
        self.old("noteling", 60, to="alex")
        self.stores["noteling"].message_send("david", "new", key="new")
        a.process_outbox()
        self.assertEqual(self.sent_bodies(), ["new"])

    def test_a_synthetics_without_the_feature_is_asked_as_before(self):
        last = self.old("noteling", 3)
        config = json.loads(json.dumps(self.config))
        config["homes"][1]["not_before"] = last["created_at"]
        a = self.adapter(config=config)
        a.features = [f for f in a.features if f != "pending.filter"]
        real, asked = a.contract.call, []

        def call(home, name, *args, **kwargs):
            if name == "pending":
                asked.append(args)
            return real(home, name, *args, **kwargs)
        a.contract.call = call
        self.stores["noteling"].message_send("david", "new", key="new")
        a.process_outbox()
        self.assertEqual(asked, [(), ()])
        self.assertEqual(self.sent_bodies(), ["new"])

    def test_the_limit_counts_what_is_left(self):
        store = self.stores["noteling"]
        last = self.old("noteling", 3)
        store.message_send("david", "elsewhere", key="e", thread="t:2")
        wanted = [store.message_send("david", "here", key="h", thread="t:1")["id"],
                  store.message_send("david", "no thread", key="n")["id"]]
        ids = lambda **kw: [m["message_id"] for m in store.channel_pending(p2.KEY, **kw)]
        self.assertEqual(len(ids()), 6)
        self.assertEqual(ids(limit=2, after=last["created_at"], thread="t:1", to="david"), wanted)
        # The same moment in another timezone notation; the message of exactly that moment stays out.
        self.assertEqual(ids(after=last["created_at"].replace("Z", "+00:00"), thread="t:1"), wanted)
        self.assertEqual(ids(to="alex"), [])

    def test_a_bad_time_is_refused(self):
        for bad in ("yesterday", "2027-01-02T10:00:00"):
            with self.assertRaises(ChannelError) as ctx:
                self.stores["noteling"].channel_pending(p2.KEY, after=bad)
            self.assertEqual(ctx.exception.code, "bad_line")


if __name__ == "__main__":
    unittest.main()
