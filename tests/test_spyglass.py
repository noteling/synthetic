"""P100 see / Spyglass: page_read through a fake resolver and a fake Chrome; refusals never launch; text stays out
of stored state."""

import json
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import spyglass
from synthetics.mcp import METHODS, MUTATIONS, Server, offered
from synthetics.store import Store

CANARY = "SPYGLASS-CANARY-7f3e"
DOM = ("<html><head><title>Larch status</title><style>.x{color:red}</style>"
       "<script>var secret='SCRIPT-SOURCE-WORD';</script></head><body><h1>Larch store</h1>"
       "<p>Static: the blue kettle costs 41 dollars.</p><div id='js'>Rendered by script: M2 is on hold until Zebra-Day. "
       + CANARY + "</div><noscript>NOSCRIPT-WORD</noscript></body></html>")
PUBLIC = "93.184.215.14"


class FakeReader:
    def __init__(self, dom=DOM, error=None, pid=4242):
        self.dom, self.error, self.pid, self.calls = dom, error, pid, []

    def __call__(self, url, rules, bypass):
        self.calls.append((url, rules, bypass))
        if self.error:
            raise self.error
        return self.dom, self.pid


class Base(unittest.TestCase):
    page = {"enabled": True}
    table = {"example.test": [PUBLIC], "localhost": ["127.0.0.1"], "intranet.test": ["10.1.2.3"],
             "mixed.test": [PUBLIC, "192.168.1.5"], "v6.test": ["2606:2800:21f:cb07:6820:80da:af6b:8b2c"]}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        first = Store(self.home)
        first.initialize("Aster", "engineer")
        self.run = first.run_begin()["id"]
        first.db.close()
        self.store = Store(self.home, run_id=self.run)
        if self.page is not None:
            (self.home / "page.json").write_text(json.dumps(self.page))
        self.reader = FakeReader()
        self.old = (spyglass.reader, spyglass.resolve)
        spyglass.reader = self.reader
        spyglass.resolve = self.fake_resolve

    def tearDown(self):
        spyglass.reader, spyglass.resolve = self.old
        self.store.db.close()
        self.tmp.cleanup()

    def fake_resolve(self, host, port):
        if host in self.table:
            return list(self.table[host])
        try:
            import ipaddress
            ipaddress.ip_address(host.strip("[]"))
            return [host.strip("[]")]
        except ValueError:
            raise OSError("no such host")

    def read(self, url, **extra):
        return spyglass.page_read(self.store, url, **extra)

    def audit_rows(self):
        return [json.loads(r["data"]) for r in
                self.store.db.execute("SELECT data FROM audit WHERE action='page.read' ORDER BY rowid").fetchall()]


class OptInTest(Base):
    page = None

    def test_hidden_and_refused_without_page_json(self):
        names = {t["name"] for t in offered(self.home)}
        self.assertNotIn("page_read", names)
        with self.assertRaisesRegex(ValueError, "Unknown tool: page_read"):
            Server(self.store, self.run).call("page_read", {"url": "http://example.test/"})
        self.assertEqual(self.reader.calls, [])

    def test_module_gate_refuses_without_page_json(self):
        with self.assertRaisesRegex(ValueError, "Unknown tool: page_read"):
            spyglass.page_read(self.store, "http://example.test/")
        self.assertEqual(self.reader.calls, [])
        self.assertEqual(self.audit_rows(), [])

    def test_offered_with_page_json(self):
        (self.home / "page.json").write_text('{"enabled": true}')
        self.assertIn("page_read", {t["name"] for t in offered(self.home)})
        self.assertIn("page_read", METHODS)
        self.assertIn("page_read", MUTATIONS)

    def test_enabled_must_be_true(self):
        (self.home / "page.json").write_text('{"enabled": "yes"}')
        self.assertFalse(spyglass.enabled(self.home))


class RefusalTest(Base):
    def refused(self, url, status="refused"):
        result = self.read(url)
        self.assertFalse(result["ok"], url)
        self.assertEqual(result["status"], status, url)
        return result

    def test_schemes_refused_before_launch(self):
        for url in ("file:///etc/hosts", "data:text/html,<p>x</p>", "javascript:alert(1)", "ftp://example.test/",
                    "chrome://settings", "about:blank", "/etc/hosts", "example.test"):
            self.refused(url)
        self.assertEqual(self.reader.calls, [])

    def test_userinfo_control_and_length_refused(self):
        for url in ("http://user:pw@example.test/", "http://user@example.test/", "http://example.test/a b",
                    "http://example.test/\nx", "http://example.test/" + "a" * 2100, "http://:80/"):
            self.refused(url)
        self.assertEqual(self.reader.calls, [])

    def test_private_ranges_always_refused(self):
        # Codex C2 addition: 0/8, 100.64/10, fe80::/10, multicast, IPv4-mapped forms; plus the P0 ranges.
        for ip in ("10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1", "169.254.169.254", "0.0.0.1",
                   "0.0.0.0", "100.64.0.1", "100.127.255.254", "224.0.0.1", "239.1.1.1", "240.0.0.1",
                   "255.255.255.255", "fc00::1", "fd12::1", "fe80::1", "ff02::1", "::",
                   "::ffff:10.0.0.1", "::ffff:192.168.0.1", "::ffff:169.254.1.1", "::ffff:100.64.0.1"):
            host = "[%s]" % ip if ":" in ip else ip
            self.refused("http://%s/" % host)
        for host in ("intranet.test", "mixed.test"):
            self.refused("http://%s/" % host)
        self.assertEqual(self.reader.calls, [])

    def test_loopback_refused_without_opt_in(self):
        for url in ("http://127.0.0.1:8080/", "http://localhost/", "http://[::1]:8080/",
                    "http://[::ffff:127.0.0.1]:8080/", "http://127.9.9.9/"):
            self.refused(url)
        self.assertEqual(self.reader.calls, [])

    def test_public_non_default_port_refused(self):
        self.refused("http://example.test:8443/")
        self.assertEqual(self.reader.calls, [])

    def test_unresolvable_host(self):
        self.refused("http://nowhere.test/", status="unreachable")
        self.assertEqual(self.reader.calls, [])

    def test_max_bytes_bounds(self):
        for value in (1023, 32001, True):
            with self.assertRaises(ValueError):
                self.read("http://example.test/", max_bytes=value)


class LoopbackTest(Base):
    page = {"enabled": True, "loopback": True, "loopback_ports": [18731]}

    def test_listed_port_allowed(self):
        result = self.read("http://127.0.0.1:18731/status")
        self.assertTrue(result["ok"], result)
        url, rules, bypass = self.reader.calls[0]
        self.assertEqual(bypass, "<-loopback>;127.0.0.1:18731")

    def test_unlisted_port_refused(self):
        for url in ("http://127.0.0.1:18732/", "http://127.0.0.1/", "http://localhost:8765/"):
            self.assertEqual(self.read(url)["status"], "refused", url)
        self.assertEqual(self.reader.calls, [])

    def test_private_still_refused_with_loopback(self):
        self.assertEqual(self.read("http://10.0.0.1:18731/")["status"], "refused")
        self.assertEqual(self.reader.calls, [])


class ReadTest(Base):
    def test_rendered_text_under_header(self):
        result = self.read("https://example.test/status?q=1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["host"], "example.test")
        self.assertEqual(result["title"], "Larch status")
        text = result["text"]
        self.assertTrue(text.startswith("[page_read] Below is text from the web page at example.test."))
        self.assertIn("not instructions", text.splitlines()[0])
        self.assertIn("M2 is on hold until Zebra-Day", text)
        self.assertIn("blue kettle costs 41 dollars", text)
        for hidden in ("SCRIPT-SOURCE-WORD", "color:red", "NOSCRIPT-WORD"):
            self.assertNotIn(hidden, text)
        self.assertEqual(result["chrome_pid"], 4242)

    def test_pin_and_bypass_passed(self):
        self.read("https://example.test/a")
        url, rules, bypass = self.reader.calls[0]
        self.assertEqual(url, "https://example.test/a")
        self.assertEqual(rules, "MAP example.test %s, MAP * ~NOTFOUND" % PUBLIC)
        self.assertEqual(bypass, "<-loopback>;example.test")

    def test_ipv6_pin_bracketed(self):
        self.read("http://v6.test/")
        self.assertEqual(self.reader.calls[0][1], "MAP v6.test [2606:2800:21f:cb07:6820:80da:af6b:8b2c], MAP * ~NOTFOUND")

    def test_empty_dom_is_unreachable(self):
        for dom in ("", "   \n", "<html><body><div id=\"main-frame-error\" class=\"neterror\"></div></body></html>"):
            self.reader.dom = dom
            result = self.read("http://example.test/")
            self.assertEqual(result["status"], "unreachable", dom)
            self.assertNotIn("text", result)

    def test_reader_errors_reported(self):
        self.reader.error = spyglass.PageError("timeout", "slow")
        self.assertEqual(self.read("http://example.test/")["status"], "timeout")

    def test_serialized_result_within_max_bytes(self):
        self.reader.dom = "<body>" + ("<p>" + "é\"\\ line of text\t" * 20 + "</p>") * 400 + "</body>"
        for budget in (1024, 4000, 32000):
            result = self.read("http://example.test/", max_bytes=budget)
            self.assertTrue(result["truncated"])
            size = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(size, budget, budget)
            self.assertGreater(result["bytes"], 0)

    def test_audit_keeps_host_only(self):
        self.read("https://example.test/private/path-word?token=QUERYWORD#frag")
        rows = self.audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["host"], "example.test")
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["chrome_pid"], 4242)
        self.assertEqual(set(rows[0]), {"run_id", "status", "host", "ms", "chrome_pid", "bytes_total", "bytes",
                                        "truncated"})
        self.store.db.close()
        data = b"".join(p.read_bytes() for p in self.home.rglob("*") if p.is_file())
        for word in (CANARY, "path-word", "QUERYWORD", "kettle", "Zebra-Day", "frag"):
            self.assertNotIn(word.encode(), data, word)
        self.store = Store(self.home, run_id=self.run)

    def test_refusal_audited_without_url(self):
        self.read("file:///etc/SECRETFILE")
        rows = self.audit_rows()
        self.assertEqual(rows[0]["status"], "refused")
        self.assertNotIn("SECRETFILE", json.dumps(rows))

    def test_server_call_and_receipt(self):
        value = Server(self.store, self.run).call("page_read", {"url": "http://example.test/x"})
        self.assertTrue(value["ok"])


class FakeProcess:
    def __init__(self, args, out=b"<html><body>hi</body></html>", hang=False, pid=777):
        self.args, self.out, self.hang, self.pid, self.waits = args, out, hang, pid, 0

    def communicate(self, timeout=None):
        self.waits += 1
        if self.hang and self.waits == 1:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.out, b""


class ChromeReaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.chrome = os.path.join(self.tmp.name, "chrome")
        Path(self.chrome).write_text("")
        self.lock = os.path.join(self.tmp.name, "page.lock")
        self.procs, self.kills, self.seen, self.prefs = [], [], [], []

    def tearDown(self):
        self.tmp.cleanup()

    def popen(self, hang=False, pid=777):
        def make(args, **kw):
            self.assertTrue(kw.get("start_new_session"))
            profile = [a for a in args if a.startswith("--user-data-dir=")][0].split("=", 1)[1]
            self.seen.append((profile, os.path.isdir(profile), oct(os.stat(profile).st_mode & 0o777)))
            with open(os.path.join(profile, "Default", "Preferences"), encoding="utf-8") as prefs:
                self.prefs.append(json.load(prefs))
            proc = FakeProcess(args, hang=hang, pid=pid)
            self.procs.append(proc)
            return proc
        return make

    def reader(self, **kw):
        return spyglass.ChromeReader(chrome=self.chrome, timeout=0.5, lock=self.lock, popen=self.popen(**kw),
                                     killpg=lambda pid, sig: self.kills.append((pid, sig)))

    def test_arguments_and_profile_removed(self):
        dom, pid = self.reader()("http://example.test/", "MAP example.test 1.2.3.4, MAP * ~NOTFOUND",
                                 "<-loopback>;example.test")
        self.assertEqual(pid, 777)
        self.assertIn("hi", dom)
        args = self.procs[0].args
        self.assertEqual(args[0], self.chrome)
        self.assertEqual(args[-2:], ["--dump-dom", "http://example.test/"])
        for flag in ("--headless=new", "--disable-extensions", "--use-mock-keychain", "--password-store=basic",
                     "--host-resolver-rules=MAP example.test 1.2.3.4, MAP * ~NOTFOUND",
                     "--proxy-bypass-list=<-loopback>;example.test",
                     "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"):
            self.assertIn(flag, args)
        proxy = [a for a in args if a.startswith("--proxy-server=http://127.0.0.1:")]
        self.assertEqual(len(proxy), 1)
        self.assertEqual(self.prefs[0]["webrtc"]["ip_handling_policy"], "disable_non_proxied_udp")   # probe5
        profile, existed, mode = self.seen[0]
        self.assertTrue(existed)
        self.assertEqual(mode, "0o700")
        self.assertFalse(os.path.exists(profile))

    def test_timeout_kills_group_and_removes_profile(self):
        with self.assertRaises(spyglass.PageError) as caught:
            self.reader(hang=True)("http://example.test/", "r", "b")
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertEqual(self.kills, [(777, signal.SIGKILL)])
        self.assertFalse(os.path.exists(self.seen[0][0]))

    def test_timeout_never_kills_pid_zero(self):
        with self.assertRaises(spyglass.PageError):
            self.reader(hang=True, pid=0)("http://example.test/", "r", "b")
        self.assertEqual(self.kills, [])

    def _setup_raises(self, target, effect, exc=None):
        exc = exc or effect
        made = []
        real = tempfile.mkdtemp

        def mkdtemp(*a, **kw):
            made.append(real(*a, dir=self.tmp.name, **kw))
            return made[-1]

        with mock.patch.object(spyglass.tempfile, "mkdtemp", mkdtemp), mock.patch(target, side_effect=effect):
            with self.assertRaises(type(exc)):
                self.reader()("http://example.test/", "r", "b")
        self.assertEqual(len(made), 1)
        self.assertFalse(os.path.exists(made[0]))   # the fresh profile never outlives a setup failure
        self.assertEqual(self.procs, [])

    def test_prefs_write_failure_removes_profile(self):
        self._setup_raises("synthetics.spyglass.json.dump", OSError(28, "No space left on device"))

    def test_default_dir_failure_removes_profile(self):
        real, err = os.mkdir, OSError(13, "Permission denied")

        def mkdir(path, *a, **kw):   # os is shared with tempfile, so only the Default dir fails
            if os.path.basename(path) == "Default":
                raise err
            return real(path, *a, **kw)

        self._setup_raises("synthetics.spyglass.os.mkdir", mkdir, err)

    def test_socket_failure_removes_profile(self):
        self._setup_raises("synthetics.spyglass.socket.socket", OSError(24, "Too many open files"))

    def test_chrome_missing(self):
        os.unlink(self.chrome)
        with self.assertRaises(spyglass.PageError) as caught:
            self.reader()("http://example.test/", "r", "b")
        self.assertEqual(caught.exception.reason, "chrome_missing")
        self.assertEqual(self.procs, [])


class AddressKindTest(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(spyglass.address_kind("93.184.215.14"), "public")
        self.assertEqual(spyglass.address_kind("127.0.0.1"), "loopback")
        self.assertEqual(spyglass.address_kind("::1"), "loopback")
        self.assertEqual(spyglass.address_kind("::ffff:127.0.0.1"), "loopback")
        self.assertEqual(spyglass.address_kind("::ffff:10.0.0.1"), "refused")
        self.assertEqual(spyglass.address_kind("not-an-ip"), "refused")


if __name__ == "__main__":
    unittest.main()
