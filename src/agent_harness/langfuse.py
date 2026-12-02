"""A ticket's Claude Code traces in Langfuse: tied together, attributed to agents, written back.

Claude Code exports OpenTelemetry traces (a beta) that Langfuse stores per session. Each prompt
and each agent hand-back starts a new trace, model calls carry no subagent type and the wait for
the person between turns is not there. The work markers (`$HARNESS_HOME/work.jsonl`) name the
sessions and the windows in which they worked on a ticket. This module reads their observations,
attributes each model call and tool call to the lead or the subagent it ran for, measures the
waits for the person from the lead transcripts (minus the time subagents worked in them), and
adds new spans to the traces: one `harness.ticket` per trace, tagged `ticket:<KEY>`, and one
`harness.human_wait` per wait. Each trace with a `harness.ticket` span also gets a categorical
score `ticket` = `<KEY>`, which the Langfuse UI can filter on (it lists trace tags only from the
root, which cannot be changed). Existing observations cannot be changed, so a summary is frozen at
the run that wrote it: a trace that may still grow is held back for a later run. Langfuse does
not upsert by span id, so a span is sent only when its id is neither read back nor in the local
log of sent spans; it carries its trace's session id, because the read by session does not
return a span without one.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

from . import activetime
from .artifacts import harness_home

OTLP_PATH = "/api/public/otel/v1/traces"
OBSERVATIONS_PATH = "/api/public/v2/observations"
SCORES_PATH = "/api/public/scores"
SCORES_READ_PATH = "/api/public/v3/scores"
SCORE_NAME = "ticket"
SCORE_PAGE_SIZE = 100
FIELDS = "core,basic,usage,model,metadata"
PAGE_SIZE = 1000
NOT_CONFIGURED = (
    "Langfuse is not configured: set LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY "
    "(inside Claude Code in the settings env); outside Claude Code only, "
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT with an Authorization=Basic entry in "
    "OTEL_EXPORTER_OTLP_HEADERS works too"
)
LEAD = "lead"
UNKNOWN = "subagent (unknown)"
SOURCE_ROWS = {"agent_summary": "summaries", "prompt_suggestion": "prompt suggestions"}
LEAD_ROWS = {LEAD, SOURCE_ROWS["prompt_suggestion"]}
OWN_PREFIX = "harness."
TICKET_SPAN = "harness.ticket"
WAIT_SPAN = "harness.human_wait"
ROOT = "claude_code.interaction"
MODEL_CALL = "claude_code.llm_request"
EXECUTION = "claude_code.tool.execution"
BLOCKED = "claude_code.tool.blocked_on_user"
SPAWNING_TOOLS = {"Agent", "SendMessage"}
WAIT_LABEL = "waiting for the person (between turns)"
AWAY_LABEL = f"away (gaps over {activetime.AWAY_SECONDS / 60:g} min)"
PERSON_SOURCE = "user"
MIN_WAIT_SECONDS = 1.0
# Pieces left between two agent spans are noise, not a wait for the person.
MIN_WAIT_PIECE_SECONDS = 30.0
MARKER_SLACK_SECONDS = 1.0
ROOT_SLACK_SECONDS = 1.0
SENT_LOG = "langfuse-sent.jsonl"
NOTIFICATION = re.compile(r"<task-notification.*?</task-notification>")
NOTIFIED_USE = re.compile(r"<tool-use-id>([^<\\]+)</tool-use-id>")
NOTIFYING_RECORDS = {"user", "attachment", "queue-operation"}
Observation = dict[str, Any]


class AnswerError(httpx.HTTPError):
    """Langfuse answered 2xx with a body the command cannot use."""


@dataclass(frozen=True)
class Config:
    host: str
    authorization: str


@dataclass(frozen=True)
class Agents:
    """What the lead transcripts say about subagents: their types and SendMessage targets."""

    by_tool_use: dict[str, str] = field(default_factory=dict)
    by_agent: dict[str, str] = field(default_factory=dict)
    targets: dict[str, str] = field(default_factory=dict)


@dataclass
class Usage:
    model_calls: int = 0
    model_seconds: float = 0.0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float | None = None
    unpriced_model_calls: int = 0
    tool_calls: int = 0
    tool_seconds: float = 0.0


@dataclass(frozen=True)
class Span:
    trace: str
    parent: str
    span_id: str
    name: str
    start: float
    end: float
    attributes: dict[str, str | list[str]]


@dataclass(frozen=True)
class Score:
    score_id: str
    trace: str
    ticket: str

    def body(self) -> dict[str, str]:
        return {
            "id": self.score_id,
            "traceId": self.trace,
            "name": SCORE_NAME,
            "value": self.ticket,
            "dataType": "CATEGORICAL",
        }


@dataclass
class Result:
    ticket: str
    agents: dict[str, Usage]
    wall_seconds: float
    person_waits: int
    person_wait_seconds: float
    turn_gap_seconds: float
    agents_working_seconds: float
    person_permission_waits: int
    person_permission_seconds: float
    permission_checks: dict[str, dict[str, float]]
    traces: int
    open_traces: int
    rootless_traces: int
    sessions: int
    spans: int
    spans_there: int
    scores: int
    scores_there: int
    open_waits: int
    away_gaps: int
    away_seconds: float
    before_first_turn: int
    before_first_turn_seconds: float
    dry_run: bool

    def as_json(self) -> dict[str, Any]:
        return asdict(self) | {
            "agents": {name: asdict(usage) for name, usage in self.agents.items()}
        }


def config(environ: Mapping[str, str]) -> Config:
    """The host and the Basic authorization, from the LANGFUSE_* variables or the OTLP export."""
    host = environ.get("LANGFUSE_HOST", "").strip().rstrip("/")
    public = environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if host and public and secret:
        token = base64.b64encode(f"{public}:{secret}".encode()).decode()
        return Config(host, f"Basic {token}")
    endpoint = environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip().rstrip("/")
    authorization = otel_authorization(environ.get("OTEL_EXPORTER_OTLP_HEADERS", ""))
    if endpoint.endswith(OTLP_PATH) and authorization:
        return Config(endpoint.removesuffix(OTLP_PATH), authorization)
    raise ValueError(NOT_CONFIGURED)


def otel_authorization(headers: str) -> str | None:
    for entry in headers.split(","):
        name, _, value = entry.partition("=")
        value = unquote(value).strip()
        if name.strip().lower() == "authorization" and value.startswith("Basic "):
            return value
    return None


def connect(settings: Config) -> httpx.Client:
    return httpx.Client(
        base_url=settings.host, headers={"Authorization": settings.authorization}, timeout=60
    )


def fetch(client: httpx.Client, session: str) -> list[Observation]:
    """Every observation of a session, page by page."""
    params: dict[str, str | int] = {"sessionId": session, "limit": PAGE_SIZE, "fields": FIELDS}
    return pages(client, OBSERVATIONS_PATH, params)


def score_ids(client: httpx.Client, ticket: str) -> set[str]:
    """The ids of the `ticket` scores Langfuse already holds for the key."""
    params: dict[str, str | int] = {
        "name": SCORE_NAME,
        "dataType": "CATEGORICAL",
        "value": ticket,
        "limit": SCORE_PAGE_SIZE,
    }
    return {str(score.get("id")) for score in pages(client, SCORES_READ_PATH, params)}


def pages(client: httpx.Client, path: str, params: dict[str, str | int]) -> list[dict[str, Any]]:
    """Every item of a paged list, following `meta.cursor` until it is missing or repeats."""
    found: list[dict[str, Any]] = []
    cursors: set[str] = set()
    while True:
        response = client.get(path, params=params)
        response.raise_for_status()
        body = json_object(response)
        found += [item for item in body.get("data") or [] if isinstance(item, dict)]
        meta = body.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        cursor = str(meta.get("cursor") or "")
        if not cursor or cursor in cursors:
            return found
        cursors.add(cursor)
        params = params | {"cursor": cursor}


def json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise AnswerError(
            f"{response.url.path} answered {response.status_code} without a JSON object"
        )
    return body


def send(client: httpx.Client, spans: list[Span]) -> None:
    """Post the spans; a response that reports rejected spans is an error."""
    response = client.post(
        OTLP_PATH,
        json=otlp(spans),
        headers={"Content-Type": "application/json", "x-langfuse-ingestion-version": "4"},
    )
    response.raise_for_status()
    try:
        body = response.json()
    except ValueError:
        return
    if not isinstance(body, dict):
        return
    partial = body.get("partialSuccess")
    if not isinstance(partial, dict) or not int(partial.get("rejectedSpans") or 0):
        return
    reason = partial.get("errorMessage") or "no reason given"
    raise AnswerError(f"rejected {partial['rejectedSpans']} of {len(spans)} spans: {reason}")


def send_scores(client: httpx.Client, scores: list[Score]) -> None:
    """Post the scores; a 207 answer reports rejected scores and is an error."""
    response = client.post(SCORES_PATH, json=[score.body() for score in scores])
    response.raise_for_status()
    if response.status_code != httpx.codes.MULTI_STATUS:
        return
    body = json_object(response)
    errors = [error for error in body.get("errors") or [] if isinstance(error, dict)] or [{}]
    reason = " ".join(str(errors[0].get("message") or "no reason given").split())
    raise AnswerError(f"rejected {body.get('rejected')} of {len(scores)} scores: {reason}")


def sent_ids(path: Path) -> set[str]:
    return {
        str(entry.get("span") or entry.get("score"))
        for entry in activetime.json_lines(path)
        if entry.get("span") or entry.get("score")
    }


def record_sent(path: Path, spans: list[Span], ticket: str, now: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    at = activetime.stamp(now)
    with path.open("a", encoding="utf-8") as log:
        for span in spans:
            entry = {"span": span.span_id, "trace": span.trace, "name": span.name}
            log.write(json.dumps(entry | {"ticket": ticket, "at": at}) + "\n")


def record_scores(path: Path, scores: list[Score], now: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    at = activetime.stamp(now)
    with path.open("a", encoding="utf-8") as log:
        for score in scores:
            entry = {"score": score.score_id, "trace": score.trace, "name": SCORE_NAME}
            log.write(json.dumps(entry | {"ticket": score.ticket, "at": at}) + "\n")


def attribute_value(observation: Observation, key: str) -> Any:
    metadata = observation.get("metadata")
    if not isinstance(metadata, dict):
        return None
    return metadata.get(f"attributes.{key}")


def seconds(observation: Observation) -> float:
    start = activetime.epoch(observation.get("startTime"))
    end = activetime.epoch(observation.get("endTime"))
    if start is None or end is None:
        return 0.0
    return max(end - start, 0.0)


def transcript_agents(entries: Iterable[dict[str, Any]]) -> Agents:
    """Agent tool calls with their subagent type and agent id, and the SendMessage targets."""
    agents = Agents()
    for entry in entries:
        for item in activetime.content_items(entry):
            tool_input = item.get("input")
            if not isinstance(tool_input, dict):
                tool_input = {}
            use_id = str(item.get("id") or item.get("tool_use_id") or "")
            if item.get("name") == "Agent" and isinstance(tool_input.get("subagent_type"), str):
                agents.by_tool_use[use_id] = tool_input["subagent_type"]
            if item.get("name") == "SendMessage" and isinstance(tool_input.get("to"), str):
                agents.targets[use_id] = tool_input["to"]
            result = entry.get("toolUseResult")
            if not isinstance(result, dict):
                result = {}
            agent = result.get("agentId")
            if item.get("type") == "tool_result" and use_id in agents.by_tool_use and agent:
                agents.by_agent[str(agent)] = agents.by_tool_use[use_id]
    return agents


def spawner(observation: Observation, by_id: Mapping[str, Observation]) -> Observation | None:
    """The nearest Agent or SendMessage tool call above an observation, if any."""
    visited = {observation.get("id")}
    parent = by_id.get(str(observation.get("parentObservationId") or ""))
    while parent is not None and parent.get("id") not in visited:
        if parent.get("name") in SPAWNING_TOOLS:
            return parent
        visited.add(parent.get("id"))
        parent = by_id.get(str(parent.get("parentObservationId") or ""))
    return None


def attribute(observations: list[Observation], agents: Agents) -> dict[str, str]:
    """The row each observation's work counts for, keyed by observation id.

    Work nested under an Agent call is that subagent's; under a SendMessage call, the work of
    the agent it continued, resolved from the lead transcript, else from the agent id the spans
    carry. Work that cannot be resolved is `subagent (unknown)`, never the lead's.
    """
    by_id = {str(o.get("id")): o for o in observations}
    spawners = {key: spawner(o, by_id) for key, o in by_id.items()}
    by_agent = dict(agents.by_agent)
    for key, found in spawners.items():
        agent = attribute_value(by_id[key], "agent_id")
        kind = found and found.get("name") == "Agent" and attribute_value(found, "subagent_type")
        if agent and kind:
            by_agent.setdefault(str(agent), str(kind))
    return {key: row(o, spawners[key], agents, by_agent) for key, o in by_id.items()}


def row(
    observation: Observation, found: Observation | None, agents: Agents, by_agent: dict[str, str]
) -> str:
    source = attribute_value(observation, "query_source_safe")
    if source in SOURCE_ROWS:
        return SOURCE_ROWS[source]
    agent = attribute_value(observation, "agent_id")
    use_id = str(attribute_value(found or {}, "tool_use_id") or "")
    if found is not None and found.get("name") == "Agent":
        return str(
            attribute_value(found, "subagent_type") or agents.by_tool_use.get(use_id, UNKNOWN)
        )
    if found is not None:
        return by_agent.get(agents.targets.get(use_id) or str(agent or ""), UNKNOWN)
    if agent:
        return by_agent.get(str(agent), UNKNOWN)
    if source == "agent.custom":
        return UNKNOWN
    return LEAD


def add_usage(usage: Usage, observation: Observation) -> None:
    if observation.get("name") == MODEL_CALL:
        details = observation.get("usageDetails") or {}
        usage.model_calls += 1
        usage.model_seconds += seconds(observation)
        usage.output_tokens += int(details.get("output") or 0)
        usage.cache_read_tokens += int(details.get("input_cached_tokens") or 0)
        usage.cache_write_tokens += int(details.get("input_cache_creation") or 0)
        cost = observation.get("totalCost")
        if isinstance(cost, int | float) and not math.isnan(cost):
            usage.cost_usd = (usage.cost_usd or 0.0) + cost
            return
        usage.unpriced_model_calls += 1
        return
    if observation.get("type") != "TOOL" or observation.get("name") == EXECUTION:
        return
    usage.tool_calls += 1
    if observation.get("name") not in SPAWNING_TOOLS:
        usage.tool_seconds += seconds(observation)


def usage_by_row(observations: Iterable[Observation], rows: Mapping[str, str]) -> dict[str, Usage]:
    found: dict[str, Usage] = {}
    for observation in observations:
        add_usage(found.setdefault(rows[str(observation.get("id"))], Usage()), observation)
    used = {name: usage for name, usage in found.items() if usage.model_calls or usage.tool_calls}
    return dict(sorted(used.items(), key=lambda item: row_order(item[0])))


def row_order(name: str) -> tuple[int, str]:
    if name == LEAD:
        return (0, name)
    if name in SOURCE_ROWS.values():
        return (3, name)
    if name == UNKNOWN:
        return (2, name)
    return (1, name)


def time_range(observations: Iterable[Observation]) -> tuple[float, float] | None:
    starts, ends = [], []
    for observation in observations:
        start = activetime.epoch(observation.get("startTime"))
        if start is None:
            continue
        starts.append(start)
        ends.append(activetime.epoch(observation.get("endTime")) or start)
    if not starts:
        return None
    return min(starts), max(ends)


def root_of(members: Iterable[Observation]) -> Observation | None:
    for observation in members:
        if observation.get("name") == ROOT and not observation.get("parentObservationId"):
            return observation
    return None


def trace_moment(members: list[Observation]) -> float | None:
    """When a trace's turn ended (its root's end), else when it began; plus the marker slack.

    A marker written during a turn (the lead's own Skill call) makes the whole turn the new
    window's; markers have whole seconds.
    """
    root = root_of(members)
    end = activetime.epoch((root or {}).get("endTime"))
    if end is not None:
        return end + MARKER_SLACK_SECONDS
    span = time_range(members)
    if span is None:
        return None
    return span[0] + MARKER_SLACK_SECONDS


def holds(window: activetime.Window, moment: float) -> bool:
    return window.start <= moment and (window.end is None or moment < window.end)


def turn_gaps(windows: Iterable[activetime.Window]) -> list[tuple[str, activetime.Interval]]:
    """Each gap from a reply of the lead to the person's next prompt, inside the windows.

    Attachments that Claude Code records with a prompt are left out, so the gap ends at the
    prompt; a gap under `MIN_WAIT_SECONDS` is a prompt queued while the lead worked, no wait.
    """
    found = []
    for window in windows:
        if window.transcript is None:
            continue
        entries = [
            (moment, entry)
            for moment, entry in activetime.records(window.transcript)
            if entry.get("type") != "attachment"
        ]
        gaps = activetime.split(entries, activetime.IDLE_SECONDS, away=math.inf).person
        found += [
            (window.session, (start, end))
            for start, end in activetime.clip(gaps, window.start, window.end)
            if end - start >= MIN_WAIT_SECONDS
        ]
    return sorted(set(found))


def subtract(
    gap: activetime.Interval, busy: Iterable[activetime.Interval]
) -> list[activetime.Interval]:
    """The parts of the gap that no busy interval covers."""
    pieces, reached = [], gap[0]
    for start, end in sorted(activetime.clip(busy, gap[0], gap[1])):
        if start > reached:
            pieces.append((reached, start))
        reached = max(reached, end)
    if reached < gap[1]:
        pieces.append((reached, gap[1]))
    return pieces


def agent_work(
    observations: Iterable[Observation], rows: Mapping[str, str], trace_session: Mapping[str, str]
) -> dict[str, list[activetime.Interval]]:
    """Per session, when model calls and tool calls of subagents ran."""
    found: dict[str, list[activetime.Interval]] = {}
    for observation in observations:
        if rows[str(observation.get("id"))] in LEAD_ROWS:
            continue
        if observation.get("name") != MODEL_CALL and observation.get("type") != "TOOL":
            continue
        start = activetime.epoch(observation.get("startTime"))
        end = activetime.epoch(observation.get("endTime"))
        if start is None or end is None:
            continue
        session = trace_session[str(observation.get("traceId"))]
        found.setdefault(session, []).append((start, end))
    return found


def launched_agent(result: Mapping[str, Any]) -> str | None:
    if result.get("status") == "async_launched" and result.get("agentId"):
        return str(result["agentId"])
    if result.get("resumedAgentId"):
        return str(result["resumedAgentId"])
    return None


def pending_launches(entries: Iterable[dict[str, Any]]) -> dict[str, tuple[str, float]]:
    """Agents launched in the background or resumed by SendMessage and not reported back since.

    Keyed by the tool-use id, with the agent id and the launch time. Only a `<task-notification>`
    that names the tool-use id ends a launch: Claude Code repeats an agent's earlier notification
    after a later resume of it.
    """
    pending: dict[str, tuple[str, float]] = {}
    for entry in entries:
        result = entry.get("toolUseResult")
        if not isinstance(result, dict):
            result = {}
        agent = launched_agent(result)
        moment = activetime.epoch(entry.get("timestamp")) or 0.0
        for item in activetime.content_items(entry):
            if item.get("type") == "tool_result" and agent:
                pending[str(item.get("tool_use_id"))] = (agent, moment)
        if entry.get("type") not in NOTIFYING_RECORDS:
            continue
        for block in NOTIFICATION.findall(json.dumps(entry)):
            for use in NOTIFIED_USE.findall(block):
                pending.pop(use, None)
    return pending


def held_back(
    traces: Mapping[str, list[Observation]],
    pending: Mapping[str, tuple[str, float]],
    observations: Iterable[Observation],
    now: float,
) -> set[str]:
    """Traces that may still grow: touched within `IDLE_SECONDS`, or holding a running agent.

    An agent counts as running until its notification, but not once it was silent (no span of
    its own, no launch) for `TOOL_CAP_SECONDS`: a resumed agent does not always report back.
    """
    last_seen: dict[str, float] = {}
    for observation in observations:
        agent = attribute_value(observation, "agent_id")
        end = activetime.epoch(observation.get("endTime"))
        if agent and end is not None:
            last_seen[str(agent)] = max(last_seen.get(str(agent), end), end)
    running = {
        use
        for use, (agent, launch) in pending.items()
        if now - max(launch, last_seen.get(agent, launch)) < activetime.TOOL_CAP_SECONDS
    }
    held = set()
    for trace, members in traces.items():
        newest = (time_range(members) or (0.0, 0.0))[1]
        launches = {
            str(attribute_value(o, "tool_use_id"))
            for o in members
            if o.get("name") in SPAWNING_TOOLS
        }
        if now - newest < activetime.IDLE_SECONDS or launches & running:
            held.add(trace)
    return held


def own_key(name: str, start: float | None, ticket: object) -> str:
    return f"{name}@{start}@{ticket}"


def span_id(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def millis(moment: float) -> str:
    return str(round(moment * 1000))


def summary(usage: Mapping[str, Usage]) -> str:
    return json.dumps({name: asdict(found) for name, found in usage.items()}, sort_keys=True)


def nanos(moment: float) -> str:
    return str(round(moment * 1_000_000_000))


def otlp_value(value: str | list[str]) -> dict[str, Any]:
    if isinstance(value, list):
        return {"arrayValue": {"values": [{"stringValue": item} for item in value]}}
    return {"stringValue": value}


def otlp(spans: list[Span]) -> dict[str, Any]:
    """An OTLP/HTTP JSON body that adds the spans to their existing traces."""
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": otlp_value("agent-harness")}]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "agent-harness"},
                        "spans": [
                            {
                                "traceId": span.trace,
                                "spanId": span.span_id,
                                "parentSpanId": span.parent,
                                "name": span.name,
                                "kind": 1,
                                "startTimeUnixNano": nanos(span.start),
                                "endTimeUnixNano": nanos(span.end),
                                "attributes": [
                                    {"key": key, "value": otlp_value(value)}
                                    for key, value in span.attributes.items()
                                ],
                            }
                            for span in spans
                        ],
                    }
                ],
            }
        ]
    }


def sync(
    ticket: str,
    client: httpx.Client,
    work_log: Path | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> Result:
    moment = now or time.time()
    windows = activetime.windows(ticket, work_log or harness_home() / "work.jsonl")
    sessions = sorted({window.session for window in windows})
    fetched = [(session, fetch(client, session)) for session in sessions]
    every_fetched = [o for _, found in fetched for o in found]
    sent_log = harness_home() / SENT_LOG
    there = sent_ids(sent_log) | {str(o.get("id")) for o in every_fetched}
    there |= {
        own_key(
            str(o.get("name")),
            activetime.epoch(o.get("startTime")),
            (o.get("metadata") or {}).get("ticket"),
        )
        for o in every_fetched
        if str(o.get("name") or "").startswith(OWN_PREFIX)
    }
    traces, trace_session = ticket_traces(fetched, windows)
    agents = Agents()
    pending: dict[str, tuple[str, float]] = {}
    for transcript in sorted({w.transcript for w in windows if w.transcript is not None}):
        entries = list(activetime.json_lines(transcript))
        found_agents = transcript_agents(entries)
        agents.by_tool_use.update(found_agents.by_tool_use)
        agents.by_agent.update(found_agents.by_agent)
        agents.targets.update(found_agents.targets)
        pending |= pending_launches(entries)
    every = [o for members in traces.values() for o in members]
    rows = attribute(every, agents)
    roots = {trace: root for trace, members in traces.items() if (root := root_of(members))}
    held = held_back(traces, pending, every_fetched, moment)
    stamp = str(activetime.stamp(moment))
    spans = [
        ticket_span(ticket, trace_session[trace], roots[trace], traces[trace], rows, stamp)
        for trace in sorted(roots)
        if trace not in held
    ]
    scores = [ticket_score(ticket, span.trace) for span in spans]
    readable = latest_root_ends(every_fetched)
    busy = agent_work(every, rows, trace_session)
    gaps: list[tuple[str, activetime.Interval]] = []
    early: list[tuple[str, activetime.Interval]] = []
    away: list[tuple[str, activetime.Interval]] = []
    for session, gap in turn_gaps(windows):
        if gap[1] - gap[0] > activetime.AWAY_SECONDS:
            away.append((session, gap))
            continue
        if wait_root(session, gap[0], roots, trace_session) is None:
            early.append((session, gap))
            continue
        gaps.append((session, gap))
    covered = [
        part for session, gap in gaps for part in activetime.clip(busy.get(session, []), *gap)
    ]
    waits = [
        (session, gap, piece)
        for session, gap in gaps
        for piece in subtract(gap, busy.get(session, []))
        if piece[1] - piece[0] >= MIN_WAIT_PIECE_SECONDS
    ]
    open_waits = 0
    for session, gap, (start, end) in waits:
        root = wait_root(session, start, roots, trace_session)
        if root is None or not settled(session, gap, traces, trace_session, held, readable):
            open_waits += 1
            continue
        spans.append(wait_span(ticket, session, root, start, end))
    new = [
        s for s in spans if s.span_id not in there and own_key(s.name, s.start, ticket) not in there
    ]
    if new and not dry_run:
        send(client, new)
        record_sent(sent_log, new, ticket, moment)
    known_scores = set(there)
    if scores:
        known_scores |= score_ids(client, ticket)
    new_scores = [score for score in scores if score.score_id not in known_scores]
    if new_scores and not dry_run:
        send_scores(client, new_scores)
        record_scores(sent_log, new_scores, moment)
    wall = time_range(every) or (0.0, 0.0)
    asked = [o for o in every if o.get("name") == BLOCKED]
    asked = [o for o in asked if str(attribute_value(o, "source")).startswith(PERSON_SOURCE)]
    return Result(
        ticket=ticket,
        agents=usage_by_row(every, rows),
        wall_seconds=wall[1] - wall[0],
        person_waits=len(waits),
        person_wait_seconds=activetime.union(piece for _, _, piece in waits),
        turn_gap_seconds=activetime.union(gap for _, gap in gaps),
        agents_working_seconds=activetime.union(covered),
        person_permission_waits=len(asked),
        person_permission_seconds=sum(seconds(o) for o in asked),
        permission_checks=permission_checks(every),
        traces=len(traces),
        open_traces=len(held),
        rootless_traces=len(set(traces) - set(roots) - held),
        sessions=len({trace_session[trace] for trace in traces}),
        spans=len(new),
        spans_there=len(spans) - len(new),
        scores=len(new_scores),
        scores_there=len(scores) - len(new_scores),
        open_waits=open_waits,
        away_gaps=len(away),
        away_seconds=activetime.union(gap for _, gap in away),
        before_first_turn=len(early),
        before_first_turn_seconds=activetime.union(gap for _, gap in early),
        dry_run=dry_run,
    )


def settled(
    session: str,
    gap: activetime.Interval,
    traces: Mapping[str, list[Observation]],
    trace_session: Mapping[str, str],
    held: set[str],
    readable: Mapping[str, float],
) -> bool:
    """Whether no span can still arrive that changes the gap: its own turn is readable, and no
    trace of the session that began before the gap's end is held back.

    A trace without a root counts once it has been quiet for `IDLE_SECONDS` (it is held back
    until then): a subagent's standalone model call never gets one. The turn the gap's prompt
    starts is left out: its trace begins up to some 30 ms before the prompt's record, so "before"
    means more than `ROOT_SLACK_SECONDS` before the end.
    """
    if gap[0] > readable.get(session, -math.inf) + ROOT_SLACK_SECONDS:
        return False
    return all(
        trace not in held
        for trace, members in traces.items()
        if trace_session[trace] == session
        and (time_range(members) or (math.inf, math.inf))[0] < gap[1] - ROOT_SLACK_SECONDS
    )


def ticket_traces(
    fetched: list[tuple[str, list[Observation]]], windows: list[activetime.Window]
) -> tuple[dict[str, list[Observation]], dict[str, str]]:
    """The ticket's traces with their observations (own spans left out) and their sessions."""
    traces: dict[str, list[Observation]] = {}
    trace_session: dict[str, str] = {}
    for session, found in fetched:
        own = [o for o in found if not str(o.get("name") or "").startswith(OWN_PREFIX)]
        by_trace: dict[str, list[Observation]] = {}
        for observation in own:
            by_trace.setdefault(str(observation.get("traceId")), []).append(observation)
        mine = [w for w in windows if w.session == session]
        for trace, members in by_trace.items():
            moment = trace_moment(members)
            if moment is not None and any(holds(window, moment) for window in mine):
                traces[trace] = members
                trace_session[trace] = session
    return traces, trace_session


def latest_root_ends(observations: Iterable[Observation]) -> dict[str, float]:
    """Per session, when the latest readable turn (root) ended."""
    found: dict[str, float] = {}
    for observation in observations:
        end = activetime.epoch(observation.get("endTime"))
        if observation.get("name") != ROOT or observation.get("parentObservationId") or end is None:
            continue
        session = str(observation.get("sessionId"))
        found[session] = max(found.get(session, end), end)
    return found


def ticket_score(ticket: str, trace: str) -> Score:
    return Score(span_id(ticket, SCORE_NAME, trace), trace, ticket)


def wait_span(ticket: str, session: str, root: Observation, start: float, end: float) -> Span:
    return Span(
        trace=str(root.get("traceId")),
        parent=str(root.get("id")),
        span_id=span_id(ticket, WAIT_SPAN, session, millis(start)),
        name=WAIT_SPAN,
        start=start,
        end=end,
        attributes={
            "langfuse.session.id": session,
            "langfuse.observation.metadata.ticket": ticket,
            "langfuse.observation.metadata.label": WAIT_LABEL,
        },
    )


def ticket_span(
    ticket: str,
    session: str,
    root: Observation,
    members: list[Observation],
    rows: Mapping[str, str],
    stamp: str,
) -> Span:
    start, end = time_range(members) or (0.0, 0.0)
    trace = str(root.get("traceId"))
    return Span(
        trace=trace,
        parent=str(root.get("id")),
        span_id=span_id(ticket, TICKET_SPAN, trace),
        name=TICKET_SPAN,
        start=start,
        end=end,
        attributes={
            "langfuse.session.id": session,
            "langfuse.trace.tags": [f"ticket:{ticket}"],
            "langfuse.trace.metadata.ticket": ticket,
            "langfuse.observation.metadata.ticket": ticket,
            "langfuse.observation.metadata.agents": summary(usage_by_row(members, rows)),
            "langfuse.observation.metadata.as_of": stamp,
            "langfuse.observation.metadata.observations": str(len(members)),
        },
    )


def wait_root(
    session: str, start: float, roots: Mapping[str, Observation], trace_session: Mapping[str, str]
) -> Observation | None:
    """The root of the session's latest trace that began at or before the wait."""
    earlier = [
        (moment, root)
        for trace, root in roots.items()
        if trace_session[trace] == session
        and (moment := activetime.epoch(root.get("startTime"))) is not None
        and moment <= start
    ]
    if not earlier:
        return None
    return max(earlier, key=lambda item: item[0])[1]


def permission_checks(observations: Iterable[Observation]) -> dict[str, dict[str, float]]:
    """Count and seconds of the tool calls blocked on a permission decision, by its source."""
    found: dict[str, dict[str, float]] = {}
    for observation in observations:
        if observation.get("name") != BLOCKED:
            continue
        source = str(attribute_value(observation, "source") or "unknown")
        entry = found.setdefault(source, {"count": 0, "seconds": 0.0})
        entry["count"] += 1
        entry["seconds"] += seconds(observation)
    return dict(sorted(found.items()))


def run(ticket: str, environ: Mapping[str, str], dry_run: bool = False) -> Result:
    settings = config(environ)
    try:
        with connect(settings) as client:
            return sync(ticket, client, dry_run=dry_run)
    except httpx.HTTPError as error:
        reason = (str(error).splitlines() or [type(error).__name__])[0]
        raise ValueError(f"Langfuse at {settings.host}: {reason}") from error


def minutes(value: float) -> str:
    return f"{value / 60:.1f} min"


def table(result: Result) -> str:
    """The per-agent table and the totals, as plain text."""
    header = (
        "agent",
        "model calls",
        "model time",
        "output tokens",
        "cache read",
        "cache write",
        "cost (API list price)",
        "tool calls",
        "tool time",
    )
    lines = [header] + [
        (
            name,
            str(usage.model_calls),
            minutes(usage.model_seconds),
            f"{usage.output_tokens:,}",
            f"{usage.cache_read_tokens:,}",
            f"{usage.cache_write_tokens:,}",
            cost_text(usage),
            str(usage.tool_calls),
            minutes(usage.tool_seconds),
        )
        for name, usage in result.agents.items()
    ]
    widths = [max(len(line[column]) for line in lines) for column in range(len(header))]
    text = [
        "  ".join(
            [line[0].ljust(widths[0])]
            + [cell.rjust(width) for cell, width in zip(line[1:], widths[1:], strict=True)]
        ).rstrip()
        for line in lines
    ]
    blocked = ", ".join(
        f"{source} {int(entry['count'])} in {minutes(entry['seconds'])}"
        for source, entry in result.permission_checks.items()
    )
    verb = "written"
    if result.dry_run:
        verb = "to write (dry run)"
    text += [
        "",
        f"wall time (first to last span): {minutes(result.wall_seconds)}",
        f"{WAIT_LABEL}: {minutes(result.person_wait_seconds)} in {result.person_waits} wait(s)",
        f"gaps between turns (up to {activetime.AWAY_SECONDS / 60:g} min): "
        f"{minutes(result.turn_gap_seconds)}, of which agents were working: "
        f"{minutes(result.agents_working_seconds)}",
        f"{AWAY_LABEL}: {minutes(result.away_seconds)} in {result.away_gaps} gap(s)",
        f"waiting for the person on permission prompts (source {PERSON_SOURCE}*): "
        f"{result.person_permission_waits} in {minutes(result.person_permission_seconds)}",
        f"permission checks by decision source: {blocked or 'none'}",
        f"traces: {result.traces} ({result.open_traces} still open, written on a later run) in "
        f"{result.sessions} session(s)",
        f"spans {verb}: {result.spans}, already there: {result.spans_there}",
        f"ticket scores {verb}: {result.scores}, already there: {result.scores_there}",
    ]
    if result.rootless_traces:
        text.append(
            f"traces without a root (no harness.ticket span or score): {result.rootless_traces}"
        )
    if result.open_waits:
        text.append(f"waits still open, written on a later run: {result.open_waits}")
    if result.before_first_turn:
        text.append(
            "before the first exported turn (agent work unknown, not in the wait): "
            f"{minutes(result.before_first_turn_seconds)} in {result.before_first_turn} gap(s)"
        )
    return "\n".join(text) + "\n"


def cost_text(usage: Usage) -> str:
    if usage.cost_usd is None:
        return "n/a"
    if usage.unpriced_model_calls:
        return f"${usage.cost_usd:.2f}+"
    return f"${usage.cost_usd:.2f}"
