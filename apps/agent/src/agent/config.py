import os

from agent.channels import email
from agent.channels.login import GitHub
from agent.channels.twilio import Account

DEFAULT_MODEL = "anthropic/claude-sonnet-5.5"
DEFAULT_VISION_MODEL = "typesafe/jev-1.14"
DEFAULT_FALLBACK_VISION_MODEL = "openai/gpt-6-luna"
DEFAULT_RESEARCH_MODEL = "perplexity/sonar-pro-search"
DEFAULT_DEEP_RESEARCH_MODEL = "perplexity/sonar-deep-research"
RESEARCH_FALLBACKS = ("perplexity/sonar-pro", "anthropic/claude-sonnet-5.5:online")
DEEP_RESEARCH_FALLBACKS = ("perplexity/sonar-reasoning-pro", "anthropic/claude-sonnet-5.5:online")
"""Tried in order when research is refused over credit or a spend limit: another Perplexity model (same web search,
a different model), then a maker's model with OpenRouter's web plugin (`:online`) for when Perplexity's host itself
refuses. A few pence to ~30p a report."""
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


def relay_token() -> str:
    return _required("ARCHANGEL_TOKEN")


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value
