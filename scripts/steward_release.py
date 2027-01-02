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
synthetics/_hosted_worker.py
synthetics/access_card.py
synthetics/actpolicy.py
synthetics/answer_desk.py
synthetics/appearance.py
synthetics/asks.py
synthetics/authmark.py
synthetics/authority.py
synthetics/board.py
synthetics/boundedreads.py
synthetics/boxed_shell.py
synthetics/brain.py
synthetics/brainconfig.py
synthetics/browser_calendar.py
synthetics/browser_driver.py
synthetics/browser_file.py
synthetics/browser_host.py
synthetics/browser_ipc.py
synthetics/browser_session.py
synthetics/browser_tools.py
synthetics/byline.py
synthetics/capture.py
synthetics/channel.py
synthetics/channeltest.py
synthetics/chat_history.py
synthetics/chat_pages.py
synthetics/cli.py
synthetics/cli_parser.py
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
synthetics/desk_approve.py
synthetics/desk_blob.py
synthetics/desk_content.py
synthetics/desk_contract.py
synthetics/desk_deployment.py
synthetics/desk_enrollment.py
synthetics/desk_feed.py
synthetics/desk_fix.py
synthetics/desk_policy.py
synthetics/desk_settings.py
synthetics/desk_setup.py
synthetics/desk_stage.py
synthetics/deskhand.py
synthetics/deskhand_chrome.py
synthetics/deskhand_trial.py
synthetics/docket.py
synthetics/doctor.py
synthetics/engine.py
synthetics/file_needs.py
synthetics/floor.py
synthetics/flooraccept.py
synthetics/floorimport.py
synthetics/floorjournal.py
synthetics/floormeeting.py
synthetics/floorpersona.py
synthetics/floorsay.py
synthetics/floorsession.py
synthetics/floortools.py
synthetics/floorzoom.py
synthetics/formhand.py
synthetics/formprepare.py
synthetics/glance.py
synthetics/group_contract.py
synthetics/group_gate.py
synthetics/group_ledger.py
synthetics/group_paging.py
synthetics/group_turns.py
synthetics/groupview.py
synthetics/hire.py
synthetics/hire_control.py
synthetics/hire_profiles.py
synthetics/hire_runner.py
synthetics/hire_setup.py
synthetics/hire_worker.py
synthetics/homeread.py
synthetics/ids.py
synthetics/imagefile.py
synthetics/inboxtake.py
synthetics/inside.py
synthetics/install.py
synthetics/jobrun.py
synthetics/jobs.py
synthetics/lantern.py
synthetics/ledgerline.py
synthetics/lookout.py
synthetics/machine.py
synthetics/mcp.py
synthetics/meetingread.py
synthetics/needs.py
synthetics/noteling_audio.py
synthetics/noteling_session.py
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
synthetics/prwatch.py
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
synthetics/saybridge.py
synthetics/secret_cli.py
synthetics/secretstore.py
synthetics/service.py
synthetics/setup.py
synthetics/sharedstatus.py
synthetics/spyglass.py
synthetics/sqlro.py
synthetics/stand_transport.py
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
synthetics/telegram_media.py
synthetics/transcripts.py
synthetics/upgradecheck.py
synthetics/usageall.py
synthetics/weekly.py
synthetics/workecho.py
synthetics/worklist.py
synthetics/zoom_hosted.py
synthetics/zoom_launch.py
synthetics/zoom_link.py
synthetics/zoom_observer.py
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
