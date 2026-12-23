"""Deterministic, test-only GEDCOM 5.5.1 emitter.

This is intentionally small and spec-oriented.  It exists so offline
round-trip tests can exercise the parser/mapper without a Gramps server.  It
is *not* a production exporter and must not be imported by ``gramps_mcp``.
"""

from __future__ import annotations

from typing import Any

from gramps_mcp.tree_model import (
    CanonicalRecord,
    TreeSnapshot,
    type_string,
)

_MONTHS = [
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
]
_HEBREW_MONTHS = [
    "TSH",
    "CSH",
    "KSL",
    "TVT",
    "SHV",
    "ADR",
    "ADS",
    "NSN",
    "IYR",
    "SVN",
    "TMZ",
    "AAV",
    "ELL",
]
_FRENCH_MONTHS = [
    "VENDEMIAIRE",
    "BRUMAIRE",
    "FRIMAIRE",
    "NIVOSE",
    "PLUVIOSE",
    "VENTOSE",
    "GERMINAL",
    "FLOREAL",
    "PRAIRIAL",
    "MESSIDOR",
    "THERMIDOR",
    "FRUCTIDOR",
    "COMPLEMENTAIRS",
]
_PERSON_EVENT_TAGS = {
    "Birth": "BIRT",
    "Christening": "CHR",
    "Death": "DEAT",
    "Burial": "BURI",
    "Cremation": "CREM",
    "Adoption": "ADOP",
    "Baptism": "BAPM",
    "Bar Mitzvah": "BARM",
    "Bas Mitzvah": "BASM",
    "Blessing": "BLES",
    "Adult Christening": "CHRA",
    "Confirmation": "CONF",
    "First Communion": "FCOM",
    "Ordination": "ORDN",
    "Naturalization": "NATU",
    "Emigration": "EMIG",
    "Immigration": "IMMI",
    "Census": "CENS",
    "Probate": "PROB",
    "Will": "WILL",
    "Graduation": "GRAD",
    "Retirement": "RETI",
    "Event": "EVEN",
    "Occupation": "OCCU",
    "Religion": "RELI",
    "Education": "EDUC",
    "Nationality": "NATI",
    "Caste": "CAST",
    "Property": "PROP",
    "Title": "TITL",
    "Physical Description": "DSCR",
    "Fact": "FACT",
}
_FAMILY_EVENT_TAGS = {
    "Marriage": "MARR",
    "Divorce": "DIV",
    "Annulment": "ANUL",
    "Engagement": "ENGA",
    "Marriage Banns": "MARB",
    "Marriage Contract": "MARC",
    "Marriage License": "MARL",
    "Marriage Settlement": "MARS",
    "Divorce Filed": "DIVF",
    "Census": "CENS",
    "Event": "EVEN",
    "Fact": "FACT",
}
_ATTRIBUTE_TAGS = {
    "SSN": "SSN",
    "ID Number": "IDNO",
    "Number of Children": "NCHI",
    "Number of Marriages": "NMR",
    "Address": "ADDR",
    "Phone": "PHON",
    "E-mail": "EMAIL",
    "Web": "WWW",
    "Religion": "RELI",
    "Temple": "TEMP",
    "Status": "STAT",
    "Age": "AGE",
    "Agency": "AGNC",
    "Cause": "CAUS",
}
_MIME_EXTENSIONS = {
    "application/gzip": "gz",
    "application/json": "json",
    "application/msword": "doc",
    "application/pdf": "pdf",
    "application/rtf": "rtf",
    "application/x-7z-compressed": "7z",
    "application/x-tar": "tar",
    "application/zip": "zip",
    "audio/midi": "mid",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "image/bmp": "bmp",
    "image/gif": "gif",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/svg+xml": "svg",
    "image/tiff": "tif",
    "image/webp": "webp",
    "text/csv": "csv",
    "text/html": "html",
    "text/plain": "txt",
    "text/vnd.familysearch.gedcom": "ged",
    "video/mp4": "mp4",
    "video/mpeg": "mpg",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "video/x-msvideo": "avi",
}


def _escape(value: str) -> str:
    return (value or "").replace("@", "@@")


def _chunks(value: str, limit: int = 180) -> list[str]:
    if value == "":
        return [""]
    return [value[index : index + limit] for index in range(0, len(value), limit)]


def _tagged(level: int, tag: str, value: str) -> str:
    if value == "":
        return f"{level} {tag}"
    return f"{level} {tag} {_escape(value)}"


def _lines_for_value(level: int, tag: str, value: str) -> list[str]:
    """Emit a value, using CONC/CONT so long and multiline values survive."""

    lines: list[str] = []
    normalized = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    logical = normalized.split("\n")
    first = True
    for line_index, logical_line in enumerate(logical):
        chunks = _chunks(logical_line)
        for chunk_index, chunk in enumerate(chunks):
            if first:
                lines.append(_tagged(level, tag, chunk))
                first = False
            elif line_index > 0 and chunk_index == 0:
                lines.append(_tagged(level + 1, "CONT", chunk))
            else:
                lines.append(_tagged(level + 1, "CONC", chunk))
    if not lines:
        lines.append(f"{level} {tag}")
    return lines


def _name_value(name: dict[str, Any]) -> str:
    first = str(name.get("first_name") or "")
    surnames = [
        item
        for item in name.get("surname_list") or []
        if isinstance(item, dict) and item.get("surname")
    ]
    surname = str(surnames[0].get("surname") or "") if surnames else ""
    suffix = str(name.get("suffix") or "")
    value = f"{first} /{surname}/".strip() if surname else first
    if suffix:
        value = f"{value} {suffix}".strip()
    return value


def _emit_name(level: int, name: dict[str, Any]) -> list[str]:
    lines = _lines_for_value(level, "NAME", _name_value(name))
    mapping = (
        ("NPFX", "title"),
        ("GIVN", "first_name"),
        ("NICK", "nick"),
        ("NSFX", "suffix"),
    )
    for tag, field_name in mapping:
        value = str(name.get(field_name) or "")
        if value:
            lines.extend(_lines_for_value(level + 1, tag, value))
    surnames = [
        item for item in name.get("surname_list") or [] if isinstance(item, dict)
    ]
    if surnames:
        surname = str(surnames[0].get("surname") or "")
        prefix = str(surnames[0].get("prefix") or "")
        if prefix:
            lines.extend(_lines_for_value(level + 1, "SPFX", prefix))
        if surname:
            lines.extend(_lines_for_value(level + 1, "SURN", surname))
    name_type = str(name.get("type") or "")
    if name_type:
        reverse = {
            "Birth Name": "birth",
            "Also Known As": "aka",
            "Married Name": "married",
        }
        lines.extend(
            _lines_for_value(
                level + 1, "TYPE", reverse.get(name_type, name_type)
            )
        )
    return lines


def _date_text(date: dict[str, Any] | None) -> str:
    if not isinstance(date, dict):
        return ""
    modifier = int(date.get("modifier") or 0)
    text = str(date.get("text") or "")
    dateval = date.get("dateval")
    if modifier == 6 or not isinstance(dateval, list) or len(dateval) < 4:
        return f"({text})" if text else ""
    if text.lstrip().upper().startswith("@#D"):
        # Unknown/Roman calendar fallback keeps the original escape in the
        # date text; emit it verbatim so it is not silently lost.
        return text
    calendar = int(date.get("calendar") or 0)
    quality = int(date.get("quality") or 0)
    if calendar == 1:
        prefix = "@#DJULIAN@ "
    elif calendar == 2:
        prefix = "@#DHEBREW@ "
    elif calendar == 3:
        prefix = "@#DFRENCH R@ "
    else:
        prefix = ""

    def part(values: list[Any]) -> str:
        day, month, year = (values[0], values[1], values[2])
        slash = bool(values[3]) if len(values) > 3 else False
        pieces: list[str] = []
        if day:
            pieces.append(str(int(day)))
        if month:
            month_int = int(month)
            if calendar == 2 and 1 <= month_int <= len(_HEBREW_MONTHS):
                pieces.append(_HEBREW_MONTHS[month_int - 1])
            elif calendar == 3 and 1 <= month_int <= len(_FRENCH_MONTHS):
                pieces.append(_FRENCH_MONTHS[month_int - 1])
            elif 1 <= month_int <= 12:
                pieces.append(_MONTHS[month_int - 1])
            else:
                pieces.append(str(month_int))
        if year:
            year_int = int(year)
            if year_int < 0:
                pieces.append(str(abs(year_int)))
                pieces.append("B.C.")
            else:
                pieces.append(str(year_int))
                if slash:
                    pieces[-1] = f"{pieces[-1]}/{(year_int + 1) % 100:02d}"
        return " ".join(pieces)

    first = part(list(dateval[:4]))
    if modifier in {4, 5} and len(dateval) >= 8:
        second = part(list(dateval[4:8]))
    else:
        second = ""
    if modifier == 1:
        body = f"BEF {first}"
    elif modifier == 2:
        body = f"AFT {first}"
    elif modifier == 3:
        keyword = "CAL" if quality == 2 else "EST" if quality == 1 else "ABT"
        body = f"{keyword} {first}"
        if text:
            body = f"INT {first} ({text})"
    elif modifier == 4:
        body = f"BET {first} AND {second}"
    elif modifier == 5:
        body = f"FROM {first} TO {second}"
    elif modifier == 7:
        body = f"FROM {first}"
    elif modifier == 8:
        body = f"TO {first}"
    else:
        body = first
    return f"{prefix}{body}".strip()


class _Emitter:
    def __init__(self, snapshot: TreeSnapshot) -> None:
        self.snapshot = snapshot
        self.xrefs: dict[str, str] = {}
        counters: dict[str, int] = {}
        prefixes = {
            "person": "I",
            "family": "F",
            "source": "S",
            "note": "N",
            "media": "O",
            "repository": "R",
        }
        for key in sorted(snapshot.records):
            record = snapshot.records[key]
            prefix = prefixes.get(record.object_type)
            if prefix is None:
                continue
            counters[prefix] = counters.get(prefix, 0) + 1
            self.xrefs[key] = f"{prefix}{counters[prefix]}"

    def xref(self, key: str) -> str | None:
        return self.xrefs.get(key)

    def pointer(self, key: str) -> str | None:
        xref = self.xref(key)
        return f"@{xref}@" if xref else None

    def emit(self) -> list[str]:
        lines = [
            "0 HEAD",
            "1 SOUR GRAMPS_MCP_TEST",
            "2 NAME Gramps MCP test-only emitter",
            "1 GEDC",
            "2 VERS 5.5.1",
            "2 FORM LINEAGE-LINKED",
            "1 CHAR UTF-8",
            "1 NOTE SYNTHETIC TEST DATA - NO REAL PEOPLE",
        ]
        for key in sorted(self.snapshot.records):
            record = self.snapshot.records[key]
            if record.object_type == "person":
                lines.extend(self.person(record))
            elif record.object_type == "family":
                lines.extend(self.family(record))
            elif record.object_type == "source":
                lines.extend(self.source(record))
            elif record.object_type == "note":
                lines.extend(self.note(record))
            elif record.object_type == "media":
                lines.extend(self.media(record))
            elif record.object_type == "repository":
                lines.extend(self.repository(record))
        lines.append("0 TRLR")
        return lines

    def _refs(self, record: CanonicalRecord, field_name: str) -> list[str]:
        return [
            key
            for key in record.refs.get(field_name) or []
            if key in self.snapshot.records
        ]

    def _notes(self, record: CanonicalRecord, level: int) -> list[str]:
        lines: list[str] = []
        for key in self._refs(record, "note_list"):
            pointer = self.pointer(key)
            if pointer:
                lines.append(f"{level} NOTE {pointer}")
        return lines

    def _citations(self, record: CanonicalRecord, level: int) -> list[str]:
        lines: list[str] = []
        for key in self._refs(record, "citation_list"):
            citation = self.snapshot.records.get(key)
            if citation is None:
                continue
            source_keys = self._refs(citation, "source_handle")
            pointer = self.pointer(source_keys[0]) if source_keys else None
            if pointer is None:
                continue
            lines.append(f"{level} SOUR {pointer}")
            if citation.private:
                lines.append(f"{level + 1} _PRIV Y")
            page = str(citation.data.get("page") or "")
            if page:
                lines.extend(_lines_for_value(level + 1, "PAGE", page))
            if "confidence" in citation.data:
                lines.append(
                    f"{level + 1} QUAY {int(citation.data.get('confidence') or 0)}"
                )
            date_text = _date_text(citation.data.get("date"))
            if date_text:
                lines.append(f"{level + 1} DATA")
                lines.extend(_lines_for_value(level + 2, "DATE", date_text))
            lines.extend(self._notes(citation, level + 1))
            lines.extend(self._media(citation, level + 1))
        return lines

    def _media(self, record: CanonicalRecord, level: int) -> list[str]:
        lines: list[str] = []
        for key in self._refs(record, "media_list"):
            pointer = self.pointer(key)
            if pointer:
                lines.append(f"{level} OBJE {pointer}")
        return lines

    def _attributes(self, record: CanonicalRecord, level: int) -> list[str]:
        lines: list[str] = []
        for attribute in record.data.get("attribute_list") or []:
            if not isinstance(attribute, dict):
                continue
            attr_type = type_string(attribute.get("type"))
            value = str(attribute.get("value") or "")
            tag = _ATTRIBUTE_TAGS.get(attr_type)
            if tag is None and attr_type.startswith("GEDCOM:"):
                candidate = attr_type.split(":", 1)[1]
                if candidate.replace("_", "").isalnum():
                    tag = candidate
            if tag is None:
                continue
            lines.extend(_lines_for_value(level, tag, value))
        return lines

    def _event(self, record: CanonicalRecord, level: int, *, family: bool) -> list[str]:
        event_type = type_string(record.data.get("type"))
        mapping = _FAMILY_EVENT_TAGS if family else _PERSON_EVENT_TAGS
        tag = mapping.get(event_type)
        custom_type = ""
        if tag is None:
            tag = "EVEN"
            custom_type = event_type
        description = str(record.data.get("description") or "")
        lines = _lines_for_value(level, tag, description)
        if record.private:
            lines.append(f"{level + 1} _PRIV Y")
        if custom_type:
            lines.extend(_lines_for_value(level + 1, "TYPE", custom_type))
        date_text = _date_text(record.data.get("date"))
        if date_text:
            lines.extend(_lines_for_value(level + 1, "DATE", date_text))
        place_keys = self._refs(record, "place")
        if place_keys:
            place = self.snapshot.records.get(place_keys[0])
            if place is not None:
                lines.extend(self._place(place, level + 1))
        lines.extend(self._attributes(record, level + 1))
        lines.extend(self._notes(record, level + 1))
        lines.extend(self._citations(record, level + 1))
        lines.extend(self._media(record, level + 1))
        return lines

    def _place(self, place: CanonicalRecord, level: int) -> list[str]:
        title = str(place.data.get("title") or "")
        lines = _lines_for_value(level, "PLAC", title)
        if place.private:
            lines.append(f"{level + 1} _PRIV Y")
        place_type = type_string(place.data.get("place_type"))
        if place_type:
            lines.extend(_lines_for_value(level + 1, "FORM", place_type))
        lat = str(place.data.get("lat") or "")
        long = str(place.data.get("long") or "")
        if lat or long:
            lines.append(f"{level + 1} MAP")
            if lat:
                lines.extend(_lines_for_value(level + 2, "LATI", lat))
            if long:
                lines.extend(_lines_for_value(level + 2, "LONG", long))
        lines.extend(self._notes(place, level + 1))
        lines.extend(self._citations(place, level + 1))
        return lines

    def person(self, record: CanonicalRecord) -> list[str]:
        xref = self.xref(record.key)
        lines = [f"0 @{xref}@ INDI"]
        name = record.data.get("primary_name")
        if isinstance(name, dict):
            lines.extend(_emit_name(1, name))
        for alternate in record.data.get("alternate_names") or []:
            if isinstance(alternate, dict):
                lines.extend(_emit_name(1, alternate))
        gender = int(record.data.get("gender") or 0)
        sex = {0: "F", 1: "M", 2: "U", 3: "X"}.get(gender, "U")
        lines.append(f"1 SEX {sex}")
        if record.private:
            lines.append("1 _PRIV Y")
        identifiers = record.identifiers
        for tag, values in (
            ("REFN", identifiers.refn),
            ("RIN", identifiers.rin),
            ("_UID", identifiers.uid),
            ("AFN", identifiers.afn),
            ("RFN", identifiers.rfn),
        ):
            for value in values:
                lines.extend(_lines_for_value(1, tag, value))
        for key in self._refs(record, "event_ref_list"):
            event = self.snapshot.records.get(key)
            if event is not None:
                lines.extend(self._event(event, 1, family=False))
        for key in self._refs(record, "parent_family_list"):
            pointer = self.pointer(key)
            if pointer:
                lines.append(f"1 FAMC {pointer}")
        for key in self._refs(record, "family_list"):
            pointer = self.pointer(key)
            if pointer:
                lines.append(f"1 FAMS {pointer}")
        for key in self._refs(record, "person_ref_list"):
            pointer = self.pointer(key)
            if pointer:
                lines.append(f"1 ASSO {pointer}")
                metadata = record.ref_meta.get("person_ref_list", {}).get(key, {})
                rel = str(metadata.get("rel") or "")
                if rel:
                    lines.extend(_lines_for_value(2, "RELA", rel))
        lines.extend(self._attributes(record, 1))
        lines.extend(self._notes(record, 1))
        lines.extend(self._citations(record, 1))
        lines.extend(self._media(record, 1))
        return lines

    def family(self, record: CanonicalRecord) -> list[str]:
        xref = self.xref(record.key)
        lines = [f"0 @{xref}@ FAM"]
        father = self._refs(record, "father_handle")
        mother = self._refs(record, "mother_handle")
        if father:
            lines.append(f"1 HUSB {self.pointer(father[0])}")
        if mother:
            lines.append(f"1 WIFE {self.pointer(mother[0])}")
        for key in self._refs(record, "child_ref_list"):
            pointer = self.pointer(key)
            if pointer:
                lines.append(f"1 CHIL {pointer}")
        if record.private:
            lines.append("1 _PRIV Y")
        for key in self._refs(record, "event_ref_list"):
            event = self.snapshot.records.get(key)
            if event is not None:
                lines.extend(self._event(event, 1, family=True))
        lines.extend(self._attributes(record, 1))
        lines.extend(self._notes(record, 1))
        lines.extend(self._citations(record, 1))
        lines.extend(self._media(record, 1))
        return lines

    def source(self, record: CanonicalRecord) -> list[str]:
        xref = self.xref(record.key)
        lines = [f"0 @{xref}@ SOUR"]
        for tag, field_name in (
            ("TITL", "title"),
            ("AUTH", "author"),
            ("PUBL", "pubinfo"),
            ("ABBR", "abbrev"),
        ):
            value = str(record.data.get(field_name) or "")
            if value:
                lines.extend(_lines_for_value(1, tag, value))
        for key in self._refs(record, "reporef_list"):
            pointer = self.pointer(key)
            if pointer:
                lines.append(f"1 REPO {pointer}")
                metadata = record.ref_meta.get("reporef_list", {}).get(key, {})
                call_number = str(metadata.get("call_number") or "")
                if call_number:
                    lines.extend(_lines_for_value(2, "CALN", call_number))
        if record.private:
            lines.append("1 _PRIV Y")
        lines.extend(self._attributes(record, 1))
        lines.extend(self._notes(record, 1))
        lines.extend(self._media(record, 1))
        return lines

    def note(self, record: CanonicalRecord) -> list[str]:
        xref = self.xref(record.key)
        text = record.data.get("text")
        if isinstance(text, dict):
            value = str(text.get("string") or "")
        else:
            value = str(text or "")
        lines = _lines_for_value(0, f"@{xref}@ NOTE", value)
        if record.private:
            lines.append("1 _PRIV Y")
        return lines

    def media(self, record: CanonicalRecord) -> list[str]:
        xref = self.xref(record.key)
        lines = [f"0 @{xref}@ OBJE"]
        path = str(record.data.get("path") or "")
        mime = str(record.data.get("mime") or "")
        if path:
            lines.extend(_lines_for_value(1, "FILE", path))
            extension = _MIME_EXTENSIONS.get(mime)
            if extension:
                lines.extend(_lines_for_value(2, "FORM", extension))
        description = str(record.data.get("desc") or "")
        if description:
            lines.extend(_lines_for_value(1, "TITL", description))
        if record.private:
            lines.append("1 _PRIV Y")
        lines.extend(self._attributes(record, 1))
        lines.extend(self._notes(record, 1))
        lines.extend(self._citations(record, 1))
        return lines

    def repository(self, record: CanonicalRecord) -> list[str]:
        xref = self.xref(record.key)
        lines = [f"0 @{xref}@ REPO"]
        name = str(record.data.get("name") or "")
        if name:
            lines.extend(_lines_for_value(1, "NAME", name))
        repo_type = type_string(record.data.get("type"))
        if repo_type:
            lines.extend(_lines_for_value(1, "TYPE", repo_type))
        if record.private:
            lines.append("1 _PRIV Y")
        for address in record.data.get("address_list") or []:
            if not isinstance(address, dict):
                continue
            lines.append("1 ADDR")
            for tag, field_name in (
                ("ADR1", "street"),
                ("ADR2", "locality"),
                ("CITY", "city"),
                ("STAE", "state"),
                ("CTRY", "country"),
                ("POST", "postal"),
                ("PHON", "phone"),
            ):
                value = str(address.get(field_name) or "")
                if value:
                    lines.extend(_lines_for_value(2, tag, value))
        for url in record.data.get("urls") or []:
            if not isinstance(url, dict):
                continue
            url_type = str(url.get("type") or "")
            tag = {"E-mail": "EMAIL", "Web": "WWW", "Phone": "PHON"}.get(
                url_type, "WWW"
            )
            path = str(url.get("path") or "")
            if path:
                lines.extend(_lines_for_value(1, tag, path))
        lines.extend(self._notes(record, 1))
        return lines


def emit_gedcom(snapshot: TreeSnapshot) -> bytes:
    """Emit a deterministic GEDCOM 5.5.1 byte stream for ``snapshot``."""

    lines = _Emitter(snapshot).emit()
    return ("\n".join(lines) + "\n").encode("utf-8")


def emit_lines(snapshot: TreeSnapshot) -> list[str]:
    return _Emitter(snapshot).emit()


__all__ = ["emit_gedcom", "emit_lines"]