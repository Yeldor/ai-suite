"""Files and pictures dropped into Bootleg Claude, turned into what a model can read.

The page reads each dropped file and hands it over as base64. Pictures arrive already
shrunk and re-encoded by the page (PNG or JPEG, longest side <= 1568 px) and go to the
model as images, so only vision models see them. Everything else becomes text that is
put in front of the user's message:

  - PDF: the text of every page (pypdf). A scanned PDF with no text layer is read as
    page pictures instead (needs Pillow), so a vision model can read it.
  - Word (.docx), PowerPoint (.pptx), Excel (.xlsx): their text, read straight from
    the file's XML with the standard library.
  - Anything that decodes as text: code, logs, CSV, JSON, Markdown, subtitles...
  - Other binaries (programs, audio, video, archives): left out, with a plain note.

The text is capped so the message fits the model's context window (`max_chars`).
"""
from __future__ import annotations

import base64
import binascii
import codecs
import io
import os
import re
import zipfile
import xml.etree.ElementTree as ET

MAX_ITEMS = 10                  # per message
MAX_FILE_BYTES = 40 * 1024 * 1024
MAX_FILE_CHARS = 400_000        # per file, before the context cap
MAX_SCAN_PAGES = 10             # scanned-PDF pages sent as pictures
IMAGE_SIDE = 1568               # longest side for pictures made here (scanned pages)

# Never worth decoding as text.
BINARY_EXT = {
    ".exe", ".dll", ".msi", ".sys", ".bin", ".dmg", ".pkg", ".app", ".so", ".dylib", ".o",
    ".zip", ".7z", ".rar", ".gz", ".tgz", ".bz2", ".xz", ".tar", ".iso", ".img",
    ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".aif", ".aiff", ".mid",
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".m4v",
    ".psd", ".ai", ".blend", ".fbx", ".obj", ".stl", ".ttf", ".otf", ".woff", ".woff2",
    ".doc", ".xls", ".ppt", ".pages", ".numbers", ".key", ".sqlite", ".db", ".pyc",
    ".heic", ".heif", ".tif", ".tiff", ".raw", ".cr2", ".nef", ".dng",
}
OLD_OFFICE = {".doc": "Word 97-2003", ".xls": "Excel 97-2003", ".ppt": "PowerPoint 97-2003"}

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def human_size(n: int) -> str:
    n = float(n or 0)
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _b64(data: str) -> bytes:
    data = (data or "").strip()
    if data.startswith("data:"):
        data = data.split(",", 1)[-1]
    return base64.b64decode(data, validate=False)


def _image_kind(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    return None


# --------------------------------------------------------------------------- text
def decode_text(raw: bytes) -> str | None:
    """The file as text, or None when it is binary."""
    if raw.startswith(codecs.BOM_UTF8):
        return raw[3:].decode("utf-8", "replace")
    if raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return raw.decode("utf-16", "replace")
    if b"\x00" in raw[:65536]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    text = raw.decode("cp1252", "replace")
    sample = text[:20000]
    bad = sum(1 for ch in sample if (ord(ch) < 32 and ch not in "\r\n\t\f") or ch == "�")
    return text if bad <= len(sample) * 0.01 else None


# --------------------------------------------------------------------------- office
def _xml(z: zipfile.ZipFile, name: str):
    try:
        return ET.fromstring(z.read(name))
    except (KeyError, ET.ParseError):
        return None


def docx_text(z: zipfile.ZipFile) -> str:
    root = _xml(z, "word/document.xml")
    if root is None:
        return ""
    lines = []
    body = root.find(_W + "body")
    for p in (body if body is not None else root).iter(_W + "p"):
        parts = []
        for node in p.iter():
            if node.tag == _W + "t" and node.text:
                parts.append(node.text)
            elif node.tag == _W + "tab":
                parts.append("\t")
            elif node.tag in (_W + "br", _W + "cr"):
                parts.append("\n")
        lines.append("".join(parts))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def pptx_text(z: zipfile.ZipFile) -> tuple[str, int]:
    slides = []
    for name in z.namelist():
        m = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)
        if m:
            slides.append((int(m.group(1)), name))
    out = []
    for num, name in sorted(slides):
        root = _xml(z, name)
        if root is None:
            continue
        paras = []
        for p in root.iter(_A + "p"):
            t = "".join(n.text or "" for n in p.iter(_A + "t"))
            if t.strip():
                paras.append(t)
        out.append(f"--- slide {num} ---\n" + "\n".join(paras))
    return "\n\n".join(out).strip(), len(slides)


def _col_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return max(0, n - 1)


def xlsx_text(z: zipfile.ZipFile, max_chars: int) -> tuple[str, int]:
    shared = []
    ss = _xml(z, "xl/sharedStrings.xml")
    if ss is not None:
        for si in ss.iter(_S + "si"):
            shared.append("".join(t.text or "" for t in si.iter(_S + "t")))
    # sheet names in workbook order -> their files (via the workbook's relationships)
    targets = {}
    rels = _xml(z, "xl/_rels/workbook.xml.rels")
    if rels is not None:
        for r in rels.iter(_PR + "Relationship"):
            t = r.get("Target") or ""
            t = t.lstrip("/")
            targets[r.get("Id")] = t if t.startswith("xl/") else "xl/" + t
    sheets = []
    wb = _xml(z, "xl/workbook.xml")
    if wb is not None:
        for s in wb.iter(_S + "sheet"):
            path = targets.get(s.get(_R + "id"))
            if path:
                sheets.append((s.get("name") or path, path))
    if not sheets:
        sheets = [(n, n) for n in sorted(z.namelist()) if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)]
    out, used = [], 0
    for name, path in sheets:
        root = _xml(z, path)
        if root is None:
            continue
        rows = []
        for row in root.iter(_S + "row"):
            cells = {}
            for c in row.iter(_S + "c"):
                t = c.get("t")
                v = c.find(_S + "v")
                if t == "s" and v is not None and (v.text or "").isdigit():
                    i = int(v.text)
                    val = shared[i] if i < len(shared) else ""
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(_S + "t"))
                elif t == "b" and v is not None:
                    val = "TRUE" if v.text == "1" else "FALSE"
                else:
                    val = v.text if v is not None and v.text else ""
                if val != "":
                    cells[_col_index(c.get("r") or "A")] = val.replace("\t", " ").replace("\n", " ")
            if cells:
                width = max(cells) + 1
                rows.append("\t".join(cells.get(i, "") for i in range(width)))
                used += len(rows[-1]) + 1
                if used > max_chars:
                    break
        out.append(f"--- sheet: {name} ---\n" + "\n".join(rows))
        if used > max_chars:
            break
    return "\n\n".join(out).strip(), len(sheets)


# --------------------------------------------------------------------------- pdf
def _shrink_to_b64(img) -> str | None:
    """A PIL image -> base64 JPEG (or PNG for images with transparency)."""
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        return None
    img.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
    buf = io.BytesIO()
    if img.mode in ("RGBA", "LA", "P"):
        img.convert("RGBA").save(buf, "PNG", optimize=True)
    else:
        img.convert("RGB").save(buf, "JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def pdf_read(raw: bytes, want_scans: bool = True) -> dict:
    """{"text", "pages", "images", "note"} for a PDF."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return {"text": "", "pages": 0, "images": [],
                "note": "can't read PDFs yet: the PDF reader (pypdf) isn't installed. Run setup again."}
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    raise ValueError
            except Exception:  # noqa: BLE001
                return {"text": "", "pages": 0, "images": [], "note": "is password-protected, so it can't be read"}
        pages = list(reader.pages)
    except Exception as e:  # noqa: BLE001 - a broken PDF must not break the message
        return {"text": "", "pages": 0, "images": [], "note": f"couldn't be opened as a PDF ({type(e).__name__})"}
    chunks, chars = [], 0
    for i, page in enumerate(pages, 1):
        try:
            t = (page.extract_text() or "").strip()
        except Exception:  # noqa: BLE001
            t = ""
        chars += len(t)
        chunks.append(f"--- page {i} ---\n{t}" if t else f"--- page {i} --- (no text on this page)")
    result = {"text": "\n\n".join(chunks), "pages": len(pages), "images": [], "note": ""}
    # A scan: hardly any text. Send the page pictures instead so a vision model can read them.
    if want_scans and pages and chars < 40 * len(pages):
        imgs = []
        for page in pages[:MAX_SCAN_PAGES]:
            try:
                found = list(page.images)
            except Exception:  # noqa: BLE001 - no Pillow, or an image filter pypdf can't decode
                found = []
            best = None
            for im in found:
                try:
                    pil = im.image
                    if best is None or pil.width * pil.height > best.width * best.height:
                        best = pil
                except Exception:  # noqa: BLE001
                    continue
            if best is not None:
                b = _shrink_to_b64(best)
                if b:
                    imgs.append(b)
        if imgs:
            result["images"] = imgs
            result["text"] = ""
            more = f" (the first {MAX_SCAN_PAGES})" if len(pages) > MAX_SCAN_PAGES else ""
            result["note"] = f"is a scan, so its pages{more} were sent as pictures"
        elif chars == 0:
            result["note"] = "has no text in it (probably a scan) and its pages couldn't be turned into pictures"
    return result


# --------------------------------------------------------------------------- main
def prepare(items: list, max_chars: int = 60_000) -> dict:
    """Turn the page's attachment list into what the model gets.

    Returns {"text": file blocks to put before the message, "images": [base64],
             "meta": [what the chat shows per attachment], "notes": [plain lines for the log]}.
    """
    out = {"text": "", "images": [], "meta": [], "notes": []}
    if not isinstance(items, list):
        return out
    if len(items) > MAX_ITEMS:
        out["notes"].append(f"Only the first {MAX_ITEMS} attachments were used.")
        items = items[:MAX_ITEMS]
    blocks = []
    budget = max(2000, int(max_chars))
    for it in items:
        if not isinstance(it, dict):
            continue
        name = os.path.basename(str(it.get("name") or "file"))[:200]
        ext = os.path.splitext(name)[1].lower()
        meta = {"name": name, "kind": "file", "size": int(it.get("size") or 0)}
        if it.get("thumb") and str(it["thumb"]).startswith("data:image/"):
            meta["thumb"] = str(it["thumb"])[:60_000]
        out["meta"].append(meta)
        try:
            raw = _b64(it.get("data") or "")
        except (binascii.Error, ValueError):
            meta["note"] = "couldn't be read"
            out["notes"].append(f"{name} couldn't be read.")
            continue
        meta["size"] = meta["size"] or len(raw)
        if len(raw) > MAX_FILE_BYTES:
            meta["note"] = f"too big ({human_size(len(raw))}; the limit is {human_size(MAX_FILE_BYTES)})"
            out["notes"].append(f"{name} was left out: {meta['note']}.")
            continue

        # pictures (already shrunk by the page)
        if it.get("kind") == "image":
            if _image_kind(raw):
                meta["kind"] = "image"
                out["images"].append(base64.b64encode(raw).decode("ascii"))
            else:
                meta["note"] = "isn't a picture this app can read"
                out["notes"].append(f"{name} was left out: it isn't a PNG or JPEG picture.")
            continue

        text, extra, note = None, "", ""
        if ext == ".pdf" or raw.startswith(b"%PDF"):
            r = pdf_read(raw)
            text = r["text"]
            note = r["note"]
            extra = f' pages="{r["pages"]}"' if r["pages"] else ""
            if r["images"]:
                meta["kind"] = "pdf-scan"
                out["images"].extend(r["images"])
            meta["pages"] = r["pages"]
        elif ext in (".docx", ".pptx", ".xlsx", ".docm", ".pptm", ".xlsm") or (
                raw.startswith(b"PK") and ext not in BINARY_EXT):
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    names = set(z.namelist())
                    if "word/document.xml" in names:
                        text = docx_text(z)
                    elif any(n.startswith("ppt/slides/") for n in names):
                        text, n = pptx_text(z)
                        extra = f' slides="{n}"'
                    elif "xl/workbook.xml" in names:
                        text, n = xlsx_text(z, min(budget, MAX_FILE_CHARS))
                        extra = f' sheets="{n}"'
                    else:
                        note = "is a zip archive; unzip it and drop the files inside"
            except zipfile.BadZipFile:
                note = "couldn't be opened"
        elif ext in (".tif", ".tiff", ".bmp", ".webp", ".gif"):
            # A picture the page couldn't open itself: try Pillow.
            b = None
            try:
                from PIL import Image
                b = _shrink_to_b64(Image.open(io.BytesIO(raw)))
            except Exception:  # noqa: BLE001 - no Pillow, or not a picture after all
                b = None
            if b:
                meta["kind"] = "image"
                out["images"].append(b)
                continue
            note = "is a picture this app can't open; save it as PNG or JPG"
        elif ext in OLD_OFFICE:
            note = (f"is an old {OLD_OFFICE[ext]} file; save it as "
                    f"{'.docx' if ext == '.doc' else '.xlsx' if ext == '.xls' else '.pptx'} and drop it again")
        elif ext in BINARY_EXT:
            note = "isn't a kind of file the model can read"
        else:
            text = decode_text(raw)
            if text is None:
                note = "isn't text, so the model can't read it"

        if note:
            # A scan read as pictures worked fine: that's information, not a problem.
            meta["info" if meta["kind"] == "pdf-scan" else "note"] = note
            out["notes"].append(f"{name} {note}.")
        if not text:
            if not note:
                meta["note"] = "has no text in it"
                out["notes"].append(f"{name} has no text in it.")
            continue
        text = text.replace("\r\n", "\n")
        full = len(text)
        cap = min(MAX_FILE_CHARS, budget)
        if cap <= 0:
            meta["note"] = "left out: the other files already fill the model's memory"
            out["notes"].append(f"{name} was left out: the other files already fill the model's memory.")
            continue
        if full > cap:
            text = text[:cap] + f"\n[... cut here: the file goes on for {full - cap:,} more characters]"
            meta["note"] = f"only the first {cap:,} of {full:,} characters fit"
            out["notes"].append(f"{name}: only the first {cap:,} of {full:,} characters fit in the model's memory.")
        budget -= min(full, cap)
        meta["chars"] = full
        blocks.append(f'<file name="{name}"{extra}>\n{text}\n</file>')
    out["text"] = "\n\n".join(blocks)
    return out
