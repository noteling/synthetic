"""Private Desk upload lifecycle. No wire authority: callers
derive scope from the authenticated session before entering this module.
"""
import hashlib
import json
import os
import secrets
from time import time as _now

from . import desk_blob, desk_content

QUOTA = 256 << 20
SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_upload (
    storage TEXT PRIMARY KEY, scope TEXT NOT NULL, upload TEXT NOT NULL,
    handle TEXT UNIQUE NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
    size INTEGER NOT NULL, sha256 TEXT NOT NULL, expires REAL NOT NULL,
    state TEXT NOT NULL, event TEXT UNIQUE, UNIQUE(scope,upload)
);
"""


class Conflict(ValueError):
    pass


class Quota(ValueError):
    pass


def scope(binding, human, session):
    generation, member = binding
    fields = [str(member.home), member.employee, human, generation, member.slot, session]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def used(store):
    return store.db.execute("SELECT COALESCE(SUM(size),0) FROM desk_upload").fetchone()[0]


def collect(store):
    """Claim expired reservations before unlink. Crashes leave a retryable claim.
    Keep the quota charged until removal is durable. Never recycle a storage ID.
    """
    with store._tx():
        store.db.execute("""UPDATE desk_upload SET state='deleting'
                         WHERE state IN ('writing','ready') AND expires<=? AND event IS NULL""", (_now(),))
        rows = store.db.execute("SELECT storage,size FROM desk_upload WHERE state='deleting'").fetchall()
    for key, size in rows:
        try:
            with desk_blob._directory(store.home, key, size) as directory:
                try:
                    os.unlink(key, dir_fd=directory)
                except FileNotFoundError:
                    pass
                os.fsync(directory)
        except FileNotFoundError:
            pass  # reservation committed before mkdir
        with store._tx():
            store.db.execute("DELETE FROM desk_upload WHERE storage=? AND state='deleting'", (key,))


def stage(store, authorize, scope, upload, name, mime, data):
    """Reserve first so even a crash between file sync and commit is accounted for."""
    meta = dict(name=name, mime=mime, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    if not 0 < len(data) <= desk_blob.MAX_BYTES:
        raise ValueError("Invalid attachment size.")
    authorize()
    desk_content.validate(name, mime, data)
    collect(store)
    with store._tx():
        authorize()
        row = store.db.execute("SELECT * FROM desk_upload WHERE scope=? AND upload=?", (scope, upload)).fetchone()
        if row:
            if any(row[k] != v for k, v in meta.items()) or row["state"] not in ("ready", "bound"):
                raise Conflict("Upload conflict.")
            return dict(meta, handle=row["handle"])
        if used(store) + len(data) > QUOTA:
            raise Quota("Attachment quota exceeded.")
        key, handle = secrets.token_hex(32), secrets.token_hex(32)
        store.db.execute("""INSERT INTO desk_upload
                         (storage,scope,upload,handle,name,mime,size,sha256,expires,state)
                         VALUES (?,?,?,?,?,?,?,?,?,'writing')""",
                         (key, scope, upload, handle, name, mime, len(data), meta["sha256"], _now()+3600))
    with store._tx():
        # Serialize the write against GC, including after a suspended worker resumes.
        if not store.db.execute("SELECT 1 FROM desk_upload WHERE storage=? AND state='writing'", (key,)).fetchone():
            raise ValueError("Upload expired.")
        desk_blob.write(store.home, key, data)
        authorize()
        if not store.db.execute("""UPDATE desk_upload SET state='ready'
                                WHERE storage=? AND expires>?""", (key, _now())).rowcount:
            raise ValueError("Upload expired.")
    return dict(meta, handle=handle)


def bind(store, scope, handle, event):
    """Inside the authenticated feed transaction, after replay and before commit."""
    if not store.db.in_transaction:
        raise RuntimeError("Binding requires an event transaction.")
    row = store.db.execute("""SELECT * FROM desk_upload WHERE scope=? AND handle=? AND state='ready'""",
                           (scope, handle)).fetchone()
    if row is None:
        raise ValueError("Unavailable attachment.")
    desk_blob.read(store.home, row["storage"], row["size"], row["sha256"])
    if not store.db.execute("""UPDATE desk_upload SET state='bound',event=?
                            WHERE storage=? AND expires>? AND event IS NULL""",
                            (event, row["storage"], _now())).rowcount:
        raise ValueError("Unavailable attachment.")


def remove(store, row):
    """Same immediate transaction as visibility and delivery. Unlink before commit;
    retry after interruption tolerates absent files. Preserve upload replay fence.
    """
    if not store.db.in_transaction or row["state"] != "bound":
        raise ValueError("Unavailable attachment.")
    if not row["mime"].startswith("image/"):
        workspace = store.home / "workspace"
        key = hashlib.sha256(row["event"].encode()).hexdigest()
        try:
            # Never unlink employee edits or a substituted workspace entry.
            desk_blob.read(workspace, key, row["size"], row["sha256"], inbox=True)
        except (FileNotFoundError, ValueError):
            pass
        else:
            _unlink(workspace, key, row["size"], inbox=True)
    _unlink(store.home, row["storage"], row["size"])
    store.db.execute("""UPDATE desk_upload SET state='removed', size=0, name='', mime='', sha256='',
                     storage=?, handle=? WHERE storage=? AND state='bound'""",
                     (secrets.token_hex(32), secrets.token_hex(32), row["storage"]))


def _unlink(home, key, size, *, inbox=False):
    try:
        with desk_blob._directory(home, key, size, inbox=inbox) as directory:
            try:
                os.unlink(key, dir_fd=directory)
            except FileNotFoundError:
                pass
            os.fsync(directory)
    except FileNotFoundError:
        pass


def _vision(brain):
    from .brain import ClaudeBrain
    from .codexbrain import CodexBrain
    from .configuredbrain import ConfiguredBrain

    if type(brain) is ConfiguredBrain:
        brain = brain.delegate
    if type(brain) is CodexBrain:
        # No vision assumption for arbitrary gateway models. Avoid CLI path splitting.
        return brain.connection["protocol"] == "chatgpt-login" and "," not in str(brain.home)
    return type(brain) is ClaudeBrain and brain.stream_output


def run_files(store, events, brain):
    """Only the run's admitted Desk inputs; do not enrich durable events or history.
    Workspace copies are ordinary employee files, never used to serve downloads.
    """
    files, images = [], []
    workspace = store.home / "workspace"
    for event in events:
        if not store._enrolled_send(event):
            continue
        row = store.db.execute("""SELECT storage,name,mime,size,sha256 FROM desk_upload
                                WHERE event=? AND state='bound'""", (event["id"],)).fetchone()
        if row is None:
            continue
        item = dict(event=event["id"], name=row["name"], mime=row["mime"],
                    size=row["size"], sha256=row["sha256"])
        files.append(item)
        if row["mime"].startswith("image/"):
            # Conservative shared envelope: at most four, 3 MiB each before
            # base64, only PNG/JPEG within the single-image dimension limit.
            if _vision(brain) and len(images) < 4 and row["size"] <= 3 << 20:
                from .imagefile import sniff
                try:
                    data = desk_blob.read(store.home, row["storage"], row["size"], row["sha256"])
                    info = sniff(data)
                    if row["mime"] == "image/" + info["type"] and max(info["width"], info["height"]) <= 8000:
                        images.append((row["mime"], data))
                        item["image_index"] = len(images)  # one-based, in prompt attachment order
                        continue
                except (OSError, ValueError):
                    pass
            store.message_send(event["sender"],
                               "I could not see this image. Please describe it in text.",
                               key="desk-image-unavailable:" + event["id"],
                               thread=event["thread"], in_reply_to=event["id"], project="")
            item["error"] = "Image unavailable. Sender notified in chat."
            continue
        try:
            # Never recreate a workspace copy after removal commits.
            with store._tx():
                data = desk_blob.read(store.home, row["storage"], row["size"], row["sha256"])
                workspace.mkdir(mode=0o700, exist_ok=True)
                key = hashlib.sha256(event["id"].encode()).hexdigest()
                try:
                    desk_blob.write(workspace, key, data, inbox=True)
                except FileExistsError:
                    pass  # retried run: never replace a workspace file
                desk_blob.read(workspace, key, row["size"], row["sha256"], inbox=True)
                item["path"] = str(workspace / "inbox-media" / key)
        except (OSError, ValueError):
            item["error"] = "Attachment unavailable. Tell the sender in chat."
    return files, images
