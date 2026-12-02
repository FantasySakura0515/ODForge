"""A document handed to LibreOffice must not be able to reach outside itself."""

import shutil
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from odforge.layoutcheck import check_layout
from odforge.preview import render_pages
from odforge.render.odp import render_odp
from odforge.untrusted import sealed_copy
from odforge.validate import find_soffice

needs_soffice = pytest.mark.skipif(find_soffice() is None, reason="LibreOffice not installed")

XLINK = "http://www.w3.org/1999/xlink"
DRAW = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
SVG = "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"


@pytest.fixture
def deck(tmp_path, sample_presentation):
    return render_odp(sample_presentation, tmp_path / "p.odp")


@pytest.fixture
def out(tmp_path):
    path = tmp_path / "sealed"
    path.mkdir()
    return path


def _with_member(package, name, data):
    with zipfile.ZipFile(package, "a") as z:
        z.writestr(name, data)
    return package


def test_only_targets_inside_the_package_survive(deck, out):
    table = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    text = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    form = "urn:oasis:names:tc:opendocument:xmlns:form:1.0"
    _with_member(
        deck,
        "Object 1/content.xml",
        f'<r xmlns:xlink="{XLINK}" xmlns:table="{table}" xmlns:text="{text}" xmlns:form="{form}">'
        '<a xlink:href="file:///etc/passwd"/>'
        '<a xlink:href="%2e%2e/%2e%2e/outside.png"/>'
        '<a xlink:href="..\\..\\outside2.png"/>'
        '<a xlink:href="Pictures/not-in-package.png"/>'
        '<keep xlink:href="../Pictures/deco.svg"/>'
        '<keep2 xlink:href="#anchor"/>'
        '<text:a xlink:href="https://example.com/clickable"/>'
        '<form:image form:image-data="http://example.com/beacon.png"/>'
        '<text:dde-connection-decl text:name="d"/>'
        "<table:table-cell table:formula=\"of:=WEBSERVICE(&quot;http://example.com/x&quot;)\"/>"
        '<table:table-cell table:formula="of:=SUM([.A1:.A3])"/>'
        "</r>",
    )
    with zipfile.ZipFile(sealed_copy(deck, out)) as z:
        nested = z.read("Object 1/content.xml").decode()
    for gone in ("passwd", "outside", "not-in-package", "beacon", "dde-connection", "WEBSERVICE"):
        assert gone not in nested, gone
    for kept in ("../Pictures/deco.svg", "#anchor", "example.com/clickable", "SUM("):
        assert kept in nested, kept


def test_embedded_svg_is_sealed_too(deck, out):
    _with_member(
        deck,
        "Pictures/x.svg",
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="{XLINK}">'
        "<style>@import url(http://example.com/a.css); .a{fill:url(#g)}</style>"
        '<image xlink:href="file:///etc/passwd"/><image href="http://example.com/b.png"/>'
        '<rect style="fill:url(http://example.com/c.svg#p)"/>'
        '<image href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGBgAAAABQABh6FO1AAAAABJRU5ErkJggg=="/><use href="#g"/>'
        '<image href="data:image/png;base64,PHN2Zy8+"/>'
        '<image href="data:image/svg+xml;base64,PHN2Zy8+"/></svg>',
    )
    with zipfile.ZipFile(sealed_copy(deck, out)) as z:
        svg = z.read("Pictures/x.svg").decode()
    assert "passwd" not in svg and "example.com" not in svg
    assert "svg+xml" not in svg and "PHN2Zy8+" not in svg  # markup, whatever it calls itself
    assert "data:image/png" in svg and "url(#g)" in svg and 'href="#g"' in svg


def test_a_part_that_does_not_parse_refuses_the_whole_document(deck, out):
    _with_member(deck, "Object 1/content.xml", "<r><unclosed></r>")
    with pytest.raises(ValueError, match="讀不懂"):
        sealed_copy(deck, out)


def test_a_package_that_is_two_formats_at_once_is_refused(deck, out):
    _with_member(deck, "[Content_Types].xml", "<Types/>")
    with pytest.raises(ValueError, match="同時像"):
        sealed_copy(deck, out)


def test_name_and_content_must_agree(deck, out):
    renamed = Path(shutil.copy(deck, deck.with_name("really-a-deck.odt")))
    with pytest.raises(ValueError, match="對不上"):
        sealed_copy(renamed, out)


def test_the_sealed_copy_never_overwrites_the_original(deck):
    with pytest.raises(ValueError, match="不能寫回原檔"):
        sealed_copy(deck, deck.parent)


def test_word_files_lose_every_outside_relationship_and_only_when_allowed(tmp_path, out):
    rels = "http://schemas.openxmlformats.org/package/2006/relationships"
    kind = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    docx = tmp_path / "d.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("_rels/.rels", f'<Relationships xmlns="{rels}"/>')
        z.writestr(
            "word/_rels/document.xml.rels",
            f'<Relationships xmlns="{rels}">'
            f'<Relationship Id="r1" Type="{kind}/image" Target="file:///etc/passwd" TargetMode="External"/>'
            f'<Relationship Id="r2" Type="{kind}/hyperlink" Target="https://example.com/" TargetMode="External"/>'
            f'<Relationship Id="r3" Type="{kind}/image" Target="media/in.png"/>'
            "</Relationships>",
        )
    with pytest.raises(ValueError, match="不是可以處理"):
        sealed_copy(docx, out)
    with zipfile.ZipFile(sealed_copy(docx, out, allow_ooxml=True)) as z:
        sealed = z.read("word/_rels/document.xml.rels").decode()
    # The declared type is the document's own claim, so "hyperlink" is no pass.
    assert "passwd" not in sealed and "example.com" not in sealed and "media/in.png" in sealed


def test_a_renamed_word_file_is_never_rendered(tmp_path):
    fake = tmp_path / "looks-like.odp"
    with zipfile.ZipFile(fake, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/_rels/document.xml.rels", "<Relationships/>")
    report = check_layout(fake, Path("soffice"))
    assert report.status == "unavailable" and "不是可以處理的文件格式" in report.message


@needs_soffice
def test_a_picture_linked_from_outside_the_document_is_not_fetched(deck, tmp_path):
    """Pinned end to end: the linked file's pixels must not reach the output."""
    import pymupdf

    secret = tmp_path / "secret.png"
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 64, 64))
    pix.set_rect(pix.irect, (255, 0, 255))
    pix.save(secret)

    with zipfile.ZipFile(deck) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    content = etree.fromstring(parts["content.xml"])
    page = content.find(f".//{{{DRAW}}}page")
    frame = etree.SubElement(page, f"{{{DRAW}}}frame")
    for key, value in (("x", "2cm"), ("y", "2cm"), ("width", "10cm"), ("height", "10cm")):
        frame.set(f"{{{SVG}}}{key}", value)
    image = etree.SubElement(frame, f"{{{DRAW}}}image")
    image.set(f"{{{XLINK}}}href", secret.as_uri())
    image.set(f"{{{XLINK}}}type", "simple")
    parts["content.xml"] = etree.tostring(content, xml_declaration=True, encoding="UTF-8")
    with zipfile.ZipFile(deck, "w") as rebuilt:
        rebuilt.writestr(
            zipfile.ZipInfo("mimetype"), parts.pop("mimetype"), compress_type=zipfile.ZIP_STORED
        )
        for name, data in parts.items():
            rebuilt.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)

    shot = pymupdf.Pixmap(str(render_pages(deck, tmp_path / "png", dpi=40)[0]))
    magenta = sum(
        1
        for x in range(0, shot.width, 4)
        for y in range(0, shot.height, 4)
        if shot.pixel(x, y)[:3] == (255, 0, 255)
    )
    assert magenta == 0


@needs_soffice
def test_a_word_file_with_links_still_converts_once_sealed(tmp_path):
    """Dropping a hyperlink's relationship must not stop the document loading."""
    from odforge.check import diff_docx_odt
    from odforge.validate import run_soffice_convert

    html = tmp_path / "linked.html"
    html.write_text(
        '<html><body><p>看 <a href="https://example.com/">這裡</a></p><p>第二段</p></body></html>',
        encoding="utf-8",
    )
    run_soffice_convert(find_soffice(), html, "docx:MS Word 2007 XML", tmp_path, trusted=True)
    docx = tmp_path / "linked.docx"
    with zipfile.ZipFile(docx) as z:
        assert "example.com" in z.read("word/_rels/document.xml.rels").decode()
    report = diff_docx_odt(docx)
    assert not report.startswith("error:"), report


def test_svg_tricks_do_not_get_past_sealing(deck, out):
    from odforge.untrusted import sealed_copy as seal

    _with_member(
        deck,
        "Pictures/tricky.bin",  # no .svg name, no svg namespace, a comment first
        " " * 5000 + "<!-- hi --><svg><style>.a{fill:u\\72l(http://example.com/esc)}<!-- x -->"
        "@import 'http://example.com/late.css';</style>"
        '<rect fill="url(http://example.com/attr#p)" mask="url(#m)"/></svg>',
    )
    with zipfile.ZipFile(seal(deck, out)) as z:
        svg = z.read("Pictures/tricky.bin").decode()
    assert "example.com" not in svg and "url(#m)" in svg


def test_compressed_markup_is_refused(deck, out):
    import gzip

    from odforge.untrusted import sealed_copy as seal

    _with_member(deck, "Pictures/x.svgz", gzip.compress(b"<svg/>"))
    with pytest.raises(ValueError, match="壓縮過"):
        seal(deck, out)


def test_a_photo_with_xml_metadata_is_still_just_a_photo(deck, out):
    from odforge.untrusted import sealed_copy as seal

    photo = b"\xff\xd8\xff\xe1" + b"<?xml version='1.0'?><x:xmpmeta" + b"\x00" * 64
    _with_member(deck, "Pictures/photo.jpg", photo)
    with zipfile.ZipFile(seal(deck, out)) as z:
        assert z.read("Pictures/photo.jpg") == photo


def test_a_picture_signature_does_not_excuse_markup(deck, out):
    from odforge.untrusted import sealed_copy as seal

    _with_member(deck, "Pictures/fake.png",
        b"\x89PNG\r\n\x1a\n<svg><image href='http://example.com/x'/></svg>",
    )
    with pytest.raises(ValueError, match="讀不懂"):
        seal(deck, out)


def test_doctype_base_inline_objects_and_indirect_formulas_do_not_travel(deck, out):
    from odforge.untrusted import sealed_copy as seal

    office = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    table = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    _with_member(
        deck,
        "Object 2/content.xml",
        '<!DOCTYPE r [<!ENTITY leak SYSTEM "file:///etc/passwd">]>'
        f'<r xmlns:office="{office}" xmlns:table="{table}" xml:base="file:///etc/">'
        "<office:binary-data>PHN2Zy8+</office:binary-data>"
        "<office:binary-data>iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGBgAAAABQABh6FO1AAAAABJRU5ErkJggg==</office:binary-data>"
        '<table:c table:condition="of:INDIRECT(&quot;x&quot;)" table:formula="of:=1+1"/>'
        "</r>",
    )
    with zipfile.ZipFile(seal(deck, out)) as z:
        part = z.read("Object 2/content.xml").decode()
    for gone in ("DOCTYPE", "passwd", "xml:base", "PHN2Zy8+", "INDIRECT"):
        assert gone not in part, gone
    assert "iVBORw0KGgo" in part and "of:=1+1" in part


def test_word_field_codes_that_load_files_are_blanked(tmp_path, out):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    docx = tmp_path / "f.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{w}"><w:instrText> INCLUDEPICTURE "http://example.com/a.png" </w:instrText>'
            '<w:fldSimple w:instr="INCLUDETEXT &quot;c:/secret.txt&quot;"/>'
            "<w:instrText> PAGE </w:instrText></w:document>",
        )
    with zipfile.ZipFile(sealed_copy(docx, out, allow_ooxml=True)) as z:
        body = z.read("word/document.xml").decode()
    assert "example.com" not in body and "secret" not in body


def test_a_field_code_split_across_runs_is_still_caught(tmp_path, out):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    docx = tmp_path / "s.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{w}"><w:r><w:instrText> INCLUDE</w:instrText></w:r>'
            '<w:r><w:instrText>PICTURE "http://example.com/a.png" </w:instrText></w:r></w:document>',
        )
    with zipfile.ZipFile(sealed_copy(docx, out, allow_ooxml=True)) as z:
        assert "example.com" not in z.read("word/document.xml").decode()


def test_harmless_field_codes_are_left_alone(tmp_path, out):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    docx = tmp_path / "p.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{w}"><w:instrText> PAGE </w:instrText></w:document>',
        )
    with zipfile.ZipFile(sealed_copy(docx, out, allow_ooxml=True)) as z:
        assert "PAGE" in z.read("word/document.xml").decode()


def test_references_into_other_files_are_dropped_wherever_they_sit(deck, out):
    from odforge.untrusted import sealed_copy as seal

    table = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    _with_member(
        deck,
        "Object 3/content.xml",
        f'<r xmlns:table="{table}">'
        "<table:n table:cell-range-address=\"'file:///etc/passwd'#$Sheet1.A1\"/>"
        '<table:c table:formula="oooc:=[.A1]"/>'
        '<table:c table:formula="of:=SUM([.A1:.A3])" table:base-cell-address="$S.$A$1"/>'
        "</r>",
    )
    with zipfile.ZipFile(seal(deck, out)) as z:
        part = z.read("Object 3/content.xml").decode()
    assert "passwd" not in part and "oooc:" not in part
    assert "of:=SUM" in part and "base-cell-address" in part
