import os

from agent.channels import email
from agent.channels.login import GitHub
from agent.channels.twilio import Account

DEFAULT_MODEL = "anthropic/claude-sonnet-5.5"
DEFAULT_VISION_MODEL = "typesafe/jev-1.14"
DEFAULT_FALLBACK_VISION_MODEL = "openai/gpt-6-luna"
DEFAULT_RESEARCH_MODEL = "perplexity/sonar-pro-search"
DEFAULT_DEEP_RESEARCH_MODEL = "perplexity/sonar-deep-research"
OPENROUTER_URL = "https://openrouter.ai/api/v1"  # where every model call goes (Pydantic AI's OpenRouter provider)
DEFAULT_RELAY_URL = "http://localhost:8080"
DEFAULT_PORT = 8765


def model() -> str:
    return os.environ.get("ARCHANGEL_MODEL", DEFAULT_MODEL)


def chat_model() -> str:
    """What the owner waits on (the orchestrator, the thread router, the twin's reader): judging whether something's
    worth a text, and where a message belongs, can want a stronger model than the background agents' many steps."""
    return os.environ.get("ARCHANGEL_CHAT_MODEL") or model()


def research_model() -> str:
    return os.environ.get("ARCHANGEL_RESEARCH_MODEL", DEFAULT_RESEARCH_MODEL)


def deep_research_model() -> str:
    return os.environ.get("ARCHANGEL_DEEP_RESEARCH_MODEL", DEFAULT_DEEP_RESEARCH_MODEL)


def vision_model() -> str:
    return os.environ.get("ARCHANGEL_VISION_MODEL", DEFAULT_VISION_MODEL)


def fallback_vision_model() -> str:
    return os.environ.get("ARCHANGEL_FALLBACK_VISION_MODEL", DEFAULT_FALLBACK_VISION_MODEL)


def relay_url() -> str:
    return os.environ.get("ARCHANGEL_RELAY_URL", DEFAULT_RELAY_URL)


def devices() -> list[str]:
    """Device names to choose between when several of a kind (phones, PCs) are connected; comma-separated."""
    return [name.strip() for name in os.environ.get("ARCHANGEL_DEVICE", "").split(",") if name.strip()]


def github() -> GitHub | None:
    """GitHub sign-in for the panel, which makes it public. None: the panel stays local."""
    if not (client_id := os.environ.get("GITHUB_CLIENT_ID")):
        return None
    return GitHub(client_id, _required("GITHUB_CLIENT_SECRET"), _required("ARCHANGEL_OWNER"))


def twilio() -> Account | None:
    """Archangel's Twilio number and the owner's mobile. None: no sms or voice."""
    if not (sid := os.environ.get("TWILIO_ACCOUNT_SID")):
        return None
    return Account(sid, _required("TWILIO_AUTH_TOKEN"), _required("TWILIO_NUMBER"), _required("ARCHANGEL_PHONE"))


def email_account() -> email.Account | None:
    """Archangel's own address, through Resend, and the owner's (comma-separated; the first is where Archangel writes
    to them). None: no email."""
    if not (key := os.environ.get("RESEND_API_KEY")):
        return None
    owner = tuple(a.strip().lower() for a in _required("ARCHANGEL_OWNER_EMAIL").split(",") if a.strip())
    return email.Account(key, _required("RESEND_WEBHOOK_SECRET"), _required("ARCHANGEL_EMAIL"), owner)


def public_url() -> str | None:
    """Where Archangel is on the internet, for links and Twilio callbacks. Railway says, unless overridden."""
    if url := os.environ.get("ARCHANGEL_PUBLIC_URL"):
        return url.rstrip("/")
    return f"https://{domain}" if (domain := os.environ.get("RAILWAY_PUBLIC_DOMAIN")) else None


def port() -> int:
    """The panel's port; hosts like Railway choose it."""
    return int(os.environ.get("PORT", DEFAULT_PORT))


def tavily_api_key() -> str | None:
    """For quick web searches. None: deep research only."""
    return os.environ.get("TAVILY_API_KEY") or None


def github_token() -> str | None:
    """A GitHub token for this repo only (Actions, contents and pull requests: read and write), for Archangel to
    improve itself through Claude Code. None: it can't."""
    return os.environ.get("GITHUB_TOKEN") or None


def openrouter_api_key() -> str:
    return _required("OPENROUTER_API_KEY")


def _list(name: str) -> list[str]:
    return [item.strip() for item in os.environ.get(name, "").split(",") if item.strip()]


RESEARCH_FALLBACKS = ["perplexity/sonar-pro", "anthropic/claude-sonnet-5.5:online"]
DEEP_RESEARCH_FALLBACKS = ["perplexity/sonar-reasoning-pro", "anthropic/claude-sonnet-5.5:online"]
"""Defaults, by preference: another Perplexity model (same web search, a different model), then a maker's model with
OpenRouter's web plugin (`:online`) for when Perplexity's host itself refuses. A few pence to ~30p a report."""


def research_fallbacks(deep: bool) -> list[str]:
    """Models tried, in order, when research is refused over credit or a spend limit. Unset: the defaults above; set
    (even empty): exactly what it says, so an empty value turns fallbacks off."""
    name = "ARCHANGEL_DEEP_RESEARCH_FALLBACKS" if deep else "ARCHANGEL_RESEARCH_FALLBACKS"
    if name not in os.environ:
        return list(DEEP_RESEARCH_FALLBACKS if deep else RESEARCH_FALLBACKS)
    return _list(name)


def research_providers(deep: bool = False) -> list[str]:
    """OpenRouter hosts research tries, in order (none: the trusted list's order). For deep research the deep
    variable, if set, wins."""
    if deep and "ARCHANGEL_DEEP_RESEARCH_PROVIDERS" in os.environ:
        return _list("ARCHANGEL_DEEP_RESEARCH_PROVIDERS")
    return _list("ARCHANGEL_RESEARCH_PROVIDERS")


def research_api_key() -> tuple[str, str]:
    """The key research uses and the variable it came from: `ARCHANGEL_RESEARCH_API_KEY` if set (its own OpenRouter
    key, so its spend limit is separate), else the shared one."""
    if key := os.environ.get("ARCHANGEL_RESEARCH_API_KEY"):
        return key, "ARCHANGEL_RESEARCH_API_KEY"
    return openrouter_api_key(), "OPENROUTER_API_KEY"


def key_fingerprint(key: str) -> str:
    """Enough to tell keys apart, never enough to use one: the last 4 characters, of a key long enough to hide the rest."""
    return f"…{key[-4:]}" if len(key) >= 16 else "(short key)"


def research_via() -> str:
    """Which key research calls with, safe to log and show: the variable, a fingerprint, the host."""
    key, source = research_api_key()
    return f"{source} ({key_fingerprint(key)}) at {OPENROUTER_URL}"


def relay_token() -> str:
    return _required("ARCHANGEL_TOKEN")


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value
