"""Bounded GEDCOM 5.5.1 parser.

This module is deliberately independent of MCP and Gramps.  It parses the
line-oriented GEDCOM structure into a small tree, decodes the encodings used
by GEDCOM 5.5.1 (UTF-8, UTF-16, ANSEL, ASCII and ANSI), and exposes helpers
for the date, name, and place values needed by the diff/merge workflow.

The parser is bounded: callers must provide record, line-length, and depth
limits, and every malformed construct raises :class:`GedcomError` instead of
being silently repaired.  Recoverable problems are reported as
:class:`GedcomWarning` entries on the returned document.
"""

from __future__ import annotations

import codecs
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Iterator

DEFAULT_MAX_RECORDS = 100_000
DEFAULT_MAX_LINE_LENGTH = 1024 * 1024
DEFAULT_MAX_DEPTH = 100
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_WARNINGS = 1_000
# Recursive helpers (continuation merging, descendant walks, structure
# preservation) are bounded independently of caller-supplied limits so a
# very large ``max_depth`` cannot trigger ``RecursionError``.
MAX_SAFE_DEPTH = 500

_XREF_RE = re.compile(r"^@([^@\s]+)@$")
_POINTER_RE = re.compile(r"^@([^@#][^@]*)@$")
_CALENDAR_RE = re.compile(r"^@#D([^@]+)@\s*", re.IGNORECASE)
_LEVEL_RE = re.compile(r"^(\d+) (.*)$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_]+$")
_VERSION_RE = re.compile(r"^(\d+)(?:\.(\d+))?")
_VOID_XREF = "VOID"
_VOID_POINTER = "@VOID@"
_STRICT_XREF_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class GedcomError(ValueError):
    """A fatal GEDCOM parse error."""


@dataclass(frozen=True, slots=True)
class GedcomWarning:
    """A non-fatal problem found while parsing."""

    message: str
    line: int | None = None
    tag: str | None = None


@dataclass(frozen=True, slots=True)
class GedcomLine:
    """One parsed GEDCOM line: ``LEVEL [XREF] TAG [VALUE]``."""

    level: int
    xref: str | None
    tag: str
    value: str
    line_number: int


@dataclass(slots=True)
class GedcomNode:
    """A GEDCOM line plus its children."""

    line: GedcomLine
    children: list["GedcomNode"] = field(default_factory=list)

    @property
    def level(self) -> int:
        return self.line.level

    @property
    def xref(self) -> str | None:
        return self.line.xref

    @property
    def tag(self) -> str:
        return self.line.tag

    @property
    def value(self) -> str:
        """Return the value with GEDCOM ``@@`` escapes resolved."""

        return self.line.value.replace("@@", "@")

    @property
    def raw_value(self) -> str:
        """Return the value exactly as written, including ``@@`` escapes."""

        return self.line.value

    @property
    def line_number(self) -> int:
        return self.line.line_number

    def child(self, tag: str) -> "GedcomNode | None":
        return child(self, tag)

    def children_with_tag(self, tag: str) -> list["GedcomNode"]:
        return children(self, tag)

    def iter_tag(self, tag: str | None = None) -> Iterator["GedcomNode"]:
        return iter_tag(self, tag)

    def pointer(self) -> str | None:
        return pointer(self.line.value)


@dataclass(slots=True)
class GedcomDate:
    """A parsed GEDCOM date value.

    ``year`` is stored as a positive number; ``bc`` records B.C. dates.  Use
    :meth:`as_gramps` for the signed-year Gramps representation.
    """

    original: str
    modifier: str = "none"
    quality: str = "normal"
    calendar: str = "gregorian"
    day: int | None = None
    month: int | None = None
    year: int | None = None
    day2: int | None = None
    month2: int | None = None
    year2: int | None = None
    dual_year: int | None = None
    bc: bool = False
    text: str | None = None
    valid: bool = True

    @property
    def signed_year(self) -> int | None:
        if self.year is None:
            return None
        return -self.year if self.bc else self.year

    def as_gramps(self) -> dict[str, Any]:
        """Return a Gramps ``Date`` dictionary."""

        if not self.valid or self.modifier == "text":
            return {
                "_class": "Date",
                "modifier": 6,
                "quality": 0,
                "calendar": 0,
                "dateval": [0, 0, 0, False],
                "text": self.text if self.text is not None else self.original,
            }
        modifier = {
            "none": 0,
            "before": 1,
            "after": 2,
            "about": 3,
            "range": 4,
            "span": 5,
            "from": 7,
            "to": 8,
        }.get(self.modifier, 0)
        quality = {"normal": 0, "estimated": 1, "calculated": 2}.get(
            self.quality, 0
        )
        calendar = {
            "gregorian": 0,
            "julian": 1,
            "hebrew": 2,
            "french": 3,
            "roman": 0,
        }.get(self.calendar, 0)
        slash = self.dual_year is not None
        dateval: list[Any] = [
            self.day or 0,
            self.month or 0,
            self.signed_year or 0,
            slash,
        ]
        if self.modifier in {"range", "span"}:
            dateval.extend(
                [
                    self.day2 or 0,
                    self.month2 or 0,
                    (-self.year2 if self.bc else self.year2) or 0
                    if self.year2 is not None
                    else 0,
                    False,
                ]
            )
        result: dict[str, Any] = {
            "_class": "Date",
            "calendar": calendar,
            "dateval": dateval,
            "modifier": modifier,
            "quality": quality,
        }
        if self.text:
            result["text"] = self.text
        if self.calendar == "roman":
            result["text"] = self.original
        return result


@dataclass(frozen=True, slots=True)
class GedcomName:
    """Parsed pieces of a GEDCOM ``NAME`` value."""

    value: str
    given: str = ""
    surname: str = ""
    suffix: str = ""
    prefix: str = ""
    nickname: str = ""
    surname_prefix: str = ""
    name_type: str = ""

    def as_gramps(self) -> dict[str, Any]:
        surname: dict[str, Any] = {"_class": "Surname", "surname": self.surname}
        if self.surname_prefix:
            surname["prefix"] = self.surname_prefix
        name: dict[str, Any] = {
            "_class": "Name",
            "first_name": self.given,
            "surname_list": [surname] if self.surname or self.surname_prefix else [],
        }
        if self.suffix:
            name["suffix"] = self.suffix
        if self.prefix:
            name["title"] = self.prefix
        if self.nickname:
            name["nick"] = self.nickname
        if self.name_type:
            name["type"] = self.name_type
        return name


@dataclass(frozen=True, slots=True)
class GedcomPlace:
    """Parsed ``PLAC`` node including form, coordinates, notes, citations."""

    name: str
    form: str = ""
    lat: str | None = None
    long: str | None = None
    notes: tuple[str, ...] = ()
    citations: tuple[str, ...] = ()

    def hierarchy(self) -> list[str]:
        return [part.strip() for part in self.name.split(",") if part.strip()]


@dataclass(slots=True)
class GedcomDocument:
    """A parsed GEDCOM stream."""

    header: GedcomNode | None
    records: list[GedcomNode]
    trailer: bool
    encoding: str
    version: str | None
    warnings: list[GedcomWarning]
    line_count: int
    version_major: int = 5
    version_minor: int = 5
    extension_tags: dict[str, str] = field(default_factory=dict)

    @property
    def by_xref(self) -> dict[str, GedcomNode]:
        return {
            record.xref: record
            for record in self.records
            if record.xref is not None
        }

    def record(self, xref: str) -> GedcomNode | None:
        return self.by_xref.get(xref)

    def records_by_tag(self, tag: str) -> list[GedcomNode]:
        return [record for record in self.records if record.tag == tag]


# ---------------------------------------------------------------------------
# ANSEL decoding


# Single-byte ANSEL assignments from the GEDCOM 5.5.1 / ANSEL tables.
_ANSEL_ONE_BYTE = {
    0xA1: "Ł",
    0xA2: "Ø",
    0xA3: "Đ",
    0xA4: "Þ",
    0xA5: "Æ",
    0xA6: "Œ",
    0xA7: "ʹ",
    0xA8: "·",
    0xA9: "♭",
    0xAA: "®",
    0xAB: "±",
    0xAC: "Ơ",
    0xAD: "Ư",
    0xAE: "ʼ",
    0xB0: "ʻ",
    0xB1: "ł",
    0xB2: "ø",
    0xB3: "đ",
    0xB4: "þ",
    0xB5: "æ",
    0xB6: "œ",
    0xB7: "ʺ",
    0xB8: "ı",
    0xB9: "£",
    0xBA: "ð",
    0xBC: "ơ",
    0xBD: "ư",
    0xBE: "□",
    0xBF: "■",
    0xC0: "°",
    0xC1: "ℓ",
    0xC2: "℗",
    0xC3: "©",
    0xC4: "♯",
    0xC5: "¿",
    0xC6: "¡",
    0xC7: "ß",
    0xC8: "€",
    0xCD: "e",
    0xCE: "o",
    0xCF: "ß",
}

# ANSEL non-spacing marks precede the base letter; Unicode combining marks
# follow it.  The decoder reorders them below.
_ANSEL_COMBINERS = {
    0xE0: "̉",
    0xE1: "̀",
    0xE2: "́",
    0xE3: "̂",
    0xE4: "̃",
    0xE5: "̄",
    0xE6: "̆",
    0xE7: "̇",
    0xE8: "̈",
    0xE9: "̌",
    0xEA: "̊",
    0xEB: "︠",
    0xEC: "︡",
    0xED: "̕",
    0xEE: "̋",
    0xEF: "̐",
    0xF0: "̧",
    0xF1: "̨",
    0xF2: "̣",
    0xF3: "̤",
    0xF4: "̥",
    0xF5: "̳",
    0xF6: "̲",
    0xF7: "̦",
    0xF8: "̜",
    0xF9: "̮",
    0xFA: "︢",
    0xFB: "︣",
    0xFC: "̸",
    0xFE: "̓",
}
_ANSEL_DIRECT = {0x8D: "‍", 0x8E: "‌"}
_ANSEL_ASCII = set(range(32, 127)) | {10, 13, 27, 29, 30, 31}


def _decode_ansel(data: bytes) -> str:
    out: list[str] = []
    index = 0
    while index < len(data):
        byte = data[index]
        if byte < 128:
            out.append(chr(byte) if byte in _ANSEL_ASCII else " ")
            index += 1
            continue
        if byte in _ANSEL_DIRECT:
            out.append(_ANSEL_DIRECT[byte])
            index += 1
            continue
        if byte in _ANSEL_COMBINERS:
            marks = [_ANSEL_COMBINERS[byte]]
            index += 1
            while index < len(data) and data[index] in _ANSEL_COMBINERS:
                marks.append(_ANSEL_COMBINERS[data[index]])
                index += 1
            if index < len(data):
                base_byte = data[index]
                if base_byte < 128 and base_byte in _ANSEL_ASCII:
                    base = chr(base_byte)
                elif base_byte in _ANSEL_ONE_BYTE:
                    base = _ANSEL_ONE_BYTE[base_byte]
                else:
                    base = ""
                if base:
                    index += 1
                    out.append(
                        unicodedata.normalize("NFC", base + "".join(marks))
                    )
                    continue
            # A combining mark with no valid base letter: preserve it rather
            # than dropping data.
            out.extend(marks)
            continue
        if byte in _ANSEL_ONE_BYTE:
            out.append(_ANSEL_ONE_BYTE[byte])
            index += 1
            continue
        out.append("�")
        index += 1
    return unicodedata.normalize("NFC", "".join(out))


def _scan_header_fields(text: str) -> tuple[bool, str | None, str | None]:
    """Scan a decoded probe for ``HEAD``'s direct ``CHAR``/``GEDC.VERS``.

    The scan is deliberately structural: a ``NOTE`` or other record cannot
    spoof the encoding/version by containing text that looks like a header.
    """

    charset: str | None = None
    version: str | None = None
    saw_head = False
    in_head = False
    in_gedc = False
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    for raw in normalized.split("\n"):
        if not raw.strip():
            continue
        parts = raw.split(" ", 2)
        if not parts[0].isdigit():
            continue
        try:
            level = int(parts[0])
        except ValueError:
            continue
        if level == 0:
            if len(parts) >= 2 and parts[1].upper() == "HEAD" and not saw_head:
                saw_head = True
                in_head = True
                in_gedc = False
            elif saw_head:
                in_head = False
            continue
        if not in_head or len(parts) < 2:
            continue
        rest = " ".join(parts[1:])
        if rest.startswith("@"):
            space = rest.find(" ")
            if space == -1:
                continue
            rest = rest[space + 1 :]
        tag_value = rest.split(" ", 1)
        tag = tag_value[0].upper()
        value = tag_value[1].strip() if len(tag_value) == 2 else ""
        if level == 1:
            in_gedc = tag == "GEDC"
            if tag == "CHAR" and value and charset is None:
                charset = value
        elif level == 2 and in_gedc and tag == "VERS" and value:
            if version is None:
                version = value
    return saw_head, charset, version


def _probe_header(data: bytes) -> tuple[str | None, str | None]:
    probe = data[:8192]
    for encoding in ("utf-8", "utf-16-le", "utf-16-be"):
        try:
            text = probe.decode(encoding, errors="ignore")
        except (UnicodeDecodeError, LookupError):
            continue
        saw_head, charset, version = _scan_header_fields(text)
        if saw_head:
            return charset, version
    return None, None


def _declared_charset(data: bytes) -> str | None:
    """Best-effort direct ``HEAD.CHAR`` lookup before the real decode.

    Only the first 8 KiB are probed.  A ``CHAR`` line that appears later is
    still honored by the parser's post-decode mismatch checks when the actual
    bytes make the encoding unambiguous, but it cannot influence the initial
    decode decision.
    """

    return _probe_header(data)[0]


def _declared_version(data: bytes) -> str | None:
    """Best-effort ``HEAD.GEDC.VERS`` lookup before the real decode."""

    return _probe_header(data)[1]


def _version_parts(version: str | None) -> tuple[int, int]:
    if not version:
        return 5, 5
    match = _VERSION_RE.match(version.strip())
    if match is None:
        return 5, 5
    major = _decimal_int(match.group(1))
    minor = _decimal_int(match.group(2) or "0")
    if major is None or minor is None:
        return 5, 5
    return major, minor


def _guess_utf16_encoding(data: bytes) -> str:
    """Guess BOM-less UTF-16 endianness from the GEDCOM ``0 HEAD`` prefix."""

    if data.startswith(b"0\x00"):
        return "utf-16-le"
    if data.startswith(b"\x000"):
        return "utf-16-be"
    even_nuls = data[0::2].count(0)
    odd_nuls = data[1::2].count(0)
    return "utf-16-le" if odd_nuls >= even_nuls else "utf-16-be"


def _looks_like_utf16(data: bytes) -> bool:
    if data.startswith(
        (
            codecs.BOM_UTF16_LE,
            codecs.BOM_UTF16_BE,
            codecs.BOM_UTF32_LE,
            codecs.BOM_UTF32_BE,
        )
    ):
        return True
    sample = data[:512]
    if not sample:
        return False
    return sample.count(0) * 5 >= len(sample)


def decode_gedcom(data: bytes) -> tuple[str, str]:
    """Decode GEDCOM bytes, returning ``(text, encoding)``.

    BOMs win over ``CHAR``.  Without a BOM, UTF-8 is attempted first unless
    the header explicitly declares ANSEL/ANSI/ASCII.  ANSEL is used as the
    final fallback because its high bytes are not valid UTF-8.

    The function is total for byte strings: unsupported containers (UTF-32)
    and malformed BOM-labelled UTF-16 raise :class:`GedcomError` rather than
    leaking :class:`UnicodeDecodeError`.
    """

    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise GedcomError("UTF-32 GEDCOM input is not supported")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return data.decode("utf-16"), "UTF-16"
        except UnicodeDecodeError as exc:
            raise GedcomError(f"Invalid UTF-16 GEDCOM input: {exc}") from exc
    if data.startswith(codecs.BOM_UTF8):
        try:
            return data.decode("utf-8-sig"), "UTF-8"
        except UnicodeDecodeError as exc:
            raise GedcomError(f"Invalid UTF-8 GEDCOM input: {exc}") from exc

    declared = (_declared_charset(data) or "").strip().upper()
    if declared == "ANSEL":
        ansel_text = _decode_ansel(data)
        if any(byte >= 128 for byte in data):
            try:
                utf8_text = data.decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                # Valid multi-byte UTF-8 is a strong signal that the CHAR
                # declaration is wrong.  Report it as UTF-8 so the caller can
                # emit the mismatch warning.
                if utf8_text != ansel_text:
                    return utf8_text, "UTF-8"
        return ansel_text, "ANSEL"
    if declared in {"UTF-16", "UTF-16LE", "UTF-16BE", "UNICODE"}:
        if declared == "UTF-16BE":
            encoding = "utf-16-be"
        elif declared == "UTF-16LE":
            encoding = "utf-16-le"
        else:
            encoding = _guess_utf16_encoding(data)
        try:
            return data.decode(encoding), "UTF-16"
        except UnicodeDecodeError:
            pass
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        if declared == "ASCII":
            return data.decode("ascii", errors="replace"), "ASCII"
        if declared == "ANSI":
            return data.decode("cp1252", errors="replace"), "ANSI"
        return _decode_ansel(data), "ANSEL"
    if declared == "ASCII":
        if any(byte >= 128 for byte in data):
            return text, "UTF-8"
        return text, "ASCII"
    if declared == "ANSI":
        if any(byte >= 128 for byte in data):
            return text, "UTF-8"
        return text, "ANSI"
    return text, "UTF-8"


# ---------------------------------------------------------------------------
# Line and tree parsing


def parse_lines(text: str) -> Iterator[GedcomLine]:
    """Yield :class:`GedcomLine` objects from GEDCOM text."""

    # GEDCOM line boundaries are CR, LF, or CRLF only.  ``str.splitlines``
    # also splits on VT, FF, FS/GS/RS, NEL, and Unicode line/paragraph
    # separators, which would let a value inject new GEDCOM structures.
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for line_number, raw in enumerate(normalized.split("\n"), start=1):
        if not raw.strip():
            continue
        match = _LEVEL_RE.match(raw)
        if match is None:
            raise GedcomError(
                f"Line {line_number}: expected 'LEVEL [XREF] TAG [VALUE]'"
            )
        try:
            level = int(match.group(1))
        except ValueError as exc:
            raise GedcomError(
                f"Line {line_number}: invalid level {match.group(1)!r}"
            ) from exc
        rest = match.group(2)
        xref: str | None = None
        if rest.startswith("@"):
            space = rest.find(" ")
            if space == -1:
                raise GedcomError(f"Line {line_number}: XREF is missing a tag")
            candidate = rest[:space]
            if not _XREF_RE.fullmatch(candidate):
                raise GedcomError(f"Line {line_number}: malformed XREF {candidate!r}")
            xref = candidate[1:-1]
            rest = rest[space + 1 :]
        space = rest.find(" ")
        if space == -1:
            tag, value = rest, ""
        else:
            tag, value = rest[:space], rest[space + 1 :]
        if not tag or not _TAG_RE.fullmatch(tag):
            raise GedcomError(f"Line {line_number}: invalid tag {tag!r}")
        yield GedcomLine(
            level=level,
            xref=xref,
            tag=tag.upper(),
            value=value,
            line_number=line_number,
        )


def _merge_continuations(node: GedcomNode, *, merge_conc: bool = True) -> None:
    kept: list[GedcomNode] = []
    for child_node in node.children:
        _merge_continuations(child_node, merge_conc=merge_conc)
        if child_node.tag == "CONC" and merge_conc:
            node.line = replace(
                node.line, value=node.line.value + child_node.line.value
            )
        elif child_node.tag == "CONT":
            node.line = replace(
                node.line, value=node.line.value + "\n" + child_node.line.value
            )
        else:
            kept.append(child_node)
    node.children = kept


def child(node: GedcomNode, tag: str) -> GedcomNode | None:
    """Return the first direct child with ``tag``."""

    tag = tag.upper()
    for item in node.children:
        if item.tag == tag:
            return item
    return None


def children(node: GedcomNode, tag: str) -> list[GedcomNode]:
    """Return all direct children with ``tag``."""

    tag = tag.upper()
    return [item for item in node.children if item.tag == tag]


def iter_tag(node: GedcomNode, tag: str | None = None) -> Iterator[GedcomNode]:
    """Yield descendants (not ``node`` itself), optionally filtered by tag."""

    wanted = tag.upper() if tag else None
    for item in node.children:
        if wanted is None or item.tag == wanted:
            yield item
        yield from iter_tag(item, tag)


def pointer(value: str) -> str | None:
    """Return the XREF target of an unescaped pointer value, or ``None``.

    ``@@`` is the GEDCOM escape for a literal at-sign, so a value containing
    it is text, not a pointer.
    """

    if "@@" in value:
        return None
    match = _POINTER_RE.fullmatch(value.strip())
    return match.group(1) if match else None


def is_void_pointer(value: str) -> bool:
    """Return ``True`` for the GEDCOM 7 ``@VOID@`` null pointer."""

    return value.strip() == _VOID_POINTER


def _header_version(header: GedcomNode | None) -> str | None:
    if header is None:
        return None
    gedc = child(header, "GEDC")
    if gedc is None:
        return None
    vers = child(gedc, "VERS")
    return vers.value.strip() if vers is not None else None


def _header_extension_tags(header: GedcomNode | None) -> dict[str, str]:
    """Read ``HEAD.SCHMA.TAG`` extension tag URIs without fetching them."""

    if header is None:
        return {}
    schma = child(header, "SCHMA")
    if schma is None:
        return {}
    extensions: dict[str, str] = {}
    for tag_node in children(schma, "TAG"):
        parts = tag_node.value.split(None, 1)
        if len(parts) == 2 and parts[0]:
            extensions[parts[0]] = parts[1].strip()
    return extensions


def parse_gedcom(
    data: bytes,
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
    max_line_length: int = DEFAULT_MAX_LINE_LENGTH,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_warnings: int = DEFAULT_MAX_WARNINGS,
) -> GedcomDocument:
    """Parse a bounded GEDCOM 5.5.1 or GEDCOM 7.0 byte stream.

    GEDCOM 7.0 support is deliberately bounded: unknown structures are
    preserved and reported rather than silently discarded.  Version 7 input
    must be UTF-8; there is no ANSEL/UTF-16 fallback for 7.x.
    """

    if len(data) > max_bytes:
        raise GedcomError(
            f"GEDCOM input is {len(data)} bytes; the limit is {max_bytes}"
        )
    early_version = _declared_version(data)
    early_major, _ = _version_parts(early_version)
    if early_major >= 7:
        if _looks_like_utf16(data):
            raise GedcomError("GEDCOM 7.x input must be UTF-8, not UTF-16/UTF-32")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise GedcomError(
                f"GEDCOM {early_version} input must be UTF-8: {exc}"
            ) from exc
        encoding = "UTF-8"
    else:
        text, encoding = decode_gedcom(data)
    warnings: list[GedcomWarning] = []

    def warn(message: str, line: int | None = None, tag: str | None = None) -> None:
        if len(warnings) < max_warnings:
            warnings.append(GedcomWarning(message=message, line=line, tag=tag))

    records: list[GedcomNode] = []
    stack: list[GedcomNode] = []
    defined: set[str] = set()
    line_count = 0
    effective_max_depth = min(max_depth, MAX_SAFE_DEPTH)

    for parsed in parse_lines(text):
        line_count += 1
        line_length = len(str(parsed.level)) + 1 + len(parsed.tag)
        if parsed.xref is not None:
            line_length += len(parsed.xref) + 3
        if parsed.value:
            line_length += 1 + len(parsed.value)
        if line_length > max_line_length:
            raise GedcomError(
                f"Line {parsed.line_number}: exceeds {max_line_length} characters"
            )
        if parsed.level > effective_max_depth:
            raise GedcomError(
                f"Line {parsed.line_number}: nesting depth {parsed.level} "
                f"exceeds {effective_max_depth}"
            )
        node = GedcomNode(line=parsed)
        if parsed.level == 0:
            if len(records) >= max_records:
                raise GedcomError(
                    f"GEDCOM contains more than {max_records} records; "
                    "the limit is reached"
                )
            if parsed.xref is not None:
                if parsed.xref in defined:
                    raise GedcomError(
                        f"Line {parsed.line_number}: duplicate XREF @{parsed.xref}@"
                    )
                defined.add(parsed.xref)
            records.append(node)
            stack = [node]
            continue
        if not stack:
            raise GedcomError(
                f"Line {parsed.line_number}: level {parsed.level} record "
                "has no level-0 parent"
            )
        parent = stack[-1]
        if parsed.level > parent.level + 1:
            raise GedcomError(
                f"Line {parsed.line_number}: level jumps from {parent.level} "
                f"to {parsed.level}"
            )
        while stack and stack[-1].level >= parsed.level:
            stack.pop()
        if not stack:
            raise GedcomError(
                f"Line {parsed.line_number}: invalid level {parsed.level}"
            )
        stack[-1].children.append(node)
        stack.append(node)

    if len(records) > max_records:
        raise GedcomError(
            f"GEDCOM contains {len(records)} records; the limit is {max_records}"
        )

    header = next((record for record in records if record.tag == "HEAD"), None)
    if header is None:
        raise GedcomError("GEDCOM is missing the required HEAD record")
    if records[0] is not header:
        raise GedcomError("HEAD must be the first record")
    version = _header_version(header)
    version_major, version_minor = _version_parts(version)
    if version is None:
        warn("HEAD.GEDC.VERS is missing; assuming GEDCOM 5.5.1")
        version_major, version_minor = 5, 5
    elif version_major >= 8:
        raise GedcomError(
            f"GEDCOM {version} is not supported; export as GEDCOM 5.5.1 or 7.0"
        )
    elif version_major == 7:
        if version_minor != 0:
            warn(
                f"GEDCOM {version} is untested; parsing as GEDCOM 7.0",
                tag="GEDC",
            )
        else:
            warn("GEDCOM 7.0 input accepted with bounded support", tag="GEDC")
    elif version == "5.5":
        warn("GEDCOM 5.5 input accepted; 5.5.1 is recommended", tag="GEDC")
    elif version != "5.5.1":
        warn(f"Unrecognized GEDCOM version {version!r}; parsing as 5.5.1")

    if version_major == 7 and early_major < 7:
        # The version was not visible to the early probe (for example a very
        # large header).  Never silently fall back to ANSEL/UTF-16 for 7.x.
        # ASCII is a UTF-8 subset; the ANSEL/ANSI labels are only acceptable
        # when the underlying bytes are valid UTF-8 as well.
        if encoding in {"ASCII", "ANSI", "ANSEL"}:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise GedcomError(
                    f"GEDCOM {version} input must be UTF-8: {exc}"
                ) from exc
            encoding = "UTF-8"
        elif encoding != "UTF-8":
            raise GedcomError(
                f"GEDCOM {version} input must be UTF-8, not {encoding}"
            )

    for record in records:
        _merge_continuations(record, merge_conc=version_major < 7)

    if version_major >= 7:
        for record in records:
            for node in iter_tag(record):
                if node.tag == "CONC":
                    warn(
                        "CONC is not part of GEDCOM 7.0; preserved as a child",
                        line=node.line_number,
                        tag=node.tag,
                    )
        gedc = child(header, "GEDC")
        if gedc is not None and child(gedc, "FORM") is not None:
            warn("GEDC.FORM is not part of GEDCOM 7.0; ignored", tag="FORM")
        for record in records:
            if (
                record.xref
                and record.xref != _VOID_XREF
                and not _STRICT_XREF_RE.fullmatch(record.xref)
            ):
                warn(
                    f"XREF @{record.xref}@ uses characters outside the "
                    "GEDCOM 7.0 XREF syntax",
                    line=record.line_number,
                    tag=record.tag,
                )

    trailer = any(record.tag == "TRLR" for record in records)
    if not trailer:
        warn("GEDCOM is missing the TRLR trailer")

    declared_char = child(header, "CHAR")
    if declared_char is not None:
        declared = declared_char.value.strip().upper()
        if version_major >= 7:
            warn(
                "CHAR is not part of GEDCOM 7.0; the UTF-8 encoding is used",
                tag="CHAR",
            )
        elif declared == "ANSEL" and encoding != "ANSEL":
            warn("CHAR declares ANSEL but the input was decoded as " + encoding)
        elif declared in {"UTF-8", "UTF8"} and encoding not in {"UTF-8", "UTF-16"}:
            warn(f"CHAR declares UTF-8 but the input was decoded as {encoding}")
        elif declared in {"ASCII", "ANSI"} and encoding != declared:
            warn(
                f"CHAR declares {declared} but the input was decoded as {encoding}"
            )

    extension_tags = _header_extension_tags(header)
    for record in records:
        for node in iter_tag(record):
            target = node.pointer()
            if target is None or target == _VOID_XREF:
                continue
            if target not in defined:
                warn(
                    f"Pointer to undefined XREF @{target}@",
                    line=node.line_number,
                    tag=node.tag,
                )
    return GedcomDocument(
        header=header,
        records=records,
        trailer=trailer,
        encoding=encoding,
        version=version,
        warnings=warnings,
        line_count=line_count,
        version_major=version_major,
        version_minor=version_minor,
        extension_tags=extension_tags,
    )


# ---------------------------------------------------------------------------
# Value parsers


_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "SEPT": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
    # French Republican calendar
    "VENDEMIAIRE": 1,
    "BRUMAIRE": 2,
    "FRIMAIRE": 3,
    "NIVOSE": 4,
    "PLUVIOSE": 5,
    "VENTOSE": 6,
    "GERMINAL": 7,
    "FLOREAL": 8,
    "PRAIRIAL": 9,
    "MESSIDOR": 10,
    "THERMIDOR": 11,
    "FRUCTIDOR": 12,
    "COMPLEMENTAIRS": 13,
    # Hebrew calendar
    "TSH": 1,
    "CSH": 2,
    "KSL": 3,
    "TVT": 4,
    "SHV": 5,
    "ADR": 6,
    "ADS": 7,
    "NSN": 8,
    "IYR": 9,
    "SVN": 10,
    "TMZ": 11,
    "AAV": 12,
    "ELL": 13,
}

_MODIFIER_RE = re.compile(
    r"^(BEF|AFT|ABT|CAL|EST|INT|BET|FROM|TO)\b\.?\s*", re.IGNORECASE
)
_BC_RE = re.compile(r"\s+B\.?C\.?(?:E\.?)?\s*$", re.IGNORECASE)
_DUAL_YEAR_RE = re.compile(r"^(.*?)(\d{1,4})\s*/\s*(\d{1,4})\s*$")
_INT_PHRASE_RE = re.compile(r"^(.*?)\s*\(([^()]*)\)\s*$")


def _decimal_int(value: str) -> int | None:
    try:
        return int(value)
    except (ValueError, OverflowError):
        return None


def _days_in_month(year: int, month: int, calendar: str) -> int:
    if calendar == "french":
        return 30 if month <= 12 else 6
    if calendar == "hebrew":
        return 30
    if month == 2:
        if calendar == "julian":
            leap = year % 4 == 0
        else:
            leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        return 29 if leap else 28
    if month in {4, 6, 9, 11}:
        return 30
    return 31


def _max_day_without_year(month: int, calendar: str) -> int:
    if calendar == "french":
        return 30 if month <= 12 else 6
    if calendar == "hebrew":
        return 30
    if month == 2:
        # The year may be a leap year; February 29 is the largest valid day.
        return 29
    if month in {4, 6, 9, 11}:
        return 30
    return 31


def _valid_ymd(year: int | None, month: int | None, day: int | None, calendar: str) -> bool:
    max_month = 12 if calendar in {"gregorian", "julian"} else 13
    if month is not None and not 1 <= month <= max_month:
        return False
    if month is None:
        return day is None
    if year is None:
        if day is None:
            return True
        return 1 <= day <= _max_day_without_year(month, calendar)
    if year < 1:
        return False
    if day is None:
        return True
    return 1 <= day <= _days_in_month(year, month, calendar)


def _parse_date_components(
    value: str, calendar: str
) -> tuple[int | None, int | None, int | None, int | None, bool] | None:
    """Return (day, month, year, dual_year, bc) or ``None`` if not a date."""

    text = value.strip()
    bc = False
    if _BC_RE.search(text):
        bc = True
        text = _BC_RE.sub("", text).strip()
    dual_year: int | None = None
    dual = _DUAL_YEAR_RE.match(text)
    if dual is not None:
        prefix, first, second = dual.groups()
        parsed_first = _decimal_int(first)
        parsed_second = _decimal_int(second)
        if parsed_first is None or parsed_second is None:
            return None
        year1 = parsed_first
        year2 = parsed_second
        second_text = second.strip()
        if len(second_text) == 1 and year2 < 10:
            # A one-digit dual year is a year in the same decade, e.g.
            # 1731/2 means 1731/1732, not 1802.
            year2 = year1 // 10 * 10 + year2
            if year2 <= year1:
                year2 += 10
        elif year2 < 100:
            year2 = year1 // 100 * 100 + year2
            if year2 <= year1:
                year2 += 100
        text = f"{prefix}{year1}"
        dual_year = year2
    parts = text.split()
    day: int | None = None
    month: int | None = None
    year: int | None = None
    if len(parts) == 3 and parts[0].isdigit() and parts[2].isdigit():
        parsed_day = _decimal_int(parts[0])
        parsed_year = _decimal_int(parts[2])
        if parsed_day is None or parsed_year is None:
            return None
        day = parsed_day
        month = _MONTHS.get(parts[1].upper())
        year = parsed_year
        if month is None:
            return None
    elif len(parts) == 2 and parts[1].isdigit():
        parsed_year = _decimal_int(parts[1])
        if parsed_year is None:
            return None
        if parts[0].isdigit():
            parsed_day = _decimal_int(parts[0])
            if parsed_day is None:
                return None
            day = parsed_day
            year = parsed_year
        else:
            month = _MONTHS.get(parts[0].upper())
            year = parsed_year
            if month is None:
                return None
    elif len(parts) == 2 and parts[0].isdigit():
        parsed_day = _decimal_int(parts[0])
        if parsed_day is None:
            return None
        day = parsed_day
        month = _MONTHS.get(parts[1].upper())
        if month is None:
            return None
    elif len(parts) == 1:
        if parts[0].isdigit():
            year = _decimal_int(parts[0])
            if year is None:
                return None
        else:
            month = _MONTHS.get(parts[0].upper())
            if month is None:
                return None
    else:
        return None
    if not _valid_ymd(year, month, day, calendar):
        return None
    return day, month, year, dual_year, bc


def parse_date(value: str) -> GedcomDate:
    """Parse a GEDCOM date, falling back to a text date when invalid."""

    original = value or ""
    text = original.strip()
    if not text:
        return GedcomDate(
            original=original, modifier="text", text=original, valid=False
        )
    if text.startswith("(") and text.endswith(")"):
        return GedcomDate(
            original=original, modifier="text", text=text[1:-1], valid=True
        )

    calendar = "gregorian"
    unknown_calendar = False
    cal_match = _CALENDAR_RE.match(text)
    if cal_match:
        token = cal_match.group(1).strip().upper()
        mapped_calendar = {
            "GREGORIAN": "gregorian",
            "JULIAN": "julian",
            "HEBREW": "hebrew",
            "FRENCH R": "french",
            "FRENCH_R": "french",
            "FRENCH": "french",
            "ROMAN": "roman",
        }.get(token)
        if mapped_calendar is None:
            calendar = "unknown"
            unknown_calendar = True
        else:
            calendar = mapped_calendar
        text = text[cal_match.end() :].strip()

    modifier = "none"
    quality = "normal"
    phrase: str | None = None
    match = _MODIFIER_RE.match(text)
    if match:
        token = match.group(1).upper()
        text = text[match.end() :].strip()
        if token == "BEF":
            modifier = "before"
        elif token == "AFT":
            modifier = "after"
        elif token == "ABT":
            modifier = "about"
        elif token == "CAL":
            modifier, quality = "about", "calculated"
        elif token == "EST":
            modifier, quality = "about", "estimated"
        elif token == "INT":
            modifier, quality = "about", "estimated"
            phrase_match = _INT_PHRASE_RE.match(text)
            if phrase_match is not None:
                text = phrase_match.group(1).strip()
                phrase = phrase_match.group(2).strip()
        elif token == "BET":
            modifier = "range"
        elif token == "FROM":
            modifier = "from"
        elif token == "TO":
            modifier = "to"

    second: tuple[int | None, int | None, int | None, int | None, bool] | None = None
    if modifier == "range":
        pieces = re.split(r"\s+AND\s+", text, maxsplit=1, flags=re.IGNORECASE)
        if len(pieces) != 2:
            return GedcomDate(
                original=original,
                modifier="text",
                text=original,
                valid=False,
                calendar=calendar,
            )
        text, second_text = pieces[0].strip(), pieces[1].strip()
        second = _parse_date_components(second_text, calendar)
        if second is None:
            return GedcomDate(
                original=original,
                modifier="text",
                text=original,
                valid=False,
                calendar=calendar,
            )
    elif modifier == "from":
        pieces = re.split(r"\s+TO\s+", text, maxsplit=1, flags=re.IGNORECASE)
        if len(pieces) == 2:
            modifier = "span"
            text, second_text = pieces[0].strip(), pieces[1].strip()
            second = _parse_date_components(second_text, calendar)
            if second is None:
                return GedcomDate(
                    original=original,
                    modifier="text",
                    text=original,
                    valid=False,
                    calendar=calendar,
                )

    parsed = _parse_date_components(text, calendar)
    if parsed is None:
        return GedcomDate(
            original=original,
            modifier="text",
            text=original,
            valid=False,
            calendar=calendar,
        )
    day, month, year, dual_year, bc = parsed
    result = GedcomDate(
        original=original,
        modifier=modifier,
        quality=quality,
        calendar=calendar,
        day=day,
        month=month,
        year=year,
        dual_year=dual_year,
        bc=bc,
        text=phrase,
    )
    if unknown_calendar:
        # Keep the unrecognized escape visible instead of silently treating
        # the date as Gregorian.
        result.text = original
    if second is not None:
        result.day2, result.month2, result.year2, _, second_bc = second
        if second_bc:
            result.bc = True
    return result


def parse_name_value(value: str) -> dict[str, str]:
    """Parse ``Given /Surname/ Suffix`` into name components."""

    text = (value or "").strip()
    surname = ""
    match = re.search(r"/([^/]*)/", text)
    if match:
        surname = match.group(1).strip()
        given = text[: match.start()].strip()
        suffix = text[match.end() :].strip()
    else:
        given, suffix = text, ""
    return {
        "value": text,
        "given": given,
        "surname": surname,
        "suffix": suffix,
        "prefix": "",
        "nickname": "",
        "surname_prefix": "",
        "name_type": "",
    }


def _coordinate(value: str, *, latitude: bool) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    sign = ""
    if text[0] in "NSEW":
        hemisphere = text[0].upper()
        text = text[1:].strip()
        if hemisphere in {"S", "W"}:
            sign = "-"
        elif (latitude and hemisphere != "N") or (
            not latitude and hemisphere != "E"
        ):
            sign = ""
    try:
        number = float(text)
    except ValueError:
        return value.strip()
    if sign == "-":
        number = -abs(number)
    return f"{number:g}"


def parse_place_node(node: GedcomNode) -> GedcomPlace:
    """Parse a ``PLAC`` node and its ``FORM``/``MAP``/note/citation children."""

    form_node = child(node, "FORM")
    lat: str | None = None
    long: str | None = None
    map_node = child(node, "MAP")
    if map_node is not None:
        lati = child(map_node, "LATI")
        longi = child(map_node, "LONG")
        if lati is not None:
            lat = _coordinate(lati.value, latitude=True)
        if longi is not None:
            long = _coordinate(longi.value, latitude=False)
    notes = tuple(
        item.value for item in children(node, "NOTE") if item.pointer() is None
    )
    citations = tuple(
        target
        for item in children(node, "SOUR")
        if (target := item.pointer()) is not None
    )
    return GedcomPlace(
        name=node.value.strip(),
        form=form_node.value.strip() if form_node is not None else "",
        lat=lat,
        long=long,
        notes=notes,
        citations=citations,
    )


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_LINE_LENGTH",
    "DEFAULT_MAX_RECORDS",
    "DEFAULT_MAX_WARNINGS",
    "MAX_SAFE_DEPTH",
    "GedcomDate",
    "GedcomDocument",
    "GedcomError",
    "GedcomLine",
    "GedcomName",
    "GedcomNode",
    "GedcomPlace",
    "GedcomWarning",
    "child",
    "children",
    "decode_gedcom",
    "is_void_pointer",
    "iter_tag",
    "parse_date",
    "parse_gedcom",
    "parse_lines",
    "parse_name_value",
    "parse_place_node",
    "pointer",
]