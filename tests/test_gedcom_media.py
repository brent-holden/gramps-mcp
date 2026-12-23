from __future__ import annotations

import builtins
from pathlib import Path


from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.media import classify_media_path, mime_for_media
from gramps_mcp.tree_model import from_gedcom


def test_media_path_classification_matrix():
    cases = {
        "photos/relative.jpg": "relative",
        "/absolute/path/photo.png": "absolute",
        "C:\\Users\\Public\\Pictures\\photo.tif": "windows",
        "C:relative-drive.jpg": "windows",
        "\\\\server\\share\\photo.bmp": "unc",
        "file:///C:/media/photo.webp": "file_uri",
        "http://example.invalid/media/photo.gif": "http",
        "https://example.invalid/media/photo.gif": "https",
        "folder/with spaces/Zoë.jpg": "relative",
        "": "empty",
        "ftp://example.invalid/photo.jpg": "malformed",
    }
    for raw, expected in cases.items():
        info = classify_media_path(raw)
        assert info.kind == expected, raw
        assert info.raw == raw
        assert info.comparison_key == classify_media_path(raw).comparison_key

    assert classify_media_path("C:\\Users\\photo.jpg").comparison_key == (
        "C:/Users/photo.jpg"
    )
    assert classify_media_path("\\\\server\\share\\photo.bmp").comparison_key == (
        "//server/share/photo.bmp"
    )
    assert classify_media_path("file:///C:/media/photo.webp").comparison_key == (
        "C:/media/photo.webp"
    )
    assert classify_media_path("folder/with spaces/Zoë.jpg").raw == (
        "folder/with spaces/Zoë.jpg"
    )


def test_media_path_safety_flags_do_not_resolve_paths():
    traversal = classify_media_path("../outside/photo.jpg")
    assert traversal.has_traversal is True
    assert traversal.suspicious is True

    control = classify_media_path("bad\x00path.jpg")
    assert control.has_control_chars is True
    assert control.kind == "malformed"

    unc_traversal = classify_media_path("\\\\server\\share\\..\\secret.jpg")
    assert unc_traversal.has_traversal is True
    assert unc_traversal.kind == "unc"


def test_deterministic_mime_map_and_gedcom7_form():
    assert mime_for_media("photo.jpg") == "image/jpeg"
    assert mime_for_media("photo.jpeg") == "image/jpeg"
    assert mime_for_media("photo.tif") == "image/tiff"
    assert mime_for_media("photo.tiff") == "image/tiff"
    assert mime_for_media("photo.png") == "image/png"
    assert mime_for_media("photo.pdf") == "application/pdf"
    assert mime_for_media("photo.ged") == "text/vnd.familysearch.gedcom"
    assert mime_for_media("photo.unknown-extension-xyz") == ""
    assert mime_for_media("photo.anything", "jpg") == "image/jpeg"
    assert mime_for_media("photo.anything", "JPEG") == "image/jpeg"
    assert mime_for_media("photo.anything", "image/jpeg") == "image/jpeg"
    assert mime_for_media("photo.anything", "IMAGE/JPEG") == "image/jpeg"


def _media_snapshot():
    data = Path("tests/fixtures/gedcom_corpus/files/media_paths.ged").read_bytes()
    return from_gedcom(parse_gedcom(data))


def test_media_mapping_path_matrix_and_blob():
    snapshot = _media_snapshot()
    paths = {
        key: record.data["path"]
        for key, record in snapshot.records.items()
        if record.object_type == "media"
    }
    assert paths["media:O1"] == "photos/relative.jpg"
    assert paths["media:O2"] == "/absolute/path/photo.png"
    assert paths["media:O3"] == "C:\\Users\\Public\\Pictures\\photo.tif"
    assert paths["media:O4"] == "\\\\server\\share\\photo.bmp"
    assert paths["media:O5"] == "file:///C:/media/photo.webp"
    assert paths["media:O6"] == "https://example.invalid/media/photo.gif"
    assert paths["media:O7"] == "folder/with spaces/Zoë.jpg"
    assert paths["media:O8"] == ""
    assert "media:O9" not in paths

    assert snapshot.records["media:O1"].data["mime"] == "image/jpeg"
    assert snapshot.records["media:O2"].data["mime"] == "image/png"
    assert snapshot.records["media:O3"].data["mime"] == "image/tiff"
    assert snapshot.records["media:O4"].data["mime"] == "image/bmp"
    assert snapshot.records["media:O5"].data["mime"] == "image/webp"
    assert snapshot.records["media:O6"].data["mime"] == "image/gif"
    assert snapshot.records["media:O7"].data["mime"] == "image/jpeg"

    # Duplicate pointers are deduplicated, inline media is not collapsed.
    person = snapshot.records["person:I1"]
    assert len(person.refs["media_list"]) == 3
    inline = [key for key in person.refs["media_list"] if key != "media:O1"]
    assert len(inline) == 2
    assert all(snapshot.records[key].data["path"] == "inline/photo.jpg" for key in inline)

    blob = snapshot.records["media:O8"]
    assert blob.data["path"] == ""
    assert all(
        "U1lOVEVUSUM" not in str(attribute.get("value"))
        for attribute in blob.data.get("attribute_list") or []
    )
    assert any("BLOB" in issue.message for issue in snapshot.issues)


def test_missing_file_and_void_obje_do_not_create_empty_media():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 7.0",
            "0 @I1@ INDI",
            "1 NAME No /Media/",
            "1 OBJE",
            "1 OBJE @VOID@",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    assert snapshot.by_type("media") == []
    person = snapshot.records["person:I1"]
    assert person.refs["media_list"] == []


def test_media_files_true_still_does_not_read_files(monkeypatch):
    data = Path("tests/fixtures/gedcom_corpus/files/media_paths.ged").read_bytes()

    def forbidden(*args, **kwargs):
        raise AssertionError("filesystem access is not allowed")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    document = parse_gedcom(data)
    snapshot = from_gedcom(document, options={"media_files": True})
    media = snapshot.records["media:O1"]
    assert media.data["path"] == "photos/relative.jpg"
    assert media.warnings == []