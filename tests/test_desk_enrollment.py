"""An enrolled server pins the operator-approved manifest, never a discovery wildcard."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import answer_desk as desk, desk_enrollment as enrollment


class Enrollment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = desk.state_dir(self.root)
        self.path = self.state / 'enrollment.json'
        self.marker = self.state / 'maintenance'
        self.rows = [dict(home='home%d' % n, employee='employee-%032x' % n,
                          slot='%032x' % n, digest='%064x' % n) for n in range(7)]
        self.doc = dict(v=1, generation='a' * 32, human='david', homes=self.rows)
        for row in self.rows:
            (self.root / row['home']).mkdir()
        self.discovery = patch.object(desk.lookout, 'homes', return_value=[self.root / 'excluded'])
        self.scan = self.discovery.start()
        self.addCleanup(self.discovery.stop)
        owner = patch.object(desk, '_owner', return_value='david')
        owner.start()
        self.addCleanup(owner.stop)

    def publish(self):
        desk._write_private(self.path, self.doc)
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_legacy_cookie(self):
        cookie = desk.redeem(self.root, desk.pair(self.root))
        self.publish()
        self.assertFalse(desk.valid_session(self.root, cookie))

    def test_legacy_code(self):
        code = desk.pair(self.root)
        self.publish()
        self.assertIsNone(desk.redeem(self.root, code))

    def test_maintenance(self):
        cookie = desk.redeem(self.root, desk.pair(self.root))
        code = desk.pair(self.root)
        self.marker.touch()
        self.assertFalse(desk.valid_session(self.root, cookie))
        self.assertIsNone(desk.redeem(self.root, code))
        with self.assertRaises(SystemExit):
            desk.pair(self.root)

    def test_no_legacy_rediscovery(self):
        self.path.symlink_to('missing')
        with self.assertRaises(SystemExit):
            desk.pair(self.root)
        self.scan.assert_not_called()

    def test_exact_deadline(self):
        code = desk.pair(self.root, now=0)
        self.assertIsNone(desk.redeem(self.root, code, now=300))

    def test_fixed_session_and_rotation(self):
        pin = self.publish()
        code = desk.pair(self.root, 0, human='david', manifest=pin)
        cookie = desk.redeem(self.root, code, 299, manifest=pin)
        self.assertTrue(desk.valid_session(self.root, cookie, 43498, manifest=pin))
        self.assertFalse(desk.valid_session(self.root, cookie, 43499, manifest=pin))
        self.assertFalse(desk.valid_session(self.root, cookie, 300))
        code = desk.pair(self.root, 300, human='david', manifest=pin)
        self.doc['generation'] = 'b' * 32
        new = self.publish()
        for digest in (pin, new):
            self.assertFalse(desk.valid_session(self.root, cookie, 301, manifest=digest))
            self.assertIsNone(desk.redeem(self.root, code, 301, manifest=digest))
        with self.assertRaises(SystemExit):
            desk.pair(self.root, 302, human='david', manifest=pin)
        self.scan.assert_not_called()

    def test_invalid_scope(self):
        for k in self.rows[0]:
            old = self.rows[1][k]
            self.rows[1][k] = self.rows[0][k]
            with self.subTest(k=k), self.assertRaises(SystemExit):
                desk.pair(self.root, human='david', manifest=self.publish())
            self.rows[1][k] = old
        (self.root / 'extra').mkdir()
        for name in ('../' + self.root.name + '/extra', 'file'):
            (self.root / 'file').touch()
            self.rows[1]['home'] = name
            with self.subTest(name=name), self.assertRaises(SystemExit):
                desk.pair(self.root, human='david', manifest=self.publish())

    def test_a_folder_that_is_gone_or_a_link_is_left_out(self):
        (self.root / 'extra').mkdir()
        (self.root / 'link').symlink_to('extra')
        for name in ('gone', 'link'):
            self.rows[1]['home'] = name
            with self.subTest(name=name):
                pin = self.publish()
                self.assertEqual([m.home.name for m in enrollment.load(self.root, pin).members],
                                 ['home%d' % n for n in range(7) if n != 1])
        for row in self.rows:
            row['home'] = 'gone-' + row['employee'][-1]
        pin = self.publish()
        with self.assertRaises(ValueError):  # nobody left
            enrollment.load(self.root, pin)

    def test_folders_that_cannot_be_looked_at_refuse_the_list(self):
        pin = self.publish()
        real = Path.lstat

        def lstat(path):
            if path.name == 'home1':
                raise PermissionError(13, 'Permission denied')
            return real(path)
        with patch.object(Path, 'lstat', lstat), self.assertRaises(OSError):
            enrollment.load(self.root, pin)
