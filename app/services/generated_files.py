"""Turn documents the agent wrote into email attachments: PDF, Word, PowerPoint, Excel,
CSV, HTML and text.

The model only writes text (Markdown, or CSV for .csv); this code decides what each file
can contain. No raw HTML, scripts, images, formulas or macros come from model output, so a
reply can't pull local files into a document, run code, or plant a formula in a spreadsheet.
"""

import base64
import csv
import io
import re
from dataclasses import dataclass, field

import markdown
import pymupdf
from docx import Document as WordDocument
from docx.shared import Pt
from openpyxl import Workbook
from openpyxl.styles import Font
from pptx import Presentation
from pptx.util import Inches
from pptx.util import Pt as PptPt

from app.agent.schemas import GeneratedFile

MAX_FILES_PER_REPLY = 3
MAX_CONTENT_CHARS = 60_000

CONTENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "csv": "text/csv",
    "html": "text/html",
    "txt": "text/plain",
    "md": "text/markdown",
}


def safe_filename(name: str, extension: str) -> str:
    """A plain file name with the right extension, whatever the model wrote."""
    stem = re.sub(r"\.\w{1,5}$", "", name.strip())
    stem = re.sub(r"[^\w\- ]+", "", stem).strip().replace(" ", "-")[:80]
    return f"{stem or 'document'}.{extension}"


# --- A small Markdown reader, shared by the Word, PowerPoint and Excel builders ------------------


@dataclass
class Block:
    kind: str  # heading, paragraph, bullets, numbered, table, code
    text: str = ""
    level: int = 0
    items: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)


HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
TABLE_SEPARATOR = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$")
INLINE = re.compile(r"(\*\*[^*]+\*\*|\*[^*\s][^*]*\*|`[^`]+`)")


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def parse_markdown(text: str) -> list[Block]:
    blocks: list[Block] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
        elif line.strip().startswith("```"):
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            blocks.append(Block("code", text="\n".join(code)))
            i += 1
        elif match := HEADING.match(line):
            blocks.append(Block("heading", text=match.group(2).strip(), level=len(match.group(1))))
            i += 1
        elif line.lstrip().startswith("|"):
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                if not TABLE_SEPARATOR.match(lines[i].strip()):
                    rows.append(_cells(lines[i]))
                i += 1
            blocks.append(Block("table", rows=rows))
        elif BULLET.match(line) or NUMBERED.match(line):
            pattern = BULLET if BULLET.match(line) else NUMBERED
            items = []
            while i < len(lines) and (match := pattern.match(lines[i])):
                items.append(match.group(1).strip())
                i += 1
            blocks.append(Block("bullets" if pattern is BULLET else "numbered", items=items))
        else:
            para = []
            while (
                i < len(lines)
                and lines[i].strip()
                and not (
                    HEADING.match(lines[i])
                    or BULLET.match(lines[i])
                    or NUMBERED.match(lines[i])
                    or lines[i].lstrip().startswith(("|", "```"))
                )
            ):
                para.append(lines[i].strip())
                i += 1
            blocks.append(Block("paragraph", text=" ".join(para)))
    return blocks


def inline_parts(text: str) -> list[tuple[str, str]]:
    """Split a line into (text, style) pieces; style is "", "bold", "italic" or "code"."""
    parts = []
    for part in INLINE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            parts.append((part[2:-2], "bold"))
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            parts.append((part[1:-1], "code"))
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            parts.append((part[1:-1], "italic"))
        else:
            parts.append((part, ""))
    return parts


def plain(text: str) -> str:
    """Inline Markdown markers removed: for spreadsheet cells and CSV."""
    return INLINE.sub(lambda m: m.group(0).strip("*`"), text)


# --- PDF ---------------------------------------------------------------------------

PAGE = pymupdf.paper_rect("a4")
MARGIN = 54  # 0.75 inch
PDF_CSS = """
body { font-family: sans-serif; font-size: 11pt; line-height: 1.4; }
h1 { font-size: 20pt; margin-bottom: 8pt; }
h2 { font-size: 15pt; margin-top: 14pt; }
h3 { font-size: 12.5pt; margin-top: 10pt; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0; }
th, td { border: 1px solid #999; padding: 3pt 5pt; font-size: 10pt; }
th { background-color: #eee; }
code, pre { font-family: monospace; font-size: 9.5pt; }
blockquote { color: #555; margin-left: 12pt; }
"""


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;")


# Links may only point to web pages or email addresses: no javascript:, file: or data:.
UNSAFE_LINK = re.compile(r'href="(?!https?://|mailto:)[^"]*"')


def markdown_html(title: str, content: str) -> str:
    """Markdown to HTML with no raw HTML, no images and only web/mailto links."""
    # Escape HTML first, so any tags in the content show as text instead of rendering.
    md = markdown.Markdown(extensions=["tables", "sane_lists", "fenced_code"])
    for pattern in ("image_link", "image_reference", "short_image_ref"):
        if pattern in md.inlinePatterns:
            md.inlinePatterns.deregister(pattern)
    html = UNSAFE_LINK.sub('href="#"', md.convert(_escape(content)))
    if title.strip():
        html = f"<h1>{_escape(title.strip())}</h1>\n{html}"
    return html


def build_pdf(title: str, content: str) -> bytes:
    story = pymupdf.Story(
        html=markdown_html(title, content),
        user_css=PDF_CSS,
        archive=pymupdf.Archive(),  # empty: nothing outside the HTML can be loaded
    )
    buffer = io.BytesIO()
    writer = pymupdf.DocumentWriter(buffer)
    frame = PAGE + (MARGIN, MARGIN, -MARGIN, -MARGIN)
    more = True
    while more:
        device = writer.begin_page(PAGE)
        more, _ = story.place(frame)
        story.draw(device)
        writer.end_page()
    writer.close()
    return buffer.getvalue()


# --- Word --------------------------------------------------------------------------


def _add_runs(paragraph, text: str) -> None:
    for part, style in inline_parts(text):
        run = paragraph.add_run(part)
        if style == "bold":
            run.bold = True
        elif style == "italic":
            run.italic = True
        elif style == "code":
            run.font.name = "Courier New"


def build_docx(title: str, content: str) -> bytes:
    doc = WordDocument()
    if title.strip():
        doc.add_heading(title.strip(), level=0)
    for block in parse_markdown(content):
        if block.kind == "heading":
            doc.add_heading(plain(block.text), level=min(block.level, 4))
        elif block.kind == "paragraph":
            _add_runs(doc.add_paragraph(), block.text)
        elif block.kind in ("bullets", "numbered"):
            style = "List Bullet" if block.kind == "bullets" else "List Number"
            for item in block.items:
                _add_runs(doc.add_paragraph(style=style), item)
        elif block.kind == "code":
            run = doc.add_paragraph().add_run(block.text)
            run.font.name, run.font.size = "Courier New", Pt(9)
        elif block.kind == "table" and block.rows:
            width = max(len(row) for row in block.rows)
            table = doc.add_table(rows=0, cols=width)
            table.style = "Table Grid"
            for r, row in enumerate(block.rows):
                cells = table.add_row().cells
                for c, value in enumerate(row):
                    paragraph = cells[c].paragraphs[0]
                    _add_runs(paragraph, value)
                    if r == 0:
                        for run in paragraph.runs:
                            run.bold = True
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


# --- PowerPoint --------------------------------------------------------------------

SLIDE_LINES = 8  # text lines per slide before it continues on the next one
SLIDE_TABLE_ROWS = 12  # table rows per slide, header included


def _pptx_runs(paragraph, text: str) -> None:
    for part, style in inline_parts(text):
        run = paragraph.add_run()
        run.text = part
        run.font.bold = style == "bold" or None
        run.font.italic = style == "italic" or None
        if style == "code":
            run.font.name = "Courier New"


def _slide_sections(title: str, content: str) -> list[tuple[str, list[Block]]]:
    """Each '#' or '##' heading starts a slide; the blocks below it go on that slide."""
    sections: list[tuple[str, list[Block]]] = []
    for block in parse_markdown(content):
        if block.kind == "heading" and block.level <= 2:
            sections.append((plain(block.text), []))
        else:
            if not sections:
                sections.append((title, []))
            sections[-1][1].append(block)
    return sections


def _text_lines(blocks: list[Block]) -> list[tuple[str, bool]]:
    """(line, is_subheading) for every non-table block."""
    lines = []
    for block in blocks:
        if block.kind == "heading":
            lines.append((block.text, True))
        elif block.kind == "paragraph":
            lines.append((block.text, False))
        elif block.kind == "bullets":
            lines += [(item, False) for item in block.items]
        elif block.kind == "numbered":
            lines += [(f"{n}. {item}", False) for n, item in enumerate(block.items, 1)]
        elif block.kind == "code":
            lines += [(f"`{line}`", False) for line in block.text.splitlines() if line.strip()]
    return lines


def _continued(heading: str, page: int) -> str:
    return heading if page == 0 else f"{heading} (cont.)"


def build_pptx(title: str, content: str) -> bytes:
    deck = Presentation()  # the default 4:3 template
    cover = deck.slides.add_slide(deck.slide_layouts[0])
    cover.shapes.title.text = title.strip() or "Presentation"
    cover.placeholders[1].text = ""
    for heading, blocks in _slide_sections(title, content):
        lines = _text_lines(blocks)
        for page, start in enumerate(range(0, len(lines), SLIDE_LINES)):
            slide = deck.slides.add_slide(deck.slide_layouts[1])  # title and content
            slide.shapes.title.text = _continued(heading, page)
            frame = slide.placeholders[1].text_frame
            frame.word_wrap = True
            for i, (line, is_subheading) in enumerate(lines[start : start + SLIDE_LINES]):
                paragraph = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
                _pptx_runs(paragraph, f"**{plain(line)}**" if is_subheading else line)
                paragraph.font.size = PptPt(20)
        for table_block in (b for b in blocks if b.kind == "table" and b.rows):
            header, body = table_block.rows[0], table_block.rows[1:] or [[]]
            width = max(len(row) for row in table_block.rows)
            step = SLIDE_TABLE_ROWS - 1
            for page, start in enumerate(range(0, len(body), step)):
                rows = [header] + body[start : start + step]
                slide = deck.slides.add_slide(deck.slide_layouts[5])  # title only
                slide.shapes.title.text = _continued(heading, page)
                table = slide.shapes.add_table(
                    len(rows), width, Inches(0.5), Inches(1.6), Inches(9), Inches(0.4) * len(rows)
                ).table
                for r, row in enumerate(rows):
                    for c in range(width):
                        paragraph = table.cell(r, c).text_frame.paragraphs[0]
                        _pptx_runs(paragraph, row[c] if c < len(row) else "")
                        paragraph.font.size = PptPt(12)
        if not blocks:  # a heading with nothing under it: a section divider slide
            slide = deck.slides.add_slide(deck.slide_layouts[5])
            slide.shapes.title.text = heading
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


# --- Spreadsheets ------------------------------------------------------------------

NUMBER = re.compile(r"^-?(0|[1-9]\d{0,2}(,\d{3})+|[1-9]\d*)(\.\d+)?$")
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def cell_value(text: str) -> str | int | float:
    """Numbers become numbers (so they can be summed); everything else stays text."""
    text = plain(text).strip()
    if NUMBER.match(text):
        number = float(text.replace(",", ""))
        return int(number) if number.is_integer() and "." not in text else number
    return text


def _tables(content: str) -> list[tuple[str, list[list[str]]]]:
    """Each Markdown table with the heading above it (used as the sheet name)."""
    tables, heading = [], ""
    for block in parse_markdown(content):
        if block.kind == "heading":
            heading = plain(block.text)
        elif block.kind == "table" and block.rows:
            tables.append((heading, block.rows))
    return tables


def _sheet_title(name: str, used: set[str]) -> str:
    title = re.sub(r"[\[\]:*?/\\]", "", name).strip()[:28] or "Sheet"
    candidate, n = title, 2
    while candidate.lower() in used:
        candidate, n = f"{title} {n}", n + 1
    used.add(candidate.lower())
    return candidate


def build_xlsx(title: str, content: str) -> bytes:
    book = Workbook()
    book.remove(book.active)
    used: set[str] = set()
    tables = _tables(content)
    if not tables:  # no table: the text, one line per row
        lines = [[plain(line)] for line in content.splitlines() if line.strip()]
        tables = [(title, lines)]
    for heading, rows in tables:
        sheet = book.create_sheet(_sheet_title(heading or title, used))
        for r, row in enumerate(rows, 1):
            for c, raw in enumerate(row, 1):
                value = cell_value(raw)
                cell = sheet.cell(row=r, column=c, value=value)
                if isinstance(value, str) and value.startswith("="):
                    cell.data_type = "s"  # text, never a formula
                if r == 1 and len(rows) > 1:
                    cell.font = Font(bold=True)
        sheet.freeze_panes = "A2" if len(rows) > 1 else None
        for column in sheet.columns:
            longest = max(len(str(cell.value or "")) for cell in column)
            sheet.column_dimensions[column[0].column_letter].width = min(max(10, longest + 2), 60)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def build_csv(title: str, content: str) -> bytes:
    """The first Markdown table, or the content read as CSV."""
    tables = _tables(content)
    rows = tables[0][1] if tables else list(csv.reader(io.StringIO(content.strip())))
    out = io.StringIO()
    writer = csv.writer(out)
    for row in rows:
        cleaned = []
        for value in (plain(cell).strip() for cell in row):
            # A leading quote stops spreadsheet apps from running the cell as a formula.
            if value.startswith(FORMULA_START) and not NUMBER.match(value):
                value = "'" + value
            cleaned.append(value)
        writer.writerow(cleaned)
    return out.getvalue().encode("utf-8-sig")  # BOM, so Excel reads UTF-8 correctly


# --- Text --------------------------------------------------------------------------


def build_txt(title: str, content: str) -> bytes:
    header = f"{title.strip()}\n{'=' * len(title.strip())}\n\n" if title.strip() else ""
    return (header + content.strip() + "\n").encode("utf-8")


HTML_CSS = """
body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; line-height: 1.5;
       color: #222; background: #fff; margin: 0; }
main { max-width: 820px; margin: 0 auto; padding: 32px 20px; }
h1 { font-size: 1.8em; } h2 { margin-top: 1.6em; }
table { border-collapse: collapse; width: 100%; margin: 1em 0; }
th, td { border: 1px solid #ccc; padding: 6px 10px; text-align: left; }
th { background: #f2f2f2; }
pre { background: #f6f6f6; padding: 12px; overflow-x: auto; }
"""


def build_html(title: str, content: str) -> bytes:
    """A standalone web page: no scripts, no external resources."""
    page = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{_escape(title.strip() or 'Document')}</title>\n"
        f"<style>{HTML_CSS}</style>\n</head>\n"
        f"<body>\n<main>\n{markdown_html(title, content)}\n</main>\n</body>\n</html>\n"
    )
    return page.encode("utf-8")


def build_md(title: str, content: str) -> bytes:
    header = f"# {title.strip()}\n\n" if title.strip() else ""
    return (header + content.strip() + "\n").encode("utf-8")


BUILDERS = {
    "pdf": build_pdf,
    "docx": build_docx,
    "pptx": build_pptx,
    "html": build_html,
    "xlsx": build_xlsx,
    "csv": build_csv,
    "txt": build_txt,
    "md": build_md,
}


def to_email_attachments(files: list[GeneratedFile]) -> list[dict]:
    """Build each file, in the shape AgentMail's send/reply calls expect."""
    attachments, names = [], set()
    for file in files[:MAX_FILES_PER_REPLY]:
        if not file.content.strip():
            continue
        data = BUILDERS[file.format](file.title, file.content[:MAX_CONTENT_CHARS])
        name = safe_filename(file.filename, file.format)
        stem, n = name.rsplit(".", 1)[0], 2
        while name.lower() in names:
            name, n = f"{stem}-{n}.{file.format}", n + 1
        names.add(name.lower())
        attachments.append(
            {
                "content": base64.b64encode(data).decode(),
                "filename": name,
                "content_type": CONTENT_TYPES[file.format],
            }
        )
    return attachments
