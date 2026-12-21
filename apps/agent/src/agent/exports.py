"""A stored report as a file to download: Markdown or PDF. Both are read from its page, the finished HTML in the
store (on the volume), which is a report's one source: every report ever written downloads, whatever layout it was
written in, and nothing is kept that could fall out of step, as a file is made on each download. Its pictures come
from the store, never the web.

`read(page)` turns a page into a `Document`, the blocks a reader sees (the layout repeated on every page left out);
each format renders those. A new format is a renderer and an entry in `FORMATS`, which the page's menu lists.
"""

import base64
import contextlib
import io
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cache
from html import escape
from html.parser import HTMLParser
from pathlib import Path

from reportlab import platypus
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from agent.messages import Image

Pictures = Callable[[str], Image | None]
"""A report's picture by the name its page uses, from the store."""


@dataclass(frozen=True)
class Span:
    """A run of text in one style."""

    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    href: str | None = None


Inline = tuple[Span, ...]


@dataclass(frozen=True)
class Heading:
    level: int
    text: Inline
    role: str = ""


@dataclass(frozen=True)
class Paragraph:
    text: Inline
    role: str = ""
    """The innermost of the page's layout classes it's in (`ROLES`), or "caption", for each format to style as it
    can: the cover's parts, a picture's caption."""


@dataclass(frozen=True)
class Item:
    text: Inline
    depth: int
    marker: str
    """"-", or "3." in a numbered list; "" for more of the item above (after a list inside it)."""


@dataclass(frozen=True)
class Table:
    rows: tuple[tuple[Inline, ...], ...]
    header: bool
    """Its first row is headings."""


@dataclass(frozen=True)
class Picture:
    name: str
    alt: str


@dataclass(frozen=True)
class PageBreak:
    pass


Block = Heading | Paragraph | Item | Table | Picture | PageBreak


@dataclass(frozen=True)
class Document:
    title: str
    blocks: tuple[Block, ...]

    @property
    def name(self) -> str:
        """For its file: the title in plain letters and dashes."""
        plain = unicodedata.normalize("NFKD", self.title).encode("ascii", "ignore").decode()
        return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:60].strip("-") or "report"


ROLES = ("cover", "brand", "kind", "summary", "label", "date")
_LEFT_OUT = {"head", "title", "script", "style", "footer", "template", "noscript", "svg", "iframe", "object"}
_RUNNING = "running"  # the class of the title repeated at the top of each page
_BLOCKS = {
    "p", "div", "section", "article", "main", "header", "aside", "nav", "blockquote", "figure", "figcaption", "pre",
    "hr", "ul", "ol", "li", "dl", "dt", "dd", "table", "h1", "h2", "h3", "h4", "h5", "h6",
}  # fmt: skip
_LINKS = ("http://", "https://", "mailto:")  # anything else (javascript:, a path on the site) is text


def read(page: str) -> Document:
    """A stored page's content: anything that parses as HTML reads, odd HTML as far as it goes."""
    reader = _Reader()
    with contextlib.suppress(Exception):
        reader.feed(page)
        reader.close()
    reader.flush()
    blocks = reader.blocks
    while blocks and isinstance(blocks[-1], PageBreak):
        blocks.pop()
    heading = next((block for block in blocks if isinstance(block, Heading)), None)
    title = " ".join(reader.title.split()) or (heading and _plain(heading.text)) or ""
    return Document(title, tuple(blocks))


class _Reader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks: list[Block] = []
        self.title = ""
        self._in_title = False
        self._skipping: str | None = None  # the tag being left out; its own kind isn't nested in it
        self._spans: list[Span] = []
        self._bold = self._italic = self._code = 0
        self._links: list[str | None] = []
        self._roles: list[tuple[str, str]] = []  # (tag, role), innermost last
        self._heading: int | None = None
        self._lists: list[list] = []  # [numbered, items so far]
        self._items: list[str] = []  # each open item's marker, until its text is out
        self._tables = 0  # depth: a table inside a cell is that cell's text
        self._rows: list[tuple[list[Inline], bool]] = []  # cells, and whether all are headings
        self._cell = False
        self._held: list[Picture] = []  # pictures in a table, placed after it

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "title":
            self._in_title = True
        if self._skipping:
            return
        if tag in _LEFT_OUT or _RUNNING in classes:
            self._skipping = tag
            return
        if tag in _BLOCKS:
            self.flush()
        if tag == "section" and "page" in classes and self.blocks and not isinstance(self.blocks[-1], PageBreak):
            self.blocks.append(PageBreak())
        if role := next((role for role in ROLES if role in classes), "caption" if tag == "figcaption" else None):
            self._roles.append((tag, role))
        match tag:
            case "h1" | "h2" | "h3" | "h4" | "h5" | "h6":
                self._heading = int(tag[1])
            case "ul" | "ol":
                self._lists.append([tag == "ol", 0])
            case "li":
                numbered, count = self._lists[-1] if self._lists else (False, 0)
                if self._lists:
                    self._lists[-1][1] += 1
                self._items.append(f"{count + 1}." if numbered else "-")
            case "b" | "strong":
                self._bold += 1
            case "i" | "em":
                self._italic += 1
            case "code" | "kbd" | "samp":
                self._code += 1
            case "a":
                href = (attrs.get("href") or "").strip()
                self._links.append(href if href.lower().startswith(_LINKS) else None)
            case "br":
                self._spans.append(Span(" " if self._cell else "\n"))
            case "img":
                self._picture(attrs)
            case "table":
                self._tables += 1
                if self._tables == 1:
                    self._rows = []
            case "tr" if self._tables == 1:
                self._end_cell()
                self._rows.append(([], True))
            case "td" | "th" if self._tables == 1 and self._rows:
                self._end_cell()
                self._spans, self._cell = [], True
                if tag == "td":
                    self._rows[-1] = (self._rows[-1][0], False)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if self._skipping:
            if tag == self._skipping:
                self._skipping = None
            return
        if tag in _BLOCKS:
            self.flush()
        match tag:
            case "h1" | "h2" | "h3" | "h4" | "h5" | "h6":
                self._heading = None
            case "ul" | "ol" if self._lists:
                self._lists.pop()
            case "li" if self._items:
                self._items.pop()
            case "b" | "strong":
                self._bold = max(self._bold - 1, 0)
            case "i" | "em":
                self._italic = max(self._italic - 1, 0)
            case "code" | "kbd" | "samp":
                self._code = max(self._code - 1, 0)
            case "a" if self._links:
                self._links.pop()
            case "td" | "th" if self._tables == 1:
                self._end_cell()
            case "table" if self._tables:
                if self._tables == 1:
                    self._end_cell()
                self._tables -= 1
                if not self._tables:
                    self._table()
        if any(open_tag == tag for open_tag, _ in self._roles):
            while self._roles.pop()[0] != tag:
                pass

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._skipping or (self._tables and not self._cell):
            return
        href = self._links[-1] if self._links else None
        text = re.sub(r"\s+", " ", data)
        self._spans.append(Span(text, self._bold > 0, self._italic > 0, self._code > 0, href))

    def flush(self) -> None:
        """What's been read since the last block, as a block of whatever it's in."""
        if self._cell:  # a cell's paragraphs run together
            self._spans.append(Span(" "))
            return
        text, self._spans = _inline(self._spans), []
        if not text or self._tables:
            return
        role = self._roles[-1][1] if self._roles else ""
        if self._heading:
            self.blocks.append(Heading(self._heading, text, role))
        elif self._items:
            marker, self._items[-1] = self._items[-1], ""
            self.blocks.append(Item(text, max(len(self._lists) - 1, 0), marker))
        else:
            self.blocks.append(Paragraph(text, role))

    def _picture(self, attrs: dict) -> None:
        if not (name := (attrs.get("src") or "").rsplit("/", 1)[-1]):
            return
        picture = Picture(name, " ".join((attrs.get("alt") or "").split()))
        if self._tables:
            self._held.append(picture)
        else:
            self.flush()
            self.blocks.append(picture)

    def _end_cell(self) -> None:
        """HTML lets a cell end where the next one, its row or its table does."""
        if self._cell:
            self._rows[-1][0].append(_inline(self._spans))
            self._spans, self._cell = [], False

    def _table(self) -> None:
        rows = tuple(tuple(cells) for cells, _ in self._rows if cells)
        if rows:
            self.blocks.append(Table(rows, header=next(all_headings for cells, all_headings in self._rows if cells)))
        self.blocks.extend(self._held)
        self._rows, self._held = [], []


def _inline(spans: list[Span]) -> Inline:
    """Runs of the same style joined, with HTML's spacing: one space between words, none at either end."""
    out: list[Span] = []
    for span in spans:
        text = span.text
        if not out or out[-1].text.endswith((" ", "\n")):
            text = text.lstrip(" ") if out else text.lstrip()
        if text.startswith("\n") and out:
            out[-1] = replace(out[-1], text=out[-1].text.rstrip(" "))
        if not text:
            continue
        if out and replace(out[-1], text="") == replace(span, text=""):
            out[-1] = replace(out[-1], text=out[-1].text + text)
        else:
            out.append(replace(span, text=text))
    while out and not out[-1].text.rstrip():
        out.pop()
    if out:
        out[-1] = replace(out[-1], text=out[-1].text.rstrip())
    return tuple(out)


# Markdown


def markdown(report: Document, pictures: Pictures) -> bytes:
    """CommonMark (tables as GitHub's). Pictures are data: links defined at the end, so the text reads plainly and
    the file stands alone: a private report's pictures need no sign-in."""
    out: list[str] = []
    kept: dict[str, Image] = {}
    after_item = False
    for block in report.blocks:
        match block:
            case Heading(level, text):
                line = "#" * min(level, 6) + " " + _md(text, breaks=" ")
            case Paragraph(_, "brand" | "kind"):
                continue  # the cover's furniture
            case Paragraph(text, role):
                line = _line_start(_md(text))
                if role == "summary":
                    line = "> " + line.replace("\n", "\n> ")
                elif role == "label":
                    line = f"**{line}**"
                elif role in ("date", "caption"):
                    line = f"*{line}*"
            case Item(text, depth, marker):
                line = "    " * depth + (f"{marker} " if marker else "  ") + _line_start(_md(text))
            case Table(rows):
                line = _md_table(rows)
            case Picture(name, alt):
                if not (image := pictures(name)):
                    continue
                kept[name] = image
                line = f"![{_escape(alt)}][{name}]"
            case PageBreak():
                line = "---"
        is_item = isinstance(block, Item)
        out.append(("\n" if is_item and after_item else "\n\n") + line if out else line)
        after_item = is_item
    for name, image in kept.items():
        out.append(f"\n\n[{name}]: data:{image.media_type};base64,{base64.b64encode(image.data).decode()}")
    return ("".join(out) + "\n").encode()


def _md(text: Inline, breaks: str = "\\\n") -> str:
    out = []
    for span in text:
        words = _code(span.text) if span.code else _escape(span.text)
        words = words.replace("\n", breaks)
        core = words.strip(" ")
        if not core:
            out.append(words)
            continue
        if span.bold and span.italic:
            core = f"***{core}***"
        elif span.bold:
            core = f"**{core}**"
        elif span.italic:
            core = f"*{core}*"
        if span.href:
            core = f"[{core}]({_url(span.href)})"
        lead, trail = words[: len(words) - len(words.lstrip(" "))], words[len(words.rstrip(" ")) :]
        out.append(lead + core + trail)
    return "".join(out)


def _md_table(rows: tuple[tuple[Inline, ...], ...]) -> str:
    """The first row heads it, as Markdown's tables must have a head."""
    width = max(len(row) for row in rows)
    cells = [[_md(cell, breaks=" ") for cell in row] + [""] * (width - len(row)) for row in rows]
    lines = ["| " + " | ".join(row) + " |" for row in cells]
    return "\n".join([lines[0], "|" + " --- |" * width, *lines[1:]])


def _plain(text: Inline) -> str:
    return "".join(span.text for span in text)


def _escape(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", text)


def _line_start(line: str) -> str:
    """Text that would start a heading, quote or list where it begins a line, kept as text."""
    if line[:1] in ("#", "+", "-", "="):
        return "\\" + line
    return re.sub(r"^(\d+)([.)])", r"\1\\\2", line)


def _code(text: str) -> str:
    fence = "``" if "`" in text else "`"
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _url(href: str) -> str:
    return re.sub(r"[ ()<>]", lambda found: f"%{ord(found[0]):02X}", href)


# PDF: the page's look, on paper of the same 9:16 shape.

WIDTH, HEIGHT, MARGIN = 306, 544, 20  # points
FRAME = WIDTH - 2 * MARGIN
INK, MUTED, ACID, PAPER, RULE = "#e9e9e4", "#8b8b84", "#c6ff3d", "#070707", "#1f1f1f"
_UPPER = {"h1", "h2", "h3", "brand", "kind", "label", "date", "head"}  # as the page's CSS writes them
_BOXED = {"label", "summary"}  # the cover's "In short", one box
_DEJAVU = Path("/usr/share/fonts/truetype/dejavu")
_PAD = 6  # reportlab's frame pads what's in it


def pdf(report: Document, pictures: Pictures) -> bytes:
    out = io.BytesIO()
    document = platypus.SimpleDocTemplate(
        out,
        pagesize=(WIDTH, HEIGHT),
        leftMargin=MARGIN - _PAD,
        rightMargin=MARGIN - _PAD,
        topMargin=42 - _PAD,
        bottomMargin=38 - _PAD,
        title=report.title,
        author="Archangel",
    )
    document.build(
        _flowables(report, pictures) or [platypus.Spacer(1, 1)],
        onFirstPage=_page(report.title, first=True),
        onLaterPages=_page(report.title, first=False),
        canvasmaker=_Numbered,
    )
    return out.getvalue()


@cache
def _font() -> str:
    """DejaVu Sans where it's installed (the image has it: Greek, Cyrillic, arrows and more), else Vera, its parent,
    which comes with reportlab and has Western European letters only."""
    dejavu = [_DEJAVU / f"DejaVuSans{face}.ttf" for face in ("", "-Bold", "-Oblique", "-BoldOblique")]
    files = dejavu if all(path.exists() for path in dejavu) else ["Vera.ttf", "VeraBd.ttf", "VeraIt.ttf", "VeraBI.ttf"]
    names = ["Report", "Report-Bold", "Report-Italic", "Report-BoldItalic"]
    for name, file in zip(names, files):
        pdfmetrics.registerFont(TTFont(name, str(file)))
    pdfmetrics.registerFontFamily(names[0], normal=names[0], bold=names[1], italic=names[2], boldItalic=names[3])
    return names[0]


@cache
def _styles() -> dict[str, ParagraphStyle]:
    body = ParagraphStyle("p", fontName=_font(), fontSize=8.5, leading=13.5, textColor=INK, spaceBefore=2, spaceAfter=4)
    bold = f"{body.fontName}-Bold"

    def style(name: str, **changes) -> ParagraphStyle:
        return ParagraphStyle(name, body, **changes)

    heading = style("h1", fontName=bold, fontSize=10, leading=13, textColor=ACID, spaceAfter=8)
    small = {"fontSize": 6, "leading": 9}
    return {
        "p": body,
        "summary": body,
        "h1": heading,
        "h2": heading,
        "h3": style("h3", fontName=bold, fontSize=7.5, leading=11, spaceBefore=9, spaceAfter=2),
        "title": style("title", fontName=bold, fontSize=19, leading=22, textColor="#ffffff", spaceAfter=16),
        "brand": style("brand", fontName=bold, fontSize=7, leading=9, textColor=ACID),
        "kind": style("kind", **small, textColor=MUTED, spaceBefore=150, spaceAfter=6),  # down the cover, as on it
        "label": style("label", **small, textColor=ACID, spaceBefore=0, spaceAfter=2),
        "date": style("date", **small, textColor=MUTED, spaceBefore=14),
        "caption": style("caption", **small, textColor=MUTED, alignment=TA_CENTER),
        "cell": style("cell", fontSize=7, leading=10, spaceBefore=0, spaceAfter=0),
        "head": style("head", fontName=bold, **small, textColor="#000000", spaceBefore=0, spaceAfter=0),
    }


def _flowables(report: Document, pictures: Pictures) -> list[platypus.Flowable]:
    styles = _styles()
    out: list[platypus.Flowable] = []
    box: list[platypus.Flowable] = []
    for block in report.blocks:
        role = getattr(block, "role", "")
        if box and role not in _BOXED:
            out.append(_box(box))
            box = []
        match block:
            case Heading(level, text, "cover"):
                flowable = platypus.Paragraph(_rl(text), styles["title"])
            case Heading(level, text):
                name = f"h{min(level, 3)}"
                prefix = "&gt; " if level <= 2 else ""
                flowable = platypus.Paragraph(prefix + _rl(text, upper=True), styles[name])
            case Paragraph(text, role):
                name = role if role in styles else "p"
                flowable = platypus.Paragraph(_rl(text, upper=name in _UPPER), styles[name])
            case Item(text, depth, marker):
                indented = ParagraphStyle(
                    "item", styles["p"], leftIndent=11 * (depth + 1), bulletIndent=11 * depth + 1, bulletColor=ACID,
                    spaceBefore=1, spaceAfter=1,
                )  # fmt: skip
                bullet = "•" if marker == "-" else marker or None
                flowable = platypus.Paragraph(_rl(text), indented, bulletText=bullet)
            case Table(rows, header):
                flowable = _table(rows, header)
            case Picture(name):
                image = pictures(name)
                flowable = image and _picture(image)
            case PageBreak():
                flowable = platypus.PageBreak()
        if flowable:
            (box if role in _BOXED else out).append(flowable)
    if box:
        out.append(_box(box))
    return out


def _rl(text: Inline, upper: bool = False) -> str:
    """reportlab's paragraph markup."""
    out = []
    for span in text:
        words = escape(span.text.upper() if upper else span.text, quote=False).replace("\n", "<br/>")
        if span.bold:
            words = f"<b>{words}</b>"
        if span.italic:
            words = f"<i>{words}</i>"
        if span.href:
            words = f'<a href="{escape(span.href)}" color="{ACID}"><u>{words}</u></a>'
        out.append(words)
    return "".join(out)


def _table(rows: tuple[tuple[Inline, ...], ...], header: bool) -> platypus.Table:
    styles, width = _styles(), max(len(row) for row in rows)
    data = [
        [platypus.Paragraph(_rl(cell, upper=head), styles["head" if head else "cell"]) for cell in row]
        + [""] * (width - len(row))
        for n, row in enumerate(rows)
        for head in [header and n == 0]
    ]
    look = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOX", (0, 0), (-1, -1), 0.5, "#343434"),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, RULE),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ] + ([("BACKGROUND", (0, 0), (-1, 0), ACID)] if header else [])
    # Wider for more words, as a browser lays a table out; the root keeps a long column from starving the rest.
    weights = [max(len(_plain(row[n])) if n < len(row) else 0 for row in rows) ** 0.5 + 3 for n in range(width)]
    return platypus.Table(
        data, colWidths=[FRAME * weight / sum(weights) for weight in weights], style=look,
        repeatRows=1 if header else 0, splitInRow=1, hAlign="LEFT", spaceBefore=6, spaceAfter=6,
    )  # fmt: skip


def _picture(image: Image) -> platypus.Flowable | None:
    """On white, as on the page, at most as big as it is and never taller than a third of a page. One that won't
    read whole is left out, rather than fail the file as it's drawn."""
    try:
        reader = ImageReader(io.BytesIO(image.data))
        reader.getRGBData()
        width, height = reader.getSize()
    except (OSError, ValueError, SyntaxError):  # what Pillow raises for a broken picture
        return None
    scale = min(FRAME / width, HEIGHT / 3 / height, 1)
    picture = platypus.Image(io.BytesIO(image.data), width * scale, height * scale)
    return platypus.Table(
        [[picture]],
        style=[("BACKGROUND", (0, 0), (-1, -1), "#ffffff")] + [(side, (0, 0), (-1, -1), 0) for side in _PADDING],
        spaceBefore=6,
        spaceAfter=2,
    )


_PADDING = ("LEFTPADDING", "RIGHTPADDING", "TOPPADDING", "BOTTOMPADDING")


def _box(flowables: list[platypus.Flowable]) -> platypus.Table:
    look = [("BOX", (0, 0), (-1, -1), 0.75, "#5d7a12"), ("BACKGROUND", (0, 0), (-1, -1), "#11130a")]
    look += [(side, (0, 0), (-1, -1), 9) for side in _PADDING]
    return platypus.Table([[flowables]], colWidths=[FRAME], style=look, splitInRow=1)


def _page(title: str, first: bool) -> Callable[[Canvas, platypus.BaseDocTemplate], None]:
    """Paper, the running title (from the second page) and the footer's rule and name; the page numbers come last
    (`_Numbered`), once the total is known."""

    def draw(canvas: Canvas, document: platypus.BaseDocTemplate) -> None:
        canvas.saveState()
        canvas.setFillColor(PAPER)
        canvas.rect(0, 0, WIDTH, HEIGHT, stroke=0, fill=1)
        canvas.setStrokeColor(RULE)
        canvas.setLineWidth(0.5)
        canvas.setFont(_font(), 5.5)
        canvas.setFillColor(MUTED)
        if first:
            canvas.setFillColor(ACID)
            canvas.rect(0, HEIGHT - 3, WIDTH, 3, stroke=0, fill=1)
        else:
            running = title.upper()
            while running and canvas.stringWidth(running) > FRAME:
                running = running[:-2] + "…"
            canvas.drawString(MARGIN, HEIGHT - 24, running)
            canvas.line(MARGIN, HEIGHT - 29, WIDTH - MARGIN, HEIGHT - 29)
        canvas.setFillColor(MUTED)
        canvas.line(MARGIN, 26, WIDTH - MARGIN, 26)
        canvas.drawString(MARGIN, 17, "ARCHANGEL")
        canvas.restoreState()

    return draw


class _Numbered(Canvas):
    """Holds the pages back to write each one's "n / total"."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pages: list[dict] = []

    def showPage(self):
        self._pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        for n, page in enumerate(self._pages, 1):
            self.__dict__.update(page)
            self.setFont(_font(), 5.5)
            self.setFillColor(MUTED)
            self.drawRightString(WIDTH - MARGIN, 17, f"{n} / {len(self._pages)}")
            super().showPage()
        super().save()


@dataclass(frozen=True)
class Format:
    label: str
    media_type: str
    render: Callable[[Document, Pictures], bytes]


FORMATS = {
    "pdf": Format("PDF", "application/pdf", pdf),
    "md": Format("Markdown", "text/markdown; charset=utf-8", markdown),
}
"""By file extension, in the menu's order."""


def with_menu(page: str, id: int) -> str:
    """The page with a download icon at its top right, opening a choice of formats. Plain HTML and CSS, as the page
    may run nothing; added as it's served, so every stored report has it and none keeps a copy."""
    links = "".join(f'<a href="/reports/{id}/download.{ext}">{f.label}</a>' for ext, f in FORMATS.items())
    menu = (
        f'<style>{MENU_STYLE}</style><details class="downloads"><summary title="Download" aria-label="Download">'
        f"{ICON}</summary><nav>{links}</nav></details>"
    )
    body = re.search(r"<body\b[^>]*>", page, re.IGNORECASE)
    return page[: body.end()] + menu + page[body.end() :] if body else page + menu


ICON = (
    '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="square"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"/></svg>'
)

# In line with the cover's brand, at the right edge of its text (the page's column is 30rem, centred), and fine over
# any layout a report was written in; a state changes colour, never size, as in the panel.
MENU_STYLE = """
.downloads{position:absolute;z-index:1;top:35px;right:calc(max(12px,50% - 15rem) + 23px);
font:11px/1 ui-monospace,"SF Mono","JetBrains Mono",Menlo,Consolas,"Roboto Mono",monospace}
.downloads summary{display:grid;place-items:center;width:32px;height:32px;list-style:none;cursor:pointer;
color:#c6ff3d;background:#000;border:1px solid #343434}
.downloads summary::-webkit-details-marker{display:none}
.downloads summary:hover,.downloads summary:focus-visible,.downloads[open] summary{border-color:#c6ff3d;outline:none}
.downloads nav{position:absolute;top:36px;right:0;display:flex;flex-direction:column;min-width:9rem;background:#000;
border:1px solid #343434}
.downloads a{padding:11px 12px;color:#e9e9e4;text-decoration:none;text-transform:uppercase;letter-spacing:.08em}
.downloads a:hover,.downloads a:focus-visible{background:#c6ff3d;color:#000;outline:none}
@media print{.downloads{display:none}}
"""
