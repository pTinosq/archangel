import base64

import httpx
from fakes import FakeReporter, panel, request, tasks, threads
from pydantic_ai import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel

from agent import background
from agent.channels.login import GitHub
from agent.messages import Address, Image, Message, Text
from agent.reports import Report, Reporter
from agent.research import TAVILY, Researcher

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
JPEG = b"\xff\xd8\xff" + b"0" * 9
PUBLIC = "93.184.216.34"


def researcher(handler, resolve=None, tavily=None) -> Researcher:
    async def public(host):
        return [PUBLIC]

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    found = httpx.AsyncClient(transport=httpx.MockTransport(tavily)) if tavily else None
    return Researcher(TestModel(), TestModel(), found, client, resolve or public)


def test_a_report_shows_only_pictures_it_has_and_drops_other_images():
    report = Report(
        tldr="t",
        title="Kettles",
        pages=['<p>A</p><img src="img1.png" alt="Red <kettle>"><img src="https://evil.example/x.png">'],
    ).attach({"img1.png": Image(PNG, "image/png")})
    html = report.page("/reports/7/images/")
    assert '<figure><img src="/reports/7/images/img1.png" alt="Red &lt;kettle&gt;" loading="lazy">' in html
    assert "<figcaption>Red &lt;kettle&gt;</figcaption>" in html
    assert "evil.example" not in html
    assert list(report.images) == ["img1.png"]


def test_pictures_the_pages_dont_use_are_not_kept():
    report = Report(tldr="t", title="T", pages=["<p>None</p>"]).attach({"img1.png": Image(PNG, "image/png")})
    assert report.images == {}


async def test_the_reporter_picks_its_pictures_from_the_web_and_the_owner():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/gone.png":
            return httpx.Response(404)
        return httpx.Response(200, content=PNG, headers={"content-type": "text/html"})  # the bytes decide

    steps = iter(
        [
            ("add_image", {"source": "https://shop.example/kettle.png", "alt": "A kettle"}),
            ("add_image", {"source": "owner 1", "alt": "The owner's mug"}),
            ("add_image", {"source": "https://shop.example/gone.png", "alt": "Missing"}),
        ]
    )
    results = []

    def model(messages, info) -> ModelResponse:
        results.append(messages[-1].parts)
        if step := next(steps, None):
            return ModelResponse(parts=[ToolCallPart(*step)])
        pages = ['<img src="img1.png" alt="A kettle"><img src="img2.jpg" alt="Mug">']
        report = {"tldr": "Kettle.", "title": "Kettles", "pages": pages}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report)])

    reporter = Reporter(FunctionModel(model), researcher=researcher(handler))
    report = await reporter.write("kettles", "Material", [Image(JPEG, "image/jpeg")])
    assert set(report.images) == {"img1.png", "img2.jpg"}
    assert "owner 1 to owner 1" in results[0][-1].content  # told what the owner sent
    assert "Added as img1.png" in str(results[1])
    assert "Couldn't get" in str(results[3])  # and the missing one is only a note


async def test_a_report_without_pictures_is_text():
    def model(messages, info) -> ModelResponse:
        report = {"tldr": "t", "title": "T", "pages": ["<p>x</p>"]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report)])

    report = await Reporter(FunctionModel(model)).write("t", "m")
    assert report.images == {} and "<img" not in report.html


async def fetch(url, handler=lambda r: httpx.Response(200, content=PNG), resolve=None):
    return await researcher(handler, resolve).image(url)


async def test_pictures_that_cant_be_fetched_are_refused():
    async def private(host):
        return ["10.0.0.5"]

    async def selective(host):
        return ["10.0.0.5"] if host == "internal.example" else [PUBLIC]

    def redirect(request):
        if request.url.host == "shop.example":
            return httpx.Response(302, headers={"location": "http://internal.example/a.png"})
        return httpx.Response(200, content=PNG)

    assert await fetch("https://shop.example/a.png") == Image(PNG, "image/png")
    assert await fetch("https://internal.example/a.png", resolve=private) is None  # not the internet
    assert await fetch("file:///etc/passwd") is None
    assert await fetch("https://shop.example/a", lambda r: httpx.Response(200, content=b"<html>")) is None
    assert await fetch("https://shop.example/a", lambda r: httpx.Response(404)) is None
    assert await fetch("https://shop.example/a", lambda r: httpx.Response(200, content=PNG + b"0" * 5_000_000)) is None
    assert await fetch("https://shop.example/a.png", redirect, selective) is None  # a redirect is checked too


async def test_images_come_from_search_results_and_the_pages_read():
    def tavily(request: httpx.Request) -> httpx.Response:
        if str(request.url) == f"{TAVILY}/search":
            images = [{"url": "https://a.example/1.jpg", "description": "A red kettle"}]
            return httpx.Response(200, json={"results": [], "images": images})
        return httpx.Response(200, json={"results": [{"url": "u", "raw_content": "", "images": ["https://b.example/2.png"]}]})

    found = researcher(lambda r: httpx.Response(404), tavily=tavily)
    assert await found.image_search("red kettle") == "https://a.example/1.jpg — A red kettle"
    assert await found.page_images("https://b.example") == "https://b.example/2.png"
    assert "isn't set up" in await researcher(lambda r: httpx.Response(404)).image_search("x")


async def test_a_reports_pictures_stay_with_it_and_follow_its_visibility(store):
    class WithPictures(FakeReporter):
        async def write(self, topic, material, supplied=()):
            self.supplied = list(supplied)
            pages = ['<img src="img1.png" alt="Kettle">']
            return Report(tldr="t", title=topic, pages=pages).attach({"img1.png": Image(PNG, "image/png")})

    owner = Address("cli", "local")
    store.save_image(Image(JPEG, "image/jpeg"))  # not sent in the thread
    thread = threads(store).store.new("Kettles")
    store.add_line(Message(owner, (Text("my mug"), Image(JPEG, "image/jpeg")), thread=thread.id), "owner")
    reporter = WithPictures()
    tasks(store, reporter=reporter).start("kettles", owner, "research", thread.id)
    await background.idle()
    assert [image.media_type for image in reporter.supplied] == ["image/jpeg"]  # what the owner sent is on offer

    assert 'src="/reports/1/images/img1.png"' in store.page(1)
    assert store.page_image(1, "img1.png") == Image(PNG, "image/png")
    assert store.page_image(1, "../1.html") is None and store.page_image(2, "img1.png") is None

    app = panel(store, GitHub("id", "secret", "owner"))

    async def stranger(url: str) -> httpx.Response:
        return await request(app, "GET", url)

    assert (await stranger("/reports/1/images/img1.png")).status_code == 307  # private: sign in first
    store.make_public(1, True)
    shown = await stranger("/reports/1/images/img1.png")
    assert (shown.status_code, shown.content, shown.headers["content-type"]) == (200, PNG, "image/png")
    assert "private" in shown.headers["cache-control"]
    assert "img-src 'self'" in (await stranger("/reports/1")).headers["content-security-policy"]
    assert base64.b64encode(PNG).decode() in (await stranger("/reports/1/download.md")).text  # it goes with it
    assert (await stranger("/reports/1/images/other.png")).status_code == 404
    assert (await stranger("/reports/1/images/img1.png/x")).status_code != 200
    store.make_public(1, False)
    assert (await stranger("/reports/1/images/img1.png")).status_code == 307
