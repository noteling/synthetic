"""#141 D1 + D3: network targets seen in an employee's Bash command text become host/port/class facts, audit rows,
today's counts in status.json and Lookout lines; the employee prompt names the sanctioned path. Visibility only,
not a boundary. Synthetic stream lines only; no network is used.

T1-T10, T8b, T8c and A2 of reviews/i141/P0/P0.md and Codex's GO (event-6a9800c3). T3, T10 and the old-status
half of T7 are guards (they pass before the change too)."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from synthetics import brain, ledgerline, lookout, sharedstatus
from synthetics.store import Store

MARKS = ("MARKUSER", "MARKPASS", "MARKPATH", "MARKQ", "MARKFRAG", "secretpath")


def bash(i, command):
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "toolu_%d" % i, "name": "Bash", "input": {"command": command}}]}}) + "\n"


def other(i, name, value):
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "toolu_%d" % i, "name": name, "input": {"command": value}}]}}) + "\n"


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "vesper"
        self.store = Store(self.home)
        self.store.initialize("Vesper", "maintainer")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reduce(self, lines, run_id="run-x"):
        path = self.home / "runs" / (run_id + ledgerline.STREAM_SUFFIX)
        path.parent.mkdir(parents=True, exist_ok=True)
        reducer = ledgerline.StreamReducer(path)
        for line in lines:
            reducer.feed(line)
        reducer.close()
        return [json.loads(l) for l in path.read_text().splitlines()]

    def net(self, lines):
        return [{k: f.get(k) for k in ("tool_use_id", "tool", "host", "port", "class")}
                for f in self.reduce(lines) if f["kind"] == "shell_net"]

    def session(self, lines, end="finish"):
        run = self.store.run_begin()
        self.reduce(lines, run["id"])
        if end == "finish":
            self.store.run_finish(run["id"], "ok")
        elif end == "fail":
            self.store.run_fail(run["id"], "boom")
        else:
            self.store.recover_runs()
        return run["id"]

    def audit(self):
        return [r for r in self.store.audit_list(500) if r["action"] == "shell.net"]

    def status(self):
        self.assertTrue(sharedstatus.write(self.store, paused=None))
        return sharedstatus.read(self.home)


class Reducer141(Case):
    def test_t1_curl_loopback_fact_without_path_or_query(self):
        facts = self.reduce([bash(1, "curl -s http://127.0.0.1:5555/secretpath?x=1")])
        net = [f for f in facts if f["kind"] == "shell_net"]
        self.assertEqual([{k: f[k] for k in ("tool_use_id", "tool", "host", "port", "class")} for f in net],
                         [{"tool_use_id": "toolu_1", "tool": "curl", "host": "127.0.0.1", "port": 5555,
                           "class": "loopback"}])
        self.assertEqual(facts[0]["kind"], "tool_use")  # the tool_use fact itself is unchanged
        text = (self.home / "runs" / "run-x.stream.jsonl").read_text()
        self.assertNotIn("secretpath", text)
        self.assertNotIn("x=1", text)

    def test_t2_wget_lan_private_and_https_public_443(self):
        self.assertEqual(self.net([bash(1, "wget http://192.168.1.20/a"), bash(2, "curl -sS https://example.com/v1")]),
                         [{"tool_use_id": "toolu_1", "tool": "wget", "host": "192.168.1.20", "port": 80, "class": "private"},
                          {"tool_use_id": "toolu_2", "tool": "curl", "host": "example.com", "port": 443, "class": "public"}])

    def test_t2b_nc_and_schemeless_curl(self):
        self.assertEqual(self.net([bash(1, "nc -z 10.0.0.7 22"), bash(2, "curl -o out.txt localhost:8765/x > log.txt"),
                                   bash(3, "nc -l 9000")]),
                         [{"tool_use_id": "toolu_1", "tool": "nc", "host": "10.0.0.7", "port": 22, "class": "private"},
                          {"tool_use_id": "toolu_2", "tool": "curl", "host": "localhost", "port": 8765, "class": "loopback"}])

    def test_t3_guard_non_network_bash_and_other_tools_give_no_fact(self):
        self.assertEqual(self.net([bash(1, "ls -la; git log -3 && echo done"), bash(2, "curl --version"),
                                   other(3, "Read", "http://127.0.0.1:1/"), bash(4, 'curl "$URL"')]), [])

    def test_t4_credentials_path_query_fragment_never_kept(self):
        url = "http://MARKUSER:MARKPASS@10.0.0.5:8080/MARKPATH?MARKQ=1#MARKFRAG"
        run_id = self.session([bash(1, "curl '%s'" % url)])
        self.assertEqual([(r["data"]["host"], r["data"]["port"]) for r in self.audit()], [("10.0.0.5", 8080)])
        status = self.status()
        exported = "".join(json.dumps(line) for line in ledgerline.export_runs(self.home, run=run_id, audit=True))
        stream = (self.home / "runs" / (run_id + ".stream.jsonl")).read_text()
        for text in (stream, json.dumps(self.audit()), json.dumps(status), exported):
            for mark in MARKS:
                self.assertNotIn(mark, text)

    def test_t5_masked_input_is_not_read(self):
        with ledgerline.text_guard(lambda text: ["secret"] if "10.9.9.9" in text else []):
            self.assertEqual(self.net([bash(1, "curl http://10.9.9.9/")]), [])
            self.assertEqual(len(self.net([bash(2, "curl http://10.8.8.8/")])), 1)

    def test_a2_url_literal_in_python_and_node_one_liners(self):
        py = "python3 -c \"import urllib.request as u; u.urlopen('http://127.0.0.1:9123/x')\""
        node = "node -e \"fetch('http://172.16.4.2:3000/y')\""
        self.assertEqual(self.net([bash(1, py), bash(2, node)]),
                         [{"tool_use_id": "toolu_1", "tool": "url-literal", "host": "127.0.0.1", "port": 9123,
                           "class": "loopback"},
                          {"tool_use_id": "toolu_2", "tool": "url-literal", "host": "172.16.4.2", "port": 3000,
                           "class": "private"}])

    def test_static_shell_net_keys_allowed_and_nothing_forbidden(self):
        self.assertEqual(ledgerline.STREAM_ALLOWED["shell_net"], {"tool_use_id", "tool", "host", "port", "class"})
        for key in ledgerline.STREAM_FORBIDDEN:
            self.assertNotIn(key, ledgerline.STREAM_ALLOWED["shell_net"])


class Audit141(Case):
    def test_t6_one_audit_row_per_target_with_run_and_tool_use_id(self):
        run_id = self.session([bash(1, "curl http://127.0.0.1:1/ http://127.0.0.1:2/"), bash(2, "ls"),
                               bash(3, "wget http://192.168.0.4/")])
        rows = sorted(self.audit(), key=lambda r: r["seq"])
        self.assertEqual([(r["record_id"], r["data"]["run_id"], r["data"]["tool_use_id"], r["data"]["port"])
                          for r in rows],
                         [(run_id, run_id, "toolu_1", 1), (run_id, run_id, "toolu_1", 2), (run_id, run_id, "toolu_3", 80)])

    def test_t6b_failed_and_interrupted_runs_audited_too(self):
        self.session([bash(1, "curl http://127.0.0.1:1/")], end="fail")
        self.session([bash(1, "curl http://127.0.0.1:2/")], end="interrupt")
        self.assertEqual(sorted(r["data"]["port"] for r in self.audit()), [1, 2])

    def test_t10_guard_run_without_stream_has_no_rows_and_no_crash(self):
        run = self.store.run_begin()
        self.store.run_finish(run["id"], "ok")  # the stream_output: false path leaves no stream.jsonl
        self.assertEqual(self.audit(), [])
        self.assertEqual(ledgerline.stream_shell_net(self.home, run["id"]), [])


class Status141(Case):
    def test_t7_status_counts_today_by_class(self):
        self.session([bash(1, "curl http://127.0.0.1:1/ http://10.0.0.1/ https://example.org/"),
                      bash(2, "curl http://127.0.0.1:3/")])
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.assertEqual(self.status().get("shell_net"),
                         {"day": today, "loopback": 2, "private": 1, "public": 1})

    def test_t7b_earlier_days_not_counted(self):
        self.session([bash(1, "curl http://10.0.0.1/")])
        self.store.db.execute("UPDATE audit SET at='2000-01-01T00:00:00.000000Z' WHERE action='shell.net'")
        self.store.db.commit()
        self.assertEqual(self.store.shell_net_today()["private"], 0)

    def test_t7c_guard_old_status_without_field_renders(self):
        self.status()
        path = sharedstatus.path(self.home)
        value = json.loads(path.read_text())
        value.pop("shell_net", None)
        path.write_text(json.dumps(value))
        html = lookout.team_page(self.root, agents={})
        self.assertNotIn("shell-net", html)
        self.assertNotIn("Shell network", html)

    def test_t8_details_line_and_none_when_zero(self):
        self.status()
        self.assertNotIn("id='shell-net'", lookout.team_page(self.root, agents={}))
        self.session([bash(1, "curl http://127.0.0.1:1/ https://example.org/")])
        self.status()
        html = lookout.team_page(self.root, agents={})
        self.assertIn("id='shell-net'", html)
        self.assertIn("2 targets: loopback 1, LAN 0, public 1", html)
        self.assertIn("seen in command text", html)
        self.assertIn("not a boundary", html)
        self.assertNotIn("example.org", html)  # counts only on Lookout

    def test_t8b_lan_gives_problems_line(self):
        self.session([bash(1, "curl http://192.168.1.20:8080/")])
        self.status()
        html = lookout.overview_page(self.root, agents={})
        self.assertIn("Vesper&#x27;s shell reached a LAN address today (seen in command text).", html)
        self.assertNotIn("192.168.1.20", html)

    def test_t8c_loopback_and_public_only_give_no_problems_line(self):
        self.session([bash(1, "curl http://127.0.0.1:8765/ https://example.org/")])
        self.status()
        self.assertNotIn("reached a LAN address", lookout.overview_page(self.root, agents={}))

    def test_t8d_yesterdays_counts_not_shown(self):
        self.session([bash(1, "curl http://192.168.1.20/")])
        status = self.status()
        status["shell_net"]["day"] = "2000-01-01"
        sharedstatus.path(self.home).write_text(json.dumps(status))
        self.assertNotIn("reached a LAN address", lookout.overview_page(self.root, agents={}))
        self.assertNotIn("id='shell-net'", lookout.team_page(self.root, agents={}))


class Prompt141(Case):
    def test_t9_prompt_names_page_read_and_the_carve_out(self):
        prompt = brain.system_prompt(self.home)
        self.assertIn("Read web pages with page_read when it is offered.", prompt)
        self.assertIn("unless your assignment names that service", prompt)
        self.assertIn("recorded in your home's audit log and shown to the owner", prompt)


if __name__ == "__main__":
    unittest.main()
