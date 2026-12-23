from __future__ import annotations

import codecs
import unicodedata
from pathlib import Path

import pytest

from gramps_mcp.gedcom import (
    GedcomError,
    _ANSEL_COMBINERS,
    _ANSEL_ONE_BYTE,
    _decode_ansel,
    decode_gedcom,
    parse_gedcom,
)

# Independent, table-driven ANSEL reference used only for differential tests.
_REF_ONE_BYTES = {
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
_REF_MARKS = {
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
_REF_DIRECT = {0x8D: "‍", 0x8E: "‌"}
_REF_ASCII = set(range(32, 127)) | {10, 13, 27, 29, 30, 31}


def _reference_ansel(data: bytes) -> str:
    out: list[str] = []
    index = 0
    while index < len(data):
        byte = data[index]
        if byte < 128:
            out.append(chr(byte) if byte in _REF_ASCII else " ")
            index += 1
        elif byte in _REF_DIRECT:
            out.append(_REF_DIRECT[byte])
            index += 1
        elif byte in _REF_MARKS:
            marks = [_REF_MARKS[byte]]
            index += 1
            while index < len(data) and data[index] in _REF_MARKS:
                marks.append(_REF_MARKS[data[index]])
                index += 1
            if index < len(data):
                base_byte = data[index]
                if base_byte < 128 and base_byte in _REF_ASCII:
                    base = chr(base_byte)
                elif base_byte in _REF_ONE_BYTES:
                    base = _REF_ONE_BYTES[base_byte]
                else:
                    base = ""
                if base:
                    index += 1
                    out.append(unicodedata.normalize("NFC", base + "".join(marks)))
                    continue
            out.extend(marks)
        elif byte in _REF_ONE_BYTES:
            out.append(_REF_ONE_BYTES[byte])
            index += 1
        else:
            out.append("�")
            index += 1
    return unicodedata.normalize("NFC", "".join(out))


def test_bom_matrix():
    text = "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n0 TRLR\n"
    decoded, encoding = decode_gedcom(b"\xef\xbb\xbf" + text.encode())
    assert encoding == "UTF-8"
    assert "HEAD" in decoded

    decoded, encoding = decode_gedcom(b"\xff\xfe" + text.encode("utf-16-le"))
    assert encoding == "UTF-16"
    assert "HEAD" in decoded

    decoded, encoding = decode_gedcom(b"\xfe\xff" + text.encode("utf-16-be"))
    assert encoding == "UTF-16"
    assert "HEAD" in decoded

    decoded, encoding = decode_gedcom(text.encode())
    assert encoding == "UTF-8"
    assert "HEAD" in decoded

    with pytest.raises(GedcomError, match="UTF-32"):
        decode_gedcom(codecs.BOM_UTF32_LE + text.encode("utf-32-le"))
    with pytest.raises(GedcomError, match="UTF-32"):
        decode_gedcom(codecs.BOM_UTF32_BE + text.encode("utf-32-be"))


def test_bom_utf16_truncation_is_controlled():
    with pytest.raises(GedcomError, match="UTF-16"):
        decode_gedcom(b"\xff\xfe0")
    with pytest.raises(GedcomError, match="UTF-8"):
        decode_gedcom(b"\xef\xbb\xbf\xe2\x82")


def test_bomless_utf16_endianness_and_odd_lengths():
    le = Path("tests/fixtures/gedcom_corpus/files/utf16le_no_bom.ged").read_bytes()
    be = Path("tests/fixtures/gedcom_corpus/files/utf16be_no_bom.ged").read_bytes()
    le_text, le_encoding = decode_gedcom(le)
    be_text, be_encoding = decode_gedcom(be)
    assert le_encoding == be_encoding == "UTF-16"
    assert "Zoë" in le_text
    assert "Zoë" in be_text

    for data in (le + b"\x00", be + b"\x00", b"\x00"):
        try:
            text, encoding = decode_gedcom(data)
        except GedcomError:
            continue
        assert isinstance(text, str)
        assert isinstance(encoding, str)


def test_declared_charset_matrix():
    header = "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR {}\n0 @I1@ INDI\n1 NAME {}\n0 TRLR\n"
    # Declared ANSEL but valid UTF-8 non-ASCII: report the UTF-8 mismatch.
    text, encoding = decode_gedcom(header.format("ANSEL", "Zoë").encode())
    assert encoding == "UTF-8"
    # Declared UTF-8 but ANSEL high bytes: fall back to ANSEL.
    text, encoding = decode_gedcom(
        header.format("UTF-8", "Jos").encode()[:-1] + b"\xe2e\n0 TRLR\n"
    )
    assert encoding == "ANSEL"
    # Declared ASCII/ANSI but valid UTF-8 non-ASCII.
    for declared in ("ASCII", "ANSI"):
        text, encoding = decode_gedcom(header.format(declared, "Zoë").encode())
        assert encoding == "UTF-8"
        assert "Zoë" in text
    # Declared ASCII with non-UTF-8 bytes uses replacement, not an exception.
    text, encoding = decode_gedcom(
        header.format("ASCII", "x").encode()[:-1] + b"\xff\n0 TRLR\n"
    )
    assert encoding == "ASCII"
    assert "�" in text
    # Declared ANSI with cp1252 bytes.
    text, encoding = decode_gedcom(
        header.format("ANSI", "x").encode()[:-1] + b"\xe9\n0 TRLR\n"
    )
    assert encoding == "ANSI"
    assert "é" in text


def test_declared_char_probe_is_bounded_to_8k():
    padding = "1 NOTE " + "x" * 9000 + "\n"
    text = (
        "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n"
        + padding
        + "1 CHAR ASCII\n0 @I1@ INDI\n1 NAME Plain\n0 TRLR\n"
    )
    # The late CHAR still appears in the parsed header, but the initial decode
    # was already made from the bytes (which are valid UTF-8/ASCII here).
    document = parse_gedcom(text.encode())
    assert document.encoding == "UTF-8"
    assert document.records_by_tag("INDI")


def test_line_endings_blank_lines_and_controls():
    for newline in ("\r\n", "\n", "\r"):
        text = newline.join(
            [
                "0 HEAD",
                "1 GEDC",
                "2 VERS 5.5.1",
                "1 CHAR UTF-8",
                "",
                "0 @N1@ NOTE first",
                "1 CONT second",
                "0 TRLR",
            ]
        )
        document = parse_gedcom(text.encode())
        assert document.records_by_tag("NOTE")[0].value == "first\nsecond"

    text = "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n0 @N1@ NOTE a\x00b\x01c\n0 TRLR"
    document = parse_gedcom(text.encode())
    assert "\x00" in document.records_by_tag("NOTE")[0].value


def test_full_ansel_byte_table_matches_independent_reference():
    for byte in range(256):
        data = bytes([byte])
        assert _decode_ansel(data) == _reference_ansel(data), hex(byte)


def test_ansel_combining_mark_order_and_orphans():
    for byte, mark in _REF_MARKS.items():
        expected = unicodedata.normalize("NFC", "a" + mark)
        assert _decode_ansel(bytes([byte, ord("a")])) == expected
        assert _decode_ansel(bytes([byte])) == mark
        non_ascii = _decode_ansel(bytes([byte, 0xA3]))
        assert non_ascii.startswith("Đ")
        assert mark in non_ascii
    assert set(_ANSEL_COMBINERS) == set(_REF_MARKS)
    assert set(_ANSEL_ONE_BYTE) == set(_REF_ONE_BYTES)


def test_decode_is_total_for_arbitrary_bytes():
    for byte in range(256):
        data = bytes([byte]) * 8
        try:
            text, encoding = decode_gedcom(data)
        except GedcomError:
            continue
        assert isinstance(text, str)
        assert isinstance(encoding, str)