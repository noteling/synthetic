"""#391 settings tabs, over HTTP against the made-up example in docs/examples/desk-settings."""
import json
import shutil
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import answer_desk as desk, desk_settings
from tests import test_enrolled_http as enrolled
from tests.test_i25_answer_desk import DeskBase

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "examples" / "desk-settings"


class Pure(unittest.TestCase):
    """File value -> form -> file value."""

    def test_untouched_form_is_the_same_file(self):
        value = {"z": 1, "a": [1.5, -2, "x", None, True, {"k": []}], "e": {}, "n": None, "big": 2 ** 70, "s": "é\n"}
        for schema in ({}, {"properties": {"new": {"type": "string"}, "deep": {"properties": {"x": {"type": "number"}}},
                                           "list": {"items": {"type": "string"}}, "n": {"type": "object"}}}):
            with self.subTest(schema):
                back = desk_settings.value_of(desk_settings.form(value, schema))
                self.assertEqual(json.dumps(back), json.dumps(value))  # order and number types too

    # Things a schema describes that the file may not have, each with something that wants a value.
    OPTIONAL = {"text": {"required": ["host"], "properties": {"host": {"type": "string"}}},
                "number": {"required": ["port"], "properties": {"port": {"type": "number"}}},
                "choice": {"required": ["mode"], "properties": {"mode": {"enum": ["a", "b"]}}},
                "flag": {"required": ["on"], "properties": {"on": {"type": "boolean"}}},
                "list": {"type": "array", "default": ["x"]},
                "object": {"type": "object", "default": {"a": 1}},
                "locked": {"readOnly": True, "properties": {"v": {"default": 1}}},
                "deep": {"required": ["in"], "properties": {"in": {"required": ["x"],
                                                                   "properties": {"x": {"default": 2}}}}}}

    def test_what_the_file_lacks_stays_out(self):
        for name, part in self.OPTIONAL.items():
            for value, schema in (({"a": 1}, {"properties": {name: part}}),
                                  ({name: None}, {"properties": {name: part}}),
                                  ([None, {"b": 1}], {"items": part}),
                                  ([{"b": 1}, {name: None}], {"items": {"properties": {name: part}}})):
                with self.subTest(name, value=value):
                    back = desk_settings.value_of(desk_settings.form(value, schema))
                    self.assertEqual(json.dumps(back), json.dumps(value))

    def test_a_missing_field_shows_no_value(self):
        schema = {"properties": {"mode": {"type": "string", "default": "read"}, "pick": {"enum": ["a", "b"]}}}
        for field in desk_settings.form({}, schema)["fields"]:
            self.assertEqual((field["node"]["value"], field["node"]["state"]), ("", "absent"))

    def test_filling_in_one_field_adds_only_that(self):
        schema = {"properties": {"proxy": {"required": ["host", "port"], "properties": {
            "host": {"type": "string"}, "port": {"type": "number"}, "mode": {"default": "x"}}}}}
        for value in ({}, {"proxy": None}):
            node = desk_settings.form(value, schema)
            host = node["fields"][0]["node"]["fields"][0]["node"]
            host["value"] = "h"
            del host["state"]
            self.assertEqual(desk_settings.value_of(node), {"proxy": {"host": "h"}})

    def test_a_row_added_to_a_missing_list_has_its_defaults(self):
        schema = {"properties": {"rows": {"items": {"properties": {"a": {"default": "read"}}}}}}
        node = desk_settings.form({}, schema)
        rows = node["fields"][0]["node"]
        rows["items"].append(rows["row"])
        self.assertEqual(desk_settings.value_of(node), {"rows": [{"a": "read"}]})

    def test_new_row_without_a_schema(self):
        rows = [{"id": "C1", "post": True}, {"id": "C2", "post": False, "note": "x"}]
        row = desk_settings.form(rows, {})["row"]
        self.assertEqual([(f["name"], f["node"]["type"], f["node"].get("state")) for f in row["fields"]],
                         [("id", "string", None), ("post", "boolean", None), ("note", "string", "absent")])
        self.assertEqual(desk_settings.value_of(row), {"id": "", "post": False})

    def test_an_empty_list_takes_text(self):
        self.assertEqual(desk_settings.form([], {})["row"], {"type": "string", "value": ""})

    def test_new_row_from_the_schema(self):
        schema = json.loads((EXAMPLE / "sites.schema.json").read_text())
        row = desk_settings.form({"sites": []}, schema)["fields"][0]["node"]["row"]
        site, access = [f["node"] for f in row["fields"]]
        self.assertEqual((site["label"], site["value"], site.get("choices")), ("Site", "", None))
        self.assertEqual((access["value"], access["choices"], access.get("state")), ("read", ["read", "write"], None))

    def test_the_file_decides_the_type(self):
        node = desk_settings.form({"port": "80"}, {"properties": {"port": {"type": "number", "title": "Port"}}})
        self.assertEqual(node["fields"][0]["node"], {"type": "string", "value": "80", "label": "Port"})

    def test_numbers(self):
        for text, value in (("3", 3), ("-0.5", -0.5), ("1e3", 1000.0), (" 7 ", 7)):
            self.assertEqual(desk_settings.value_of({"type": "number", "value": text}), value)
        for text in ("", "x", "NaN", "1e999", "0x1", "01", "1 2", "٣"):
            with self.subTest(text), self.assertRaises(desk_settings.Problem):
                desk_settings.value_of({"type": "number", "value": text})

    def test_a_number_too_long_to_keep(self):
        for text in ("0.12345678901234567890123", "1e-400", "1e999", "1e-99999999999999999999"):
            with self.subTest(text), self.assertRaises(desk_settings.Problem) as caught:
                desk_settings.value_of({"type": "number", "value": text}, "Share")
            self.assertEqual(str(caught.exception), "Desk can’t keep the number in “Share” exactly.")
        for text in ("1.50", "0.1", "1E3", "0.30000000000000004", "123456789012345678901234567890"):
            desk_settings.value_of({"type": "number", "value": text})

    def test_not_a_form(self):
        for node in (None, {}, {"type": "object"}, {"type": "array", "items": [1]}, {"type": "boolean", "value": 1},
                     {"type": "string", "value": 1}, {"type": "string", "value": "", "state": "gone"},
                     {"type": "array", "items": [{"type": "string", "value": "", "state": "absent"}]},
                     {"type": "object", "fields": [{"name": "a", "node": {"type": "string", "value": ""}}] * 2}):
            with self.subTest(node), self.assertRaises(ValueError):
                desk_settings.value_of(node)

    def test_read_only_outside_lists(self):
        schema = {"properties": {"id": {"readOnly": True, "title": "ID"},
                                 "in": {"properties": {"x": {"readOnly": True}}}}}
        def changed(old, new):
            return desk_settings.locked_change(old, new, schema)
        self.assertIsNone(changed({"id": 1, "b": 1}, {"id": 1, "b": 2}))
        self.assertEqual(changed({"id": 1}, {"id": 2}), "ID")
        self.assertEqual(changed({"id": 1}, {"id": True}), "ID")
        self.assertEqual(changed({"id": 1}, {}), "ID")
        self.assertEqual(changed({}, {"id": 1}), "ID")
        self.assertEqual(changed({"in": {"x": 1}}, {"in": {"x": 2}}), "x")


class SettingsHTTP(DeskBase):
    SITES = {"sites": [{"site": "wiki.example.test", "access": "read"}], "kept": {"b": 1, "a": 2}}

    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / "rowan"
        self.state = desk.state_dir(self.root)
        self.file = self.home / "sites.json"
        self.put(self.SITES)
        shutil.copy(EXAMPLE / "sites.schema.json", self.state)
        self.tab = json.loads((EXAMPLE / "deployment.json").read_text())["tabs"][0]
        self.tab["submit"] = [sys.executable, str(EXAMPLE / "sites_hook.py")]
        self.register(self.tab)
        self.cookie = self.paired()[1]
        self.path = "/api/v1/settings/sites/rowan"

    def put(self, value):
        self.file.write_text(json.dumps(value))
        self.file.chmod(0o640)

    def register(self, *tabs, manifest=None):
        desk._write_private(self.state / "deployment.json", dict(v=1, tabs=list(tabs)))
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=manifest)

    def hook(self, code):
        path = self.state / "hook.py"
        path.write_text("import json,sys,time,pathlib\nr=json.load(sys.stdin)\n" + code)
        self.register(dict(self.tab, submit=[sys.executable, str(path)]))

    def api(self, path=None, data=None, status=200, **kwargs):
        kwargs.setdefault("cookie", self.cookie)
        if data is not None:
            kwargs.setdefault("headers", {"Content-Type": "application/json"})
            kwargs["raw"] = json.dumps(data).encode()
        code, _, raw = self.request("GET" if data is None else "POST", path or self.path, **kwargs)
        self.assertEqual(code, status, raw)
        return json.loads(raw)

    def edit(self, change=None):
        shown = self.api()
        if change:
            change(shown["form"])
        return {k: shown[k] for k in ("nonce", "token", "version", "form")}

    @staticmethod
    def add(*values):
        def change(form):
            rows = form["fields"][0]["node"]
            row = json.loads(json.dumps(rows["row"]))
            for field, value in zip(row["fields"], values):
                field["node"]["value"] = value
            rows["items"].append(row)
        return change

    def saved(self):
        return json.loads(self.file.read_text())

    def log(self):
        path = self.state / "owner-actions.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def unchanged(self):
        self.assertEqual(self.file.read_text(), json.dumps(self.SITES))
        self.assertEqual(self.log(), [])

    # ---- what the owner sees

    def test_index(self):
        data = self.api("/api/v1/settings")
        self.assertEqual(data["tabs"], [{"id": "sites", "name": "Site access"}])
        self.assertEqual([(h["home"], h["employee"]) for h in data["homes"]], [("rowan", "Rowan")])
        self.assertNotIn("error", data)

    def test_nothing_registered(self):
        (self.state / "deployment.json").unlink()
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key)
        self.assertEqual(self.api("/api/v1/settings"), {"tabs": [], "homes": []})
        self.api(status=404)

    def test_a_wrong_config_turns_only_the_tabs_off(self):
        for wrong in (dict(self.tab, sumbit=["/x"]), dict(self.tab, file="sites.json"), dict(self.tab, id="../x"),
                      dict(self.tab, file="{home}/../x.json"), dict(self.tab, submit="/bin/true"),
                      dict(self.tab, schema="gone.json"), dict(self.tab, name=" "), 1):
            with self.subTest(wrong):
                self.register(wrong)
                data = self.api("/api/v1/settings")
                self.assertEqual(data["tabs"], [])
                self.assertIn("tab 1", data["error"])
                self.api("/api/v1/inbox")
        self.register(self.tab, self.tab)
        self.assertIn("same id", self.api("/api/v1/settings")["error"])

    # ---- saving

    def test_a_pasted_address_is_saved_as_its_site(self):
        result = self.api(data=self.edit(self.add("https://Docs.example.test/page?x=1", "write")))
        self.assertEqual((result["receipt"], result["rewritten"]), ("saved", True))
        self.assertEqual(self.saved(), {"sites": [{"site": "wiki.example.test", "access": "read"},
                                                  {"site": "docs.example.test", "access": "write"}],
                                        "kept": {"b": 1, "a": 2}})
        self.assertEqual(list(self.saved()["kept"]), ["b", "a"])
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o640)
        self.assertEqual([p.name for p in self.home.iterdir() if p.name.endswith(".tmp")], [])
        # The reply is the new form, ready for a second save.
        again = {k: result[k] for k in ("nonce", "token", "version", "form")}
        again["form"]["fields"][0]["node"]["items"].pop()
        self.api(data=again)
        self.assertEqual(self.saved(), self.SITES)
        rows = self.log()
        self.assertEqual([r["result"] for r in rows], ["writing", "saved"] * 2)
        self.assertEqual((rows[0]["human"], rows[0]["action"], rows[0]["tab"], rows[0]["home"], rows[0]["file"]),
                         ("david", "settings.save", "sites", "rowan", str(self.file)))
        self.assertEqual(rows[1]["after"], rows[2]["before"])
        self.assertNotIn("example.test", (self.state / "owner-actions.jsonl").read_text())

    def test_reject_shows_the_hooks_words(self):
        error = self.api(data=self.edit(self.add("news.example.com", "read")), status=422)
        self.assertEqual(error["error"], "rejected")
        self.assertIn("news.example.com doesn't use the company sign-in", error["message"])
        self.unchanged()

    def test_plain_accept_and_what_the_hook_is_told(self):
        self.hook("pathlib.Path(%r).write_text(json.dumps(r)); print(json.dumps({'result':'accept'}))"
                  % str(self.state / "told"))
        result = self.api(data=self.edit(self.add("any", "read")))
        self.assertFalse(result["rewritten"])
        told = json.loads((self.state / "told").read_text())
        self.assertEqual(told["old"], self.SITES)
        self.assertEqual(told["new"], self.saved())
        self.assertEqual((told["v"], told["tab"], told["home"], told["file"], told["owner"]),
                         (1, "sites", "rowan", str(self.file), "david"))

    def test_an_unusable_hook_saves_nothing(self):
        for code in ("", "print('ok')", "print('{}')", "print(json.dumps({'result':'reject'}))", "raise SystemExit(1)",
                     "print(json.dumps({'result':'accept','value':None}))"):
            with self.subTest(code):
                self.hook(code)
                error = self.api(data=self.edit(self.add("a", "read")), status=503)
                self.assertEqual(error["error"], "not_saved")
                self.unchanged()

    def test_no_hook(self):
        del self.tab["submit"]
        self.register(self.tab)
        self.api(data=self.edit(self.add("anything", "read")))
        self.assertEqual(len(self.saved()["sites"]), 2)

    def test_nothing_changed_writes_nothing(self):
        before = self.file.stat().st_ino
        self.assertEqual(self.api(data=self.edit())["receipt"], "saved")
        self.assertEqual(self.file.stat().st_ino, before)
        self.unchanged()

    def test_a_save_adds_nothing_else(self):
        plain = json.loads((self.state / "sites.schema.json").read_text())
        for name, part in Pure.OPTIONAL.items():
            with self.subTest(name):
                self.put(self.SITES)
                schema = dict(plain, properties=dict(plain["properties"], extra=part))
                (self.state / "sites.schema.json").write_text(json.dumps(schema))
                self.register(self.tab)
                self.api(data=self.edit(self.add("a.example.test", "read")))
                self.assertEqual(self.saved(), dict(self.SITES, sites=self.SITES["sites"] + [
                    {"site": "a.example.test", "access": "read"}]))

    def test_a_number_that_is_not_one(self):
        def change(form):
            form["fields"][1]["node"]["fields"][0]["node"]["value"] = "many"
        self.assertIn("“b” needs a number", self.api(data=self.edit(change), status=422)["message"])
        self.unchanged()

    def test_a_read_only_field_stays(self):
        (self.state / "sites.schema.json").write_text(json.dumps({"properties": {"kept": {"properties": {
            "b": {"readOnly": True, "title": "Batch"}}}}}))
        self.register(self.tab)
        def change(form):
            node = form["fields"][1]["node"]["fields"][0]["node"]
            self.assertTrue(node["read_only"])
            node["value"] = "5"
        self.assertIn("“Batch” can’t be changed", self.api(data=self.edit(change), status=422)["message"])
        self.unchanged()

    # ---- two writers

    def test_changed_since_it_was_loaded(self):
        first, second = self.edit(self.add("a.example.test", "read")), self.edit(self.add("b.example.test", "read"))
        self.api(data=first)
        self.assertEqual(self.api(data=second, status=409)["error"], "changed")
        self.assertEqual(self.saved()["sites"][-1]["site"], "a.example.test")

    def test_a_stale_form_never_reaches_the_hook(self):
        self.hook("pathlib.Path(%r).touch(); print(json.dumps({'result':'accept'}))" % str(self.state / "asked"))
        data = self.edit(self.add("a", "read"))
        self.put({"sites": []})
        self.api(data=data, status=409)
        self.assertFalse((self.state / "asked").exists())

    def test_changed_or_removed_while_the_hook_ran(self):
        for step in ("write_text('{}')", "unlink()"):
            with self.subTest(step):
                self.put(self.SITES)
                self.hook("pathlib.Path(r['file']).%s; print(json.dumps({'result':'accept'}))" % step)
                self.assertEqual(self.api(data=self.edit(self.add("a", "read")), status=409)["error"], "changed")
                self.assertEqual(self.file.exists() and self.file.read_text(), step.startswith("write") and "{}")
        self.assertEqual(self.log(), [])

    def test_logged_out_while_the_hook_ran(self):
        started, go = self.state / "started", self.state / "go"
        self.hook("pathlib.Path(%r).touch()\nwhile not pathlib.Path(%r).exists(): time.sleep(.02)\n"
                  "print(json.dumps({'result':'accept'}))" % (str(started), str(go)))
        data = self.edit(self.add("a", "read"))
        result = []
        thread = threading.Thread(target=lambda: result.append(self.request(
            "POST", self.path, raw=json.dumps(data).encode(), cookie=self.cookie,
            headers={"Content-Type": "application/json"})[0]))
        thread.start()
        while not started.exists() and thread.is_alive():
            pass
        desk.logout_all(self.root)
        go.touch()
        thread.join(20)
        self.assertEqual(result, [401])
        self.unchanged()

    # ---- the write itself

    def test_no_log_no_write(self):
        (self.state / "owner-actions.jsonl").mkdir()
        self.assertEqual(self.api(data=self.edit(self.add("a.example.test", "read")), status=503)["error"], "not_saved")
        self.assertEqual(self.file.read_text(), json.dumps(self.SITES))

    def test_a_failed_write_keeps_the_old_file_and_says_so_in_the_log(self):
        data = self.edit(self.add("a.example.test", "read"))
        with patch.object(desk_settings.os, "replace", side_effect=OSError):
            self.api(data=data, status=503)
        self.assertEqual(self.file.read_text(), json.dumps(self.SITES))
        self.assertEqual([r["result"] for r in self.log()], ["writing", "failed"])
        self.assertEqual([p.name for p in self.home.iterdir() if p.name.endswith(".tmp")], [])

    def test_first_file(self):
        self.file.unlink()
        shown = self.api()
        self.assertEqual(shown["version"], "missing")
        self.api(data=self.edit(self.add("a.example.test", "read")))
        self.assertEqual(self.saved(), {"sites": [{"site": "a.example.test", "access": "read"}]})
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.file.unlink()
        del self.tab["schema"]
        self.register(self.tab)
        answer = self.api(status=422)
        self.assertEqual(answer["error"], "no_file")
        # Who, what to do about it, and which file. No word about schemas.
        self.assertIn("Rowan doesn’t have this file yet", answer["message"])
        self.assertIn("Ask whoever set up this tab", answer["message"])
        self.assertTrue(answer["message"].endswith(str(self.file)))
        self.assertNotIn("schema", answer["message"])

    def test_files_desk_wont_edit(self):
        outside = self.root / "outside.json"
        outside.write_text("{}")
        def link():
            self.file.unlink()
            self.file.symlink_to(outside)
        for name, make in (("broken", lambda: self.file.write_text("{")), ("null", lambda: self.file.write_text("null")),
                           ("twice", lambda: self.file.write_text('{"a":1,"a":2}')),
                           ("infinite", lambda: self.file.write_text("[1e999]")),
                           ("long number", lambda: self.file.write_text("[0.12345678901234567890123]")),
                           ("deep", lambda: self.file.write_text("[" * 40 + "]" * 40)),
                           ("very deep", lambda: self.file.write_text("[" * 100000 + "]" * 100000)),
                           ("large", lambda: self.file.write_text("{}" + " " * (256 << 10))), ("link", link)):
            with self.subTest(name):
                self.file.unlink()
                self.file.touch()
                make()
                self.assertEqual(self.api(status=422)["error"], "unreadable")

    def test_a_linked_folder_leads_nowhere(self):
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "sites.json").write_text("{}")
        (self.home / "conf").symlink_to(other)
        self.register(dict(self.tab, file="{home}/conf/sites.json"))
        self.assertEqual(self.api(status=422)["error"], "unreadable")

    def test_a_file_outside_the_homes(self):
        folder = Path(self.tmp.name).resolve() / "adapter"
        folder.mkdir()
        (folder / "rowan.json").write_text('{"sites": []}')
        self.register(dict(self.tab, file=str(folder / "{home}.json")))
        self.api(data=self.edit(self.add("a.example.test", "read")))
        self.assertIn("a.example.test", (folder / "rowan.json").read_text())
        self.assertEqual(self.saved(), self.SITES)

    # ---- who may

    def test_only_the_owners_session(self):
        data = self.edit(self.add("a.example.test", "read"))
        for cookie in (None, "0" * 64):
            for path in (self.path, "/api/v1/settings"):
                self.api(path, cookie=cookie, status=401)
            self.api(data=data, cookie=cookie, status=401)
        json_type = {"Content-Type": "application/json"}
        for head in ({"Origin": None}, {"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            self.api(data=data, headers=dict(json_type, **head), status=403)
        self.api(headers={"Host": "localhost:%d" % self.port}, status=403)
        self.api(data=data, headers={"Content-Type": "text/plain"}, status=400)
        for field, value in (("token", "0" * 64), ("nonce", "0" * 32)):
            self.assertEqual(self.api(data=dict(data, **{field: value}), status=403)["error"], "forbidden")
        self.api(data=dict(data, extra=1), status=400)
        self.unchanged()

    def test_only_this_owners_homes_and_registered_tabs(self):
        other = self.root / "fern"
        shutil.copytree(self.home, other)
        desk.capture.write_humans(other, {"default_human": "someone", "senders": ["someone"]})
        data = self.edit(self.add("a.example.test", "read"))
        self.assertEqual([h["home"] for h in self.api("/api/v1/settings")["homes"]], ["rowan"])
        for path in ("sites/fern", "sites/nobody", "sites/..", "sites/%2e%2e", "other/rowan", "sites/rowan/x", "sites",
                     "sites/r%C3%B6wan", "sites/rowan%2Fsites.json"):
            with self.subTest(path):
                self.api("/api/v1/settings/" + path, status=404)
                self.assertIn(self.request("POST", "/api/v1/settings/" + path, raw=json.dumps(data).encode(),
                                           cookie=self.cookie, headers={"Content-Type": "application/json"})[0],
                              (403, 404))
        self.unchanged()


class EnrolledSettings(enrolled.EnrolledHTTP):
    """The same endpoints under a pinned manifest: an excluded home stays out."""

    def test_homes(self):
        state = desk.state_dir(self.root)
        desk._write_private(state / "deployment.json", dict(v=1, tabs=[dict(id="s", name="S", file="{home}/s.json")]))
        for name in ("rowan", "excluded"):
            (self.root / name / "s.json").write_text('{"a": "b"}')
        pin = enrolled.hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin)
        data = self.api("/api/v1/settings")
        self.assertEqual({h["home"] for h in data["homes"]}, {"rowan", "fern"})
        self.assertEqual({h["employee_id"] for h in data["homes"]}, {m["employee"] for m in self.members})
        shown = self.api("/api/v1/settings/s/rowan")
        shown["form"]["fields"][0]["node"]["value"] = "c"
        self.api("/api/v1/settings/s/rowan", {k: shown[k] for k in ("nonce", "token", "version", "form")})
        self.assertEqual(json.loads((self.root / "rowan" / "s.json").read_text()), {"a": "c"})
        self.api("/api/v1/settings/s/excluded", status=404)


# Inherited tests already run in their own module.
for _name in dir(enrolled.EnrolledHTTP):
    if _name.startswith("test_") and _name != "test_homes":
        setattr(EnrolledSettings, _name, None)

if __name__ == "__main__":
    unittest.main()
