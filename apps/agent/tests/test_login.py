import time

import httpx
from fakes import request
from fastapi import FastAPI

from agent.channels import login
from agent.channels.login import SESSION, STATE, GitHub, protect

GITHUB = GitHub("id", "secret", "SamOwner")


def github(user: str | None = "samowner") -> httpx.AsyncClient:
    """GitHub, signing in `user` (None: the code is refused)."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url == login.TOKEN:
            assert b"code=good" in request.content
            return httpx.Response(200, json={"access_token": "t"} if user else {"error": "bad_verification_code"})
        assert request.headers["authorization"] == "Bearer t"
        return httpx.Response(200, json={"login": user})

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def app(user: str | None = "samowner") -> FastAPI:
    app = FastAPI()
    protect(app, GITHUB, client=github(user))

    @app.get("/api/tasks")
    async def tasks() -> list:
        return []

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True}

    @app.get("/")
    async def home() -> str:
        return "panel"

    return app


async def call(app: FastAPI, url: str, cookies: dict | None = None) -> httpx.Response:
    return await request(app, "GET", url, cookies=cookies)


async def sign_in(app: FastAPI) -> httpx.Response:
    state = (await call(app, "/auth/login")).cookies[STATE]
    return await call(app, f"/auth/callback?code=good&state={state}", {STATE: state})


async def test_signed_out_is_sent_to_github():
    assert (await call(app(), "/api/tasks")).status_code == 401
    assert (await call(app(), "/")).headers["location"] == "/auth/login"
    assert (await call(app(), "/auth/login")).headers["location"].startswith(login.AUTHORIZE + "?client_id=id&state=")
    assert (await call(app(), "/health")).status_code == 200


async def test_the_owner_gets_in():
    panel = app()
    signed_in = await sign_in(panel)
    assert signed_in.headers["location"] == "/"
    session = {SESSION: signed_in.cookies[SESSION]}
    assert (await call(panel, "/api/tasks", session)).json() == []
    assert (await call(panel, "/", session)).json() == "panel"


async def test_anyone_else_is_turned_away():
    assert (await sign_in(app("someone-else"))).status_code == 403
    assert (await sign_in(app(None))).status_code == 400


async def test_the_state_must_match():
    await call(app(), "/auth/login")
    assert (await call(app(), "/auth/callback?code=good&state=forged", {STATE: "real"})).status_code == 400


async def test_sessions_cant_be_forged_or_outlive_their_time(monkeypatch):
    panel = app()
    cookie = (await sign_in(panel)).cookies[SESSION]
    name, expires, signature = cookie.split(".")
    assert (await call(panel, "/api/tasks", {SESSION: f"someone.{expires}.{signature}"})).status_code == 401
    assert (await call(panel, "/api/tasks", {SESSION: f"{name}.{int(expires) + 1}.{signature}"})).status_code == 401

    monkeypatch.setattr(time, "time", lambda: int(expires) + 1)
    assert (await call(panel, "/api/tasks", {SESSION: cookie})).status_code == 401


async def test_signing_in_returns_to_the_page_asked_for():
    panel = app()
    assert (await call(panel, "/reports/3")).headers["location"] == "/auth/login?after=/reports/3"
    for after, back in (("/reports/3", "/reports/3"), ("//evil.com", "/"), ("https://evil.com", "/")):
        state = (await call(panel, f"/auth/login?after={after}")).cookies[STATE]
        signed_in = await call(panel, f"/auth/callback?code=good&state={state}", {STATE: state, login.AFTER: after})
        assert signed_in.headers["location"] == back
