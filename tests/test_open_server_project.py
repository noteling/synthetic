"""projectservice.open_server_project: the public way to open one server project (plan OSP r0, Codex GO 12-11,
rulings o1-o3 A, conditions c1-c3).

The hook is open_company's twin: a bad name or the reserved ``company`` is refused before any connection
(ProjectError bad_project), a missing projects row closes the backend and raises LookupError (o1), and the backend
is closed on any exception from the row check (c1). The serving path's private ``_open`` goes through it with
create=False (o2, c2) and keeps its HTTP replies exactly (c3): not_found "no project P" for a bad name or company,
unknown_project "no project P" for a missing project."""

import unittest
from unittest import mock

from synthetics import projectservice
from synthetics.projects import ProjectError
from synthetics.projectstore import postgres as pg

from tests.pgcluster import PgDatabase

BAD_NAMES = ("", "Bad", "a/b", "-x", "x" * 65, "company", None, 7)


class Refused(Exception):
    pass


class BadNames(unittest.TestCase):
    """No Postgres needed: a refused name never reaches the backend."""

    def test_a_bad_name_or_company_is_refused_before_connecting(self):
        made = []

        def backend(*a, **kw):
            made.append((a, kw))
            raise Refused("the backend was constructed")
        with mock.patch.object(pg, "PostgresProjectBackend", side_effect=backend):
            for name in BAD_NAMES:
                with self.subTest(name=name):
                    with self.assertRaises(ProjectError) as cm:
                        projectservice.open_server_project("dbname=x", "tenant-a", name)
                    self.assertEqual(cm.exception.code, "bad_project")
                    with self.assertRaises(ProjectError):
                        projectservice.open_server_project("dbname=x", "tenant-a", name, create=True)
        self.assertEqual(made, [])

    def test_a_good_name_reaches_the_backend(self):
        # The refusal above is about the name, not a hook that never opens anything.
        with mock.patch.object(pg, "PostgresProjectBackend", side_effect=Refused("reached")) as be:
            for name in ("p", "a-b_1", "x" * 64):
                with self.assertRaises(Refused):
                    projectservice.open_server_project("dbname=x", "tenant-a", name)
        self.assertEqual(be.call_count, 3)

    def test_the_serving_path_maps_a_bad_name_to_not_found(self):
        with mock.patch.object(pg, "PostgresProjectBackend", side_effect=Refused("reached")):
            for name in ("Bad", "company", "a.b"):
                status, out = projectservice.dispatch("dbname=x", "tenant-a", "emp-a", "GET",
                                                      "/v1/project/%s/state" % name)
                self.assertEqual((status, out), (404, {"error": "not_found", "message": "no project %s" % name}))


class Recording(pg.PostgresProjectBackend):
    made = []

    def __init__(self, *a, **kw):
        Recording.made.append(self)
        self.create_arg = kw.get("create", False)
        super().__init__(*a, **kw)


class OnServer(PgDatabase, unittest.TestCase):
    def setUp(self):
        self.pg_setup()
        Recording.made = []

    def rows(self, name):
        conn = self.admin()
        return conn.execute("SELECT count(*) FROM projects.projects WHERE tenant_id = %s AND name = %s",
                            ("tenant-a", name)).fetchone()[0]

    def recorded(self):
        return mock.patch.object(pg, "PostgresProjectBackend", Recording)

    def test_an_existing_project_opens(self):
        self.owner(project="p").close()
        ps = projectservice.open_server_project(self.owner_dsn, "tenant-a", "p")
        self.addCleanup(ps.close)
        self.assertIsInstance(ps, projectservice._ServerProject)
        self.assertEqual(ps.project, "p")
        served = projectservice._open(self.app_dsn, "tenant-a", "p")
        self.addCleanup(served.close)
        self.assertEqual((ps.head_seq(), ps.grants_enforced()), (served.head_seq(), served.grants_enforced()))

    def test_a_missing_project_raises_lookup_and_closes(self):
        with self.recorded():
            with self.assertRaises(LookupError) as cm:
                projectservice.open_server_project(self.owner_dsn, "tenant-a", "nope")
        self.assertTrue(str(cm.exception).startswith("unknown_project: "), str(cm.exception))
        self.assertIn("nope", str(cm.exception))
        self.assertEqual(len(Recording.made), 1)
        self.assertIsNone(Recording.made[0].conn)
        self.assertEqual(self.rows("nope"), 0)

    def test_any_row_check_failure_closes(self):
        # c1: not only a missing row; whatever the check raises, no connection stays open.
        self.owner(project="p").close()
        with self.recorded(), mock.patch.object(Recording, "_one", side_effect=Refused("row check")):
            with self.assertRaises(Refused):
                projectservice.open_server_project(self.owner_dsn, "tenant-a", "p")
        self.assertEqual(len(Recording.made), 1)
        self.assertIsNone(Recording.made[0].conn)

    def test_create_makes_the_row(self):
        self.assertEqual(self.rows("fresh"), 0)
        ps = projectservice.open_server_project(self.owner_dsn, "tenant-a", "fresh", create=True)
        self.addCleanup(ps.close)
        self.assertEqual(self.rows("fresh"), 1)
        self.assertEqual(ps.head_seq(), 0)
        again = projectservice.open_server_project(self.owner_dsn, "tenant-a", "fresh")
        self.addCleanup(again.close)
        self.assertEqual(again.project, "fresh")

    def test_create_is_false_by_default(self):
        with self.recorded():
            with self.assertRaises(LookupError):
                projectservice.open_server_project(self.owner_dsn, "tenant-a", "nope")
        self.assertEqual([b.create_arg for b in Recording.made], [False])

    # ---- the serving path (o2, c2, c3) ------------------------------------------------------------------------
    def test_the_serving_path_goes_through_the_hook(self):
        self.owner(project="p").close()
        real = projectservice.open_server_project
        with mock.patch.object(projectservice, "open_server_project", wraps=real) as hook:
            status, _out = projectservice.dispatch(self.app_dsn, "tenant-a", "emp-a", "GET", "/v1/project/p/state")
        self.assertEqual(status, 200)
        hook.assert_called_once_with(self.app_dsn, "tenant-a", "p", create=False)

    def test_the_serving_path_never_creates(self):
        # c2: even on a login that may make projects (the owner's), a request for a missing one makes nothing.
        with self.recorded():
            status, out = projectservice.dispatch(self.owner_dsn, "tenant-a", "emp-a", "GET",
                                                  "/v1/project/nope/state")
        self.assertEqual((status, out), (404, {"error": "unknown_project", "message": "no project nope"}))
        self.assertEqual(self.rows("nope"), 0)
        self.assertEqual([b.create_arg for b in Recording.made], [False])
        self.assertIsNone(Recording.made[0].conn)

    def test_the_serving_path_replies_are_pinned(self):
        # c3: exact codes and texts, as before the hook; nothing new reaches HTTP.
        self.owner(project="p").close()
        for path, want in (
                ("/v1/project/nope/state", (404, {"error": "unknown_project", "message": "no project nope"})),
                ("/v1/project/nope", (404, {"error": "unknown_project", "message": "no project nope"})),
                ("/v1/project/Bad/state", (404, {"error": "not_found", "message": "no project Bad"})),
                ("/v1/project/company/state", (404, {"error": "not_found", "message": "no project company"})),
                ("/v1/project/company", (404, {"error": "not_found", "message": "no project company"}))):
            with self.subTest(path=path):
                self.assertEqual(projectservice.dispatch(self.app_dsn, "tenant-a", "emp-a", "GET", path), want)
        status, out = projectservice.dispatch(self.app_dsn, "tenant-a", "emp-a", "GET", "/v1/project/p")
        self.assertEqual((status, out["project"]), (200, "p"))

    def test_the_list_route_still_lists(self):
        self.owner(project="p").close()
        self.owner(project="q").close()
        status, out = projectservice.dispatch(self.app_dsn, "tenant-a", "emp-a", "GET", "/v1/project")
        self.assertEqual((status, out["projects"]), (200, ["p", "q"]))


if __name__ == "__main__":
    unittest.main()
