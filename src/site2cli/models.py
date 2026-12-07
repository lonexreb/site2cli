"""Pydantic models for site2cli data structures."""

from __future__ import annotations

import enum
from datetime import datetime

from pydantic import BaseModel, Field


class Tier(str, enum.Enum):
    """Execution tier for a site action."""

    BROWSER = "browser"  # Tier 1: LLM-driven browser automation
    WORKFLOW = "workflow"  # Tier 2: Cached/recorded workflow replay
    API = "api"  # Tier 3: Direct API call


class AuthType(str, enum.Enum):
    """Authentication method."""

    NONE = "none"
    COOKIE = "cookie"
    API_KEY = "api_key"
    OAUTH = "oauth"
    SESSION = "session"


class HealthStatus(str, enum.Enum):
    """Health status of a discovered API."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    BROKEN = "broken"
    UNKNOWN = "unknown"


# --- Network capture models ---


class CapturedHeader(BaseModel):
    name: str
    value: str


class CapturedRequest(BaseModel):
    """A single captured HTTP request/response pair."""

    method: str
    url: str
    headers: list[CapturedHeader] = Field(default_factory=list)
    body: str | None = None
    content_type: str | None = None
    timestamp: float = 0.0


class CapturedResponse(BaseModel):
    """Captured HTTP response."""

    status: int
    headers: list[CapturedHeader] = Field(default_factory=list)
    body: str | None = None
    content_type: str | None = None
    # Set for a `text/event-stream` response (issue #11), which has no body to
    # wait for: the first few events seen while the page was open, each
    # {"event": "<name>", "data": "<text>", "id": "<id or empty>"}.
    sse_events: list[dict] | None = None


class CapturedExchange(BaseModel):
    """A request-response pair."""

    request: CapturedRequest
    response: CapturedResponse
    duration_ms: float = 0.0


class DroppedRequest(BaseModel):
    """An example of a request the capture filter threw away."""

    url: str
    reason: str  # "static" | "other_domain" | "non_api"
    content_type: str | None = None


class PageVisit(BaseModel):
    """What one page of a multi-page capture contributed (issue #47)."""

    url: str
    final_url: str = ""
    seen: int = 0
    kept: int = 0
    auth_page: str | None = None
    waited_seconds: float = 0.0  # time spent waiting for traffic after the load
    # Why the wait ended: "quiet", "max" or "fixed"; None when a callback drove the page.
    wait_stopped: str | None = None


class WebSocketInfo(BaseModel):
    """A WebSocket a page opened (issue #11). Discovery only: not runnable yet.

    No payloads and no handshake headers are kept; the URL is stored without
    its query string, which often carries a token.
    """

    url: str
    frames_received: int = 0
    frames_sent: int = 0
    # A bounded sample of distinct shapes, each {"direction": "received" | "sent",
    # "kind": "json" | "text" | "binary", "type": ..., "keys": [...top-level names]}.
    message_shapes: list[dict] = Field(default_factory=list)


class WebMCPTool(BaseModel):
    """A WebMCP tool a page declared (issue #22). Discovery only: not runnable.

    The tool's callback lives in the page's document, so a name and schema are
    not an endpoint: calling one needs that page open in a WebMCP-enabled browser,
    and this record is a snapshot that a navigation or tool change makes stale.
    """

    name: str
    description: str = ""
    input_schema: dict | None = None  # JSON Schema as the browser reported it
    annotations: dict | None = None  # readOnlyHint, consequentialHint, ...
    page: str = ""  # the declaring page, without query string or fragment
    # "document.modelContext" or "navigator.modelContextTesting" (listed by the
    # browser), or "form-attribute" (read from <form toolname>; no schema).
    source: str = ""


class CaptureStats(BaseModel):
    """What a capture saw and why it dropped it (issue #49)."""

    seen: int = 0
    static: int = 0
    other_domain: int = 0
    non_api: int = 0
    kept: int = 0
    no_body: int = 0  # kept responses whose body could not be read
    streams: int = 0  # kept event-stream responses; they have no body to read
    websockets: list[WebSocketInfo] = Field(default_factory=list)
    webmcp_tools: list[WebMCPTool] = Field(default_factory=list)
    webmcp_api: str | None = None  # the tool-listing API the browser exposed, if any
    # Documents whose tool list was read (query string stripped), and how many
    # page loads it could not be read on (timed out, threw, or the page went away).
    webmcp_pages: list[str] = Field(default_factory=list)
    webmcp_unread: int = 0
    dropped: list[DroppedRequest] = Field(default_factory=list)
    final_url: str = ""
    auth_page: str | None = None  # detector kind ("login", "sso", ...) or None
    # One entry per page loaded, in order; final_url/auth_page above are the first page's.
    pages: list[PageVisit] = Field(default_factory=list)


# --- API Discovery models ---


class ParameterInfo(BaseModel):
    """Discovered API parameter."""

    name: str
    location: str = "query"  # query, path, header, body
    param_type: str = "string"
    required: bool = False
    description: str = ""
    example: str | None = None


class EndpointInfo(BaseModel):
    """A discovered API endpoint."""

    method: str
    path_pattern: str  # e.g., /api/search/{query}
    parameters: list[ParameterInfo] = Field(default_factory=list)
    description: str = ""
    request_content_type: str | None = None
    response_content_type: str | None = None
    request_schema: dict | None = None
    response_schema: dict | None = None
    example_request: dict | None = None
    example_response: dict | list | None = None
    auth_required: bool = False
    # Set for a page whose rows live in an HTML table (issue #50):
    # {"select": "" | "<index>" | "<id or class>", "columns": [...seen at discovery]}.
    html_table: dict | None = None
    # Set for a page whose form fields are read as data, never submitted (issue #111):
    # {"select": as for html_table, "fields": [names seen at discovery], "labels": {name: label}}.
    # Names and labels only: a field's value is never stored.
    html_form: dict | None = None
    # Set for an action that submits a form (opt-in, `discover --form-submit`): the same
    # evidence as html_form. The path is the page holding the form; hidden fields and the
    # target URL are read from that page on every run. Always a write: see is_replay_safe.
    html_form_submit: dict | None = None
    # Set for a page registered as it is, without a table (issue #110):
    # {"title": "<the page's <title> at discovery>"}.
    html_page: dict | None = None
    # How `run --all-pages` walks this collection, detected at discovery (issue #7):
    # {"style": "page" | "offset", "param": "<query parameter>", "size_param": "<if seen>"}
    # or {"style": "link"} for an RFC 8288 `Link: <...>; rel="next"` response header.
    pagination: dict | None = None
    # Set for one GraphQL operation seen in captured traffic (issue #8). The document
    # is sent as captured; the endpoint's body parameters are its variables:
    # {"key": "<operation name or anon_<hash>>", "operation_type": "query" | "mutation" |
    #  "subscription", "operation_name": "<name>" | None, "query": "<document>"}.
    graphql: dict | None = None
    # Set for a Server-Sent Events endpoint (issue #11). `run` reads it as a bounded
    # stream instead of waiting for a body that never ends:
    # {"kind": "sse", "events": ["<event names seen>"], "example": <first event's data>,
    #  "shapes": {"<event name>": ["<top-level keys of its JSON data>"]}}.
    stream: dict | None = None


class DiscoveredAPI(BaseModel):
    """Complete discovered API for a site."""

    site_url: str
    base_url: str
    endpoints: list[EndpointInfo] = Field(default_factory=list)
    websockets: list[WebSocketInfo] = Field(default_factory=list)
    webmcp_tools: list[WebMCPTool] = Field(default_factory=list)
    auth_type: AuthType = AuthType.NONE
    description: str = ""
    openapi_spec: dict | None = None
    discovered_at: datetime = Field(default_factory=datetime.utcnow)


# --- Site Registry models ---


class Transport(str, enum.Enum):
    """What is known about how an action can be executed.

    Seeing a request succeed in Chromium does not show that the same request
    works from a plain HTTP client, so the two are tracked separately.
    """

    HTTP_CANDIDATE = "http_candidate"  # captured in a browser; direct HTTP unproven
    HTTP_VERIFIED = "http_verified"  # a direct HTTP execution has succeeded
    BROWSER_REQUIRED = "browser_required"  # explicit: never use direct HTTP


class SiteAction(BaseModel):
    """A specific action available on a site."""

    name: str  # e.g., "search_flights"
    description: str = ""
    tier: Tier = Tier.BROWSER
    endpoint: EndpointInfo | None = None
    workflow_id: str | None = None  # Reference to cached workflow
    transport: Transport = Transport.HTTP_CANDIDATE
    success_count: int = 0
    failure_count: int = 0
    last_used: datetime | None = None
    last_checked: datetime | None = None
    health: HealthStatus = HealthStatus.UNKNOWN


class SiteEntry(BaseModel):
    """Registry entry for a discovered site."""

    domain: str
    base_url: str
    description: str = ""
    actions: list[SiteAction] = Field(default_factory=list)
    auth_type: AuthType = AuthType.NONE
    openapi_spec_path: str | None = None
    client_module_path: str | None = None
    discovered_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    health: HealthStatus = HealthStatus.UNKNOWN


# --- Workflow models ---


class WorkflowStep(BaseModel):
    """A single step in a recorded workflow."""

    action: str  # click, fill, navigate, wait, extract
    selector: str | None = None
    value: str | None = None
    url: str | None = None
    description: str = ""
    parameterized: bool = False  # If True, value is a template like "{departure_city}"
    may_write: bool = False  # cached Tier 1 step that may submit or change something
    # What a click confirmed as a write caused in the recording session (issue
    # #138): "POST /save/id/{id}/set/{}" (a form POST) or "GET /done/{id}" (a
    # navigation). "{name}" is an argument, "{}" any one segment. A replay waits
    # for it after the click and fails without it.
    expect: str | None = None


class RecordedWorkflow(BaseModel):
    """A recorded browser workflow that can be replayed."""

    id: str
    site_domain: str
    action_name: str
    steps: list[WorkflowStep] = Field(default_factory=list)
    parameters: list[ParameterInfo] = Field(default_factory=list)
    recorded_at: datetime = Field(default_factory=datetime.utcnow)
    replay_count: int = 0
    success_count: int = 0
    # Set when the steps were remembered from an LLM-driven run (issue #16).
    # These live in the workflow file the router replays, not in the registry row.
    auto_cached: bool = False
    may_write: bool = False  # a replay may repeat a side effect; never re-run automatically
    expect_path: str | None = None  # URL path the LLM accepted; "{param}" for arguments
    extract: dict[str, str] = Field(default_factory=dict)  # result field -> selector
    consecutive_failures: int = 0


# --- MCP Tool models ---


class MCPToolSchema(BaseModel):
    """Schema for a generated MCP tool."""

    name: str
    description: str
    input_schema: dict
    site_domain: str
    action_name: str
    tier: Tier


# --- OAuth models ---


class OAuthProviderConfig(BaseModel):
    """Configuration for an OAuth device flow provider."""

    name: str  # e.g., "github", "google", "custom"
    client_id: str
    device_authorization_endpoint: str
    token_endpoint: str
    scopes: list[str] = Field(default_factory=list)
    audience: str | None = None


class OAuthTokenData(BaseModel):
    """Stored OAuth token data with expiry tracking."""

    access_token: str
    refresh_token: str | None = None
    token_type: str = "Bearer"
    expires_at: float | None = None  # Unix timestamp
    scope: str | None = None
    provider_name: str = ""


class DeviceCodeResponse(BaseModel):
    """Response from device authorization endpoint (RFC 8628 Section 3.2)."""

    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None = None
    expires_in: int = 900
    interval: int = 5


# --- Orchestration models ---


class DataMapping(BaseModel):
    """Maps output from a previous step to input of the next step."""

    source_path: str  # e.g., "$result.data[0].id" or "$steps.step1.result.price"
    target_param: str  # Parameter name in the next step


class OrchestrationStep(BaseModel):
    """A single step in a multi-site orchestration pipeline."""

    step_id: str
    domain: str
    action: str
    params: dict = Field(default_factory=dict)
    data_mappings: list[DataMapping] = Field(default_factory=list)
    description: str = ""
    on_error: str = "fail"  # "fail", "skip", "retry"
    retries: int = 0
    condition: str | None = None


class OrchestrationPipeline(BaseModel):
    """A complete multi-site orchestration definition."""

    id: str
    name: str
    description: str = ""
    steps: list[OrchestrationStep] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    run_count: int = 0
    last_run: datetime | None = None


class StepResult(BaseModel):
    """Result of executing a single orchestration step."""

    step_id: str
    domain: str
    action: str
    success: bool
    result: dict = Field(default_factory=dict)
    error: str | None = None
    duration_ms: float = 0.0


class OrchestrationResult(BaseModel):
    """Result of executing a complete orchestration pipeline."""

    pipeline_id: str
    pipeline_name: str
    success: bool
    step_results: list[StepResult] = Field(default_factory=list)
    total_duration_ms: float = 0.0
    started_at: datetime = Field(default_factory=datetime.utcnow)


# --- Crawl models ---


class CrawlStatus(str, enum.Enum):
    """Status of a crawl job."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"


class CrawlPage(BaseModel):
    """A single crawled page."""

    url: str
    depth: int = 0
    status_code: int = 0
    content_type: str = ""
    title: str = ""
    content: str = ""
    content_hash: str = ""
    links_found: int = 0
    crawled_at: datetime = Field(default_factory=datetime.utcnow)
    error: str | None = None


class CrawlJob(BaseModel):
    """State of a crawl session, persisted for resume."""

    id: str
    start_url: str
    domain: str
    max_depth: int = 3
    max_pages: int = 100
    status: CrawlStatus = CrawlStatus.PENDING
    pages_crawled: int = 0
    pages_total: int = 0
    output_format: str = "markdown"
    main_content_only: bool = True
    respect_robots: bool = True
    started_at: datetime = Field(default_factory=datetime.utcnow)
    completed_at: datetime | None = None
    error: str | None = None


# --- Monitor models ---


class MonitorWatch(BaseModel):
    """A monitored URL configuration."""

    id: str
    url: str
    interval_seconds: int = 3600
    webhook_url: str | None = None
    output_format: str = "diff"
    main_content_only: bool = True
    active: bool = True
    last_checked: datetime | None = None
    last_changed: datetime | None = None
    check_count: int = 0
    change_count: int = 0
    created_at: datetime = Field(default_factory=datetime.utcnow)


class MonitorSnapshot(BaseModel):
    """A point-in-time snapshot of a URL's content."""

    id: str
    watch_id: str
    url: str
    content_hash: str
    content_text: str = ""
    status_code: int = 0
    captured_at: datetime = Field(default_factory=datetime.utcnow)


class DiffLine(BaseModel):
    """A single line of diff output."""

    operation: str  # "add", "remove", "unchanged"
    line_number: int = 0
    content: str = ""


class MonitorDiff(BaseModel):
    """Diff result between two snapshots."""

    watch_id: str
    url: str
    changed: bool
    old_snapshot_id: str | None = None
    new_snapshot_id: str | None = None
    added_lines: int = 0
    removed_lines: int = 0
    diff_lines: list[DiffLine] = Field(default_factory=list)
    computed_at: datetime = Field(default_factory=datetime.utcnow)


# --- Screenshot models ---


class ScreenshotResult(BaseModel):
    """Result of a screenshot capture."""

    url: str
    path: str
    width: int = 0
    height: int = 0
    format: str = "png"
    full_page: bool = True
    selector: str | None = None
    captured_at: datetime = Field(default_factory=datetime.utcnow)


def is_html_action(endpoint: EndpointInfo) -> bool:
    """True for an action whose answer is the page's HTML (table, page or form action).

    Such an action is always fetched over raw HTTP with ``Accept: text/html``,
    never through a generated client, and is never seen in captured traffic.
    """
    return html_kind(endpoint) is not None


def html_kind(endpoint: EndpointInfo) -> str | None:
    """Which HTML action this is: ``"table"``, ``"page"``, ``"form"``,
    ``"form_submit"``, or ``None``."""
    kinds = ("table", "page", "form", "form_submit")
    return next(
        (k for k in kinds if getattr(endpoint, f"html_{k}") is not None),
        None,
    )
