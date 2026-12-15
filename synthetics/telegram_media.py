"""Receive one Telegram image after authentication and final home selection."""
import json
import os
import re
import stat
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from . import imagefile


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _read(opener, url, limit):
    with opener.open(url, timeout=10) as response:
        length = getattr(response, "headers", {}).get("Content-Length")
        data = response.read(limit + 1)
        if len(data) > limit or (length is not None and int(length) != len(data)):
            raise ValueError
        return data


def fetch_image(base, token, file_id):
    # Both URLs contain credentials. Never follow redirects or propagate
    # exception text (including HTTPError URLs and API descriptions).
    try:
        opener = urllib.request.build_opener(_NoRedirect())
        query = urllib.parse.urlencode({"file_id": file_id})
        meta = json.loads(_read(opener, f"{base}/bot{token}/getFile?{query}", 65536))
        if meta.get("ok") is not True:
            return None
        result = meta["result"]
        path = result["file_path"]
        if (result.get("file_size", 0) > imagefile.MAX_BYTES
                or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*(?:\.[A-Za-z0-9]+)?", path)):
            return None
        return _read(opener, f"{base}/file/bot{token}/{path}", imagefile.MAX_BYTES)
    except Exception:
        return None


def _save(workspace, name, data):
    # Pin both directory handles. Replace on retry, never open an existing
    # destination for writing (it may have been edited or linked elsewhere).
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    root = os.open(workspace, flags)
    try:
        try:
            os.mkdir("inbox-media", 0o700, dir_fd=root)
        except FileExistsError:
            pass
        folder = os.open("inbox-media", flags, dir_fd=root)
    finally:
        os.close(root)
    try:
        info = os.fstat(folder)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError
        temp = "." + uuid.uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            os.unlink(temp, dir_fd=folder)
            raise
    finally:
        os.close(folder)
    return Path(workspace) / "inbox-media" / name


def receive(client, workspace, bot_id, update_id, message, body, kind):
    """Keep the existing fallback for unrelated content and clients without media."""
    if client is None or kind not in ("unsupported_photo", "unsupported_document"):
        return body, kind
    try:
        if kind == "unsupported_photo":
            item = max(message["photo"], key=lambda p: p["width"] * p["height"])
        else:
            item = message["document"]
            if item.get("mime_type") not in ("image/png", "image/jpeg"):
                return body, kind
        if item.get("file_size", 0) > imagefile.MAX_BYTES or not item.get("file_id"):
            raise ValueError
        data = client.fetch_image(item["file_id"])
        if not data or len(data) > imagefile.MAX_BYTES:
            raise ValueError
        ext = imagefile.EXTENSIONS[imagefile.sniff(data)["type"]]
        path = _save(workspace, "tg-%d-%d.%s" % (bot_id, update_id, ext), data)
    except Exception:
        return "[Image unavailable: download, size, format or storage error] " + body, kind
    caption = message.get("caption")
    return f"[Image: {path}]" + (f" Caption: {caption}" if caption else ""), "image"
