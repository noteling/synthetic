"""Image attachments for message_send (image-send S1, docs/human-channel.md "Images").

An employee may send one PNG or JPEG file from its own workspace to the home's default human. The Store checks the
file once, at queue time, and snapshots the checked bytes to <home>/attachments/<sha256>.<ext> (0600). The row
records {sha256, size, type, width, height, name}. A delivery adapter sends only bytes that still match that record
(load / load_path). Nothing here decides where the pixels came from: rule 4 (one window, never the full screen)
belongs to the capture step that wrote the file.
"""
import hashlib
import os
import stat
import struct
import uuid
from pathlib import Path

MAX_BYTES = 10 * 1024 * 1024      # Telegram sendPhoto limit
MAX_SIDE_SUM = 10000              # Telegram: width + height must not exceed 10000
MAX_RATIO = 20                    # Telegram: the ratio of width and height must be at most 20
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
EXTENSIONS = {"png": "png", "jpeg": "jpg"}
ATTACHMENTS_DIR = "attachments"
# JPEG start-of-frame markers that carry the image size (not DHT C4, JPG C8, DAC CC).
_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
_STANDALONE = {0x01} | set(range(0xD0, 0xD9))  # TEM, RSTn, SOI: no length field


class ImageError(ValueError):
    """A refused image: the message names the rule and the limit."""


def _png_size(data):
    if len(data) < 24 or data[12:16] != b"IHDR":
        raise ImageError("The PNG has no IHDR header, so its size can't be read.")
    return struct.unpack(">II", data[16:24])


def _jpeg_size(data):
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            raise ImageError("The JPEG is malformed (no marker at byte %d)." % i)
        marker = data[i + 1]
        if marker == 0xFF:            # fill byte before a marker
            i += 1
            continue
        if marker in _STANDALONE:
            i += 2
            continue
        if marker in (0xD9, 0xDA):    # EOI or start of scan before any frame header
            break
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if length < 2:
            raise ImageError("The JPEG is malformed (segment length %d at byte %d)." % (length, i))
        if marker in _SOF:
            if i + 9 > len(data):
                break
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        i += 2 + length
    raise ImageError("The JPEG has no frame header, so its size can't be read.")


def sniff(data):
    """{type, width, height} from the magic bytes and header; never from a file name."""
    if data.startswith(PNG_MAGIC):
        kind, (width, height) = "png", _png_size(data)
    elif data.startswith(JPEG_MAGIC):
        kind, (width, height) = "jpeg", _jpeg_size(data)
    else:
        raise ImageError("Only PNG and JPEG images can be sent (checked by content, not by file name).")
    if width < 1 or height < 1:
        raise ImageError("The image is %dx%d; both sides must be at least 1 pixel." % (width, height))
    if width + height > MAX_SIDE_SUM:
        raise ImageError("The image is %dx%d; width + height must be at most %d." % (width, height, MAX_SIDE_SUM))
    if max(width, height) > MAX_RATIO * min(width, height):
        raise ImageError("The image is %dx%d; the long side may be at most %d times the short side."
                         % (width, height, MAX_RATIO))
    return {"type": kind, "width": width, "height": height}


def _read_regular(path, limit):
    """Read a regular file without following a symlink at the last component; at most limit + 1 bytes.

    O_NONBLOCK keeps a FIFO (or device) from blocking the open; fstat then refuses anything not regular."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ImageError("The image %s can't be opened: %s." % (path, exc.strerror or exc)) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ImageError("The image %s is not a regular file." % path)
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(fd, min(1 << 20, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def check(workspace, path):
    """Check one image for message_send. Returns (data, info). Raises ImageError naming the broken rule.

    path is absolute or relative to *workspace*. After realpath it must lie inside the workspace (rule 1, Codex
    ruling I1): not elsewhere in the home, and not through a symlink that leads out."""
    if not isinstance(path, str) or not path.strip():
        raise ImageError("image must be a file path in your workspace.")
    root = os.path.realpath(str(workspace))
    candidate = path.strip()
    if not os.path.isabs(candidate):
        candidate = os.path.join(root, candidate)
    real = os.path.realpath(candidate)
    if not real.startswith(root + os.sep):
        raise ImageError("The image must be a file inside your workspace (%s); %s is not." % (root, path))
    data = _read_regular(real, MAX_BYTES)
    if not data:
        raise ImageError("The image %s is empty." % path)
    if len(data) > MAX_BYTES:
        raise ImageError("The image %s is larger than %d bytes (10 MB)." % (path, MAX_BYTES))
    info = sniff(data)
    info = dict(sha256=hashlib.sha256(data).hexdigest(), size=len(data), type=info["type"],
                width=info["width"], height=info["height"], name=os.path.basename(real))
    return data, info


def snapshot_path(home, info):
    return Path(home) / ATTACHMENTS_DIR / ("%s.%s" % (info["sha256"], EXTENSIONS[info["type"]]))


def snapshot(home, data, info):
    """Copy the checked bytes to <home>/attachments/<sha256>.<ext> (dir 0700, file 0600, temp + rename).

    An existing snapshot whose bytes still match is kept; one that doesn't is replaced."""
    target = snapshot_path(home, info)
    folder = target.parent
    folder.mkdir(mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    try:
        if hashlib.sha256(_read_regular(target, MAX_BYTES)).hexdigest() == info["sha256"]:
            return target
    except ImageError:
        pass
    tmp = folder / (".%s.%s.tmp" % (target.name, uuid.uuid4().hex))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(target))
    return target


def load_path(path, image, home=None):
    """The bytes at *path*, only if they still match the row's image record (size and sha256).

    With *home*, the path must also be that home's attachments folder (an adapter reading another home's row)."""
    expected = "%s.%s" % (image.get("sha256"), EXTENSIONS.get(image.get("type"), ""))
    if not path or Path(path).name != expected or Path(path).parent.name != ATTACHMENTS_DIR:
        raise ImageError("The image snapshot path %s does not name the row's image." % path)
    if home is not None and os.path.realpath(str(Path(path).parent)) != \
            os.path.realpath(str(Path(home) / ATTACHMENTS_DIR)):
        raise ImageError("The image snapshot %s is not in this home's attachments folder." % path)
    data = _read_regular(path, MAX_BYTES)
    if len(data) != image.get("size") or hashlib.sha256(data).hexdigest() != image.get("sha256"):
        raise ImageError("image changed after queueing (snapshot %s no longer matches sha256 %s)."
                         % (Path(path).name, image.get("sha256")))
    return data


def load(home, image):
    """load_path for this home's snapshot of *image*."""
    if image.get("type") not in EXTENSIONS:
        raise ImageError("The row's image type %r is not sendable." % image.get("type"))
    return load_path(snapshot_path(home, image), image)
