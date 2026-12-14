"""Generate isolated, literal-pin Steward entry points (stdlib only).

The owner reviews the whole paste. Installed commands and launchd use the
same pre-import checks. Like Warrant, not a boundary against hostile same-uid
code. The OS, Python installation and owner's copy of the paste are trusted.
"""


_VERIFY = """
import hashlib, os, stat, sys
from pathlib import Path


def require(ok):
    if not ok:
        raise ValueError("Steward integrity check failed")


def private(directory):
    root = Path(directory)
    require(root.is_absolute() and str(root.resolve(strict=True)) == str(directory))
    info = root.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o700)


def read_pin(path, expected, limit, mode):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path)
    if mode is not None:
        private(path.parent)
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= limit)
    if mode is not None:
        require(before.st_uid == os.geteuid() and before.st_nlink == 1
                and stat.S_IMODE(before.st_mode) == mode)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        require(os.fstat(f.fileno()) == before)
        data = f.read(limit + 1)
        after = os.fstat(f.fileno())
        require(after.st_ctime_ns == before.st_ctime_ns and os.path.samestat(before, after)
                and os.path.samestat(path.lstat(), before))
    require(len(data) == before.st_size and hashlib.sha256(data).hexdigest() == expected)
    return data


def verify(pins, source=False):
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
    require(sys.executable == pins["executable"])
    read_pin(sys.executable, pins["runtime"], 128 << 20, None)
    archive = Path(pins["archive"])
    if not source:
        require(archive.name == "release.zip" and archive.parent.name == ".synthetics-steward")
    return read_pin(archive, pins["release"], 16 << 20, 0o400)


def installed(pins):
    verify(pins)
    return read_pin(Path(pins["archive"]).with_name("config.json"), pins["config"], 65536, 0o600)
"""
# Identical checks inside the installed release at each policy boundary.
exec(_VERIFY)

_ENTRY = """
run, home = "SYNTHETICS_SESSION_RUN", "SYNTHETICS_HOME"
markers = {}
require(mode in ("command", "install", "service"))
if mode != "command":
    require(run not in os.environ and len(sys.argv) == 1)
elif run in os.environ:
    require(os.environ[run] and os.environ.get(home))
    markers = {k: os.environ[k] for k in (run, home)}
os.environ.clear()
os.environ.update(markers)
os.chdir("/")
os.umask(0o077)


def dispatch(archive, data):
    sys.path.insert(0, str(archive))
    from synthetics.steward_install import entry
    return entry(mode, pins, data)


if mode == "install":
    import tempfile
    payload = verify(pins, source=True)
    data = pins["policy"].encode("ascii")
    require(0 < len(data) <= 65536 and hashlib.sha256(data).hexdigest() == pins["config"])
    # Stage privately so preview/cancel never overwrites an existing install.
    with tempfile.TemporaryDirectory(dir=str(Path(pins["archive"]).parent)) as tmp:
        stage = Path(tmp) / "release.zip"
        with os.fdopen(os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400), "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        read_pin(stage, pins["release"], 16 << 20, 0o400)
        raise SystemExit(dispatch(stage, data))
else:
    raise SystemExit(dispatch(pins["archive"], installed(pins)))
"""


def argv(mode, pins):
    if mode not in ("command", "install", "service"):
        raise ValueError("invalid entry")
    literal = ascii(dict(sorted(pins.items())))
    code = _VERIFY + "\nmode, pins = " + repr(mode) + ", " + literal + "\n" + _ENTRY
    return [pins["executable"], "-I", "-S", "-B", "-c", code]


def paste(pins):
    """Render a single shell line from independently verified release pins."""
    import shlex

    args = argv("install", pins)
    require(args[0].isprintable() and args[0].startswith("/"))
    args[-1] = "exec(" + ascii(args[-1]) + ")"
    return shlex.join(args)
