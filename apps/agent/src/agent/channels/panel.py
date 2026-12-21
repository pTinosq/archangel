"""The control panel's side of the agent: a channel for chatting, plus an HTTP API (on `Web`) onto the transcript,
tasks and their steps, and the prompts. The React app in apps/panel polls it, and watches live activity as a
stream (server-sent events: one way, so nothing can be commanded through it).

The Twin page shows the context twin's graph, and lets the owner edit or delete a node (`Graph`).

The Threads page shows the conversation's threads: each one's summary, size, what was said in it and its tasks.

The Roadmap page is docs/roadmap.md parsed per request (`roadmap.py`).

The Tasks page shows what's scheduled too (`Schedule`), above the tasks.

The Connectors page adds the owner's online services and signs in to them (`Connectors`); services send the owner
back to /connectors/callback. It also switches the quick tools on and off and sets what they need (`Tools`).

Its buttons (approve, decline, cancel a task or something scheduled) send ordinary owner messages, so every decision
goes through the one conversation and the orchestrator knows about it.
"""

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import asdict
from html import escape
from typing import Literal

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import Base64Bytes, BaseModel, Field

from agent import activity, evals_tab, exports, roadmap
from agent.channels import WebChannel
from agent.connectors import Connector, Connectors, Kind
from agent.messages import MAX_IMAGE_BYTES, MAX_IMAGES, Address, Image, Message, Part, Text
from agent.prompts import Prompt, Prompts
from agent.schedule import Job, Schedule
from agent.store import Line, Step, Store, Task
from agent.threads import FULL, Threads
from agent.tools import Tools
from agent.twin.graph import Graph, Link
from agent.web import Web

log = logging.getLogger(__name__)

FOREVER = "max-age=31536000, immutable"  # an image never changes under its name
_REPORT_PATH = re.compile(r"/reports/([0-9]+)(?:/images/[^/]+|/download\.[a-z]+)?")
HEARTBEAT_SECONDS = 1


class PanelChannel(WebChannel):
    name = "panel"
    shows = "text and pictures"
    owner = Address(name, "owner")

    def __init__(
        self,
        store: Store,
        prompts: Prompts,
        connectors: Connectors,
        tools: Tools,
        graph: Graph,
        threads: Threads,
        schedule: Schedule,
        web: Web,
    ):
        super().__init__(web)
        _routes(web.app, self, store, prompts, threads)
        _connector_routes(web.app, connectors)
        _tool_routes(web.app, tools)
        _twin_routes(web.app, graph)
        _thread_routes(web.app, threads, store)

        @web.app.get("/api/schedule")
        async def scheduled() -> list[Job]:
            return schedule.upcoming()

        @web.app.get("/api/roadmap")
        async def roadmap_() -> roadmap.Roadmap:
            """docs/roadmap.md, parsed now: the page is a view of the document and never a copy."""
            return roadmap.read()

        if not web.public:  # the twin's evals: for working on it locally, never on the internet
            evals_tab.routes(web.app)
        web.share(lambda path: _public_report(store, path))

    async def send(self, message: Message) -> None:
        pass  # the panel shows the transcript, where the gateway has already put this

    @property
    def stopping(self) -> bool:
        return self._web.stopping

    async def receive(self, text: str, thread: int | None = None, images: tuple[Image, ...] = ()) -> None:
        """What the owner typed and attached; in `thread` if they chose one, otherwise for the router to place."""
        parts: tuple[Part, ...] = (*images, Text(text)) if text.strip() else images
        if self._deliver and parts:
            await self._deliver(Message(self.owner, parts, thread=thread))


class Said(BaseModel):
    text: str


class Picture(BaseModel):
    data: Base64Bytes
    media_type: Literal["image/jpeg", "image/png", "image/gif", "image/webp"]  # what every model reads


class Sent(BaseModel):
    """What the owner sends from the chat: text, pictures, or both."""

    text: str = ""
    images: list[Picture] = Field(default=[], max_length=MAX_IMAGES)
    thread: int | None = None
    """The thread chosen when it was typed; none: the main conversation."""


class Visibility(BaseModel):
    public: bool


STARTED = time.time()
"""When this deploy went live, near enough: Archangel starts as it does."""


class ToolChange(BaseModel):
    enabled: bool | None = None
    settings: dict[str, str] | None = None


class NewConnector(BaseModel):
    kind: Kind
    settings: dict[str, str] = {}
    profile: str = ""


def _routes(app: FastAPI, channel: PanelChannel, store: Store, prompts: Prompts, threads: Threads) -> None:
    # Every route is async: sync ones run on a thread pool, and the store's SQLite connection belongs to this thread.

    @app.get("/api/transcript")
    async def transcript(after: int = 0) -> list[Line]:
        return store.lines(after)

    @app.post("/api/messages")
    async def say(sent: Sent) -> None:
        if sent.thread is not None and not threads.store.get(sent.thread):
            raise HTTPException(404, f"No thread #{sent.thread}")
        if not sent.text.strip() and not sent.images:
            raise HTTPException(400, "Nothing to send")
        if any(len(picture.data) > MAX_IMAGE_BYTES for picture in sent.images):
            raise HTTPException(413, f"An image over {MAX_IMAGE_BYTES // 1024 // 1024} MB")
        images = tuple(Image(picture.data, picture.media_type) for picture in sent.images)
        await channel.receive(sent.text, sent.thread, images)

    @app.get("/api/version")
    async def version() -> dict:
        """What's running, so the owner sees a deploy land: the commit (Railway's, for a deploy from GitHub) and
        since when."""
        message = os.environ.get("RAILWAY_GIT_COMMIT_MESSAGE", "")
        commit = os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")[:7]
        return {"commit": commit, "message": message.split("\n")[0], "started": STARTED}

    @app.get("/api/tasks")
    async def tasks() -> list[dict]:
        return [_task(task, store) for task in store.tasks()]

    @app.get("/api/tasks/{id}/steps")
    async def steps(id: int, after: int = 0) -> list[Step]:
        return store.steps(id, after)

    @app.put("/api/tasks/{id}/public")
    async def make_public(id: int, visibility: Visibility) -> Visibility:
        if not store.has_page(id):
            raise HTTPException(404, "No such report")
        store.make_public(id, visibility.public)
        return visibility

    @app.get("/api/images/{name}")
    async def image(name: str) -> Response:
        if not (found := store.image(name)):
            raise HTTPException(404, "No such image, or it has expired")
        return Response(found.data, media_type=found.media_type, headers={"Cache-Control": FOREVER})

    @app.get("/reports/{id}")
    async def report(id: int) -> HTMLResponse:
        if (page := store.page(id)) is None:
            raise HTTPException(404, "No such report")
        # Written by a model from what the web said: show it, but let nothing in it run or load.
        # Only its own pictures (`img-src 'self'`, which the sign-in or public rules cover as the page's own).
        return HTMLResponse(
            exports.with_menu(page, id),
            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'"},
        )

    @app.get("/reports/{id}/download.{format}")
    async def download(id: int, format: str) -> Response:
        """The report as a file, made now from its page (`exports`); open exactly when the page is."""
        if (page := store.page(id)) is None or format not in exports.FORMATS:
            raise HTTPException(404, "No such report")
        report, kind = exports.read(page), exports.FORMATS[format]
        data = await asyncio.to_thread(kind.render, report, lambda name: store.page_image(id, name))
        return Response(
            data,
            media_type=kind.media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{report.name}.{format}"',
                "Cache-Control": "private, no-cache",  # as its pictures: it may be made private later
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/reports/{id}/images/{name}")
    async def report_image(id: int, name: str) -> Response:
        if not (found := store.page_image(id, name)):
            raise HTTPException(404, "No such picture")
        return Response(
            found.data,
            media_type=found.media_type,
            # `private`: a proxy in front mustn't keep a picture that may be made private later.
            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/activity")
    async def live() -> StreamingResponse:
        return StreamingResponse(
            _events(channel), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    @app.get("/api/prompts")
    async def list_prompts() -> list[Prompt]:
        return prompts.all()

    @app.put("/api/prompts/{name}")
    async def edit_prompt(name: str, said: Said) -> Prompt:
        return _edit(prompts, name, said.text)

    @app.delete("/api/prompts/{name}")
    async def reset_prompt(name: str) -> Prompt:
        return _edit(prompts, name, None)


def _connector_routes(app: FastAPI, connectors: Connectors) -> None:
    @app.get("/api/connectors")
    async def listed() -> dict:
        return {"services": connectors.services(), "connectors": [_connector(c) for c in connectors.all()]}

    @app.post("/api/connectors")
    async def add(new: NewConnector) -> str | None:
        try:
            connector = connectors.add(new.kind, new.settings, new.profile)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        return await sign_in(connector.name)

    @app.post("/api/connectors/{name}/sign-in")
    async def sign_in(name: str) -> str | None:
        """Where to send the owner to sign in; none if they still are."""
        try:
            return await connectors.sign_in(name)
        except KeyError as error:
            raise HTTPException(404, f"No connector called {name!r}") from error
        except Exception as error:  # the service: down, or refusing
            log.exception("Couldn't start signing in to %s", name)
            raise HTTPException(502, f"Couldn't reach it: {error}") from error

    @app.delete("/api/connectors/{name}")
    async def remove(name: str) -> None:
        connectors.remove(name)

    @app.get("/connectors/callback")
    async def callback(state: str = "", code: str = "", error: str = "", iss: str | None = None) -> HTMLResponse:
        if error or not code:
            return _done(f"Not connected: {error or 'no sign-in'}.", 400)
        try:
            connector = await connectors.finish(state, code, iss)
        except Exception as failure:
            log.exception("Couldn't finish signing in")
            return _done(f"Not connected: {failure}", 400)
        return _done(f"{connector.title} is connected.")


def _tool_routes(app: FastAPI, tools: Tools) -> None:
    @app.get("/api/tools")
    async def listed() -> list[dict]:
        return tools.all()

    @app.put("/api/tools/{name}")
    async def change(name: str, change: ToolChange) -> list[dict]:
        try:
            tools.configure(name, change.enabled, change.settings)
        except KeyError as error:
            raise HTTPException(404, f"No quick tool called {name!r}") from error
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        return tools.all()


async def _events(channel: PanelChannel) -> AsyncIterator[str]:
    # Ends itself on shutdown: the server waits for open responses, and this one would never finish.
    async with aclosing(activity.listen(idle=HEARTBEAT_SECONDS)) as notices:
        async for notice in notices:
            if channel.stopping:
                return
            yield f"data: {json.dumps(asdict(notice))}\n\n" if notice else ": still here\n\n"


class Page(BaseModel):
    page: str


class NewNode(BaseModel):
    name: str
    page: str = ""


class Name(BaseModel):
    name: str


class NewLink(BaseModel):
    source: str
    target: str
    relation: str = ""
    preview: str = ""


def _twin_routes(app: FastAPI, graph: Graph) -> None:
    # The owner's own edits: no words to quote, made on the panel. Previews of links to an edited page go stale
    # until the writer's next run, which can't end before it rewrites them.

    @app.get("/api/twin")
    async def whole() -> dict:
        """Without the pages: it's polled every second, and a page is read when its node is opened."""
        return {
            "nodes": [{"name": n.name, "aliases": n.aliases, "router": not n.page.strip()} for n in graph.nodes()],
            "links": _links(graph, graph.links()),
        }

    @app.get("/api/twin/nodes/{name}")
    async def node(name: str) -> dict:
        found = _found(graph, name)
        return {
            **asdict(found),
            "from": _links(graph, graph.links_from(found.name)),
            "to": _links(graph, graph.links_to(found.name)),
            "history": graph.history(found.name),
        }

    @app.post("/api/twin/nodes")
    async def add(new: NewNode) -> None:
        _refused(lambda: graph.add(new.name, new.page, origin="panel"))

    @app.put("/api/twin/nodes/{name}")
    async def write(name: str, page: Page) -> None:
        graph.write(_found(graph, name).name, page.page, origin="panel")

    @app.put("/api/twin/nodes/{name}/name")
    async def rename(name: str, new: Name) -> None:
        _refused(lambda: graph.rename(_found(graph, name).name, new.name, origin="panel"))

    @app.post("/api/twin/nodes/{name}/aliases")
    async def alias(name: str, alias: Name) -> None:
        _refused(lambda: graph.alias(_found(graph, name).name, alias.name, origin="panel"))

    @app.delete("/api/twin/aliases/{alias}")
    async def unalias(alias: str) -> None:
        _found(graph, alias)
        _refused(lambda: graph.unalias(alias, origin="panel"))

    @app.delete("/api/twin/nodes/{name}")
    async def delete(name: str) -> None:
        _refused(lambda: graph.delete(_found(graph, name).name, origin="panel"))

    @app.put("/api/twin/links")
    async def link(new: NewLink) -> None:
        """Adds a link, or rewrites one's relation and preview."""
        _refused(lambda: graph.link(new.source, new.target, new.relation, new.preview, origin="panel"))

    @app.delete("/api/twin/links")
    async def unlink(source: str, target: str) -> None:
        _refused(lambda: graph.unlink(source, target, origin="panel"))


THREADS_LISTED = 200


def _thread_routes(app: FastAPI, threads: Threads, store: Store) -> None:
    @app.get("/api/threads")
    async def listed() -> list[dict]:
        """`full`: the size at which a thread carries on in a new one."""
        return [{**asdict(thread), "full": FULL} for thread in threads.store.recent(THREADS_LISTED)]

    @app.get("/api/threads/{id}")
    async def one(id: int) -> dict:
        """What was said in it and its tasks; the list has the rest."""
        if not threads.store.get(id):
            raise HTTPException(404, f"No thread #{id}")
        return {"lines": store.lines(thread=id), "tasks": [_task(task, store) for task in store.tasks(thread=id)]}


def _found(graph: Graph, name: str):
    if not (node := graph.find(name)):
        raise HTTPException(404, f"No node called {name!r}")
    return node


def _refused(edit) -> None:
    """What the graph won't do (a taken name, the root) goes back to the owner as the reason."""
    try:
        edit()
    except ValueError as error:
        raise HTTPException(400, str(error))


def _links(graph: Graph, links: list[Link]) -> list[dict]:
    """Each with `stale`: its target's page changed since its preview was written; the writer rewrites it next run."""
    stale = set(graph.stale())
    return [{**asdict(link), "stale": link in stale} for link in links]


def _public_report(store: Store, path: str) -> bool:
    """A report's page, its pictures and its downloads open together, or none does."""
    if not (found := _REPORT_PATH.fullmatch(path)):
        return False
    return bool((task := store.task(int(found[1]))) and task.public)


def _task(task: Task, store: Store) -> dict:
    """Not its run (the sub-agent's history): large, and its steps show it. `page`: it wrote a report."""
    shown = ("id", "goal", "kind", "status", "report", "report_to", "public", "thread")
    return {name: getattr(task, name) for name in shown} | {"open": task.status.open, "page": store.has_page(task.id)}


def _connector(connector: Connector) -> dict:
    """Never its settings or tokens: they hold its secrets."""
    return {name: getattr(connector, name) for name in ("name", "title", "account", "profile", "signed_in")}


def _done(text: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        '<!DOCTYPE html><meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<p style="font:16px system-ui;margin:2rem">{escape(text)} <a href="/connectors">Back to Archangel</a></p>',
        status,
    )


def _edit(prompts: Prompts, name: str, text: str | None) -> Prompt:
    try:
        prompts.edit(name, text)
    except KeyError:
        raise HTTPException(404, f"No prompt called {name!r}") from None
    return prompts.get(name)
