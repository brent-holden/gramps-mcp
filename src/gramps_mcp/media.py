"""Media path, MIME, and checksum helpers.

The metadata helpers are pure: GEDCOM media references are *data*, never
filesystem inputs.  :func:`classify_media_path` only derives a comparison key
and safety flags, and the raw path is always preserved.  MIME detection uses
a static table rather than the host ``mimetypes`` database.

The WS9b filesystem helpers are explicitly opt-in.  ``confine_media_path``
resolves paths below a configured root (including symlinks), and the checksum
helpers only read file bytes.  Nothing in this module creates, modifies, or
deletes files.
"""

from __future__ import annotations

import errno
import hashlib
import os
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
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


# ---------------------------------------------------------------------------
# Filesystem-safe media helpers (WS9b)
#
# The metadata helpers above deliberately never touch the filesystem.  The
# helpers below are the explicitly opt-in filesystem surface used by media
# synchronization.  They never write or delete; they only confine paths and
# read bytes for checksums.


class MediaPathError(ValueError):
    """A media path escapes its configured root or cannot be read safely."""


SUPPORTED_CHECKSUM_ALGORITHMS = ("md5", "sha1", "sha256")
_DIGEST_LENGTH_ALGORITHMS = {32: "md5", 40: "sha1", 64: "sha256"}


@dataclass(frozen=True, slots=True)
class ChecksumVerification:
    """Result of comparing one file's checksum with an expected value."""

    path: str
    expected: str = ""
    actual: str = ""
    algorithm: str = ""
    status: str = "unverified"
    handle: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "match"

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "path": self.path,
            "expected": self.expected,
            "actual": self.actual,
            "algorithm": self.algorithm,
            "status": self.status,
            "ok": self.ok,
            "error": self.error,
        }


def normalize_checksum(value: Any) -> str:
    """Return a lower-case, whitespace-trimmed checksum.

    Both bare hex digests (``"ABC123"``) and algorithm-prefixed values
    (``"sha256:ABC123"``) are accepted.  The value is never interpreted as a
    filesystem path.
    """

    if value is None:
        return ""
    text = str(value).strip().lower()
    if not text:
        return ""
    if ":" in text:
        algorithm, digest = text.split(":", 1)
        return f"{algorithm.strip()}:{digest.strip()}"
    return text


def checksum_hex(value: Any) -> str:
    """Return only the hex portion of a normalized checksum."""

    normalized = normalize_checksum(value)
    return normalized.split(":", 1)[1] if ":" in normalized else normalized


def checksum_algorithm(value: Any) -> str | None:
    """Return the algorithm prefix of a checksum, if present."""

    normalized = normalize_checksum(value)
    if ":" not in normalized:
        return None
    algorithm = normalized.split(":", 1)[0]
    return algorithm or None


def checksum_matches(expected: Any, actual: Any) -> bool:
    """Compare checksums, tolerating an omitted algorithm prefix."""

    left = normalize_checksum(expected)
    right = normalize_checksum(actual)
    if not left or not right:
        return False
    if ":" in left and ":" in right:
        return left == right
    return checksum_hex(left) == checksum_hex(right)


def confine_media_path(
    root: str | os.PathLike[str],
    candidate: str | os.PathLike[str],
    *,
    must_exist: bool = False,
    max_bytes: int | None = None,
) -> Path:
    """Resolve ``candidate`` below ``root`` or raise :class:`MediaPathError`.

    Relative candidates are interpreted below ``root``.  The fully resolved
    path (symlinks included) must stay inside the fully resolved root.  The
    function never creates, removes, or modifies anything.
    """

    if root is None:
        raise MediaPathError("A configured media root is required")
    raw_root = os.fspath(root)
    if not raw_root or not str(raw_root).strip():
        raise MediaPathError("A configured media root is required")
    if str(raw_root).strip() in {".", "./"}:
        raise MediaPathError(
            "Media root must be an explicit directory, not the current directory"
        )
    raw = os.fspath(candidate)
    if not raw or "\x00" in raw:
        raise MediaPathError("Media path is empty or contains a NUL byte")
    root_path = Path(raw_root).expanduser()
    try:
        if not root_path.is_dir():
            raise MediaPathError(f"Media root is not a directory: {raw_root}")
        root_path = root_path.resolve()
    except MediaPathError:
        raise
    except (OSError, RuntimeError) as exc:
        raise MediaPathError(f"Media root cannot be resolved: {exc}") from exc
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = root_path / path
    try:
        try:
            # Strict resolution detects symlink loops on every supported
            # Python.  Missing paths are allowed when must_exist is false,
            # so fall back to non-strict resolution for ENOENT only.
            resolved = path.resolve(strict=True)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                raise
            resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise MediaPathError(f"Media path cannot be resolved: {exc}") from exc
    if resolved != root_path and root_path not in resolved.parents:
        raise MediaPathError(f"Media path escapes its configured root: {raw}")
    if must_exist and not resolved.is_file():
        raise MediaPathError(f"Media file not found: {raw}")
    if max_bytes is not None and resolved.is_file():
        size = resolved.stat().st_size
        if size > max_bytes:
            raise MediaPathError(
                f"Media file is {size} bytes; the limit is {max_bytes}"
            )
    return resolved


def file_checksum(
    path: str | os.PathLike[str],
    algorithm: str = "sha256",
    *,
    max_bytes: int | None = None,
) -> str:
    """Return ``<algorithm>:<hex>`` for a file, reading it in bounded chunks."""

    algorithm = algorithm.strip().lower()
    if (
        not algorithm
        or algorithm.startswith("shake_")
        or algorithm not in hashlib.algorithms_available
    ):
        raise ValueError(f"Unsupported checksum algorithm: {algorithm}")
    digest = hashlib.new(algorithm)
    total = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise MediaPathError(
                    f"Media file exceeds the checksum limit of {max_bytes} bytes"
                )
            digest.update(chunk)
    return f"{algorithm}:{digest.hexdigest()}"


def file_checksums(
    path: str | os.PathLike[str],
    algorithms: tuple[str, ...] = ("md5", "sha1", "sha256"),
    *,
    max_bytes: int | None = None,
) -> dict[str, str]:
    """Return several ``algorithm -> hex`` digests in one bounded pass."""

    normalized = tuple(dict.fromkeys(item.strip().lower() for item in algorithms))
    for algorithm in normalized:
        if (
            not algorithm
            or algorithm.startswith("shake_")
            or algorithm not in hashlib.algorithms_available
        ):
            raise ValueError(f"Unsupported checksum algorithm: {algorithm}")
    digests = {algorithm: hashlib.new(algorithm) for algorithm in normalized}
    total = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise MediaPathError(
                    f"Media file exceeds the checksum limit of {max_bytes} bytes"
                )
            for digest in digests.values():
                digest.update(chunk)
    return {algorithm: digest.hexdigest() for algorithm, digest in digests.items()}


def verify_media_checksum(
    path: str | os.PathLike[str],
    expected: Any,
    *,
    algorithm: str | None = None,
    handle: str = "",
    max_bytes: int | None = None,
) -> ChecksumVerification:
    """Verify one file against an expected checksum.

    A bare expected digest is checked against MD5, SHA-1, and SHA-256 so
    Gramps' historical MD5 checksums and modern SHA-256 values both work.
    An explicit ``algorithm`` (or an ``algorithm:digest`` expected value)
    restricts the comparison to one digest.
    """

    expected_normalized = normalize_checksum(expected)
    path_text = os.fspath(path)
    if not expected_normalized:
        return ChecksumVerification(
            path=path_text, expected="", status="unverified", handle=handle
        )
    candidate = Path(path)
    if not candidate.is_file():
        return ChecksumVerification(
            path=path_text,
            expected=expected_normalized,
            status="missing",
            handle=handle,
        )
    explicit = (algorithm or checksum_algorithm(expected_normalized) or "").lower()
    if explicit and explicit not in SUPPORTED_CHECKSUM_ALGORITHMS:
        return ChecksumVerification(
            path=path_text,
            expected=expected_normalized,
            algorithm=explicit,
            status="unsupported",
            handle=handle,
            error=f"Unsupported checksum algorithm: {explicit}",
        )
    inferred = ""
    if not explicit:
        inferred = _DIGEST_LENGTH_ALGORITHMS.get(
            len(checksum_hex(expected_normalized)), ""
        )
    algorithms = (
        (explicit,)
        if explicit
        else (inferred,)
        if inferred
        else SUPPORTED_CHECKSUM_ALGORITHMS
    )
    try:
        computed = file_checksums(candidate, algorithms, max_bytes=max_bytes)
    except (MediaPathError, ValueError, TypeError) as exc:
        return ChecksumVerification(
            path=path_text,
            expected=expected_normalized,
            algorithm=explicit or inferred,
            status="unreadable"
            if isinstance(exc, (MediaPathError, OSError))
            else "unsupported",
            handle=handle,
            error=str(exc),
        )
    except OSError as exc:
        return ChecksumVerification(
            path=path_text,
            expected=expected_normalized,
            algorithm=explicit or inferred,
            status="unreadable",
            handle=handle,
            error=str(exc),
        )
    actual = ""
    selected = explicit or inferred
    for name, hexdigest in computed.items():
        candidate_value = f"{name}:{hexdigest}"
        if name == selected or (not selected and not actual):
            actual = candidate_value
        if checksum_matches(expected_normalized, candidate_value):
            return ChecksumVerification(
                path=path_text,
                expected=expected_normalized,
                actual=candidate_value,
                algorithm=name,
                status="match",
                handle=handle,
            )
    if not actual and computed:
        first = next(iter(computed))
        actual = f"{first}:{computed[first]}"
    if not selected and computed:
        selected = next(iter(computed))
        actual = f"{selected}:{computed[selected]}"
    return ChecksumVerification(
        path=path_text,
        expected=expected_normalized,
        actual=actual,
        algorithm=selected,
        status="mismatch",
        handle=handle,
    )


# Short aliases used by callers and tests.
media_checksum = file_checksum
checksum_file = file_checksum
sha256_file = file_checksum


__all__ = [
    "ChecksumVerification",
    "MediaPath",
    "MediaPathError",
    "MediaReferenceKind",
    "SUPPORTED_CHECKSUM_ALGORITHMS",
    "checksum_algorithm",
    "checksum_file",
    "checksum_hex",
    "checksum_matches",
    "classify_media_path",
    "confine_media_path",
    "file_checksum",
    "file_checksums",
    "media_checksum",
    "mime_for_media",
    "normalize_checksum",
    "sha256_file",
    "verify_media_checksum",
]
