"""Floor lifecycle and Zoom join claims on Store's existing transaction boundary."""

import re


class _MeetingStore:
    # Resolve Store globals at call time to avoid an import cycle and keep
    # the same clock and helper patch points as the rest of Store.
    # -- MTG F1 (Floor): a meeting yields the idle boundary (docs/floor.md) ------------------------------------
    MEETING_KEY = "meeting_pending"
    MEETING_GRACE = 45          # E2: seconds a running session gets after the yield notice before it is stopped
    MEETING_WAIT_SECONDS = 300  # a pending meeting nobody attaches to (or renews) lapses after this
    FLOOR_HOLD_SECONDS = 300    # the attach hold expires 5 min after its last renewal (a killed attach frees the worker)
    MEETING_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")

    def _meeting_row(self):
        from .store import json, timestamp
        self.db.execute("CREATE TABLE IF NOT EXISTS capture_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        row = self.db.execute("SELECT v FROM capture_meta WHERE k=?", (self.MEETING_KEY,)).fetchone()
        if row is None:
            return None
        pending = json.loads(row["v"])
        return pending if pending.get("expires_at", "") > timestamp() else None

    def meeting_pending(self):
        """The unexpired pending meeting (begun, not yet attached), or None. While it exists no run starts."""
        return self._meeting_row()

    def _floor_only(self, meeting_id):
        if self.run_id is not None:
            raise ValueError("floor meetings are begun by the stand channel's attach process, not by a session tool.")
        if not isinstance(meeting_id, str) or not self.MEETING_ID.fullmatch(meeting_id):
            raise ValueError("meeting must be 1-64 letters, digits or _.:- characters.")

    def meeting_begin(self, meeting_id, channel, grace=None, *, session=False):
        """C3/F1: record a pending meeting. If a session is running it is the yield target: its tool results carry
        the yield notice and the worker stops it once `deadline` passes. Idempotent for the same meeting."""
        from .store import datetime, json, timedelta, timestamp, timezone
        self._floor_only(meeting_id)
        grace = self.MEETING_GRACE if grace is None else float(grace)
        if not (0 <= grace <= 600):
            raise ValueError("grace must be between 0 and 600 seconds.")
        with self._tx():
            old = self._meeting_row()
            if old is not None and old["meeting"] != meeting_id:
                raise ValueError("meeting %s is already pending in this home." % old["meeting"])
            hold = self._hold_row()
            if hold is not None and hold.get("kind") == "floor":
                raise ValueError("meeting %s is attached in this home." % hold.get("meeting"))
            if old is not None:
                return old
            now = datetime.now(timezone.utc)
            active = next((run for run in self._all("runs") if run["status"] == "running"), None)
            if active is not None and active.get("executor") in ("codex", "configured"):
                label = "Codex" if active["executor"] == "codex" else "configured"
                raise ValueError("The active %s executor does not support persistent meeting sessions; "
                                 "ordinary work has not been yielded." % label)
            running = active["id"] if active else None
            row = dict(meeting=meeting_id, channel=channel, at=timestamp(now), grace_seconds=grace, yield_run=running,
                       deadline=timestamp(now + timedelta(seconds=grace)) if running else None,
                       expires_at=timestamp(now + timedelta(seconds=grace + self.MEETING_WAIT_SECONDS)))
            if session:
                row["session"] = True
            self.db.execute("INSERT OR REPLACE INTO capture_meta(k,v) VALUES (?,?)", (self.MEETING_KEY, json.dumps(row)))
            self._audit("floor.meeting_pending", meeting_id, row)
            return row

    def meeting_wait_renew(self, meeting_id):
        """The attach process is still waiting for the yield: keep the pending row alive."""
        from .store import datetime, json, timedelta, timestamp, timezone
        self._floor_only(meeting_id)
        with self._tx():
            row = self._meeting_row()
            if row is None or row["meeting"] != meeting_id:
                return None
            row["expires_at"] = timestamp(datetime.now(timezone.utc) + timedelta(seconds=self.MEETING_WAIT_SECONDS))
            self.db.execute("UPDATE capture_meta SET v=? WHERE k=?", (json.dumps(row), self.MEETING_KEY))
            return row

    def meeting_attach(self, meeting_id):
        """C4: take the idle hold for a pending meeting, as its own holder kind `floor`. Returns the hold, or None
        while a run is still running or another hold is unexpired. The pending row is consumed."""
        from .store import datetime, json, timedelta, timestamp, timezone, uuid
        self._floor_only(meeting_id)
        with self._tx():
            row = self._meeting_row()
            if row is None or row["meeting"] != meeting_id:
                raise ValueError("meeting %s is not pending in this home." % meeting_id)
            if any(run["status"] == "running" for run in self._all("runs")) or self._hold_row() is not None:
                return None
            now = datetime.now(timezone.utc)
            hold = dict(kind="floor", op="floor attach", meeting=meeting_id, channel=row.get("channel"),
                        yield_run=row.get("yield_run"), token=uuid.uuid4().hex, at=timestamp(now),
                        expires_at=timestamp(now + timedelta(seconds=self.FLOOR_HOLD_SECONDS)))
            self.db.execute("INSERT OR REPLACE INTO capture_meta(k,v) VALUES (?,?)", (self.HOLD_KEY, json.dumps(hold)))
            self.db.execute("DELETE FROM capture_meta WHERE k=?", (self.MEETING_KEY,))
            self._audit("floor.attached", meeting_id, dict(hold, waited_for_run=row.get("yield_run")))
            return hold

    def meeting_renew(self, token):
        """Extend the floor hold. None when it is gone or expired (the attach then ends the meeting)."""
        from .store import datetime, json, timedelta, timestamp, timezone
        if self.run_id is not None:  # #74 n1: like the other meeting calls, never from a session-bound Store
            raise ValueError("floor meetings are held by the stand channel's attach process, not by a session tool.")
        with self._tx():
            hold = self._hold_row()
            if hold is None or hold.get("kind") != "floor" or hold.get("token") != token:
                return None
            hold["expires_at"] = timestamp(datetime.now(timezone.utc) + timedelta(seconds=self.FLOOR_HOLD_SECONDS))
            self.db.execute("UPDATE capture_meta SET v=? WHERE k=?", (json.dumps(hold), self.HOLD_KEY))
            return hold

    def meeting_end(self, meeting_id, token=None, reason="end"):
        """Release this meeting's hold (by token) or drop its pending row. Audited once; idempotent."""
        from .store import json
        self._floor_only(meeting_id)
        with self._tx():
            self.db.execute("CREATE TABLE IF NOT EXISTS capture_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            released = dropped = False
            row = self.db.execute("SELECT v FROM capture_meta WHERE k=?", (self.HOLD_KEY,)).fetchone()
            if token and row is not None and json.loads(row["v"]).get("token") == token:
                self.db.execute("DELETE FROM capture_meta WHERE k=?", (self.HOLD_KEY,))
                released = True
            row = self.db.execute("SELECT v FROM capture_meta WHERE k=?", (self.MEETING_KEY,)).fetchone()
            if row is not None and json.loads(row["v"]).get("meeting") == meeting_id:
                self.db.execute("DELETE FROM capture_meta WHERE k=?", (self.MEETING_KEY,))
                dropped = True
            if released or dropped:
                self._audit("floor.ended", meeting_id, dict(reason=str(reason)[:64], released_hold=released,
                                                           dropped_pending=dropped))
            return dict(meeting=meeting_id, released_hold=released, dropped_pending=dropped)

    def meeting_run_begin(self, meeting_id, token, text_mode="full"):
        """F2: the meeting session's run row (kind `meeting`), created only by the attach that holds this meeting's
        floor hold (by token). run_begin refuses while any hold is held; this is the one run allowed under the floor
        hold. It captures no inbox events (they stay pending for the next ordinary session). Audited."""
        from .store import json, timestamp, uuid
        self._floor_only(meeting_id)
        with self._tx():
            hold = self._hold_row()
            if hold is None or hold.get("kind") != "floor" or hold.get("token") != token \
                    or hold.get("meeting") != meeting_id:
                raise ValueError("meeting %s does not hold this home's floor." % meeting_id)
            if any(run["status"] == "running" for run in self._all("runs")):
                raise ValueError("Another run is active.")
            if text_mode not in ("full", "hash"):
                raise ValueError("text_mode must be full or hash.")
            now = timestamp()
            history_sequence = self.db.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM audit").fetchone()["seq"]
            record = dict(id="run-" + uuid.uuid4().hex, status="running", started_at=now, created_at=now,
                          kind="meeting", meeting=meeting_id, text_mode=text_mode, event_ids=[], events=[],
                          history_sequence=history_sequence, finished_at=None, summary="", error=None, cost=None)
            from . import profiles
            # #81 L2: the meeting prompt carries the role block too; record it. Always present (None = no profile.json),
            # so a record without the key is distinguishable and the session fails closed on it (#85 L1).
            record["profile"] = profiles.triple(self.home)
            # Bind the lease to this exact run. Renewals preserve the field;
            # an older, unbound lease cannot attest a Calendar session.
            hold["floor_run"] = record["id"]
            self.db.execute("UPDATE capture_meta SET v=? WHERE k=?", (json.dumps(hold), self.HOLD_KEY))
            return self._save("runs", record, "run.started")

    def _stand_session(self, hold, meeting_id, run_id):
        if not (hold and hold.get("kind") == "floor" and hold.get("channel") == "stand"
                and hold.get("meeting") == meeting_id and run_id and hold.get("floor_run") == run_id):
            return False
        run = self._find("runs", run_id)
        return bool(run and run.get("kind") == "meeting" and run.get("meeting") == meeting_id
                    and run.get("status") == "running")

    def stand_session_matches(self, meeting_id, run_id):
        with self._tx():
            return self._stand_session(self._hold_row(), meeting_id, run_id)

    def speech_hold(self, meeting_id, yield_run):
        """Worker-only binding snapshot. Never return this to a tool."""
        if self.run_id is not None or not yield_run:
            return None
        with self._tx():
            hold = self._hold_row()
            if (hold and hold.get("yield_run") == yield_run
                    and self._stand_session(hold, meeting_id, hold.get("floor_run"))):
                return hold
        return None

    def floor_ready(self, meeting_id, token, run_id):
        """Only the authenticated attach may mark the live lease after emitting ready."""
        from .store import json
        self._floor_only(meeting_id)
        with self._tx():
            hold = self._hold_row()
            if not self._stand_session(hold, meeting_id, run_id) or token != hold["token"]:
                return False
            hold["ready_run"] = run_id
            self.db.execute("UPDATE capture_meta SET v=? WHERE k=?", (json.dumps(hold), self.HOLD_KEY))
            return True

    def confirm_join(self, attempt, meeting_id, yield_run):
        """Return status and the exact Floor run verified in this transaction."""
        with self._tx():
            record = self._get("join_attempts", attempt)
            if record["status"] != "claimed":
                return record["status"], None
            hold = self._hold_row()
            if (yield_run and hold and hold.get("yield_run") == yield_run
                    and self._stand_session(hold, meeting_id, hold.get("ready_run"))):
                return self._settle_join(record, "dispatched"), hold["ready_run"]
            return "claimed", None

    def floor_yield_audit(self, run_id, meeting, grace, outcome):
        """C2: the worker records how a yield target ended: `stopped` after the grace, `ended` by itself, or
        `stopped_completed` (stop sent, yet the CLI returned a successful result)."""
        if self.run_id is not None:  # #74 n1: the worker writes this, never a session-bound Store
            raise ValueError("floor.yield is audited by the worker, not by a session tool.")
        with self._tx():
            self._audit("floor.yield", run_id, dict(run=run_id, meeting=meeting, grace_seconds=grace, outcome=outcome))

    def floor_accept(self, meeting, cid, title, priority=0):
        """MTG F3 (P0 §3, Codex K1/K2): turn one issued meeting promise into work. The one path to origin "meeting".

        Refused (audited floor.refused {code, meeting, cid}; never text) unless the cid is a `commit` line in the
        meeting's journal, the meeting has ended (an `end` line, no pending row, no floor hold for it), the wrap event
        exists and the journal chain verifies against its head, and the panel did not decline it (latest confirm
        yes:false). The check, the work write and the audit row are one BEGIN IMMEDIATE transaction; the idempotency
        row (namespace floor_accept, key meeting:cid) makes (meeting, cid) unique, so a repeat returns the same work.
        A commit naming work_id adds evidence to that work (unknown_work / work_closed when it isn't an open work of
        this home; never reopened)."""
        from . import flooraccept as fa
        try:
            return self._floor_accept(fa, meeting, cid, title, priority)
        except fa.AcceptRefused as exc:
            with self._tx():
                self._audit("floor.refused", str(meeting)[:64] if isinstance(meeting, str) else "-",
                            dict(command="floor_accept", code=exc.code, cid=str(cid)[:64], run=self.run_id))
            raise

    def _floor_accept(self, fa, meeting, cid, title, priority):
        from .store import _json, _text, timestamp, uuid
        if not isinstance(meeting, str) or not self.MEETING_ID.fullmatch(meeting):
            raise fa.AcceptRefused("bad_meeting", "meeting must be a meeting ID from a wrap event.")
        if self.run_id is not None and (self._find("runs", self.run_id) or {}).get("kind") == "meeting":
            raise ValueError("floor_accept is for the wrap session, not the meeting session.")
        title = _text(title, "title")
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise ValueError("Priority must be an integer.")
        with self._tx():
            key = "%s:%s" % (meeting, cid)
            previous = self.db.execute("SELECT record_id FROM idempotency WHERE namespace='floor_accept' AND key=?",
                                       (key,)).fetchone()
            if previous:
                return dict(self._get("works", previous["record_id"]), accepted=dict(meeting=meeting, cid=cid,
                                                                                     repeated=True))
            lines = fa.numbered(self.home, meeting)
            number, commit = fa.commit_line(lines, cid)
            if commit is None:
                raise fa.AcceptRefused("unknown_cid", "%s is not a promise issued in meeting %s." % (cid, meeting))
            hold, pending = self._hold_row(), self._meeting_row()
            if (not any(l.get("op") == "end" for _, l in lines)
                    or (hold and hold.get("kind") == "floor" and hold.get("meeting") == meeting)
                    or (pending and pending.get("meeting") == meeting)):
                raise fa.AcceptRefused("meeting_running", "meeting %s has not ended." % meeting)
            found = fa.wrap_event(fa.wrap_rows(self.db, meeting), meeting)
            if found is None:
                raise fa.AcceptRefused("no_wrap", "no wrap event for meeting %s in this home." % meeting)
            wrap, body = found
            from . import floorjournal
            chain = floorjournal.verify(self.home, meeting, anchor=body["head"]).get("chain")
            if chain != "chain_ok":
                raise fa.AcceptRefused("chain_broken", "meeting %s journal: %s." % (meeting, chain))
            confirm = fa.latest_confirm(lines, cid)
            if confirm and confirm[1] is False:
                raise fa.AcceptRefused("declined", "the human declined %s on the panel (journal line %d)."
                                       % (cid, confirm[0]))
            confirmed_by = "human-panel line %d" % confirm[0] if confirm else "issued"
            now = timestamp()
            item = self._evidence_item(dict(level="observed", ref=wrap["id"],
                                            note="meeting %s journal line %d, %s (%s)" % (meeting, number, cid,
                                                                                         confirmed_by)), None)
            target = commit.get("work_id")
            if target:
                old = self._find("works", target) if isinstance(target, str) else None
                if old is None:
                    raise fa.AcceptRefused("unknown_work", "the promise names %s, which is not a work in this home."
                                           % target)
                if old.get("status") in ("done", "cancelled"):
                    raise fa.AcceptRefused("work_closed", "the promise names %s, which is %s; it is never reopened."
                                           % (target, old["status"]))
                record = dict(old, evidence=list(old.get("evidence") or []) + [item], updated_at=now)
            else:
                record = dict(id="work-" + uuid.uuid4().hex, title=title, description=fa.description(commit),
                              status="ready", waiting_for="", waiting_question_id=None, waiting_question_ids=[],
                              wake_at=None, priority=priority, note="", created_at=now, updated_at=now,
                              origin=fa.ORIGIN, evidence=[item],
                              meeting=dict(id=meeting, cid=cid, line=number, wrap_event=wrap["id"]))
            self._save("works", record, "work.put")
            self.db.execute("INSERT INTO idempotency(namespace,key,payload,record_id) VALUES ('floor_accept',?,?,?)",
                            (key, _json(dict(meeting=meeting, cid=cid)), record["id"]))
            self._audit("floor.accepted", meeting, dict(meeting=meeting, cid=cid, line=number, work=record["id"],
                                                         confirmed_by=confirmed_by, existing=bool(target),
                                                         run=self.run_id))
            return dict(record, accepted=dict(meeting=meeting, cid=cid, line=number, confirmed_by=confirmed_by))

    def claim_join(self, run_id, meeting_ref, start, number):
        """Commit separately from run_finish. A new calendar lookup must not bypass a claim."""
        from .store import datetime, hashlib, hmac, os, re, timestamp, timezone, uuid
        from . import countersign
        if (not run_id or type(meeting_ref) is not str or not re.fullmatch("[a-f0-9]{32}", meeting_ref)
                or type(number) is not str or not re.fullmatch("[0-9]{9,11}", number) or type(start) is not str):
            return None
        try:
            when = datetime.fromisoformat(start[:-1] + "+00:00" if start.endswith("Z") else start)
            if when.utcoffset() is None:
                return None
            utc = when.astimezone(timezone.utc).isoformat()
            human = countersign.approver(self)
        except (OverflowError, ValueError):
            return None
        with self._tx():
            if (self._find("runs", run_id) or {}).get("status") != "running":
                return None
            # Never put the random home key into _save (audit), or generate a replacement
            # over uncleared attempts: losing that key would silently disable deduplication.
            row = self.db.execute("SELECT secret FROM join_key WHERE id=1").fetchone()
            if not row:
                if any(not a.get("cleared_at") for a in self._all("join_attempts")):
                    return None
                self.db.execute("INSERT INTO join_key VALUES(1,?)", (os.urandom(32),))
                row = self.db.execute("SELECT secret FROM join_key WHERE id=1").fetchone()
            digest = hmac.digest(row[0], (utc + "/" + number).encode("ascii"), "sha256").hex()
            if any(a["digest"] == digest and not a.get("cleared_at") for a in self._all("join_attempts")):
                return None
            attempt = "join-" + uuid.uuid4().hex
            self._save("join_attempts", dict(id=attempt, digest=digest, human=human,
                       ref_hash=hashlib.sha256(meeting_ref.encode("ascii")).hexdigest(),
                       status="claimed", created_at=timestamp()), "join.claimed")
            return attempt

    def settle_join(self, attempt, status, *, dialog=False):
        with self._tx():
            record = self._get("join_attempts", attempt)
            if record["status"] != "claimed":
                return record["status"]
            return self._settle_join(record, status, dialog=dialog)

    def _settle_join(self, record, status, *, dialog=False):
        # The one transition out of claimed and the outbox insert share a transaction.
        from .store import timestamp, uuid
        if type(status) is not str or status not in ("dispatched", "refused"):
            status = "uncertain"
        record.update(status=status, settled_at=timestamp())
        self._save("join_attempts", record, "join." + status)
        if status == "uncertain":
            body = ("Zoom: uncertain join %s. Do not retry. Check Stand, Zoom meeting and microphone state "
                    "before clearing the attempt." % record["id"])
            if dialog is True:
                body += "\nJoin with Computer Audio may be showing."
            message = dict(id="message-" + uuid.uuid4().hex, sender=self.identity()["id"],
                           to=record["human"], body=body, kind="message", level="urgent",
                           question_id=None, work_id=None, created_at=timestamp())
            self._save("messages", message, "outbox.queued")
        return status

    def clear_join(self, attempt):
        from .store import timestamp
        with self._tx():
            record = self._find("join_attempts", attempt)
            if not record or record.get("cleared_at") or record["status"] == "claimed":
                raise ValueError("Expected an uncleared, settled Zoom attempt ID.")
            record["cleared_at"] = timestamp()
            self._save("join_attempts", record, "join.cleared")
            return dict(cleared=attempt, previous_status=record["status"])
