import base64
import io
from datetime import date

import pytest
from PIL import Image as Picture
from pypdf import PdfReader

from agent.exports import Document, Heading, Item, PageBreak, Paragraph, Span, Table, markdown, pdf, read
from agent.messages import Image
from agent.reports import Report


def png(colour: str = "red") -> bytes:
    out = io.BytesIO()
    Picture.new("RGB", (40, 30), colour).save(out, "PNG")
    return out.getvalue()


RED = png()
KETTLES = Report(
    tldr="The Brightwater 2 boils fastest.",
    title="Kettles: the best for 2027",
    pages=[
        '<h1>The answer</h1><p>The <strong>Brightwater 2</strong>, from <a href="https://shop.example/bw2">Shop</a>.'
        '</p><img src="img1.png" alt="A red kettle">',
        "<h2>Compared</h2><table><tr><th>Kettle</th><th>Boils</th></tr><tr><td>Brightwater 2</td><td>2 min</td></tr>"
        "</table><ul><li>Quiet<ul><li>Under 50 dB</li></ul></li><li>Cheap</li></ul>",
    ],
).attach({"img1.png": Image(RED, "image/png")})
STORED = KETTLES.page("/reports/7/images/")  # as tasks.py saves it


def pictures(name: str) -> Image | None:
    return KETTLES.images.get(name)


def test_a_stored_report_reads_as_what_its_reader_sees():
    report = read(STORED)
    assert report.title == "Kettles: the best for 2027"
    assert report.name == "kettles-the-best-for-2027"
    blocks = report.blocks
    assert [block.role for block in blocks[:6]] == ["brand", "kind", "cover", "label", "summary", "date"]
    assert blocks[6] == PageBreak()
    assert blocks[8] == Paragraph(
        (Span("The "), Span("Brightwater 2", bold=True), Span(", from "), Span("Shop", href="https://shop.example/bw2"),
         Span(".")),
    )  # fmt: skip
    cells = (((Span("Kettle"),), (Span("Boils"),)), ((Span("Brightwater 2"),), (Span("2 min"),)))
    assert blocks[13] == Table(cells, header=True)
    assert [(item.depth, item.marker) for item in blocks if isinstance(item, Item)] == [(0, "-"), (1, "-"), (0, "-")]
    # Layout repeated on every page isn't content.
    assert "1 / 3" not in str(blocks) and sum("Kettles" in str(block) for block in blocks) == 1


def test_markdown_is_the_whole_report_with_its_links_and_pictures():
    data = base64.b64encode(RED).decode()
    assert markdown(read(STORED), pictures).decode() == (
        "# Kettles: the best for 2027\n\n"
        "**In short**\n\n"
        "> The Brightwater 2 boils fastest.\n\n"
        f"*{date.today():%-d %B %Y}*\n\n"
        "---\n\n"
        "# The answer\n\n"
        "The **Brightwater 2**, from [Shop](https://shop.example/bw2).\n\n"
        "![A red kettle][img1.png]\n\n"
        "*A red kettle*\n\n"
        "---\n\n"
        "## Compared\n\n"
        "| Kettle | Boils |\n"
        "| --- | --- |\n"
        "| Brightwater 2 | 2 min |\n\n"
        "- Quiet\n"
        "    - Under 50 dB\n"
        "- Cheap\n\n"
        f"[img1.png]: data:image/png;base64,{data}\n"
    )


def test_markdown_keeps_text_as_written():
    page = Report(
        tldr="t",
        title="T",
        pages=[
            "<p>1. Not a list: *stars*, [brackets], a_b &lt;tag&gt;<br>and a new line</p><p># not a heading</p>"
            '<table><tr><td>a | b</td></tr></table><p><a href="javascript:alert(1)">no link</a> <code>x*y</code></p>'
        ],
    ).html
    text = markdown(read(page), lambda name: None).decode()
    assert "1\\. Not a list: \\*stars\\*, \\[brackets\\], a\\_b \\<tag\\>\\\nand a new line" in text
    assert "\\# not a heading" in text
    assert "| a \\| b |" in text
    assert "no link `x*y`" in text


def test_the_pdf_is_the_whole_report_with_its_links_and_pictures():
    reader = PdfReader(io.BytesIO(pdf(read(STORED), pictures)))
    assert reader.metadata.title == "Kettles: the best for 2027"
    assert len(reader.pages) == 3  # the page's three, on the same 9:16 paper
    assert {round(page.mediabox.height / page.mediabox.width, 2) for page in reader.pages} == {1.78}
    cover, *pages = [" ".join(page.extract_text().split()) for page in reader.pages]
    assert "Kettles: the best for 2027" in cover and "The Brightwater 2 boils fastest." in cover and "1 / 3" in cover
    assert "KETTLES: THE BEST FOR 2027" in pages[0]  # its running head
    assert "THE ANSWER" in pages[0] and "The Brightwater 2, from Shop." in pages[0] and "A red kettle" in pages[0]
    assert "Brightwater 2 2 min" in pages[1] and "Under 50 dB" in pages[1] and "3 / 3" in pages[1]
    links = [link.get_object()["/A"]["/URI"] for page in reader.pages for link in page.get("/Annots", [])]
    assert links == ["https://shop.example/bw2"]
    assert [len(page.images) for page in reader.pages] == [0, 1, 0]


@pytest.mark.parametrize(
    "page",
    [
        # Before the cover: phone-shaped pages, numbered.
        '<html><head><title>Funds</title></head><body><section class="page"><h1>Funds</h1><p>One</p>'
        '<footer>1 / 2</footer></section><section class="page"><p>Two</p><footer>2 / 2</footer></section>'
        "</body></html>",
        # The first reports: one page the model wrote, styles and all.
        "<!DOCTYPE html><html><head><title>Funds</title><style>p{color:red}</style></head><body><h1>Funds</h1>"
        "<p>One</p><script>steal()</script><p>Two</p></body></html>",
    ],
)
def test_reports_in_older_layouts_download(page):
    report = read(page)
    assert report.title == "Funds"
    assert [block for block in report.blocks if not isinstance(block, PageBreak)] == [
        Heading(1, (Span("Funds"),)), Paragraph((Span("One"),)), Paragraph((Span("Two"),)),
    ]  # fmt: skip
    assert markdown(report, lambda name: None).startswith(b"# Funds\n\nOne\n\n")
    assert PdfReader(io.BytesIO(pdf(report, lambda name: None))).pages


@pytest.mark.parametrize("page", ["", "<p>unclosed <b>bold", "<table><tr><td>a<td>b</table>", "<ul><li>x</ul>"])
def test_odd_html_reads_as_far_as_it_goes(page):
    report = read(page)
    assert markdown(report, lambda name: None)
    assert PdfReader(io.BytesIO(pdf(report, lambda name: None))).pages


def test_a_cell_ends_where_html_says_it_may():
    [table] = read("<table><tr><th>Dog<th>Weight<tr><td>Dachshund<td>9 kg</table>").blocks
    assert [[cell[0].text for cell in row] for row in table.rows] == [["Dog", "Weight"], ["Dachshund", "9 kg"]]
    assert table.header


def test_a_picture_that_wont_read_is_left_out_of_the_pdf():
    report = read('<p>A</p><img src="img1.png" alt="Broken">')
    broken = pdf(report, lambda name: Image(b"\x89PNG\r\n\x1a\n" + b"0" * 20, "image/png"))
    assert [len(page.images) for page in PdfReader(io.BytesIO(broken)).pages] == [0]


def test_a_file_is_named_from_the_title():
    assert Document("Café prices: the best of 2027!", ()).name == "cafe-prices-the-best-of-2027"
    assert Document("", ()).name == "report"
