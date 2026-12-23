"""Metadata-only helpers for GEDCOM media paths and MIME types.

GEDCOM media references are *data*, never filesystem inputs.  Nothing in this
module opens, stats, resolves, or normalizes a path for filesystem access.
The raw path is always preserved; :func:`classify_media_path` only derives a
separate comparison key and safety flags.

MIME detection uses a static table for the formats commonly found in GEDCOM
files.  It deliberately does not consult the host ``mimetypes`` database,
which can read ``/etc/mime.types`` and vary between operating systems.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

MediaReferenceKind = Literal[
    "empty",
    "relative",
    "absolute",
    "windows",
    "unc",
    "file_uri",
    "http",
    "https",
    "malformed",
]

# Common GEDCOM media formats.  Keys are lower-case extensions without a dot.
_STATIC_MIME = {
    "7z": "application/x-7z-compressed",
    "avi": "video/x-msvideo",
    "bmp": "image/bmp",
    "bz2": "application/x-bzip2",
    "csv": "text/csv",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "ged": "text/vnd.familysearch.gedcom",
    "gif": "image/gif",
    "gz": "application/gzip",
    "htm": "text/html",
    "html": "text/html",
    "ico": "image/x-icon",
    "jpe": "image/jpeg",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "json": "application/json",
    "m4a": "audio/mp4",
    "mid": "audio/midi",
    "midi": "audio/midi",
    "mkv": "video/x-matroska",
    "mov": "video/quicktime",
    "mp3": "audio/mpeg",
    "mp4": "video/mp4",
    "mpeg": "video/mpeg",
    "mpg": "video/mpeg",
    "oga": "audio/ogg",
    "ogg": "audio/ogg",
    "ogv": "video/ogg",
    "pdf": "application/pdf",
    "png": "image/png",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "rar": "application/vnd.rar",
    "rtf": "application/rtf",
    "svg": "image/svg+xml",
    "tar": "application/x-tar",
    "tif": "image/tiff",
    "tiff": "image/tiff",
    "txt": "text/plain",
    "wav": "audio/wav",
    "webm": "video/webm",
    "webp": "image/webp",
    "wma": "audio/x-ms-wma",
    "wmv": "video/x-ms-wmv",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xml": "application/xml",
    "zip": "application/zip",
}

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_URI_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")


@dataclass(frozen=True, slots=True)
class MediaPath:
    """Classification of a raw GEDCOM media reference."""

    raw: str
    kind: MediaReferenceKind
    comparison_key: str
    has_control_chars: bool = False
    has_traversal: bool = False

    @property
    def suspicious(self) -> bool:
        return self.has_control_chars or self.has_traversal

    def to_dict(self) -> dict[str, object]:
        return {
            "raw": self.raw,
            "kind": self.kind,
            "comparison_key": self.comparison_key,
            "has_control_chars": self.has_control_chars,
            "has_traversal": self.has_traversal,
            "suspicious": self.suspicious,
        }


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _has_traversal(value: str) -> bool:
    return ".." in value.replace("\\", "/").split("/")


def _comparison_key(raw: str, kind: MediaReferenceKind) -> str:
    """Return a deterministic comparison key without changing ``raw``.

    The key is intentionally *not* a filesystem path.  It normalizes slash
    direction, a ``file://`` wrapper, and drive-letter case so the same media
    reference exported by different systems can be compared.
    """

    if kind == "empty":
        return ""
    key = raw.replace("\\", "/")
    if kind == "file_uri":
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return key
        path = parsed.path or ""
        if parsed.netloc and parsed.netloc.lower() not in {"", "localhost"}:
            path = f"//{parsed.netloc}{path}"
        # file:///C:/x and C:/x should compare equal.
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        key = path or raw
    elif kind in {"http", "https"}:
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return key
        scheme = (parsed.scheme or kind).lower()
        try:
            host = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return key
        if port:
            host = f"{host}:{port}"
        key = f"{scheme}://{host}{parsed.path}"
        if parsed.query:
            key = f"{key}?{parsed.query}"
        return key
    if kind in {"windows", "unc"} and len(key) >= 2 and key[1] == ":":
        key = key[0].upper() + key[1:]
    if key.startswith("//"):
        prefix, rest = "//", key[2:]
    else:
        prefix, rest = "", key
    collapsed = posixpath.normpath(rest) if rest else ""
    if collapsed == ".":
        collapsed = ""
    return prefix + collapsed


def classify_media_path(value: str | None) -> MediaPath:
    """Classify a media reference without touching the filesystem."""

    raw = value or ""
    control = _has_control_chars(raw)
    traversal = _has_traversal(raw)
    stripped = raw.strip()
    kind: MediaReferenceKind
    if not stripped:
        kind = "empty"
    elif stripped.startswith(("\\\\", "//")):
        kind = "unc"
    elif _WINDOWS_DRIVE_RE.match(stripped):
        kind = "windows"
    elif re.match(r"^file://", stripped, re.IGNORECASE):
        kind = "file_uri"
    elif re.match(r"^https://", stripped, re.IGNORECASE):
        kind = "https"
    elif re.match(r"^http://", stripped, re.IGNORECASE):
        kind = "http"
    elif stripped.startswith("/"):
        kind = "absolute"
    else:
        scheme = _URI_SCHEME_RE.match(stripped)
        if scheme and scheme.group(1).lower() not in {"file", "http", "https"}:
            # Unknown URI schemes are not local paths; keep them as data but
            # flag them as malformed for the caller's review.
            kind = "malformed"
        elif control:
            kind = "malformed"
        else:
            kind = "relative"
    if kind in {"http", "https"}:
        try:
            parsed = urlsplit(stripped)
            if not parsed.netloc:
                kind = "malformed"
        except ValueError:
            kind = "malformed"
    return MediaPath(
        raw=raw,
        kind=kind,
        comparison_key=_comparison_key(raw, kind),
        has_control_chars=control,
        has_traversal=traversal,
    )


def _extension(path: str) -> str:
    clean = path.strip().split("?", 1)[0].split("#", 1)[0]
    if "." not in clean.rsplit("/", 1)[-1]:
        return ""
    return clean.rsplit(".", 1)[-1].lower()


def mime_for_media(path: str | None, form: str | None = None) -> str:
    """Return a deterministic MIME type for a GEDCOM media reference.

    GEDCOM 7 ``FILE.FORM`` values that contain ``/`` are MIME types and are
    used directly.  Otherwise ``FORM`` is treated as a format/extension hint.
    """

    form_value = (form or "").strip()
    if "/" in form_value:
        return form_value.lower()
    if form_value:
        key = form_value.lower().lstrip(".")
        if key in _STATIC_MIME:
            return _STATIC_MIME[key]
    ext = _extension(path or "")
    if ext in _STATIC_MIME:
        return _STATIC_MIME[ext]
    return ""


__all__ = [
    "MediaPath",
    "MediaReferenceKind",
    "classify_media_path",
    "mime_for_media",
]