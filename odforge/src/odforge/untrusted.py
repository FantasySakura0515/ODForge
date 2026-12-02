"""Make a copy of a document that cannot reach outside itself when rendered.

A document may point at things that are not in its package: a picture at
``file:///…`` or ``http://…``, a linked section, a DDE source, a downloadable
font. LibreOffice follows those while converting — so rendering a file from
someone else could pull a local file into the output, or call out to a server.
Its own "block untrusted links" setting does not stop this for a file opened
from disk (tried; the linked picture still rendered).

So the copy keeps only what points back into the package. Any attribute that
names something to load (``xlink:href``, ``*-url``, ``form:image-data``…) is
kept only when its target is a member of the package; DDE connections are
removed; formulas that call the web or read another file lose the formula and
keep their stored value; link refresh on load is switched off; embedded SVG
gets the same treatment, including ``url(…)`` in its styles, and inline
``data:`` content is kept only when it is a plain raster image. Hyperlinks a
reader would have to click (``text:a``, ``draw:a``) are left alone: nothing
fetches them. For a layout check this changes nothing that matters — text
frames and their text are untouched.

Word-family files keep their outside targets in relationship parts instead;
there, every relationship that leaves the package is dropped, hyperlinks
included (the declared type cannot be trusted).
They are only accepted when the caller asks (``allow_ooxml``).

Everything here fails closed. A part that should be XML and does not parse, a
package that looks like two formats at once, a file whose name disagrees with
what it contains: each is refused, because the alternative is handing
LibreOffice bytes this code did not understand.

This closes the ways a document asks LibreOffice to fetch something that we know
of. It is not a sandbox: to render files from strangers on a machine that holds
secrets, also run the process without network or access to those files.
"""

from __future__ import annotations

import base64
import binascii
import posixpath
import re
import zipfile
from pathlib import Path
from typing import Set
from urllib.parse import unquote

from lxml import etree

from .xmlsafe import safe_fromstring

_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_TABLE = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
_CONFIG = "urn:oasis:names:tc:opendocument:xmlns:config:1.0"
# Links that are only followed when a person clicks them.
_CLICK_ONLY = {
    f"{{{_TEXT}}}a",
    "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}a",
}
# Elements whose whole purpose is to pull data from another program or file.
_DDE = {
    f"{{{_TEXT}}}dde-connection-decls",
    f"{{{_TEXT}}}dde-connection-decl",
    f"{{{_TEXT}}}dde-connection",
    f"{{{_OFFICE}}}dde-source",
    f"{{{_TABLE}}}dde-links",
    f"{{{_TABLE}}}dde-link",
}
# Attributes that hold something LibreOffice evaluates.
_FORMULA_NAMES = ("formula", "expression", "condition")
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_BINARY_DATA = f"{{{_OFFICE}}}binary-data"
# Word field codes that load another file or talk to another program.
# No word boundaries: it is matched against instructions joined without spaces.
_OUTSIDE_FIELD = re.compile(r"INCLUDEPICTURE|INCLUDETEXT|IMPORT|LINK|DDE", re.IGNORECASE)
# A formula that reaches out: web and DDE functions, or a reference into another
# file ('file:///…'#Sheet.A1). The cell keeps its stored value without it.
_OUTSIDE_FORMULA = re.compile(
    r"WEBSERVICE|FILTERXML|\bDDE\s*\(|\bINDIRECT\s*\(|'[^']*'\s*#|://", re.IGNORECASE
)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
# In SVG styles: url(#gradient) stays, url(anything else) goes. @import too.
_CSS_URL = re.compile(r"url\(\s*(['\"]?)(?!#)[^)]*\1\s*\)", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"@import[^;]*;?", re.IGNORECASE)

_INLINE_RASTER = re.compile(
    r"data:image/(png|jpeg|gif|webp);base64,([A-Za-z0-9+/]*={0,2})$", re.IGNORECASE
)
_PNG, _JPEG, _GIF = b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", (b"GIF87a", b"GIF89a")
_FONT_MAGIC = (b"OTTO", b"\x00\x01\x00\x00", b"true", b"ttcf", b"wOFF", b"wOF2")
_BINARY_MAGIC = (_PNG, _JPEG, *_GIF, *_FONT_MAGIC)


def _is_raster_base64(text: str) -> bool:
    """Whether base64 ``text`` (as in ``office:binary-data``) decodes to plain pixels."""
    try:
        head = base64.b64decode(re.sub(r"\s+", "", text)[:64], validate=True)
    except (binascii.Error, ValueError):
        return False
    return head.startswith((_PNG, _JPEG, *_GIF)) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")


def _is_inline_raster(value: str) -> bool:
    """A declared raster type, strict base64, and bytes that are that type."""
    match = _INLINE_RASTER.match(value.strip())
    if match is None:
        return False
    try:
        data = base64.b64decode(match.group(2), validate=True)
    except (binascii.Error, ValueError):
        return False
    kind = match.group(1).lower()
    if kind == "png":
        return data.startswith(_PNG)
    if kind == "jpeg":
        return data.startswith(_JPEG)
    if kind == "gif":
        return data.startswith(_GIF)
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


_RELATIONSHIP = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"

_ODF_MIMETYPE_PREFIX = "application/vnd.oasis.opendocument."
# What a package says it is must match what its name says it is: LibreOffice
# looks at both, and a disagreement is a way to be read as something else.
_ODF_SUFFIXES = {
    "text": {".odt", ".ott", ".oth", ".odm", ".otm"},
    "presentation": {".odp", ".otp"},
    "spreadsheet": {".ods", ".ots"},
    "graphics": {".odg", ".otg"},
}
_OOXML_SUFFIXES = {".docx", ".pptx", ".xlsx"}
_OOXML_MARKERS = ("[Content_Types].xml", "_rels/.rels")

_MAX_PART_BYTES = 64 * 1024 * 1024
_MAX_TOTAL_BYTES = 512 * 1024 * 1024


def _is_target_attribute(name: str) -> bool:
    """Attributes that name something to load: any ``href``, ``*-url``, ``image-data``…"""
    local = name.rsplit("}", 1)[-1].lower()
    return local in ("href", "url", "src", "image-data") or local.endswith(("-url", "-uri"))


def _stays_inside(value: str, base: str, members: Set[str]) -> bool:
    """Whether ``value`` names something that is actually in the package.

    An allowlist, not a search for bad patterns: the target is decoded,
    resolved against the part it appears in, and kept only when the package has
    a member there. Anything LibreOffice might read differently from this code
    (odd escapes, schemes, absolute or parent paths) simply names no member.
    """
    value = value.strip()
    if not value or value.startswith("#"):
        return True  # empty, or a place inside this same part
    if value[:5].lower() == "data:":
        # Inline bytes fetch nothing — as long as they are plain pixels. An
        # inline SVG or HTML is another document, with links of its own that
        # nothing here has looked at.
        return _is_inline_raster(value)
    for _ in range(3):  # %252e%252e → %2e%2e → ..
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    value = value.replace("\\", "/").split("#", 1)[0]
    if _SCHEME.match(value) or value.startswith("/"):
        return False
    resolved = posixpath.normpath(posixpath.join(base, value))
    if resolved in (".", "") or resolved.startswith(".."):
        return False
    return resolved in members or any(m.startswith(resolved + "/") for m in members)


def _css_unescape(css: str) -> str:
    """Read CSS escapes the way a stylesheet parser does (``u\\72l`` is ``url``)."""

    def char(match: re.Match[str]) -> str:
        try:
            return chr(int(match.group(1), 16))
        except (ValueError, OverflowError):
            return ""

    css = re.sub(r"\\([0-9A-Fa-f]{1,6})[ \t\r\n\f]?", char, css)
    return re.sub(r"\\(.)", r"\1", css, flags=re.DOTALL)


def _seal_css(css: str) -> str:
    # Escapes are resolved before looking; no legitimate url() needs one.
    return _CSS_URL.sub("none", _CSS_IMPORT.sub("", _css_unescape(css)))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _seal_xml(data: bytes, base: str, members: Set[str]) -> bytes:
    root = safe_fromstring(data)
    changed = False
    is_svg = _local(root.tag) == "svg"  # by local name: the namespace is the file's own claim
    for element in list(root.iter()):
        if not isinstance(element.tag, str):
            continue
        if element.tag in _DDE:
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
                changed = True
            continue
        for name, value in list(element.attrib.items()):
            local = _local(name)
            if local == "formula" and not value.lstrip().lower().startswith(("of:", "=")):
                # Older formula grammars spell an outside reference differently;
                # only the one this code can read is let through.
                del element.attrib[name]
                changed = True
            elif (
                local in _FORMULA_NAMES or local.endswith(("-address", "-range", "-ranges"))
            ) and _OUTSIDE_FORMULA.search(value):
                del element.attrib[name]
                changed = True
        if element.get(_XML_BASE) is not None:
            # Would re-point every relative target below it somewhere else.
            del element.attrib[_XML_BASE]
            changed = True
        if element.tag == _BINARY_DATA and not _is_raster_base64(element.text or ""):
            # Inline content that is not plain pixels (an SVG, an OLE object)
            # is a document of its own that nothing here has read.
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
                changed = True
            continue
        if element.tag not in _CLICK_ONLY:
            for name, value in list(element.attrib.items()):
                if _is_target_attribute(name) and not _stays_inside(value, base, members):
                    del element.attrib[name]
                    changed = True
        # url(…) can sit in any attribute (style, fill, filter, mask…).
        for name, value in list(element.attrib.items()):
            if "url(" in _css_unescape(value).lower():
                sealed = _seal_css(value)
                if sealed != value:
                    element.set(name, sealed)
                    changed = True
        if is_svg and _local(element.tag) == "style":
            # All of it, including text hidden after comments inside the element.
            css = "".join(element.itertext())
            for child in list(element):
                element.remove(child)
            element.text = _seal_css(css)
            changed = True
        # settings.xml: never refresh links on load.
        if (
            element.tag == f"{{{_CONFIG}}}config-item"
            and element.get(f"{{{_CONFIG}}}name") == "LinkUpdateMode"
            and (element.text or "").strip() != "0"
        ):
            element.text = "0"
            changed = True
    return _serialise(root, data, changed)


def _serialise(root: etree._Element, original: bytes, changed: bool) -> bytes:
    """The original bytes when nothing changed — unless they carry a DTD.

    A DOCTYPE can declare entities this parser refused to expand and another
    parser might not, so it never travels: the tree is written out without it.
    Entity references left in the tree then name nothing, which is a load error
    rather than a file read.
    """
    info = root.getroottree().docinfo
    if not changed and not info.doctype and not info.internalDTD and not info.externalDTD:
        return original
    body = etree.tostring(root, encoding="UTF-8", with_tail=False, doctype="")
    return b"<?xml version='1.0' encoding='UTF-8'?>\n" + body.lstrip()


def _seal_ooxml_part(data: bytes) -> bytes:
    """Blank Word field codes that would load a file or call another program.

    A field's instruction can be split across any number of runs ("INCLUDE" +
    "PICTURE"), so the instructions of the whole part are read as one string
    with the whitespace taken out. If a loading keyword shows up anywhere in
    it, every instruction in the part is blanked: fields then show the result
    the file already stores, which is all a render needs.
    """
    root = safe_fromstring(data)
    instructions = [
        el for el in root.iter() if isinstance(el.tag, str) and _local(el.tag) == "instrtext"
    ]
    simple = [
        (el, name)
        for el in root.iter()
        if isinstance(el.tag, str)
        for name in el.attrib
        if _local(name) == "instr"
    ]
    combined = "".join(el.text or "" for el in instructions) + "".join(
        el.get(name, "") for el, name in simple
    )
    changed = False
    if _OUTSIDE_FIELD.search(re.sub(r"\s+", "", combined)):
        for el in instructions:
            el.text = ""
        for el, name in simple:
            el.set(name, "")
        changed = True
    return _serialise(root, data, changed)


def _seal_rels(data: bytes) -> bytes:
    """Drop every OOXML relationship that points outside the package.

    Hyperlinks go too. The type a relationship declares is the document's own
    claim: one labelled "hyperlink" can still be referenced from a picture, and
    would then be fetched. Losing clickable links costs a render nothing.
    """
    root = safe_fromstring(data)
    changed = False
    for rel in list(root.iter(_RELATIONSHIP)):
        target = rel.get("Target", "")
        leaves = (
            rel.get("TargetMode", "").lower() == "external"
            or _SCHEME.match(target) is not None
            or target.startswith(("\\\\", "//"))
        )
        if leaves:
            parent = rel.getparent()
            if parent is not None:
                parent.remove(rel)
                changed = True
    return _serialise(root, data, changed)


def _looks_like_xml(name: str, data: bytes) -> bool:
    """By name *or* by content: a part LibreOffice would parse must be sealed."""
    if name.lower().endswith((".xml", ".svg", ".rels", ".rdf", ".xhtml")):
        return True
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or data[:4] == b"\x00\x00\xfe\xff":
        return True  # UTF-16 / UTF-32 text
    # Anything that opens with markup, however much padding comes first — and
    # anything that mentions a document root early on, whatever precedes it.
    if data.lstrip(b"\xef\xbb\xbf \t\r\n\f\x00").startswith(b"<"):
        return True
    head = data[:8192].lower()
    if b"<svg" in head or b"<!doctype" in head or b"<html" in head:
        return True  # whatever the first bytes claim; unparseable → refused
    # A real picture or font may carry an XML metadata packet (photos often
    # embed XMP), and refusing those would refuse ordinary documents. Only a
    # full signature earns that, and only for the bare "<?xml" marker.
    if data.startswith(_BINARY_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return False
    return b"<?xml" in head


def _kind(path: Path, source: zipfile.ZipFile, members: Set[str], allow_ooxml: bool) -> str:
    """``"odf"`` or ``"ooxml"``; raises ``ValueError`` for anything ambiguous."""
    mimetype = ""
    if "mimetype" in members:
        with source.open("mimetype") as member:
            mimetype = member.read(256).decode("ascii", errors="replace").strip()
    looks_ooxml = any(marker in members for marker in _OOXML_MARKERS)
    suffix = path.suffix.lower()

    if mimetype.startswith(_ODF_MIMETYPE_PREFIX):
        if looks_ooxml:
            raise ValueError(f"{path.name} 同時像 ODF 又像 Word 家族的檔案,不處理")
        # "text-web", "text-master", "presentation-template" → their base kind.
        family = mimetype[len(_ODF_MIMETYPE_PREFIX) :].split("-", 1)[0]
        if suffix not in _ODF_SUFFIXES.get(family, set()):
            raise ValueError(f"{path.name} 的副檔名和內容({mimetype})對不上,不處理")
        return "odf"
    if allow_ooxml and looks_ooxml and not mimetype and suffix in _OOXML_SUFFIXES:
        return "ooxml"
    raise ValueError(f"{path.name} 不是可以處理的文件格式")


def sealed_copy(path: Path, outdir: Path, *, allow_ooxml: bool = False) -> Path:
    """Write ``path`` into ``outdir`` under the same name, without outside links.

    Raises ``ValueError`` for a file that is not what its name says, that holds
    a part which should be XML and is not, or that is too large to be a real
    document; ``zipfile.BadZipFile`` for one that is not a zip at all.
    """
    path = Path(path)
    target = Path(outdir) / path.name
    if target.resolve() == path.resolve():
        raise ValueError("封住連結的副本不能寫回原檔")
    total = 0
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(target, "w") as out:
        members = {info.filename for info in source.infolist()}
        kind = _kind(path, source, members, allow_ooxml)
        for info in source.infolist():
            with source.open(info) as member:
                data = member.read(_MAX_PART_BYTES + 1)
            total += len(data)
            if len(data) > _MAX_PART_BYTES or total > _MAX_TOTAL_BYTES:
                raise ValueError(f"{path.name} 解開後太大,不處理")
            if data[:2] == b"\x1f\x8b" or info.filename.lower().endswith(".svgz"):
                # Compressed markup (.svgz) would reach LibreOffice unread.
                raise ValueError(f"{path.name} 內含壓縮過的 {info.filename},不處理")
            if data and _looks_like_xml(info.filename, data):
                try:
                    if kind == "ooxml" and not info.filename.lower().endswith(".svg"):
                        if info.filename.lower().endswith(".rels"):
                            data = _seal_rels(data)
                        else:
                            data = _seal_ooxml_part(data)
                    else:
                        data = _seal_xml(data, posixpath.dirname(info.filename), members)
                except etree.XMLSyntaxError as exc:
                    # Never pass on bytes that could not be read: a part this
                    # parser rejects but LibreOffice accepts would go unsealed.
                    raise ValueError(f"{path.name} 的 {info.filename} 讀不懂,不處理") from exc
            stored = info.filename == "mimetype"
            out.writestr(
                zipfile.ZipInfo(info.filename, date_time=info.date_time),
                data,
                compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED,
            )
    return target
