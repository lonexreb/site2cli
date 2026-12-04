"""Configuration management for site2cli."""

from __future__ import annotations

import os
from contextvars import ContextVar
from pathlib import Path

from pydantic import BaseModel, Field

# Extra request headers for the current command (issue #48), read by the
# browser context factory, the direct-API tier and discovery. Values may be
# secrets: they live in memory only and are never written to the config file,
# registry, spec or trace.
extra_headers: ContextVar[dict[str, str]] = ContextVar("site2cli_extra_headers", default={})


def _default_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "site2cli"
    new_dir = Path.home() / ".site2cli"
    # Fallback: migrate from old ~/.webcli if it exists
    old_dir = Path.home() / ".webcli"
    if not new_dir.exists() and old_dir.exists():
        old_dir.rename(new_dir)
    return new_dir


class LLMConfig(BaseModel):
    """LLM configuration for API discovery and analysis."""

    provider: str = "anthropic"
    model: str = "claude-sonnet-4-20250514"
    api_key: str | None = None
    max_tokens: int = 4096

    def get_api_key(self) -> str:
        key = self.api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise ValueError(
                "No API key configured. Set ANTHROPIC_API_KEY"
                " or use `site2cli config set llm.api_key`"
            )
        return key


class ProxyConfig(BaseModel):
    """Proxy configuration for browser and HTTP requests."""

    url: str | None = None  # e.g., "http://user:pass@proxy.example.com:8080"
    server: str | None = None  # proxy server (alternative to url)
    username: str | None = None
    password: str | None = None
    bypass: list[str] = Field(default_factory=list)  # domains to skip proxy

    def get_proxy_url(self) -> str | None:
        """Build the full proxy URL."""
        if self.url:
            return self.url
        if self.server:
            if self.username and self.password:
                # Insert credentials into server URL
                if "://" in self.server:
                    scheme, rest = self.server.split("://", 1)
                    return f"{scheme}://{self.username}:{self.password}@{rest}"
                return f"http://{self.username}:{self.password}@{self.server}"
            return self.server
        return None

    def get_playwright_proxy(self) -> dict | None:
        """Get proxy config in Playwright format."""
        url = self.get_proxy_url()
        if not url:
            return None
        proxy: dict = {"server": url}
        if self.bypass:
            proxy["bypass"] = ",".join(self.bypass)
        return proxy

    def get_httpx_proxy(self) -> str | None:
        """Get proxy URL for httpx."""
        return self.get_proxy_url()


class BrowserConfig(BaseModel):
    """Browser automation configuration."""

    headless: bool = True
    timeout_ms: int = 30_000
    stealth: bool = True
    user_data_dir: str | None = None
    action_retries: int = 2
    retry_delay_ms: int = 1000
    profile: str | None = None
    session: str | None = None
    # Replays of remembered Tier 1 steps that may fail in a row before the
    # steps are dropped and the action returns to the LLM-driven tier.
    step_cache_max_failures: int = 2


class RateLimitConfig(BaseModel):
    """How the direct-API tier reacts to HTTP 429.

    Both budgets cover one ``run`` of one action. They are not shared between
    concurrent calls or processes: N parallel runs may each use the full budget.
    """

    max_attempts: int = 3  # requests per call, the first one included
    max_wait_seconds: float = 5.0  # total sleep per call; a longer wait is returned, not slept
    backoff_seconds: float = 1.0  # first wait when the server names none; doubles each retry


class PaginationConfig(BaseModel):
    """Bounds of one ``run --all-pages``. Hitting either is reported, never silent."""

    max_pages: int = 20  # requests for distinct pages per run (rate-limit retries excluded)
    max_items: int = 1000  # items returned per run; the list is cut here


class StreamConfig(BaseModel):
    """Bounds of one ``run`` of a Server-Sent Events action, whichever is hit first.

    A stream cut by either is reported as incomplete, never silently.
    """

    max_events: int = 20  # events returned per run
    max_seconds: float = 10.0  # time spent reading after the response headers arrived


class CaptureWaitConfig(BaseModel):
    """How long ``discover`` stays on a page after it loads (issue #100).

    The wait ends once no request has started for ``quiet_seconds`` and none is
    in flight, but not before ``min_seconds`` and not after the caller's maximum.
    A call the page makes later than that is not captured: use ``discover --wait``.
    """

    min_seconds: float = 3.0  # catches a call fired by a short timer after load
    quiet_seconds: float = 1.5  # no request started for this long
    # A request in flight longer than this (a long-poll) no longer holds the wait.
    long_request_seconds: float = 5.0


class SpecHistoryConfig(BaseModel):
    """How many spec snapshots ``sites history`` keeps per site."""

    # The newest N versions; the most recent breaking one is kept besides. Below 1 acts as 1.
    max_versions: int = 20


class CrawlConfig(BaseModel):
    """Crawl configuration defaults."""

    max_depth: int = 3
    max_pages: int = 100
    concurrent_requests: int = 5
    delay_ms: int = 100
    respect_robots: bool = True
    user_agent: str = "site2cli/0.6.0 (+https://github.com/lonexreb/site2cli)"


class MonitorConfig(BaseModel):
    """Monitor configuration defaults."""

    default_interval_seconds: int = 3600
    max_snapshot_history: int = 50
    normalize_whitespace: bool = True


class Config(BaseModel):
    """Top-level site2cli configuration."""

    data_dir: Path = Field(default_factory=_default_data_dir)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    pagination: PaginationConfig = Field(default_factory=PaginationConfig)
    stream: StreamConfig = Field(default_factory=StreamConfig)
    spec_history: SpecHistoryConfig = Field(default_factory=SpecHistoryConfig)
    capture_wait: CaptureWaitConfig = Field(default_factory=CaptureWaitConfig)
    crawl: CrawlConfig = Field(default_factory=CrawlConfig)
    monitor: MonitorConfig = Field(default_factory=MonitorConfig)
    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "registry.db"

    @property
    def specs_dir(self) -> Path:
        return self.data_dir / "specs"

    @property
    def clients_dir(self) -> Path:
        return self.data_dir / "clients"

    @property
    def workflows_dir(self) -> Path:
        return self.data_dir / "workflows"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def screenshots_dir(self) -> Path:
        return self.data_dir / "screenshots"

    @property
    def crawl_dir(self) -> Path:
        return self.data_dir / "crawls"

    @property
    def daemon_socket_path(self) -> Path:
        return self.data_dir / "daemon.sock"

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.yaml"

    def ensure_dirs(self) -> None:
        for d in [
            self.data_dir,
            self.specs_dir,
            self.clients_dir,
            self.workflows_dir,
            self.profiles_dir,
            self.screenshots_dir,
            self.crawl_dir,
        ]:
            d.mkdir(parents=True, exist_ok=True)

    def save(self) -> None:
        import yaml

        self.ensure_dirs()
        with open(self.config_path, "w") as f:
            yaml.dump(self.model_dump(mode="json"), f, default_flow_style=False)

    @classmethod
    def load(cls) -> Config:
        import yaml

        default = cls()
        if default.config_path.exists():
            with open(default.config_path) as f:
                data = yaml.safe_load(f) or {}
            return cls(**data)
        return default


_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = Config.load()
        _config.ensure_dirs()
    return _config


def reset_config() -> None:
    global _config
    _config = None
