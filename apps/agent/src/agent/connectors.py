"""The owner's online services (Gmail and Calendar, Notion, Slack, any other MCP server), for the helper to use
without the phone. Added and signed in to from the panel's Connectors page; the sign-ins live in the store.

Each is an MCP server. Hosted ones (Notion, Slack, …) sit behind OAuth: the MCP SDK signs in (registering Archangel
itself where the server allows; Slack wants the owner's own Slack app) and refreshes the tokens. Google's own are
invite-only, so Gmail and Calendar run here (workspace-mcp, a subprocess) on a Google sign-in done by Archangel.

Read-only tools run freely; anything else (send, write, delete) waits for the owner's approval.
"""

import asyncio
import json
import logging
import re
import secrets
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import httpx2
from fastmcp.client.transports import StdioTransport
from mcp.client.auth import OAuthClientProvider, OAuthFlowError
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from pydantic_ai import ApprovalRequired, RunContext
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.toolsets import AbstractToolset, ToolsetTool, WrapperToolset

from agent import activity, gmail
from agent.store import Store

log = logging.getLogger(__name__)

Kind = Literal["google", "notion", "slack", "mcp"]
SIGN_IN_SECONDS = 600
GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_USER = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gmail.modify",  # read, label, draft, send; not delete forever
    "https://www.googleapis.com/auth/calendar",
]
WORKSPACE_MCP = "workspace-mcp@2.1.0"  # the version the Dockerfile installs
WORKSPACE_MCP_ARGS = ["--single-user", "--tools", "gmail", "calendar", "--tool-tier", "extended"]
WORKSPACE_MCP_OFF = ["list_gmail_filters", "manage_gmail_filter"]  # need a scope not asked for
WORKSPACE_MCP_START = 60
"""Seconds workspace-mcp gets to answer: a few to load Python and Google's libraries, and uvx's first fetch of it
when developing takes about 25. MCPToolset's own 5 gave up on a slow start."""


@dataclass(frozen=True)
class Service:
    """One the Connectors page offers."""

    kind: Kind
    title: str
    url: str = ""
    """The MCP server; Google's runs here, and other MCP servers are given by the owner."""
    needs: tuple[str, ...] = ()
    """What the owner enters to set it up."""
    help: str = ""


SERVICES = [
    Service(
        "google",
        "Gmail and Calendar",
        needs=("client_id", "client_secret"),
        help="A Google Cloud OAuth client (web application) with this redirect URI: {callback}",
    ),
    Service("notion", "Notion", "https://mcp.notion.com/mcp"),
    Service(
        "slack",
        "Slack",
        "https://mcp.slack.com/mcp",
        needs=("client_id", "client_secret"),
        help="An internal Slack app in your workspace with this redirect URL: {callback}",
    ),
    Service("mcp", "Another MCP server", needs=("url",), help="Its address, e.g. https://mcp.example.com/mcp"),
]


@dataclass
class Connector:
    name: str
    kind: Kind
    title: str
    url: str = ""
    settings: dict[str, str] = field(default_factory=dict)
    """What the owner entered: for some, a client id and secret."""
    tokens: dict[str, Any] | None = None
    client: dict[str, Any] | None = None
    """The client registered with the server (OAuth dynamic registration)."""
    account: str = ""
    """Who it's signed in as, where the service says (Google)."""
    signed_in: bool = False
    profile: str = ""
    """Which side of the owner's life it's for ("work", "personal"): several accounts of one service are told
    apart by it, and the agents choose by it."""

    def describe(self) -> str:
        return self.title + (f" ({self.account})" if self.account else "")


class Connectors:
    def __init__(self, store: Store, site: str, directory: Path, client: httpx.AsyncClient | None = None):
        """`site`: Archangel's web address, which services send the owner back to after signing in. `directory`:
        where the Google connector keeps its credentials."""
        self._store = store
        self._callback = f"{site}/connectors/callback"
        self._google = directory / "google"
        self._http = client or httpx.AsyncClient(timeout=30)
        self._signing_in: dict[str, _SignIn] = {}  # by OAuth state

    def services(self) -> list[dict]:
        return [
            {"kind": s.kind, "title": s.title, "needs": s.needs, "help": s.help.format(callback=self._callback)}
            for s in SERVICES
        ]

    def all(self) -> list[Connector]:
        return [Connector(**data) for data in self._store.connectors().values()]

    def connected(self) -> list[Connector]:
        return [connector for connector in self.all() if connector.signed_in]

    def describe(self, prefixes: bool = False) -> str:
        """What's connected, by profile, for the agents; with `prefixes`, which tools are whose."""
        profiles: dict[str, list[str]] = {}
        for c in self.connected():
            profiles.setdefault(c.profile, []).append(c.describe() + (f" [tools {c.name}_…]" if prefixes else ""))
        return "; ".join(
            (f"{profile}: " if profile else "") + ", ".join(services) for profile, services in profiles.items()
        )

    def add(self, kind: Kind, settings: dict[str, str], profile: str = "") -> Connector:
        """Add a connector, one per account (several Gmails, Notions…), each with its own settings (a work account's
        Google client may live in the company's Google Cloud), in a `profile`. The owner signs in next."""
        service = next(s for s in SERVICES if s.kind == kind)
        if missing := [need for need in service.needs if not settings.get(need, "").strip()]:
            raise ValueError(f"{service.title} needs {', '.join(missing)}")
        url = settings.pop("url", "").strip() or service.url
        title = (urlparse(url).hostname or url) if kind == "mcp" else service.title
        profile = profile.strip().lower()
        base = re.sub(r"[^a-z0-9]+", "_", f"{profile} {title if kind == 'mcp' else kind}".lower()).strip("_")
        taken = self._store.connectors()
        name = next(n for n in [base, *(f"{base}_{i}" for i in range(2, 100))] if n not in taken)
        settings = {k: v.strip() for k, v in settings.items()}
        connector = Connector(name, kind, title, url, settings, profile=profile)
        self._save(connector)
        return connector

    def remove(self, name: str) -> None:
        self._store.save_connector(name, None)

    async def sign_in(self, name: str) -> str | None:
        """Where the owner signs in to `name`; None if they already are (its sign-in still works)."""
        connector = self._get(name)
        state = secrets.token_urlsafe(24)
        if connector.kind == "google":
            self._signing_in[state] = _SignIn(name)
            return f"{GOOGLE_AUTHORIZE}?" + urlencode(
                {
                    "client_id": connector.settings["client_id"],
                    "redirect_uri": self._callback,
                    "response_type": "code",
                    "scope": " ".join(GOOGLE_SCOPES),
                    "access_type": "offline",
                    "prompt": "consent select_account",  # a refresh token every time; any of their accounts
                    "state": state,
                }
            )
        # Signing in again starts afresh: the old registration may be revoked, or name a callback on an old address.
        connector.client = connector.tokens = None
        self._save(connector)
        # The SDK runs the whole sign-in itself, on connecting: hand the owner its link, and it the code they bring.
        link, code = asyncio.get_running_loop().create_future(), asyncio.get_running_loop().create_future()
        auth = self._oauth(connector, redirect=lambda url: _set(link, url), code=code)
        connecting = asyncio.create_task(self._connect(connector, auth))
        await asyncio.wait([link, connecting], return_when=asyncio.FIRST_COMPLETED)
        if connecting.done():
            connecting.result()  # raises what went wrong
            self._signed_in(name)
            return None
        self._signing_in[_state(link.result())] = _SignIn(name, code, connecting)
        return link.result()

    async def finish(self, state: str, code: str, issuer: str | None = None) -> Connector:
        """The owner is back from signing in, with `code` (and who issued it, which the SDK checks: RFC 9207)."""
        if not (signing_in := self._signing_in.pop(state, None)) or signing_in.expired:
            raise ValueError("That sign-in has expired. Try again from Connectors.")
        connector = self._get(signing_in.name)
        if connector.kind == "google":
            await self._google_tokens(connector, code)
        else:
            if signing_in.connecting.done():  # it gave up waiting: say why, not that the code came too late
                signing_in.connecting.result()
            signing_in.code.set_result(AuthorizationCodeResult(code=code, state=state, iss=issuer))
            await signing_in.connecting
            connector = self._get(connector.name)  # tokens saved meanwhile
        self._save(connector)
        return self._signed_in(connector.name)

    def toolsets(self, mark: Callable[[str], None]) -> list[AbstractToolset]:
        """Every signed-in connector's tools, read-only ones free, the rest needing approval; `mark` hears each
        call, for the task's steps."""
        return [
            _Guarded(self._toolset(connector), connector, mark, self._signed_out).prefixed(connector.name)
            for connector in self.connected()
        ]

    def _toolset(self, connector: Connector) -> MCPToolset:
        if connector.kind == "google":
            files = self._google / connector.name / "files"
            return MCPToolset(
                self._workspace(connector),
                id=connector.name,
                process_tool_call=gmail.processor(files),
                init_timeout=WORKSPACE_MCP_START,
            )
        return MCPToolset(connector.url, id=connector.name, auth=self._oauth(connector))

    def _workspace(self, connector: Connector) -> StdioTransport:
        # workspace-mcp reads (and refreshes) the sign-in from a file of its own; ours, in the store, is the original.
        # Its single-user mode uses whichever sign-in it finds: one folder per account.
        folder = self._google / connector.name
        folder.mkdir(parents=True, exist_ok=True)
        # Written only for a new sign-in: afterwards the file is workspace-mcp's, holding the access token it last
        # refreshed. Rewritten each run with the first token and no expiry (so taken as good), every call met a 401.
        tokens = connector.tokens or {}
        path = folder / f"{connector.account}.json"
        kept = json.loads(path.read_text()) if path.exists() else {}
        if kept.get("refresh_token") != tokens.get("refresh_token") or not kept.get("expiry"):
            # An older sign-in has no expires_at: taken as expired, so refreshed on its first call, and kept.
            expiry = datetime.fromtimestamp(tokens.get("expires_at", 0), UTC).replace(tzinfo=None)  # as it writes it
            credentials = {
                "token": tokens.get("access_token"),
                "refresh_token": tokens.get("refresh_token"),
                "token_uri": GOOGLE_TOKEN,
                "client_id": connector.settings["client_id"],
                "client_secret": connector.settings["client_secret"],
                "scopes": GOOGLE_SCOPES,
                "expiry": expiry.isoformat(),
            }
            path.write_text(json.dumps(credentials))
        env = {
            "GOOGLE_OAUTH_CLIENT_ID": connector.settings["client_id"],
            "GOOGLE_OAUTH_CLIENT_SECRET": connector.settings["client_secret"],
            "WORKSPACE_MCP_CREDENTIALS_DIR": str(folder.resolve()),
            "WORKSPACE_ATTACHMENT_DIR": str((folder / "files").resolve()),  # where gmail.py reads whole emails from
            "USER_GOOGLE_EMAIL": connector.account,
            "WORKSPACE_MCP_DISABLED_TOOLS": ",".join(WORKSPACE_MCP_OFF),
        }
        # Run as installed where it is (the Dockerfile installs it), not through uvx: workspace-mcp doesn't pin its
        # dependencies, so once uvx's index cache is 10 minutes old every start resolves them again, and after a
        # release of any of them builds a whole new environment, longer than a start may take. Developing, uvx
        # fetches it once.
        installed = shutil.which("workspace-mcp")
        command, args = (installed, WORKSPACE_MCP_ARGS) if installed else ("uvx", [WORKSPACE_MCP, *WORKSPACE_MCP_ARGS])
        # A fresh one each run, ended with it: kept alive (FastMCP's default), every connector task left one
        # running, ~260 MB each, and the agent sat at 3 GB.
        return StdioTransport(command, args, env=env, keep_alive=False)

    async def _google_tokens(self, connector: Connector, code: str) -> None:
        response = await self._http.post(
            GOOGLE_TOKEN,
            data={
                "code": code,
                "client_id": connector.settings["client_id"],
                "client_secret": connector.settings["client_secret"],
                "redirect_uri": self._callback,
                "grant_type": "authorization_code",
            },
        )
        response.raise_for_status()
        connector.tokens = response.json()
        connector.tokens["expires_at"] = time.time() + connector.tokens.get("expires_in", 0)
        bearer = {"Authorization": f"Bearer {connector.tokens['access_token']}"}
        user = await self._http.get(GOOGLE_USER, headers=bearer)
        user.raise_for_status()
        connector.account = user.json()["email"]

    def _oauth(
        self,
        connector: Connector,
        redirect: Callable[[str], None] | None = None,
        code: asyncio.Future | None = None,
    ) -> OAuthClientProvider:
        """Signs in to a hosted server. Without `redirect` and `code`, only uses (and refreshes) the sign-in it has:
        one that has stopped working fails, and the owner signs in again from the panel."""

        async def redirected(url: str) -> None:
            redirect(url)

        async def came_back() -> AuthorizationCodeResult:
            return await asyncio.wait_for(code, SIGN_IN_SECONDS)

        return OAuthClientProvider(
            connector.url,
            OAuthClientMetadata(
                client_name="Archangel",
                redirect_uris=[self._callback],
                grant_types=["authorization_code", "refresh_token"],
                token_endpoint_auth_method="client_secret_post" if "client_secret" in connector.settings else "none",
            ),
            _Storage(self, connector.name),
            redirected if redirect else None,
            came_back if code else None,
        )

    async def _connect(self, connector: Connector, auth: OAuthClientProvider) -> None:
        # Connecting is what signs in, so it waits as long as the owner may take: MCPToolset gives up after 5 seconds.
        async with MCPToolset(connector.url, auth=auth, init_timeout=SIGN_IN_SECONDS):
            pass

    def _signed_in(self, name: str) -> Connector:
        connector = self._get(name)
        connector.signed_in = True
        self._save(connector)
        log.info("Signed in to %s", connector.title)
        return connector

    def _signed_out(self, connector: Connector) -> None:
        connector = self._get(connector.name)
        connector.signed_in = False
        self._save(connector)

    def _get(self, name: str) -> Connector:
        if not (data := self._store.connectors().get(name)):
            raise KeyError(f"No connector called {name!r}")
        return Connector(**data)

    def _save(self, connector: Connector) -> None:
        self._store.save_connector(connector.name, connector.__dict__)


@dataclass
class _SignIn:
    name: str
    code: asyncio.Future | None = None
    connecting: asyncio.Task | None = None
    started: float = field(default_factory=time.monotonic)

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.started > SIGN_IN_SECONDS


class _Storage:
    """The MCP SDK's tokens and registration, kept with the connector."""

    def __init__(self, connectors: Connectors, name: str):
        self._connectors, self._name = connectors, name

    async def get_tokens(self) -> OAuthToken | None:
        tokens = self._connectors._get(self._name).tokens
        return OAuthToken.model_validate(tokens) if tokens else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        connector = self._connectors._get(self._name)
        connector.tokens = tokens.model_dump(mode="json", exclude_none=True)
        self._connectors._save(connector)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        connector = self._connectors._get(self._name)
        if connector.client:
            return OAuthClientInformationFull.model_validate(connector.client)
        if "client_id" in connector.settings:  # the owner's own app (Slack): nothing to register
            return OAuthClientInformationFull(
                client_id=connector.settings["client_id"],
                client_secret=connector.settings.get("client_secret"),
                redirect_uris=[self._connectors._callback],
                token_endpoint_auth_method="client_secret_post",
            )
        return None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        connector = self._connectors._get(self._name)
        connector.client = client_info.model_dump(mode="json", exclude_none=True)
        self._connectors._save(connector)


class _Guarded(WrapperToolset):
    """A connector's tools as the helper gets them: named after the connector, the read-only ones free, the rest
    paused for the owner's approval. A connector that won't connect drops out of the run; signed out only if the
    service refused its sign-in."""

    def __init__(self, wrapped, connector: Connector, mark: Callable[[str], None], signed_out):
        super().__init__(wrapped)
        self._connector, self._mark, self._signed_out = connector, mark, signed_out
        self._failed = False

    @property
    def id(self) -> str:
        return self._connector.name

    async def __aenter__(self):
        title = self._connector.title
        try:
            await self.wrapped.__aenter__()
        except Exception as error:
            self._failed = True
            # Signed out, it stays out of every run, and of what the agents are told is connected, until the owner
            # signs in again: only for a refused sign-in, never for what may pass (a slow start, a crash, the network).
            if _refused(error):
                log.exception("%s refused its sign-in", title)
                self._signed_out(self._connector)
                self._mark(f"{title} refused its sign-in: sign in again from Connectors.")
            else:
                log.exception("Couldn't connect to %s", title)
                self._mark(f"Couldn't reach {title}; it'll be tried again next time.")
        return self

    async def __aexit__(self, *args):
        return None if self._failed else await self.wrapped.__aexit__(*args)

    async def get_tools(self, ctx: RunContext) -> dict[str, ToolsetTool]:
        return {} if self._failed else await super().get_tools(ctx)

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext, tool: ToolsetTool) -> Any:
        call = f"{name} {json.dumps(tool_args, ensure_ascii=False)}"
        action = f"{self._connector.describe()}: {call}"
        annotations = (tool.tool_def.metadata or {}).get("annotations") or {}
        if not annotations.get("readOnlyHint") and not ctx.tool_call_approved:
            raise ApprovalRequired(metadata={"action": action})
        self._mark(action)
        with activity.call(self._connector.name, "service", call) as reply:  # for the cockpit
            result = await super().call_tool(name, tool_args, ctx, tool)
            reply(result)
        return result


def _refused(failure: BaseException) -> bool:
    """Whether a failed connection was the service refusing the sign-in: the MCP SDK's OAuth failure (a refresh
    turned down, with no owner there to sign in again) or an HTTP 401 or 403, wherever FastMCP has wrapped it."""
    seen, errors = set(), [failure]
    while errors:
        if (error := errors.pop()) is None or id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, OAuthFlowError):
            return True
        if isinstance(error, httpx2.HTTPStatusError) and error.response.status_code in (401, 403):
            return True
        errors += [error.__cause__, error.__context__]
        if isinstance(error, BaseExceptionGroup):
            errors += error.exceptions
    return False


def _state(url: str) -> str:
    return parse_qs(urlparse(url).query)["state"][0]


def _set(future: asyncio.Future, value: Any) -> None:
    if not future.done():
        future.set_result(value)
