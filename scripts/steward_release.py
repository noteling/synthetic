"""Offline build: python3 -ISB scripts/steward_release.py FULL_COMMIT NEW_PATH.

Run from a clean review checkout. Read only named git blobs, not working
files or archive filters. New engine modules require an inventory review.
"""
import hashlib
import io
from pathlib import Path
import re
import subprocess
import sys
import zipfile


INVENTORY = """
synthetics/__init__.py
synthetics/__main__.py
synthetics/actpolicy.py
synthetics/answer_desk.py
synthetics/appearance.py
synthetics/asks.py
synthetics/authmark.py
synthetics/authority.py
synthetics/board.py
synthetics/boundedreads.py
synthetics/brain.py
synthetics/brainconfig.py
synthetics/byline.py
synthetics/capture.py
synthetics/channel.py
synthetics/channeltest.py
synthetics/cli.py
synthetics/click.py
synthetics/codex_history.py
synthetics/codexbrain.py
synthetics/codexevents.py
synthetics/compaction.py
synthetics/companyjoin.py
synthetics/companypush.py
synthetics/configuredbrain.py
synthetics/contextbudget.py
synthetics/costdefaults.py
synthetics/costwhy.py
synthetics/countersign.py
synthetics/desk_blob.py
synthetics/desk_content.py
synthetics/desk_policy.py
synthetics/desk_stage.py
synthetics/deskhand.py
synthetics/docket.py
synthetics/doctor.py
synthetics/engine.py
synthetics/floor.py
synthetics/flooraccept.py
synthetics/floorimport.py
synthetics/floorjournal.py
synthetics/floormeeting.py
synthetics/floorpersona.py
synthetics/floorsession.py
synthetics/floortools.py
synthetics/formhand.py
synthetics/glance.py
synthetics/hire.py
synthetics/homeread.py
synthetics/ids.py
synthetics/imagefile.py
synthetics/inside.py
synthetics/install.py
synthetics/jobrun.py
synthetics/jobs.py
synthetics/lantern.py
synthetics/ledgerline.py
synthetics/lookout.py
synthetics/mcp.py
synthetics/meetingread.py
synthetics/pennant.py
synthetics/pennantconnector.py
synthetics/pennanthub.py
synthetics/pennantrelay.py
synthetics/pininstall.py
synthetics/postern.py
synthetics/profiles.py
synthetics/projectlog.py
synthetics/projectmirror.py
synthetics/projectpush.py
synthetics/projects.py
synthetics/projectservice.py
synthetics/projectstore/__init__.py
synthetics/projectstore/base.py
synthetics/projectstore/postgres.py
synthetics/projectstore/sqlite.py
synthetics/projecttools.py
synthetics/projectview.py
synthetics/promptcontext.py
synthetics/readiness.py
synthetics/reference_adapter.py
synthetics/remoteproject.py
synthetics/requestclaims.py
synthetics/roster.py
synthetics/rostercli.py
synthetics/rostertools.py
synthetics/routines.py
synthetics/runlease.py
synthetics/runtime.py
synthetics/satchel.py
synthetics/service.py
synthetics/setup.py
synthetics/sharedstatus.py
synthetics/spyglass.py
synthetics/sqlro.py
synthetics/steward.py
synthetics/steward_boot.py
synthetics/steward_install.py
synthetics/steward_live.py
synthetics/steward_review.py
synthetics/steward_runner.py
synthetics/steward_service.py
synthetics/store.py
synthetics/store_meetings.py
synthetics/telegram.py
synthetics/telegram_cli.py
synthetics/telegram_homes.py
synthetics/transcripts.py
synthetics/upgradecheck.py
synthetics/usageall.py
synthetics/weekly.py
synthetics/workecho.py
synthetics/worklist.py
""".split()


def pack(sources):
    if sorted(sources) != INVENTORY:
        raise ValueError("release inventory changed")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", allowZip64=False) as archive:
        for name in INVENTORY:
            item = zipfile.ZipInfo(name)
            item.create_system = 3
            item.external_attr = 0o100400 << 16
            archive.writestr(item, sources[name])
    if output.tell() > 16 * 1024 * 1024:
        raise ValueError("release too large")
    return output.getvalue()


def _git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], timeout=30)


def build(commit):
    if (not re.fullmatch("[0-9a-f]{40}", commit)
            or _git("rev-parse", "HEAD").decode().strip() != commit
            or _git("status", "--porcelain", "--untracked-files=normal")
            or _git("show", commit + ":scripts/steward_release.py") != Path(__file__).read_bytes()):
        raise ValueError("need clean, pinned checkout")
    blobs = {}
    for record in _git("ls-tree", "-rz", commit, "synthetics").split(b"\0"):
        if not record:
            continue
        header, name = record.decode().split("\t", 1)
        if name.endswith(".py"):
            mode, kind, oid = header.split()
            if mode != "100644" or kind != "blob" or name not in INVENTORY:
                raise ValueError("unreviewed source")
            blobs[name] = oid
    return pack({name: _git("cat-file", "blob", oid) for name, oid in blobs.items()})


if __name__ == "__main__":
    revision, target = sys.argv[1:]
    data = build(revision)
    with Path(target).open("xb") as stream:
        stream.write(data)
    print(hashlib.sha256(data).hexdigest(), target)
