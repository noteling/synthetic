"""Settings tabs: the owner edits a deployment's own JSON files in Desk (docs/answer-desk.md, "Settings tabs").

Desk knows nothing about what the files mean. The service turns a file into a form, asks the tab's submit hook, and
does the write. The form travels as a tree that keeps the file's order, and all schema reading
happens here, so the app only draws rows and fields:

    {"type": "object", "fields": [{"name": ..., "node": NODE}]}
    {"type": "array", "items": [NODE], "row": NODE}         row: what "Add" adds; absent when nothing says
    {"type": "string" | "number", "value": TEXT, "choices": [TEXT]?}
    {"type": "boolean", "value": BOOL}

Any node may carry label, help, read_only, and state: "absent" (not in the file) or "null". A field left alone keeps
its state, so opening and saving a file never adds what the owner didn't touch. Such a node shows no value, and
everything inside it is absent too: schema defaults are only for new rows and a first file.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from . import desk_deployment, sharedstatus

MAX_FILE = 256 << 10
MAX_BODY = 4 << 20
MAX_DEPTH = 16
MAX_MESSAGE = 1000
TAB_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
MISSING = "missing"

CHANGED = "This file changed after you opened it. Nothing was saved. Load it again, then make your change."
HOOK_FAILED = "The check for this tab didn’t finish, so nothing was saved. Try again."
UNREADABLE = "Desk can’t edit this file: it isn’t plain JSON that Desk can read and write back."
NO_FILE = ("%s doesn’t have this file yet, and Desk can’t create it from here. Ask whoever set up this tab to add the "
           "first one, then choose Load again. The file: %s")
WRITE_FAILED = "Desk couldn’t write the file. Nothing was saved."
UNLOGGED = "Desk couldn’t write its owner log, so nothing was saved."


class Problem(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


@dataclass(frozen=True)
class Tab:
    id: str
    name: str
    file: str
    schema: dict = None
    submit: tuple = None


# ---------------------------------------------------------------- the deployment's tabs


def _schema(state, value):
    if not isinstance(value, str) or not value:
        raise desk_deployment.Invalid("schema must be a file path")
    try:
        raw, _ = desk_deployment.read_owned(state / value, MAX_FILE)
        schema = desk_deployment.strict(raw)
    except (OSError, ValueError):
        raise desk_deployment.Invalid("the schema file can't be read") from None
    if not isinstance(schema, dict):
        raise desk_deployment.Invalid("the schema must be a JSON object")
    return schema


def _tab(state, row):
    if not isinstance(row, dict):
        raise desk_deployment.Invalid("must be an object")
    # A misspelled "submit" must not quietly become a tab without its check.
    unknown = set(row) - {"id", "name", "file", "schema", "submit"}
    if unknown:
        raise desk_deployment.Invalid("unknown field " + ", ".join(sorted(unknown)))
    if not isinstance(row.get("id"), str) or not TAB_ID.fullmatch(row["id"]):
        raise desk_deployment.Invalid("id must be lowercase letters, digits and hyphens")
    if not isinstance(row.get("name"), str) or not row["name"].strip():
        raise desk_deployment.Invalid("name is missing")
    file = row.get("file")
    if (not isinstance(file, str) or "\0" in file or "{home}" not in file or file.endswith("/")
            or ".." in Path(file).parts):
        raise desk_deployment.Invalid("file must be a path with {home} in it, one file per home")
    return Tab(row["id"], row["name"].strip(), file,
               _schema(state, row["schema"]) if "schema" in row else None,
               desk_deployment.command(row["submit"]) if "submit" in row else None)


def load(state):
    """(tabs, error). A wrong file gives no tabs and a sentence for the owner: Desk itself still starts."""
    try:
        rows = desk_deployment.load(state).get("tabs", [])
        if not isinstance(rows, list):
            raise desk_deployment.Invalid("tabs must be a list")
        tabs = {}
        for index, row in enumerate(rows, 1):
            try:
                tab = _tab(state, row)
                if tab.id in tabs:
                    raise desk_deployment.Invalid("another tab has the same id")
            except desk_deployment.Invalid as error:
                raise desk_deployment.Invalid("tab %d: %s" % (index, error)) from None
            tabs[tab.id] = tab
        return tabs, None
    except desk_deployment.Invalid as error:
        return {}, "Settings tabs are off: %s." % error


# ---------------------------------------------------------------- file value -> form


def _part(schema, *path):
    for key in path:
        schema = schema.get(key) if isinstance(schema, dict) else None
    return schema if isinstance(schema, dict) else {}


def _kind(value):
    if isinstance(value, bool):
        return "boolean"
    return {dict: "object", list: "array", str: "string", int: "number", float: "number"}.get(type(value))


def _schema_kind(schema):
    named = schema.get("type")
    for name in named if isinstance(named, list) else [named]:
        if name in ("object", "array", "string", "number", "integer", "boolean"):
            return "number" if name == "integer" else name
    if "properties" in schema:
        return "object"
    if "items" in schema:
        return "array"
    choices = schema.get("enum")
    return _kind(choices[0]) if isinstance(choices, list) and choices else None


def _hints(node, schema):
    for key, name in (("title", "label"), ("description", "help")):
        if isinstance(schema.get(key), str) and schema[key].strip():
            node[name] = schema[key]
    if schema.get("readOnly") is True:
        node["read_only"] = True
    if node["type"] in ("string", "number") and isinstance(schema.get("enum"), list):
        choices = [_text(v) for v in schema["enum"] if _kind(v) == node["type"]]
        if choices:
            node["choices"] = choices
    return node


def _text(value):
    return value if isinstance(value, str) else json.dumps(value)


def exact(text):
    """The decimal as a float, or ValueError if writing it back would change the number."""
    number = float(text)
    try:
        if Decimal(text) == Decimal(repr(number)):
            return number
    except ArithmeticError:  # an exponent beyond even Decimal's
        pass
    raise ValueError("a number Desk can't keep")


def form(value, schema, depth=0):
    """The node for a value in the file. The value decides the type; the schema only adds to it."""
    if depth > MAX_DEPTH:
        raise ValueError("nested too deeply")
    if value is None:
        return blank([], schema, depth, "null")
    kind = _kind(value)
    if kind == "object":
        properties = _part(schema, "properties")
        fields = [dict(name=name, node=form(item, _part(properties, name), depth + 1))
                  for name, item in value.items()]
        for name in properties:
            if name not in value:
                fields.append(dict(name=name, node=blank([], _part(properties, name), depth + 1, "absent")))
        node = dict(type=kind, fields=fields)
    elif kind == "array":
        items = _part(schema, "items")
        node = dict(type=kind, items=[form(item, items, depth + 1) for item in value])
        if value or items:
            node["row"] = blank(value, items, depth + 1)
        else:
            node["row"] = dict(type="string", value="")
    elif kind == "boolean":
        node = dict(type=kind, value=value)
    else:
        node = dict(type=kind, value=_text(value))
    return _hints(node, schema)


def blank(samples, schema, depth=0, state=None):
    """An unfilled node, from the schema and the rows beside it: a new row, or with a state, a field that isn't set."""
    if depth > MAX_DEPTH:
        raise ValueError("nested too deeply")
    default = schema.get("default")
    if default is not None and state is None:
        return form(schema["default"], {k: v for k, v in schema.items() if k != "default"}, depth)
    kind = _schema_kind(schema) or next((_kind(s) for s in [default, *samples] if s is not None), "string")
    samples = [s for s in samples if _kind(s) == kind]
    if kind == "object":
        properties = _part(schema, "properties")
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        names = list(dict.fromkeys([name for row in samples for name in row] + list(properties)))
        fields = []
        for name in names:
            part = _part(properties, name)
            if name in properties:
                needed = name in required or part.get("default") is not None
            else:
                needed = all(name in row for row in samples)
            needed = needed and state is None and part.get("readOnly") is not True
            fields.append(dict(name=name, node=blank([row[name] for row in samples if name in row], part, depth + 1,
                                                     None if needed else "absent")))
        node = dict(type=kind, fields=fields)
    elif kind == "array":
        node = dict(type=kind, items=[],
                    row=blank([item for row in samples for item in row], _part(schema, "items"), depth + 1))
    elif kind == "boolean":
        node = dict(type=kind, value=False)
    else:
        node = _hints(dict(type=kind, value=""), schema)
        if node.get("choices") and state is None:
            node["value"] = node["choices"][0]
    if state is not None:
        node["state"] = state
    return _hints(node, schema)


# ---------------------------------------------------------------- form -> file value


OMIT = object()


def value_of(node, name="", depth=0):
    """The value a submitted node stands for, or OMIT for a field that stays out of the file."""
    if depth > MAX_DEPTH or not isinstance(node, dict):
        raise ValueError("not a form")
    kind, state = node.get("type"), node.get("state")
    if state not in (None, "absent", "null"):
        raise ValueError("not a form")
    left_alone = OMIT if state == "absent" else None
    if kind == "object":
        if not isinstance(node.get("fields"), list):
            raise ValueError("not a form")
        result, seen = {}, set()
        for field in node["fields"]:
            if not isinstance(field, dict) or not isinstance(field.get("name"), str) or field["name"] in seen:
                raise ValueError("not a form")
            seen.add(field["name"])
            value = value_of(field.get("node"), field["name"], depth + 1)
            if value is not OMIT:
                result[field["name"]] = value
        return result if result or state is None else left_alone
    if kind == "array":
        if not isinstance(node.get("items"), list):
            raise ValueError("not a form")
        result = [value_of(item, name, depth + 1) for item in node["items"]]
        if any(item is OMIT for item in result):
            raise ValueError("not a form")
        return result if result or state is None else left_alone
    value = node.get("value")
    if kind not in ("string", "number", "boolean") or type(value) is not (bool if kind == "boolean" else str):
        raise ValueError("not a form")
    if state is not None:
        return left_alone
    if kind != "number":
        return value
    label = node["label"] if isinstance(node.get("label"), str) else name or "This field"
    if not NUMBER.fullmatch(value.strip()):
        raise Problem(422, "invalid", "“%s” needs a number." % label)
    try:
        return json.loads(value, parse_float=exact)
    except ValueError:
        raise Problem(422, "invalid", "Desk can’t keep the number in “%s” exactly." % label) from None


def same(a, b):
    """Equal as JSON. Python alone calls 1, 1.0 and true equal."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def locked_change(old, new, schema, name="This file"):
    """The label of a read-only field that differs, outside lists. List rows have no identity to compare by."""
    if schema.get("readOnly") is True:
        return None if same(old, new) else schema.get("title") or name
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None
    properties = _part(schema, "properties")
    for key in properties:
        part = _part(properties, key)
        if (key in old) != (key in new):
            if part.get("readOnly") is True:
                return part.get("title") or key
        elif key in old:
            found = locked_change(old[key], new[key], part, key)
            if found:
                return found
    return None


# ---------------------------------------------------------------- one file


def path_of(tab, root, home):
    """The file for this home. One inside the home stays inside it: a linked folder can't lead elsewhere."""
    path = Path(root) / tab.file.replace("{home}", home.name)
    if home in path.parents and home.resolve() not in (path.parent.resolve(), *path.parent.resolve().parents):
        raise Problem(422, "unreadable", UNREADABLE)
    return path


def read(path):
    """(value, version, mode); value None and version "missing" when there is no file."""
    try:
        raw, mode = desk_deployment.read_owned(path, MAX_FILE)
        value = desk_deployment.strict(raw, exact)
        if value is None:
            raise ValueError("null")
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except FileNotFoundError:
        return None, MISSING, 0o600
    except (OSError, ValueError, RecursionError):
        raise Problem(422, "unreadable", UNREADABLE) from None
    return value, hashlib.sha256(raw).hexdigest(), mode


def replace(path, raw, mode):
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            os.fchmod(fh.fileno(), mode)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Settings:
    """The registered tabs, for one running service. `locked` is the Desk state lock: pairing and logout use it too,
    so a session that ends while a hook runs can't still write."""

    def __init__(self, root, state, locked):
        self.root, self.state, self.locked = Path(root), Path(state), locked
        self.tabs, self.error = load(self.state)

    def index(self, scope):
        homes = []
        for home in scope.homes() if self.tabs else ():
            shared = sharedstatus.read(home) or {}
            homes.append(dict(home=home.name, employee_id=shared.get("employee"),
                              employee=shared.get("name") or home.name))
        homes.sort(key=lambda row: (row["employee"].casefold(), row["home"]))
        result = dict(tabs=[dict(id=tab.id, name=tab.name) for tab in self.tabs.values()], homes=homes)
        if self.error:
            result["error"] = self.error
        return result

    def find(self, scope, tab_id, slug):
        tab, home = self.tabs.get(tab_id), scope.home(slug)
        if tab is None or home is None:
            raise Problem(404, "not_open", "This tab or employee isn’t available any more.")
        return tab, home

    def open(self, scope, tab_id, slug):
        tab, home = self.find(scope, tab_id, slug)
        path = path_of(tab, self.root, home)
        value, version, _ = read(path)
        if value is None and not tab.schema:
            name = (sharedstatus.read(home) or {}).get("name") or home.name
            raise Problem(422, "no_file", NO_FILE % (name, path))
        return self.shown(tab, home, path, value, version)

    def shown(self, tab, home, path, value, version):
        schema = tab.schema or {}
        try:
            node = blank([], schema) if value is None else form(value, schema)
        except ValueError:
            raise Problem(422, "unreadable", UNREADABLE) from None
        return dict(tab=tab.id, home=home.name, file=str(path), version=version, form=node)

    def save(self, scope, tab_id, slug, version, node, alive):
        """`alive()` raises when the owner's session has ended. It runs under the lock, right before the write."""
        tab, home = self.find(scope, tab_id, slug)
        path = path_of(tab, self.root, home)
        old, now, _ = read(path)
        if now != version:
            raise Problem(409, "changed", CHANGED)
        try:
            new = value_of(node)
            if new is OMIT or new is None:
                raise ValueError("nothing to save")
        except ValueError:
            raise Problem(400, "invalid", "Desk sent a form the service can’t read. Nothing was saved.") from None
        locked = locked_change({} if old is None else old, new, tab.schema or {})
        if locked:
            raise Problem(422, "invalid", "“%s” can’t be changed here." % locked)
        rewritten = False
        if tab.submit:
            new, rewritten = self.ask(tab, home, path, scope.human, old, new)
        raw = self.encode(new)
        shown = self.shown(tab, home, path, new, version)  # before the write: a saved file must be one Desk can show
        with self.locked():
            alive()
            if scope.home(slug) is None:
                raise Problem(404, "not_open", "This tab or employee isn’t available any more.")
            # The hook can take a while: check the path and the file once more, right before the write.
            _, now, mode = read(path_of(tab, self.root, home))
            if now != version:
                raise Problem(409, "changed", CHANGED)
            if old is None or not same(old, new):
                entry = dict(tab=tab.id, home=home.name, file=str(path), before=version,
                             after=hashlib.sha256(raw).hexdigest(), rewritten=rewritten)
                try:
                    desk_deployment.record(self.state, scope.human, "settings.save", result="writing", **entry)
                except OSError:
                    raise Problem(503, "not_saved", UNLOGGED) from None
                try:
                    replace(path, raw, mode)
                except OSError:
                    self.note(scope.human, "failed", entry)
                    raise Problem(503, "not_saved", WRITE_FAILED) from None
                self.note(scope.human, "saved", entry)
                version = entry["after"]
        return dict(shown, version=version, receipt="saved", rewritten=rewritten)

    def note(self, human, result, entry):
        # The "writing" line already names this write; losing the second line must not undo or hide it.
        try:
            desk_deployment.record(self.state, human, "settings.save", result=result, **entry)
        except OSError:
            pass

    def encode(self, value):
        try:
            raw = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        except (ValueError, RecursionError):
            raise Problem(422, "invalid", "This can’t be written as JSON. Nothing was saved.") from None
        if len(raw) > MAX_FILE:
            raise Problem(422, "invalid", "This file would be too large. Nothing was saved.")
        return raw

    def ask(self, tab, home, path, human, old, new):
        try:
            answer = desk_deployment.run(tab.submit, dict(v=1, tab=tab.id, home=home.name, file=str(path),
                                                          owner=human, old=old, new=new))
        except desk_deployment.HookFailed:
            raise Problem(503, "not_saved", HOOK_FAILED) from None
        if answer.get("result") == "reject" and isinstance(answer.get("message"), str) and answer["message"].strip():
            raise Problem(422, "rejected", answer["message"].strip()[:MAX_MESSAGE])
        if answer.get("result") != "accept" or answer.get("value", new) is None:
            raise Problem(503, "not_saved", HOOK_FAILED)
        final = answer.get("value", new)
        return final, not same(final, new)


# ---------------------------------------------------------------- HTTP


def handle(handler, settings, cookie, parts, post, head_only, csrf, alive):
    """/api/v1/settings and /api/v1/settings/<tab>/<home>, after the desk checked Host, session and owner."""
    try:
        if len(parts) == 1 and not post:
            return handler._json(200, settings.index(handler.scope), head_only)
        if len(parts) != 3 or not TAB_ID.fullmatch(parts[1]) or not parts[2].isascii():
            raise Problem(404, "not_open", "Unknown route.")
        # Prefixed, so a token for a settings file is never one for a question or a chat.
        purpose = "settings/" + parts[1] + "/" + parts[2]
        if post:
            fields = body(handler)
            if not hmac.compare_digest(csrf(cookie, purpose, fields["nonce"]), fields["token"]):
                raise Problem(403, "forbidden", "Bad token.")
            data = settings.save(handler.scope, parts[1], parts[2], fields["version"], fields["form"], alive)
        else:
            data = settings.open(handler.scope, parts[1], parts[2])
            alive()
        nonce = secrets.token_hex(16)
        return handler._json(200, dict(data, nonce=nonce, token=csrf(cookie, purpose, nonce)), head_only)
    except Problem as problem:
        return handler._json(problem.status, {"error": problem.code, "message": str(problem)}, head_only)


def body(handler):
    handler._origin()
    invalid = Problem(400, "invalid", "Desk sent a request the service can’t read. Nothing was saved.")
    kind = (handler.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    length = handler.headers.get("Content-Length") or ""
    if kind != "application/json" or not re.fullmatch("[0-9]{1,8}", length):
        raise invalid
    if int(length) > MAX_BODY:
        raise Problem(413, "invalid", "This form is too large. Nothing was saved.")
    try:
        fields = desk_deployment.strict(handler.rfile.read(int(length)))
    except ValueError:
        raise invalid from None
    if (not isinstance(fields, dict) or set(fields) != {"nonce", "token", "version", "form"}
            or not all(isinstance(fields[k], str) for k in ("nonce", "token", "version"))
            or not re.fullmatch("[0-9a-f]{32}", fields["nonce"]) or not fields["token"].isascii()):
        raise invalid
    return fields
