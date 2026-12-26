#!/usr/bin/env python3
"""
Convert PDFs dropped into incoming/ into Markdown under content/.

Extraction strategy (per page):
  1. Text layer present  → PyMuPDF, dual-column aware (公报 left→right)
  2. Image-only / scanned → Tesseract Chinese OCR (chi_sim), two-column split
  3. Fallback            → markitdown/pdfminer

Post-process:
  - fullwidth → halfwidth digits/letters
  - strip 公报 running headers / page numbers
  - join soft line-wraps from justified Chinese typesetting
  - emit blank lines between 第N条 / 章 so Markdown renders one article per paragraph
  - normalize conversion artifacts (private-use glyphs, non-standard brackets)
    so every new file landing in content/ is already clean

After successful conversion the source PDF is deleted (keeps the repo light).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

INCOMING_ROOT = Path("incoming")
CONTENT_ROOT = Path("content")

SUBFOLDERS = [
    "01_Constitution",
    "02_Statutes",
    "03_Administrative_Regulations",
    "04_Local_Regulations",
    "05_Rules",
    "06_Judicial_Interpretations",
    "07_Authoritative_Cases",
    "08_Judicial_Guidance_Documents",
    "09_Local_Judicial_Guidance",
    "10_Other_Authoritative_Materials",
]

MIN_CJK_PAGE = 8
MIN_CJK_DOC = 30

OCR_DPI = 280
OCR_LANG = "chi_sim+eng"

_FW_TRANS = str.maketrans(
    {
        **{ord("０") + i: ord("0") + i for i in range(10)},
        **{ord("Ａ") + i: ord("A") + i for i in range(26)},
        **{ord("ａ") + i: ord("a") + i for i in range(26)},
        ord("　"): " ",
        ord("（"): "(",
        ord("）"): ")",
    }
)

# Private-use glyph that appears in some 公报 text-layer extractions
# (U+100170 stands in for 年). Mapped early so later header regexes see clean text.
_GLYPH_MAP = str.maketrans({
    "\U00100170": "\u5e74",  # ခ70 → 年
})

# Non-standard title brackets that some PDF fonts emit
_BRACKET_MAP = str.maketrans({
    "\u2039": "\u3008",  # ‹ → 〈
    "\u203a": "\u3009",  # › → 〉
    "\u00ab": "\u300a",  # « → 《
    "\u00bb": "\u300b",  # » → 》
})

_ARTIFACT_MAP = str.maketrans({**_GLYPH_MAP, **_BRACKET_MAP})

# Residual mid-paragraph running-header fragments after glyph mapping
_HEADER_FRAG = re.compile(
    r"全国人民代表大会常务委员会公报\d{4}年\d+"
)

_HEADER_RE = re.compile(
    r"^\s*全国人民代表大会常务委员会公报[\d０-９·\.\s\U00100170]+\s*$",
    re.MULTILINE,
)
_PAGE_NUM_RE = re.compile(
    r"^\s*[—\-–]\s*[\d０-９]+\s*[—\-–]\s*$",
    re.MULTILINE,
)
_STRUCT_START = re.compile(
    r"^(第[一二三四五六七八九十百千零〇\d]+[编章节条分节]"
    r"|[（(][一二三四五六七八九十\d]+[)）]"
    r"|\d+[、.]\s"
    r"|附\s*则"
    r"|[一二三四五六七八九十]+、"
    r"|目\s*录)"
)
_TITLE_ONLY = re.compile(
    r"^(中华人民共和国主席令"
    r"|第[一二三四五六七八九十百零〇\d]+号"
    r"|\d{4}年\d{1,2}月\d{1,2}日"
    r"|中华人民共和国主席\s*[\u4e00-\u9fff]{2,4}"
    r"|中华人民共和国[\u4e00-\u9fff·]{2,30}法"
    r"|目\s*录)$"
)
_SENT_END = set("。！？；：”』」）】》…")
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")


def safe_name(name: str) -> str:
    name = name or "untitled"
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\-\.]+", "_", name, flags=re.UNICODE)
    return cleaned.strip("_ ")[:120] or "untitled"


def source_stamp(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def archive_verified(
    source: Path, destination: Path, data: bytes, expected: tuple[int, ...]
) -> bool:
    """Publish complete bytes without replacing any existing destination."""
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Expected a regular input file: {source}")
    if source_stamp(source) != expected:
        raise OSError(f"Input changed during conversion: {source}")
    if not data.strip():
        raise ValueError(f"Empty output for {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = False
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as out:
            staged = Path(out.name)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if staged.read_bytes() != data:
            raise OSError(f"Staging verification failed for {source}")
        try:
            # Link only if absent, even if another writer won the race.
            os.link(staged, destination)
            created = True
        except FileExistsError:
            pass
        if (destination.is_symlink() or not destination.is_file()
                or destination.read_bytes() != data):
            raise FileExistsError(
                f"Conflict at {destination}. Both files retained. "
                f"Review or rename {source} before retrying."
            )
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    if source_stamp(source) != expected:
        raise OSError(f"Input changed during archiving: {source}")
    source.unlink()
    print(f"  {'WROTE' if created else 'IDENTICAL'} {destination}")
    return created


def cjk_count(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def join_soft_wraps(text: str) -> str:
    """Join mid-sentence wraps; keep each 第N条 / 章 as its own Markdown paragraph.

    Markdown collapses single newlines to spaces — so structural breaks MUST
    emit a blank line (\n\n), otherwise the whole statute becomes one wall of text.
    """
    lines = [ln.rstrip() for ln in text.split("\n")]
    out: list[str] = []
    buf = ""

    def flush(paragraph: bool = False) -> None:
        nonlocal buf
        if buf:
            out.append(buf)
            buf = ""
            if paragraph:
                out.append("")

    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()

        if not stripped:
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if buf and j < n:
                nxt = lines[j].strip()
                # soft-join across blank when mid-sentence continues
                if (
                    buf[-1] not in _SENT_END
                    and not _STRUCT_START.match(nxt)
                    and not _PAGE_NUM_RE.match(nxt)
                    and not _TITLE_ONLY.match(buf)
                ):
                    i += 1
                    continue
            flush(paragraph=True)
            i += 1
            continue

        if _PAGE_NUM_RE.match(stripped) or _HEADER_RE.match(stripped):
            i += 1
            continue

        if _STRUCT_START.match(stripped):
            flush(paragraph=True)
            buf = stripped
            i += 1
            continue

        if not buf:
            buf = stripped
            i += 1
            continue

        if buf[-1] in _SENT_END:
            flush(paragraph=True)
            buf = stripped
            i += 1
            continue

        if _TITLE_ONLY.match(buf):
            flush(paragraph=True)
            buf = stripped
            i += 1
            continue

        # short standalone line (e.g. signature) before a title/date
        if (
            len(buf) <= 25
            and not any(c in buf for c in "。；，、")
            and (
                _TITLE_ONLY.match(stripped)
                or stripped.startswith("《")
                or stripped.startswith("中华人民共和国")
                or re.match(r"^\d{4}年", stripped)
            )
        ):
            flush(paragraph=True)
            buf = stripped
            i += 1
            continue

        # mid-sentence soft wrap → join
        buf = buf + stripped
        i += 1

    flush(paragraph=False)
    result = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return result.strip()


def normalize_artifacts(text: str) -> str:
    """Map private-use glyphs + non-standard brackets; strip residual headers.

    Called on every newly written content/ file so the authoritative text
    stays clean without a separate pass.
    """
    text = text.translate(_ARTIFACT_MAP)
    text = _HEADER_FRAG.sub("", text)
    text = re.sub(r" {2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def cleanup_text(text: str) -> str:
    text = text.translate(_FW_TRANS)
    # Map PUA early so the header regex can see ordinary digits/年
    text = text.translate(_GLYPH_MAP)
    text = _HEADER_RE.sub("", text)
    text = _PAGE_NUM_RE.sub("", text)
    text = join_soft_wraps(text)
    text = normalize_artifacts(text)  # brackets + residual header fragments
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _blocks_to_columns(page) -> str:
    """Extract blocks with 公报 dual-column reading order.

    Gazette layout: full-width headers first, then entire left column
    top→bottom, then entire right column top→bottom.
    """
    blocks = page.get_text("blocks", sort=True) or []
    items: list[tuple] = []
    for b in blocks:
        if len(b) < 7:
            continue
        x0, y0, x1, y1, txt, _bno, btype = (
            b[0], b[1], b[2], b[3], b[4], b[5], b[6]
        )
        if btype != 0:
            continue
        if not (txt or "").strip():
            continue
        cleaned = re.sub(r"\s*\n\s*", "", txt.strip())
        items.append((x0, y0, x1, y1, cleaned))

    if not items:
        return ""

    page_w = float(page.rect.width)
    mid = page_w / 2.0
    key = lambda b: (round(b[1], 1), b[0])

    left: list = []
    right: list = []
    spanning: list = []
    for x0, y0, x1, y1, t in items:
        w = x1 - x0
        if x1 <= mid + 8 and w < page_w * 0.50:
            left.append((x0, y0, x1, y1, t))
        elif x0 >= mid - 8 and w < page_w * 0.50:
            right.append((x0, y0, x1, y1, t))
        else:
            spanning.append((x0, y0, x1, y1, t))

    def is_running(t: str) -> bool:
        return bool(_HEADER_RE.search(t)) or bool(_PAGE_NUM_RE.match(t.strip()))

    body_left = [b for b in left if not is_running(b[4])]
    body_right = [b for b in right if not is_running(b[4])]
    lc = sum(cjk_count(b[4]) for b in body_left)
    rc = sum(cjk_count(b[4]) for b in body_right)
    dual = (
        lc >= MIN_CJK_PAGE
        and rc >= MIN_CJK_PAGE
        and min(lc, rc) / max(lc, rc) > 0.12
    )

    if not dual:
        return "\n".join(b[4] for b in sorted(items, key=key))

    dual_top = None
    for lb in body_left:
        for rb in body_right:
            if abs(lb[1] - rb[1]) < 50:
                y = min(lb[1], rb[1])
                dual_top = y if dual_top is None else min(dual_top, y)
    if dual_top is None:
        dual_top = min(b[1] for b in body_left + body_right)

    top: list = []
    col_l: list = []
    col_r: list = []
    for b in items:
        x0, y0, x1, y1, t = b
        w = x1 - x0
        if y0 < dual_top - 2:
            top.append(b)
        elif x1 <= mid + 8 and w < page_w * 0.50:
            col_l.append(b)
        elif x0 >= mid - 8 and w < page_w * 0.50:
            col_r.append(b)
        else:
            top.append(b)

    parts = (
        [b[4] for b in sorted(top, key=key)]
        + [b[4] for b in sorted(col_l, key=key)]
        + [""]
        + [b[4] for b in sorted(col_r, key=key)]
    )
    return "\n".join(parts)


def extract_text_layer(pdf_path: Path) -> tuple[str | None, str]:
    try:
        import fitz
    except ImportError:
        return None, "no-fitz"

    try:
        doc = fitz.open(pdf_path)
        parts: list[str] = []
        for page in doc:
            t = _blocks_to_columns(page)
            if not t.strip():
                t = page.get_text("text", sort=True) or ""
            if t.strip():
                parts.append(t.strip())
        doc.close()
        raw = "\n\n".join(parts).strip()
        if cjk_count(raw) < MIN_CJK_DOC:
            return None, f"text-layer-low-cjk={cjk_count(raw)}"
        return raw, "text-layer"
    except Exception as e:
        print(f"  text-layer fail {pdf_path.name}: {e}")
        return None, f"text-layer-error:{e}"


def _tesseract_available() -> bool:
    try:
        r = subprocess.run(
            ["tesseract", "--list-langs"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        langs = (r.stdout or "") + (r.stderr or "")
        return "chi_sim" in langs
    except Exception:
        return False


def _ocr_clip_tesseract(page, clip, dpi: int, tmpdir: Path) -> str:
    import fitz

    mat = fitz.Matrix(dpi / 72.0, dpi / 72.0)
    pix = page.get_pixmap(matrix=mat, clip=clip, colorspace=fitz.csGRAY)
    img_path = tmpdir / f"clip_{int(clip.x0)}_{int(clip.y0)}.png"
    pix.save(str(img_path))
    out_base = tmpdir / f"out_{int(clip.x0)}_{int(clip.y0)}"
    cmd = [
        "tesseract",
        str(img_path),
        str(out_base),
        "-l",
        OCR_LANG,
        "--psm",
        "6",
        "-c",
        "preserve_interword_spaces=1",
    ]
    subprocess.run(cmd, capture_output=True, timeout=180)
    txt_path = Path(str(out_base) + ".txt")
    if not txt_path.exists():
        return ""
    return txt_path.read_text(encoding="utf-8", errors="ignore").strip()


def ocr_page_two_column(page, dpi: int = OCR_DPI) -> str:
    import fitz

    w, h = float(page.rect.width), float(page.rect.height)
    left_clip = fitz.Rect(0, 0, w * 0.52, h)
    right_clip = fitz.Rect(w * 0.48, 0, w, h)

    with tempfile.TemporaryDirectory(prefix="prc_ocr_") as td:
        tmp = Path(td)
        left = _ocr_clip_tesseract(page, left_clip, dpi, tmp)
        right = _ocr_clip_tesseract(page, right_clip, dpi, tmp)
    parts = [p for p in (left, right) if p]
    return "\n\n".join(parts)


def ocr_page_full(page, dpi: int = OCR_DPI) -> str:
    try:
        tp = page.get_textpage_ocr(language=OCR_LANG, dpi=dpi, full=True)
        return (page.get_text("text", textpage=tp, sort=True) or "").strip()
    except Exception as e:
        print(f"  textpage_ocr fail: {e}")
        return ""


def extract_with_ocr(pdf_path: Path) -> tuple[str | None, str]:
    if not _tesseract_available():
        print("  OCR skipped: tesseract chi_sim not available")
        return None, "ocr-unavailable"

    try:
        import fitz
    except ImportError:
        return None, "no-fitz"

    try:
        doc = fitz.open(pdf_path)
        parts: list[str] = []
        n = doc.page_count
        print(f"  OCR pages={n} dpi={OCR_DPI} lang={OCR_LANG}")
        for i, page in enumerate(doc):
            t = ocr_page_two_column(page)
            if cjk_count(t) < MIN_CJK_PAGE:
                t2 = ocr_page_full(page)
                if cjk_count(t2) > cjk_count(t):
                    t = t2
            if t.strip():
                parts.append(t.strip())
            if (i + 1) % 5 == 0 or i + 1 == n:
                print(f"    ocr progress {i + 1}/{n}")
        doc.close()
        raw = "\n\n".join(parts).strip()
        if cjk_count(raw) < MIN_CJK_DOC:
            return None, f"ocr-low-cjk={cjk_count(raw)}"
        return raw, "ocr"
    except Exception as e:
        print(f"  OCR fail {pdf_path.name}: {e}")
        return None, f"ocr-error:{e}"


def extract_with_markitdown(pdf_path: Path) -> tuple[str | None, str]:
    try:
        from markitdown import MarkItDown

        md = MarkItDown()
        result = md.convert(str(pdf_path))
        text = (result.text_content or "").strip()
        if cjk_count(text) < MIN_CJK_DOC:
            return None, f"markitdown-low-cjk={cjk_count(text)}"
        return text, "markitdown"
    except Exception as e:
        print(f"  markitdown fail {pdf_path.name}: {e}")
        return None, f"markitdown-error:{e}"


def extract_text(pdf_path: Path) -> tuple[str | None, str]:
    text, note = extract_text_layer(pdf_path)
    if text:
        print(f"  engine=text-layer ({note})")
        return cleanup_text(text), "text-layer"

    print(f"  text-layer insufficient ({note}), trying OCR…")
    text, note = extract_with_ocr(pdf_path)
    if text:
        print(f"  engine=ocr ({note})")
        return cleanup_text(text), "ocr"

    print(f"  OCR insufficient ({note}), trying markitdown…")
    text, note = extract_with_markitdown(pdf_path)
    if text:
        print(f"  engine=markitdown ({note})")
        return cleanup_text(text), "markitdown"

    return None, note


def convert_one(pdf_path: Path, out_dir: Path) -> bool:
    expected = source_stamp(pdf_path)
    text, engine = extract_text(pdf_path)
    if not text:
        raise ValueError(f"Empty extraction for {pdf_path.name} ({engine})")

    cjk = cjk_count(text)
    if cjk < MIN_CJK_DOC:
        raise ValueError(f"Only {cjk} CJK characters in {pdf_path.name}. Check extraction before archiving.")

    base = safe_name(pdf_path.stem)
    out_path = out_dir / f"{base}.md"

    header = (
        f"# {pdf_path.stem}\n\n"
        f"> original PDF: `{pdf_path.name}`  \n"
        f"> folder: `{out_dir.name}`  \n"
        f"> engine: `{engine}`\n\n"
    )
    full = header + text

    return archive_verified(pdf_path, out_path, full.encode("utf-8"), expected)


def main() -> int:
    changed = 0
    errors = 0
    total_pdfs = 0

    tess_ok = _tesseract_available()
    print(f"tesseract chi_sim available: {tess_ok}")

    for sub in SUBFOLDERS:
        src_dir = INCOMING_ROOT / sub
        if not src_dir.is_dir():
            print(f"(no folder) {src_dir}")
            continue

        pdfs = sorted(f for f in src_dir.iterdir() if f.suffix.lower() == ".pdf")
        if not pdfs:
            print(f"(empty)    {src_dir}")
            continue

        print(f"\n=== {sub} ({len(pdfs)} PDF(s)) ===")
        out_dir = CONTENT_ROOT / sub

        for pdf in pdfs:
            total_pdfs += 1
            print(f"\n--- {pdf.name} ---")
            try:
                if convert_one(pdf, out_dir):
                    changed += 1
            except (OSError, ValueError) as exc:
                print(f"  REVIEW: {exc}", file=sys.stderr)
                errors += 1

    print(f"\nDone. scanned={total_pdfs}  written={changed}  review={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
