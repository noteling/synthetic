"""A throwaway private Postgres cluster for the project-backend tests (storage P2; the relay's tests/pgcluster.py).

SYNTHETICS_TEST_PG_BIN names a directory with initdb, pg_ctl and postgres (for example Postgres.app's
/Applications/Postgres.app/Contents/Versions/18/bin). The first test that needs it starts one cluster for the whole
test process: initdb in a new 0700 directory /tmp/<prefix>XXXX, owned by the user running the tests, listening on a
unix socket in that directory only (listen_addresses=''), trust auth on that socket. It is stopped and removed when
the process exits. It never connects to any other Postgres on the machine.

The prefix is SYNTHETICS_TEST_PG_PREFIX (1-6 lowercase letters; default "spg"), so a gate's clusters can be told from
another person's. Before initdb the directory gets owner.json (this process's pid and start time): a test process
that is killed never runs its exit hook, and `python -m tests.pgreap` uses the file to stop and remove such a
cluster once its owner is gone, never by its name alone.

Without SYNTHETICS_TEST_PG_BIN, or without psycopg, the Postgres tests skip, and say so once on stderr.
"""

import atexit
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from synthetics.projectstore import postgres as pg
from tests import pgreap

ADMIN = "projects_admin"
TMP = "/tmp"  # short: a unix socket path is limited to ~100 bytes
_cluster = None
_warned = []
_numbers = itertools.count(1)


def skip_reason():
    if not os.environ.get("SYNTHETICS_TEST_PG_BIN"):
        return "SYNTHETICS_TEST_PG_BIN is not set"
    if pg.psycopg is None:
        return "psycopg is not installed"
    return None


def require():
    """Skip the calling test unless a private cluster can run."""
    reason = skip_reason()
    if reason:
        if not _warned:
            _warned.append(1)
            sys.stderr.write("\n*** POSTGRES PROJECT TESTS SKIPPED: %s ***\n" % reason)
        raise unittest.SkipTest("Postgres tests: " + reason)
    return cluster()


class Cluster:
    def __init__(self, bindir):
        self.bindir = bindir
        self.root = tempfile.mkdtemp(prefix=pgreap.prefix(), dir=TMP)
        os.chmod(self.root, 0o700)
        pgreap.write_owner(self.root)  # before initdb: a cluster whose process dies can be reaped (tests/pgreap.py)
        self.data = os.path.join(self.root, "data")
        self.log = os.path.join(self.root, "server.log")
        self.started = False
        atexit.register(self.stop)
        self._run("initdb", "-D", self.data, "-U", ADMIN, "-A", "trust", "-E", "UTF8", "--no-locale",
                  "--no-instructions")
        opts = ("-c listen_addresses='' -c unix_socket_directories='%s' -c unix_socket_permissions=0700 "
                "-c fsync=off -c synchronous_commit=off -c full_page_writes=off -c max_connections=200" % self.root)
        self._run("pg_ctl", "-D", self.data, "-l", self.log, "-w", "-o", opts, "start")
        self.started = True
        with self.connect("postgres") as conn:
            for role in (pg.OWNER_ROLE, pg.APP_ROLE):
                conn.execute("CREATE ROLE %s LOGIN" % role)

    def _run(self, tool, *args):
        res = subprocess.run([os.path.join(self.bindir, tool)] + list(args), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if res.returncode != 0:
            raise RuntimeError("%s failed (%d): %s" % (tool, res.returncode, res.stdout.decode("utf-8", "replace")))

    def dsn(self, dbname, user=ADMIN):
        return "host=%s dbname=%s user=%s" % (self.root, dbname, user)

    def connect(self, dbname, user=ADMIN):
        return pg.psycopg.connect(self.dsn(dbname, user), autocommit=True)

    def new_database(self):
        """A fresh database bootstrapped as the relay's BOOTSTRAP_SQL plus ours say, not migrated. Returns its name."""
        name = "proj_%d" % next(_numbers)
        with self.connect("postgres") as conn:
            conn.execute("CREATE DATABASE %s" % name)
        with self.connect(name) as conn:
            conn.execute("REVOKE ALL ON DATABASE %s FROM PUBLIC" % name)
            conn.execute("GRANT CONNECT ON DATABASE %s TO %s, %s" % (name, pg.OWNER_ROLE, pg.APP_ROLE))
            for statement in pg.BOOTSTRAP_SQL:
                conn.execute(statement)
        return name

    def drop_database(self, name):
        with self.connect("postgres") as conn:
            conn.execute("DROP DATABASE IF EXISTS %s WITH (FORCE)" % name)

    def stop(self):
        if self.started:
            self.started = False
            subprocess.run([os.path.join(self.bindir, "pg_ctl"), "-D", self.data, "-m", "immediate", "-w", "stop"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(self.root, True)


def cluster():
    global _cluster
    if _cluster is None:
        _cluster = Cluster(os.environ["SYNTHETICS_TEST_PG_BIN"])
    return _cluster


class PgDatabase:
    """Mixin: a fresh bootstrapped, migrated database per test; owner()/app() open backends as the two roles."""

    migrate = True

    def pg_setup(self):
        self.cluster = require()
        self.dbname = self.cluster.new_database()
        self.addCleanup(self.cluster.drop_database, self.dbname)
        if self.migrate:
            be = pg.PostgresProjectBackend(self.owner_dsn, "t-admin", "boot", migrating=True)
            try:
                be.migrate()
            finally:
                be.close()

    @property
    def owner_dsn(self):
        return self.cluster.dsn(self.dbname, pg.OWNER_ROLE)

    @property
    def app_dsn(self):
        return self.cluster.dsn(self.dbname, pg.APP_ROLE)

    def owner(self, tenant="tenant-a", project="p", create=True, **kw):
        be = pg.PostgresProjectBackend(self.owner_dsn, tenant, project, create=create, **kw)
        self.addCleanup(be.close)
        return be

    def app(self, tenant="tenant-a", project="p", create=True, **kw):
        """The app login on (tenant, project). create=True makes the project's row first with the owner login, as
        the relay CLI does: relay_app may not make a project (migration 3, #255)."""
        if create:
            pg.PostgresProjectBackend(self.owner_dsn, tenant, project, create=True).close()
        be = pg.PostgresProjectBackend(self.app_dsn, tenant, project, **kw)
        self.addCleanup(be.close)
        return be

    def admin(self):
        conn = self.cluster.connect(self.dbname)
        self.addCleanup(conn.close)
        return conn
