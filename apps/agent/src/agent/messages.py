"""What flows between the owner and Archangel, independent of any medium or model, and what of it the models read."""

import contextlib
from dataclasses import dataclass
from html.parser import HTMLParser

IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
"""What every model reads, each with its file extension."""
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # what the models take; the panel shrinks a bigger photo before sending it
MAX_IMAGES = 4  # with a message


@dataclass(frozen=True)
class Address:
    """Where a message comes from or goes: a channel, and who on it (a chat id, a phone number, an email)."""

    channel: str
    id: str


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class Image:
    data: bytes
    media_type: str


Part = Text | Image


@dataclass(frozen=True)
class Message:
    address: Address
    parts: tuple[Part, ...]
    answering: bool = False
    """A reply to what the owner just said, not news: a channel they've since left (a call) may drop it."""
    ends: bool = False
    """The last word: a call hangs up once it's said."""
    thread: int | None = None
    """The conversation thread it belongs to, for the transcript: the orchestrator's replies are in one."""

    @property
    def text(self) -> str:
        return "\n".join(part.text for part in self.parts if isinstance(part, Text))

    @property
    def images(self) -> list[Image]:
        return [part for part in self.parts if isinstance(part, Image)]


def text_of(html: str) -> str:
    """HTML's words, for a model to read: a line per block (paragraph, list item, table row…), each link's address
    after its text. What isn't content is left out: scripts, styles, the head, and a report's footers and running
    head. Reports are kept only as finished HTML, and some emails come only as HTML."""
    reader = _Text()
    with contextlib.suppress(Exception):  # odd HTML: whatever was read so far
        reader.feed(html)
        reader.close()
    lines = "".join(reader.out).split("\n")
    return "\n".join(line for line in (" ".join(line.split()) for line in lines) if line)


class _Text(HTMLParser):
    BLOCKS = {"p", "div", "br", "h1", "h2", "h3", "h4", "li", "tr", "blockquote", "section", "table"}
    SKIPPED = {"script", "style", "head", "title", "footer"}  # and a report's running head (class "running")

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self._skipping: str | None = None  # the tag being skipped; its own kind isn't nested in it
        self._hrefs: list[str | None] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self._skipping and (tag in self.SKIPPED or "running" in (attrs.get("class") or "").split()):
            self._skipping = tag
        if tag == "a":
            self._hrefs.append(attrs.get("href"))
        if tag in self.BLOCKS:
            self.out.append("\n")
        if tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag == "a" and self._hrefs and (href := self._hrefs.pop()) and not self._skipping:
            self.out.append(f" ({href})")
        if tag == self._skipping:
            self._skipping = None
        if tag in self.BLOCKS:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skipping:
            self.out.append(data)
