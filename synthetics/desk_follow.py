"""The running Desk service keeps its own list of employees up to date, so that the owner never has to.

A login is tied to the exact bytes of enrollment.json, and nothing here loosens that. Only the service moves a login to
another list, and only to one it just made from the list it has pinned: same owner, same generation, kept rows
unchanged. A list that anything else wrote still fails the pin. `desk setup` still ends every login.

Someone is added only while a login exists, so nothing happens after Disconnect. Someone leaves the list only for a
definite reason seen twice in a row; a home that can't be read right now stays. A new employee gets no ability that
the others don't all have.
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import secrets
import time

from . import answer_desk as desk, desk_enrollment, desk_feed, desk_setup
from .store import Store

EVERY = 10.0  # seconds between two looks at the employees' folder
IDLE = 10.0   # wait this long for a moment without requests, which delays nobody
HOLD = 2.0    # after that, new requests wait this long at most for the running ones: the app gives up after 15
ABILITIES = ("compose", "owner_questions", "owner_answers", "owner_approvals")


class DamagedCompanyLog(ValueError):
    """Some of it can't be read, so nobody knows who is retired."""


def _company(root):
    """Who is retired. Unlike lookout.company, a log that can't be read in full raises: else everyone retired comes
    back."""
    people, whole = desk_feed._roster(root)
    if not whole:
        raise DamagedCompanyLog
    return dict(people=people)


def _pairing_open(state):
    pairing = desk._read_private(state / "pairing.json") or {}
    return float(pairing.get("expires") or 0) > time.time()


def _logged_in(root, pin):
    return any(desk._pinned_to(record, pin) for record in desk._sessions(root, time.time()).values())


class Follower:
    def __init__(self, root, report=lambda home, code: None):
        self.root, self.state, self.report = root, root / "answer-desk", report
        self.leaving = set()  # rows the last look wanted to drop

    def run(self, change_list, stop):
        while not stop.wait(EVERY):
            try:
                if self.look():
                    change_list(self.change, IDLE, HOLD)  # too busy: the next look tries again
            except Exception as error:  # noqa: BLE001 - the list the service has keeps working
                self.report(None, type(error).__name__)

    def _current(self):
        """(list, record) when this is our own finished setup with nobody else at work on it, else None."""
        if (self.state / desk_setup.MARKER).exists() or (self.state / "groups.json").exists():  # groups pin the list
            return None
        record, old = desk_setup._record(self.state), desk._read_private(self.state / desk_setup.MANIFEST)
        if not record or not old or old.get("v") != 2 or old.get("generation") != record["generation"]:
            return None
        return None if _pairing_open(self.state) else (old, record)

    def _wanted(self, old, record, adding):
        """(rows that must go, people to add). Reads only."""
        found, skipped = desk_setup.people(self.root, _company(self.root))
        here = {person.home.name: person for person in found}

        def gone(row):
            home, person = self.root / row["home"], here.get(row["home"])
            if person:
                return person.owner != old["human"] or person.employee != row["employee"]
            try:
                # An employee is its database: a stopping worker can leave its folder behind with a last log in it.
                if desk_enrollment.absent(home) or desk_enrollment.absent(home / "state.sqlite3"):
                    return True
                why = skipped.get(row["home"], desk_setup.UNREADABLE)
                return why != desk_setup.UNREADABLE and not (
                    why == desk_setup.NO_OWNER and desk_enrollment.absent(home / "humans.json"))
            except OSError:
                return False
        drop = {row["home"] for row in old["homes"] if gone(row)}
        if not adding:
            return drop, []
        stay = {row["employee"] for row in old["homes"] if row["home"] not in drop}
        listed = {row["home"] for row in old["homes"]} - drop
        mine = [p for p in found if p.owner == old["human"] and p.home.name not in listed]
        times = collections.Counter(p.employee for p in found if p.home.name not in listed)
        add = []
        for person in mine:
            if person.employee in stay or times[person.employee] > 1:
                self.report(person.home.name, "same_employee_twice")
            elif desk_setup._foreign(person.home / desk_setup.POLICY, record["generation"]):
                self.report(person.home.name, "other_settings")
            elif desk_setup._started(person):  # before that its home may still be half made
                add.append(person)
        return drop, add

    def look(self):
        """True when the list should change now. Cheap, and beside the requests."""
        current = self._current()
        if current is None:
            return False
        drop, add = self._wanted(*current, _logged_in(self.root, desk_setup.pin(self.root)))
        before, self.leaving = self.leaving, drop
        # Who is added now is judged as if the rows in `drop` were gone already, so wait until they may go.
        return bool(drop or add) and drop <= before or self._leftovers(*current)

    def _abilities(self, old, drop):
        """What every current employee's settings allow. None when there are none to go by."""
        policies = [desk._read_private(self.root / row["home"] / desk_setup.POLICY)
                    for row in old["homes"] if row["home"] not in drop]
        policies = [policy for policy in policies if policy]
        return {name: all(policy.get(name) is True for policy in policies)
                for name in ABILITIES} if policies else None

    def _leftovers(self, old, record):
        """What a change that was cut left behind: a login that names two lists, or files of someone who left."""
        if any(isinstance(login, dict) and "next" in login
               for login in desk._sessions(self.root, time.time()).values()):
            return True
        slots = {row["slot"] for row in old["homes"]}
        return (set(record["homes"]) != {row["home"] for row in old["homes"]}
                or any(re.fullmatch("[0-9a-f]{32}", path.name) and path.name not in slots
                       for path in self.state.iterdir()))

    def _tidy(self, rows, record, pin):
        homes = {row["home"] for row in rows}
        try:
            desk.settle_logins(self.root, pin)
            for name in sorted(set(record["homes"]) - homes):
                desk_setup._take_back(self.root, record, name)
            record["homes"] = sorted(homes)
            desk_setup._save(self.state, record)
            desk_setup._drop_keys(self.state, {row["slot"] for row in rows})
        except Exception as error:  # noqa: BLE001 - the list is right already; the next look tries again
            self.report(None, type(error).__name__)

    def change(self, pin):
        """Between two requests: make the list `look` wanted, from what is on disk now. Returns the pin to use."""
        try:
            with desk_setup._one_at_a_time(self.root, wait=0), desk._locked(self.root):
                return self._change(pin)
        except desk_setup.SetupError as error:
            if error.code != "busy":
                raise
            return pin

    def _change(self, pin):
        current = self._current()
        if current is None or desk_setup.pin(self.root) != pin:  # not the list this service has pinned
            return pin
        old, record = current
        drop, add = self._wanted(old, record, _logged_in(self.root, pin))
        if not (drop or add) or not drop <= self.leaving:
            if self._leftovers(old, record):
                self._tidy(old["homes"], record, pin)
            return pin
        can = self._abilities(old, drop) if add else None
        add = add if can else []
        rows, keys = [row for row in old["homes"] if row["home"] not in drop], {}
        for person in add:
            key, slot = secrets.token_hex(32), secrets.token_hex(16)
            keys[slot] = key
            rows.append(dict(home=person.home.name, employee=person.employee, slot=slot,
                             digest=Store.credential_hash(key), owner_questions=can["owner_questions"]))
        if not rows or rows == old["homes"]:
            return pin
        value = dict(old, homes=rows)
        raw = json.dumps(value).encode()  # the bytes _write_private writes
        new = hashlib.sha256(raw).hexdigest()
        desk_enrollment.parse(self.root, raw)
        try:
            # Named before anything is written, as setup does: a later setup or remove then finds every file.
            record["homes"] = sorted(set(record["homes"]) | {row["home"] for row in rows})
            desk_setup._save(self.state, record)
            for slot, key in keys.items():
                desk_setup._write_text(self.state / slot, key)
            for row in rows[len(rows) - len(add):]:
                # A record without the choice is older than approvals: the owner never said yes to them.
                policy = desk_setup._policy(row, old["human"], old["generation"], record.get("approvals") is True)
                desk._write_private(self.root / row["home"] / desk_setup.POLICY,
                                    dict(policy, **{name: policy[name] and can[name] for name in ABILITIES}))
            desk.move_logins(self.root, pin, new,
                             lambda: desk._write_private(self.state / desk_setup.MANIFEST, value))
        except BaseException:
            if desk_setup.pin(self.root) != new:  # else the new list is in place, and it is the one that counts
                desk_setup._drop_keys(self.state, {row["slot"] for row in old["homes"]})
                raise
        self.leaving = set()
        self._tidy(rows, record, new)
        return new
