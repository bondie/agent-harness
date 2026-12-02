import base64
import json
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_harness import activetime, cli, langfuse
from agent_harness.artifacts import harness_home

T0 = datetime(2026, 3, 2, 8, 0, tzinfo=UTC).timestamp()
LATER = T0 + 3 * 3600
IMPLEMENTER = "agent-harness:implementer"


def iso(offset: float) -> str:
    return datetime.fromtimestamp(T0 + offset, UTC).isoformat().replace("+00:00", "Z")


def observation(
    key: str,
    trace: str,
    name: str,
    start: float,
    end: float,
    parent: str | None = None,
    kind: str = "TOOL",
    session: str = "s-1",
    **attributes: Any,
) -> dict[str, Any]:
    found: dict[str, Any] = {
        "id": key,
        "traceId": trace,
        "parentObservationId": parent,
        "type": kind,
        "name": name,
        "startTime": iso(start),
        "endTime": iso(end),
        "sessionId": session,
        "metadata": {f"attributes.{k}": v for k, v in attributes.items()},
    }
    return found


def model_call(
    key: str, trace: str, start: float, end: float, parent: str | None, source: str, **extra: Any
) -> dict[str, Any]:
    found = observation(
        key, trace, langfuse.MODEL_CALL, start, end, parent, "GENERATION", query_source_safe=source
    )
    found["metadata"] |= {f"attributes.{k}": v for k, v in extra.items() if k != "usage"}
    found["usageDetails"] = extra.get("usage", {"output": 10})
    found["totalCost"] = extra.get("cost", 0.25)
    return found


def root(key: str, trace: str, start: float, end: float, session: str = "s-1") -> dict[str, Any]:
    return observation(key, trace, langfuse.ROOT, start, end, None, "AGENT", session)


def observations() -> list[dict[str, Any]]:
    return [
        root("r0", "t0", -7200, -7100),
        model_call("g0", "t0", -7190, -7180, "r0", "repl_main_thread"),
        observation("w-before", "t0", langfuse.WAIT_SPAN, -7100, 0, "r0", "SPAN"),
        root("r1", "t1", 0, 625),
        model_call(
            "g-lead1",
            "t1",
            1,
            9,
            "r1",
            "repl_main_thread",
            usage={"output": 100, "input_cached_tokens": 1000, "input_cache_creation": 50},
            cost=0.5,
        ),
        observation(
            "agent1",
            "t1",
            "Agent",
            10,
            20,
            "r1",
            subagent_type=IMPLEMENTER,
            tool_use_id="use-agent",
        ),
        observation("exec1", "t1", langfuse.EXECUTION, 10, 20, "agent1"),
        model_call("g-sub1", "t1", 30, 90, "exec1", "agent.custom", agent_id="a-impl"),
        observation("bash1", "t1", "Bash", 100, 160, "exec1", agent_id="a-impl"),
        observation("bexec1", "t1", langfuse.EXECUTION, 101, 160, "bash1", agent_id="a-impl"),
        observation("block1", "t1", langfuse.BLOCKED, 100, 102, "bash1", "SPAN", source="config"),
        model_call("g-sum1", "t1", 40, 41, "exec1", "agent_summary", agent_id="a-impl"),
        root("r2", "t2", 1800, 1835),
        observation("send2", "t2", "SendMessage", 1810, 1820, "r2", tool_use_id="use-send"),
        observation("exec2", "t2", langfuse.EXECUTION, 1810, 1820, "send2"),
        model_call("g-sub2", "t2", 1900, 1960, "exec2", "agent.custom", cost=2.0),
        observation("edit2", "t2", "Edit", 1960, 1961, "exec2", agent_id="a-impl"),
        observation(
            "block2", "t2", langfuse.BLOCKED, 1960, 1965, "edit2", "SPAN", source="user_temporary"
        ),
        observation("late2", "t2", langfuse.EXECUTION, 5100, 5200, "edit2", agent_id="a-impl"),
        model_call("g-lead3", "t3", 3001, 3005, "r3-not-exported", "repl_main_thread"),
        observation("hook3", "t3", "claude_code.hook", 3003, 3004, None, "SPAN"),
        model_call(
            "g-sub3", "t3", 3002, 3006, "r3-not-exported", "agent.custom", agent_id="a-impl"
        ),
        root("r5", "t5", 4999.4, 5010),
        root("r4", "t4", 6000, 6100),
        model_call("g4", "t4", 6010, 6020, "r4", "repl_main_thread"),
    ]


def prompt(offset: float, text: str) -> dict[str, Any]:
    return {"type": "user", "timestamp": iso(offset), "message": {"content": text}}


def reply(offset: float, *items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "assistant", "timestamp": iso(offset), "message": {"content": list(items)}}


def tool_result(offset: float, use_id: str, result: dict[str, Any]) -> dict[str, Any]:
    item = {"type": "tool_result", "tool_use_id": use_id, "content": "ok"}
    return {
        "type": "user",
        "timestamp": iso(offset),
        "message": {"content": [item]},
        "toolUseResult": result,
    }


NOTIFICATION = (
    "<task-notification><task-id>a-impl</task-id><tool-use-id>use-agent</tool-use-id>"
    "<status>completed</status></task-notification>"
)


def lead_transcript(target: str = "a-impl") -> list[dict[str, Any]]:
    agent = {"subagent_type": IMPLEMENTER, "prompt": "Implement SHOP-412"}
    return [
        prompt(0, "Work on SHOP-412"),
        reply(10, {"type": "tool_use", "id": "use-agent", "name": "Agent", "input": agent}),
        tool_result(20, "use-agent", {"agentId": "a-impl", "status": "async_launched"}),
        reply(30, {"type": "text", "text": "Started."}),
        prompt(600, NOTIFICATION),
        reply(620, {"type": "text", "text": "Approve?"}),
        prompt(1800, "Also fix the test."),
        reply(
            1810,
            {"type": "tool_use", "id": "use-send", "name": "SendMessage", "input": {"to": target}},
        ),
        tool_result(1820, "use-send", {"success": True}),
        reply(1830, {"type": "text", "text": "Sent."}),
        prompt(3000, "Thanks."),
        reply(3010, {"type": "text", "text": "Done."}),
    ]


def write_lines(path: Path, lines: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


class FakeLangfuse:
    """Serves the v2 observations by session, page by page, and stores the spans posted to it;
    stores posted scores by id (Langfuse upserts them) and serves them by name and value."""

    def __init__(self, stored: list[dict[str, Any]], page: int = 1000) -> None:
        self.stored = stored
        self.page = page
        self.ingest = True
        self.answer: dict[str, Any] = {"name": "otel-ingestion-job"}
        self.posts: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.scores: dict[str, dict[str, Any]] = {}
        self.score_posts: list[list[dict[str, Any]]] = []
        self.score_answer: tuple[int, dict[str, Any]] = (202, {"message": "Accepted"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == langfuse.SCORES_PATH:
            body = json.loads(request.content)
            self.score_posts.append(body)
            self.scores |= {score["id"]: score for score in body if self.ingest}
            return httpx.Response(self.score_answer[0], json=self.score_answer[1])
        if request.url.path == langfuse.SCORES_READ_PATH:
            return self.read_scores(request.url.params)
        if request.method == "POST":
            body = json.loads(request.content)
            self.posts.append(body)
            for resource in body["resourceSpans"]:
                for scope in resource["scopeSpans"]:
                    self.stored += [
                        self.stored_span(span) for span in scope["spans"] if self.ingest
                    ]
            return httpx.Response(200, json=self.answer)
        params = request.url.params
        matching = [o for o in self.stored if o.get("sessionId") == params["sessionId"]]
        offset = int(params.get("cursor", "0"))
        limit = min(int(params["limit"]), self.page)
        meta = {}
        if offset + limit < len(matching):
            meta["cursor"] = str(offset + limit)
        return httpx.Response(200, json={"data": matching[offset : offset + limit], "meta": meta})

    def read_scores(self, params: httpx.QueryParams) -> httpx.Response:
        assert params["dataType"] == "CATEGORICAL"
        assert int(params["limit"]) <= 100
        matching = [
            {"id": score["id"], "name": score["name"], "value": score["value"]}
            for score in self.scores.values()
            if score["name"] == params["name"] and score["value"] in params["value"].split(",")
        ]
        offset = int(params.get("cursor", "0"))
        meta: dict[str, Any] = {"limit": 1}
        if offset + 1 < len(matching):
            meta["cursor"] = str(offset + 1)
        return httpx.Response(200, json={"data": matching[offset : offset + 1], "meta": meta})

    @staticmethod
    def stored_span(span: dict[str, Any]) -> dict[str, Any]:
        attributes = {a["key"]: a["value"] for a in span["attributes"]}
        session = attributes.get("langfuse.session.id", {}).get("stringValue", "")
        prefix = "langfuse.observation.metadata."
        metadata = {
            key.removeprefix(prefix): value.get("stringValue")
            for key, value in attributes.items()
            if key.startswith(prefix)
        }
        start = int(span["startTimeUnixNano"]) / 1e9
        end = int(span["endTimeUnixNano"]) / 1e9
        return {
            "id": span["spanId"],
            "traceId": span["traceId"],
            "parentObservationId": span.get("parentSpanId"),
            "type": "SPAN",
            "name": span["name"],
            "startTime": datetime.fromtimestamp(start, UTC).isoformat(timespec="milliseconds"),
            "endTime": datetime.fromtimestamp(end, UTC).isoformat(timespec="milliseconds"),
            "sessionId": session,
            "metadata": metadata,
        }

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="http://langfuse.test", transport=httpx.MockTransport(self.handler)
        )

    def spans(self) -> list[dict[str, Any]]:
        return [
            span
            for body in self.posts
            for resource in body["resourceSpans"]
            for scope in resource["scopeSpans"]
            for span in scope["spans"]
        ]


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    transcript = write_lines(tmp_path / "projects" / "s-1.jsonl", lead_transcript())
    log = write_lines(
        tmp_path / "harness" / "work.jsonl",
        [
            {"session": "s-1", "ticket": "SHOP-412", "at": iso(0), "transcript": str(transcript)},
            {
                "session": "s-1",
                "ticket": "SHOP-500",
                "at": iso(5000),
                "transcript": str(transcript),
            },
        ],
    )
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "harness"))
    return log


def test_work_after_a_send_message_counts_for_the_subagent_it_continued(work):
    fake = FakeLangfuse(observations())
    result = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert list(result.agents) == [langfuse.LEAD, IMPLEMENTER, "summaries"]
    implementer = result.agents[IMPLEMENTER]
    assert implementer.model_calls == 3
    assert implementer.cost_usd == pytest.approx(0.25 + 2.0 + 0.25)
    assert implementer.tool_calls == 2
    assert implementer.tool_seconds == pytest.approx(61)
    lead = result.agents[langfuse.LEAD]
    assert lead.model_calls == 2
    assert lead.output_tokens == 110
    assert lead.cache_read_tokens == 1000
    assert lead.cache_write_tokens == 50
    assert lead.tool_calls == 2
    assert lead.tool_seconds == 0
    assert result.agents["summaries"].model_calls == 1


def test_a_send_message_target_resolves_from_the_transcript_not_from_the_span(work):
    stored = [o for o in observations() if o["traceId"] == "t2"]
    rows = langfuse.attribute(stored, langfuse.transcript_agents(lead_transcript()))
    assert rows["g-sub2"] == IMPLEMENTER
    assert rows["send2"] == langfuse.LEAD


def test_an_unresolved_send_message_target_is_an_unknown_subagent_never_the_lead():
    stored = [o for o in observations() if o["traceId"] == "t2"]
    rows = langfuse.attribute(stored, langfuse.transcript_agents(lead_transcript("a-other")))
    assert rows["g-sub2"] == langfuse.UNKNOWN
    assert rows["edit2"] == langfuse.UNKNOWN


def test_without_a_transcript_the_agent_id_of_the_spans_names_the_subagent():
    rows = langfuse.attribute(observations(), langfuse.Agents())
    assert rows["edit2"] == IMPLEMENTER
    assert rows["g-sub3"] == IMPLEMENTER
    assert rows["g-sub2"] == langfuse.UNKNOWN
    assert rows["g-lead3"] == langfuse.LEAD


def test_a_subagent_call_without_any_agent_id_outside_a_spawner_is_unknown():
    orphan = model_call("g-x", "t9", 0, 1, "gone", "agent.custom")
    assert langfuse.attribute([orphan], langfuse.Agents()) == {"g-x": langfuse.UNKNOWN}


def test_an_agent_call_without_a_type_on_the_span_takes_it_from_the_transcript():
    stored = [o for o in observations() if o["traceId"] == "t1"]
    stored[2]["metadata"] = {"attributes.tool_use_id": "use-agent"}
    rows = langfuse.attribute(stored, langfuse.transcript_agents(lead_transcript()))
    assert rows["g-sub1"] == IMPLEMENTER
    assert langfuse.attribute(stored, langfuse.Agents())["g-sub1"] == langfuse.UNKNOWN


def test_a_parent_cycle_does_not_hang():
    first = observation("a", "t", "Bash", 0, 1, "b")
    second = observation("b", "t", "Bash", 0, 1, "a")
    assert langfuse.attribute([first, second], langfuse.Agents()) == {
        "a": langfuse.LEAD,
        "b": langfuse.LEAD,
    }


def test_the_waits_end_in_real_prompts_minus_agent_work_and_land_in_the_trace_before(work):
    fake = FakeLangfuse(observations())
    result = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert result.turn_gap_seconds == pytest.approx((1800 - 620) + (3000 - 1830))
    assert result.agents_working_seconds == pytest.approx(1961 - 1900)
    assert result.person_waits == 3
    assert result.person_wait_seconds == pytest.approx((1800 - 620) + (3000 - 1830) - 61)
    waits = [span for span in fake.spans() if span["name"] == langfuse.WAIT_SPAN]
    assert [
        (span["traceId"], span["parentSpanId"], span["startTimeUnixNano"], span["endTimeUnixNano"])
        for span in waits
    ] == [
        ("t1", "r1", langfuse.nanos(T0 + 620), langfuse.nanos(T0 + 1800)),
        ("t2", "r2", langfuse.nanos(T0 + 1830), langfuse.nanos(T0 + 1900)),
        ("t2", "r2", langfuse.nanos(T0 + 1961), langfuse.nanos(T0 + 3000)),
    ]


def test_the_lead_and_prompt_suggestions_do_not_count_as_agent_work():
    rows = {"a": langfuse.LEAD, "b": "prompt suggestions", "c": "summaries", "d": IMPLEMENTER}
    stored = [
        model_call("a", "t", 0, 10, None, "repl_main_thread"),
        model_call("b", "t", 20, 30, None, "prompt_suggestion"),
        model_call("c", "t", 40, 50, None, "agent_summary"),
        observation("d", "t", "Bash", 60, 70),
        observation("e", "t", langfuse.BLOCKED, 80, 90, kind="SPAN"),
    ]
    rows["e"] = IMPLEMENTER
    assert langfuse.agent_work(stored, rows, {"t": "s-1"}) == {
        "s-1": [(T0 + 40, T0 + 50), (T0 + 60, T0 + 70)]
    }
    assert langfuse.subtract((T0, T0 + 100), [(T0 + 40, T0 + 50), (T0 + 45, T0 + 70)]) == [
        (T0, T0 + 40),
        (T0 + 70, T0 + 100),
    ]
    assert langfuse.subtract((T0, T0 + 100), [(T0 + 40, T0 + 70), (T0 + 45, T0 + 50)]) == [
        (T0, T0 + 40),
        (T0 + 70, T0 + 100),
    ]


def test_an_attachment_before_a_prompt_does_not_hide_the_wait_and_a_queued_prompt_is_none(
    tmp_path,
):
    transcript = write_lines(
        tmp_path / "s-1.jsonl",
        [
            prompt(0, "Work on SHOP-412"),
            reply(10, {"type": "text", "text": "Done?"}),
            {"type": "attachment", "timestamp": iso(70), "attachment": {"type": "delta"}},
            prompt(70.2, "Yes, go on."),
            reply(80, {"type": "text", "text": "Going on."}),
            prompt(80.4, "And keep it short."),
        ],
    )
    window = activetime.Window("s-1", T0, None, transcript)
    assert langfuse.turn_gaps([window]) == [("s-1", (T0 + 10, T0 + 70.2))]


def test_the_ticket_spans_tag_each_closed_trace_of_the_window(work):
    fake = FakeLangfuse(observations())
    result = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert (result.traces, result.open_traces, result.sessions) == (3, 0, 1)
    assert result.rootless_traces == 1
    tickets = [span for span in fake.spans() if span["name"] == langfuse.TICKET_SPAN]
    assert [(span["traceId"], span["parentSpanId"]) for span in tickets] == [
        ("t1", "r1"),
        ("t2", "r2"),
    ]
    attributes = {a["key"]: a["value"] for a in tickets[0]["attributes"]}
    assert attributes["langfuse.trace.tags"] == {
        "arrayValue": {"values": [{"stringValue": "ticket:SHOP-412"}]}
    }
    assert attributes["langfuse.session.id"] == {"stringValue": "s-1"}
    agents = json.loads(attributes["langfuse.observation.metadata.agents"]["stringValue"])
    assert agents[IMPLEMENTER]["model_calls"] == 1
    assert agents[langfuse.LEAD]["tool_calls"] == 1
    assert tickets[0]["startTimeUnixNano"] == langfuse.nanos(T0)
    assert tickets[0]["endTimeUnixNano"] == langfuse.nanos(T0 + 625)
    headers = next(r for r in fake.requests if r.method == "POST").headers
    assert headers["x-langfuse-ingestion-version"] == "4"
    assert headers["content-type"] == "application/json"


def test_a_second_run_writes_nothing_and_measures_the_same(work):
    fake = FakeLangfuse(observations())
    first = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    second = langfuse.sync("SHOP-412", fake.client(), now=LATER + 60)
    assert (first.spans, first.spans_there) == (5, 0)
    assert (second.spans, second.spans_there) == (0, 5)
    assert len(fake.posts) == 1
    assert (first.scores, second.scores, second.scores_there) == (2, 0, 2)
    moved = {"spans": 5, "spans_there": 0, "scores": 2, "scores_there": 0}
    assert second.as_json() | moved == first.as_json()


def test_a_wait_written_up_to_the_next_marker_does_not_stretch_the_wall_time(work, tmp_path):
    late = [reply(3300, {"type": "text", "text": "Anything else?"}), prompt(5000.5, "SHOP-500.")]
    write_lines(tmp_path / "projects" / "s-1.jsonl", [*lead_transcript(), *late])
    fake = FakeLangfuse([o for o in observations() if o["id"] != "late2"])
    first = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    second = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert first.person_waits == 4
    assert first.wall_seconds == pytest.approx(3006)
    assert second.wall_seconds == pytest.approx(3006)


def test_a_span_already_there_under_another_id_is_not_sent_again(work):
    fake = FakeLangfuse(observations())
    langfuse.sync("SHOP-412", fake.client(), now=LATER)
    for stored in fake.stored:
        stored["id"] = "x" + str(stored["id"])
    (harness_home() / langfuse.SENT_LOG).unlink()
    assert langfuse.sync("SHOP-412", fake.client(), now=LATER).spans == 0


def test_each_trace_counts_for_the_ticket_whose_window_holds_its_start(work):
    fake = FakeLangfuse(observations())
    assert langfuse.sync("SHOP-412", fake.client(), now=LATER).traces == 3
    later = langfuse.sync("SHOP-500", fake.client(), now=LATER)
    assert later.traces == 2
    assert {span["traceId"] for span in fake.spans() if span["name"] == langfuse.TICKET_SPAN} == {
        "t1",
        "t2",
        "t4",
        "t5",
    }


def test_another_tickets_span_with_the_same_start_does_not_block_this_one(work):
    fake = FakeLangfuse(observations())
    langfuse.sync("SHOP-412", fake.client(), now=LATER)
    for stored in fake.stored:
        stored["id"] = "x" + str(stored["id"])
        if str(stored["name"]).startswith(langfuse.OWN_PREFIX):
            stored["metadata"]["ticket"] = "SHOP-7"
    (harness_home() / langfuse.SENT_LOG).unlink()
    assert langfuse.sync("SHOP-412", fake.client(), now=LATER).spans == 5


def test_a_dry_run_counts_the_spans_but_sends_none(work):
    fake = FakeLangfuse(observations())
    result = langfuse.sync("SHOP-412", fake.client(), dry_run=True, now=LATER)
    assert (result.spans, result.dry_run) == (5, True)
    assert fake.posts == []


def test_the_read_follows_the_cursor(work):
    fake = FakeLangfuse(observations(), page=3)
    result = langfuse.sync("SHOP-412", fake.client(), dry_run=True, now=LATER)
    assert result.agents[IMPLEMENTER].model_calls == 3
    reads = [r for r in fake.requests if r.url.path == langfuse.OBSERVATIONS_PATH]
    assert [r.url.params.get("cursor") for r in reads][:3] == [None, "3", "6"]
    assert all(r.url.params["fields"] == langfuse.FIELDS for r in reads)


def test_only_permission_prompts_the_person_decided_are_waits_for_the_person(work):
    result = langfuse.sync("SHOP-412", FakeLangfuse(observations()).client(), now=LATER)
    assert result.permission_checks == {
        "config": {"count": 1, "seconds": pytest.approx(2)},
        "user_temporary": {"count": 1, "seconds": pytest.approx(5)},
    }
    assert result.person_permission_waits == 1
    assert result.person_permission_seconds == pytest.approx(5)
    assert result.wall_seconds == pytest.approx(5200)


def test_a_gap_before_the_first_exported_turn_is_shown_apart_from_the_wait(work):
    stored = [o for o in observations() if o["traceId"] != "t1"]
    result = langfuse.sync("SHOP-412", FakeLangfuse(stored).client(), now=LATER)
    assert (result.before_first_turn, result.before_first_turn_seconds) == (1, 1800 - 620)
    assert result.person_waits == 2
    assert result.person_wait_seconds == pytest.approx(3000 - 1830 - 61)
    assert result.turn_gap_seconds == pytest.approx(3000 - 1830)
    assert result.spans == 3
    line = (
        "before the first exported turn (agent work unknown, not in the wait): 19.7 min in 1 gap(s)"
    )
    assert line in langfuse.table(result).splitlines()


def test_a_model_call_without_a_price_shows_no_cost():
    usage = langfuse.Usage()
    unpriced = model_call("g", "t", 0, 1, None, "repl_main_thread")
    unpriced["totalCost"] = None
    langfuse.add_usage(usage, unpriced)
    assert (usage.cost_usd, usage.unpriced_model_calls) == (None, 1)
    assert langfuse.cost_text(usage) == "n/a"
    langfuse.add_usage(usage, model_call("h", "t", 0, 1, None, "repl_main_thread", cost=1.5))
    assert langfuse.cost_text(usage) == "$1.50+"


def test_the_config_comes_from_the_langfuse_variables():
    settings = langfuse.config(
        {
            "LANGFUSE_HOST": "http://lf.test/",
            "LANGFUSE_PUBLIC_KEY": "pk",
            "LANGFUSE_SECRET_KEY": "sk",
        }
    )
    assert settings == langfuse.Config(
        "http://lf.test", "Basic " + base64.b64encode(b"pk:sk").decode()
    )


def test_the_config_falls_back_to_the_otlp_export_settings():
    settings = langfuse.config(
        {
            "LANGFUSE_HOST": "http://ignored.test",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://lf.test/api/public/otel/v1/traces",
            "OTEL_EXPORTER_OTLP_HEADERS": "x-other=1,Authorization=Basic%20cGs6c2s=",
        }
    )
    assert settings == langfuse.Config("http://lf.test", "Basic cGs6c2s=")


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://lf.test/api/public/otel/v1/traces"},
        {
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://collector.test/v1/traces",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic cGs6c2s=",
        },
        {
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://lf.test/api/public/otel/v1/traces",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer abc",
        },
    ],
)
def test_without_config_the_command_fails_with_one_line(environ, monkeypatch, capsys):
    for name in (
        "LANGFUSE_HOST",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    assert cli.main(["langfuse-sync", "SHOP-412"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: {langfuse.NOT_CONFIGURED}\n"


@pytest.fixture
def configured(work, monkeypatch) -> FakeLangfuse:
    monkeypatch.setenv("LANGFUSE_HOST", "http://langfuse.test")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    fake = FakeLangfuse(observations())
    monkeypatch.setattr(langfuse, "connect", lambda settings: fake.client())
    return fake


def test_the_command_prints_a_table_per_agent_and_the_totals(configured, capsys):
    assert cli.main(["langfuse-sync", "SHOP-412", "--dry-run"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split("  ")[0] == "agent"
    assert "cost (API list price)" in lines[0]
    assert [line.split()[0] for line in lines[1:4]] == ["lead", IMPLEMENTER, "summaries"]
    assert lines[2].split()[1:] == ["3", "2.1", "min", "30", "0", "0", "$2.50", "2", "1.0", "min"]
    assert "waiting for the person (between turns): 38.1 min in 3 wait(s)" in lines
    gaps = "gaps between turns (up to 30 min): 39.2 min, of which agents were working: 1.0 min"
    assert gaps in lines
    assert "waiting for the person on permission prompts (source user*): 1 in 0.1 min" in lines
    assert (
        "permission checks by decision source: config 1 in 0.0 min, user_temporary 1 in 0.1 min"
        in lines
    )
    assert "traces: 3 (0 still open, written on a later run) in 1 session(s)" in lines
    assert "traces without a root (no harness.ticket span or score): 1" in lines
    assert "away (gaps over 30 min): 0.0 min in 0 gap(s)" in lines
    assert "ticket scores to write (dry run): 2, already there: 0" in lines
    assert "spans to write (dry run): 5, already there: 0" in lines
    assert configured.posts == []


def test_the_command_writes_and_reports_as_json(configured, capsys):
    assert cli.main(["langfuse-sync", "SHOP-412", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["agents"][IMPLEMENTER]["model_calls"] == 3
    assert (data["spans"], data["dry_run"], data["ticket"]) == (5, False, "SHOP-412")
    assert len(configured.posts) == 1
    assert cli.main(["langfuse-sync", "SHOP-412"]) == 0
    assert "spans written: 0, already there: 5" in capsys.readouterr().out.splitlines()


def test_a_ticket_without_traces_says_so(configured, capsys):
    assert cli.main(["langfuse-sync", "SHOP-9"]) == 0
    assert capsys.readouterr().out.startswith("SHOP-9: no trace in Langfuse")


def test_a_failing_request_ends_in_one_error_line(configured, monkeypatch, capsys):
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Invalid credentials"})

    client = httpx.Client(base_url="http://langfuse.test", transport=httpx.MockTransport(refuse))
    monkeypatch.setattr(langfuse, "connect", lambda settings: client)
    assert cli.main(["langfuse-sync", "SHOP-412"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("error: Langfuse at http://langfuse.test: Client error '401")
    assert error.count("\n") == 1


def ticket_traces(fake: FakeLangfuse, ticket: str) -> set[str]:
    return {
        span["traceId"]
        for span in fake.spans()
        for attribute in span["attributes"]
        if attribute["key"] == "langfuse.trace.metadata.ticket"
        and attribute["value"]["stringValue"] == ticket
    }


def test_a_turn_during_which_the_marker_is_written_counts_for_the_new_window(work, tmp_path):
    transcript = str(tmp_path / "projects" / "s-1.jsonl")
    write_lines(
        work,
        [
            {"session": "s-1", "ticket": "SHOP-412", "at": iso(0), "transcript": transcript},
            {"session": "s-1", "ticket": "SHOP-500", "at": iso(5017), "transcript": transcript},
        ],
    )
    turn = [root("r6", "t6", 5000, 5100), model_call("g6", "t6", 5001, 5099, "r6", "x")]
    fake = FakeLangfuse([*observations(), *turn])
    langfuse.sync("SHOP-412", fake.client(), now=LATER)
    langfuse.sync("SHOP-500", fake.client(), now=LATER)
    assert ticket_traces(fake, "SHOP-412") == {"t1", "t2", "t5"}
    assert ticket_traces(fake, "SHOP-500") == {"t4", "t6"}


def test_a_first_marker_written_during_a_turn_keeps_that_turn(work, tmp_path):
    transcript = str(tmp_path / "projects" / "s-1.jsonl")
    write_lines(
        work, [{"session": "s-1", "ticket": "SHOP-412", "at": iso(17), "transcript": transcript}]
    )
    fake = FakeLangfuse([o for o in observations() if o["traceId"] in {"t1", "t2"}])
    assert langfuse.sync("SHOP-412", fake.client(), now=LATER).traces == 2
    assert ticket_traces(fake, "SHOP-412") == {"t1", "t2"}


def paged(
    pages: dict[str | None, tuple[list[str], str | None]], requests: list[httpx.Request]
) -> httpx.Client:
    """Serves the pages by cursor; from the fifth request on, without a cursor, so a loop ends."""

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        keys, cursor = pages[request.url.params.get("cursor")]
        data = [observation(key, "t", "Bash", 0, 1) for key in keys]
        meta = {"cursor": cursor}
        if len(requests) > 4:
            meta = {}
        return httpx.Response(200, json={"data": data, "meta": meta})

    return httpx.Client(base_url="http://langfuse.test", transport=httpx.MockTransport(handler))


def test_the_read_goes_on_past_an_empty_page_while_a_cursor_comes_back():
    requests: list[httpx.Request] = []
    client = paged({None: (["a"], "c1"), "c1": ([], "c2"), "c2": (["b"], None)}, requests)
    assert [o["id"] for o in langfuse.fetch(client, "s-1")] == ["a", "b"]
    assert len(requests) == 3


def test_a_repeated_cursor_ends_the_read():
    requests: list[httpx.Request] = []
    client = paged({None: (["a"], "c1"), "c1": (["b"], "c1")}, requests)
    assert [o["id"] for o in langfuse.fetch(client, "s-1")] == ["a", "b"]
    assert len(requests) == 2


def test_a_trace_touched_within_the_idle_time_is_held_back_with_its_waits(work):
    recent = LATER - T0 - 60
    late = observation("late1", "t1", "Bash", recent - 30, recent, "exec1", agent_id="a-impl")
    fake = FakeLangfuse([*observations(), late])
    result = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert (result.open_traces, result.open_waits) == (1, 3)
    assert ticket_traces(fake, "SHOP-412") == {"t2"}
    assert [span for span in fake.spans() if span["name"] == langfuse.WAIT_SPAN] == []


def test_a_trace_with_an_agent_still_running_is_held_back_until_it_reports_or_goes_silent(
    work, tmp_path
):
    path = tmp_path / "projects" / "s-1.jsonl"
    other = NOTIFICATION.replace("use-agent", "use-other").replace("a-impl", "a-other")
    transcript = lead_transcript()
    transcript[4] = prompt(600, other)
    write_lines(path, transcript)
    fake = FakeLangfuse(observations())
    busy = T0 + 5200 + 600
    assert langfuse.sync("SHOP-412", fake.client(), dry_run=True, now=busy).open_traces == 1
    silent = T0 + 5200 + activetime.TOOL_CAP_SECONDS + 1
    assert langfuse.sync("SHOP-412", fake.client(), dry_run=True, now=silent).open_traces == 0
    write_lines(path, lead_transcript())
    assert langfuse.sync("SHOP-412", fake.client(), dry_run=True, now=busy).open_traces == 0


def test_only_a_notification_naming_the_tool_use_ends_a_launch():
    def notice(kind: str, text: str) -> dict[str, Any]:
        return {"type": kind, "timestamp": iso(50), "content": text}

    entries = [
        tool_result(20, "use-agent", {"agentId": "a-impl", "status": "async_launched"}),
        tool_result(30, "use-send", {"resumedAgentId": "a-rev", "success": True}),
        tool_result(40, "use-sync", {"agentId": "a-sync", "status": "completed"}),
        notice("queue-operation", NOTIFICATION.replace("use-agent", "use-earlier")),
        notice("api-request-blob", NOTIFICATION.replace("use-agent", "use-send")),
    ]
    assert langfuse.pending_launches(entries) == {
        "use-agent": ("a-impl", T0 + 20),
        "use-send": ("a-rev", T0 + 30),
    }
    entries.append(notice("attachment", NOTIFICATION))
    assert langfuse.pending_launches(entries) == {"use-send": ("a-rev", T0 + 30)}


def test_a_rerun_before_langfuse_ingested_the_spans_sends_none_again(work):
    fake = FakeLangfuse(observations())
    fake.ingest = False
    first = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    second = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert (first.spans, second.spans, len(fake.posts)) == (5, 0, 1)
    log = harness_home() / langfuse.SENT_LOG
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    logged = [line["span"] for line in lines if "span" in line]
    assert sorted(logged) == sorted(span["spanId"] for span in fake.spans())


def test_a_wait_after_the_latest_readable_turn_is_held_back(work):
    unread = {"t2", "t4", "t5"}
    fake = FakeLangfuse([o for o in observations() if o["traceId"] not in unread])
    result = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert (result.person_waits, result.open_waits) == (2, 1)
    waits = [span for span in fake.spans() if span["name"] == langfuse.WAIT_SPAN]
    assert [span["traceId"] for span in waits] == ["t1"]


@pytest.mark.parametrize("body", [b"<html>busy</html>", b"[1, 2]"])
def test_an_answer_without_a_json_object_ends_in_one_error_line(
    configured, monkeypatch, capsys, body
):
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    client = httpx.Client(base_url="http://langfuse.test", transport=httpx.MockTransport(answer))
    monkeypatch.setattr(langfuse, "connect", lambda settings: client)
    assert cli.main(["langfuse-sync", "SHOP-412"]) == 1
    assert capsys.readouterr().err == (
        "error: Langfuse at http://langfuse.test: /api/public/v2/observations answered 200 "
        "without a JSON object\n"
    )


def test_spans_langfuse_rejects_are_an_error_and_not_logged_as_sent(work):
    fake = FakeLangfuse(observations())
    fake.ingest = False
    fake.answer = {"partialSuccess": {"rejectedSpans": "2", "errorMessage": "bad parent"}}
    with pytest.raises(langfuse.AnswerError, match="rejected 2 of 5 spans: bad parent"):
        langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert not (harness_home() / langfuse.SENT_LOG).exists()
    fake.answer = {"partialSuccess": {"rejectedSpans": 0}}
    assert langfuse.sync("SHOP-412", fake.client(), now=LATER).spans == 5


def test_the_missing_config_line_says_where_each_source_works():
    assert "inside Claude Code in the settings env" in langfuse.NOT_CONFIGURED
    assert "outside Claude Code only" in langfuse.NOT_CONFIGURED


@given(
    busy=st.lists(
        st.tuples(st.integers(0, 60), st.integers(0, 60)).map(sorted).map(tuple), max_size=12
    ),
    gap=st.tuples(st.integers(0, 60), st.integers(0, 60)).map(sorted).map(tuple),
)
def test_subtract_matches_counting_each_second(busy, gap):
    pieces = langfuse.subtract(gap, busy)
    free = {s for s in range(gap[0], gap[1]) if not any(a <= s < b for a, b in busy)}

    assert {s for a, b in pieces for s in range(int(a), int(b))} == free
    assert all(a < b for a, b in pieces)
    assert all(left[1] < right[0] for left, right in pairwise(pieces))


def background_turns(notified: bool, retro: bool, end: float = 2000) -> list[dict[str, Any]]:
    agent = {"subagent_type": IMPLEMENTER}
    lines = [
        prompt(0, "Work on SHOP-412"),
        reply(10, {"type": "tool_use", "id": "use-a", "name": "Agent", "input": agent}),
        tool_result(12, "use-a", {"agentId": "a-1", "status": "async_launched"}),
        reply(30, {"type": "text", "text": "Started."}),
        prompt(100, "Status?"),
        reply(110, {"type": "text", "text": "Still working."}),
    ]
    if notified:
        notice = "<task-notification><tool-use-id>use-a</tool-use-id></task-notification>"
        lines += [prompt(1500, notice), reply(1510, {"type": "text", "text": "Done."})]
    if retro:
        return [*lines, prompt(end, "/agent-harness:retro SHOP-412")]
    return [*lines, prompt(end, "Go on."), reply(end + 10, {"type": "text", "text": "ok"})]


def background_spans() -> list[dict[str, Any]]:
    return [
        root("r1", "t1", 0, 35),
        observation(
            "ag", "t1", "Agent", 10, 12, "r1", subagent_type=IMPLEMENTER, tool_use_id="use-a"
        ),
        observation("ex", "t1", langfuse.EXECUTION, 10, 12, "ag"),
        model_call("g1", "t1", 40, 60, "ex", "agent.custom", agent_id="a-1"),
        root("r2", "t2", 100, 115),
    ]


def one_window(work: Path, transcript: Path, lines: list[dict[str, Any]]) -> None:
    write_lines(transcript, lines)
    marker = {"session": "s-1", "ticket": "SHOP-412", "at": iso(0), "transcript": str(transcript)}
    write_lines(work, [marker])


def written_waits(fake: FakeLangfuse) -> list[tuple[float, float]]:
    return [
        (int(span["startTimeUnixNano"]) / 1e9 - T0, int(span["endTimeUnixNano"]) / 1e9 - T0)
        for span in fake.spans()
        if span["name"] == langfuse.WAIT_SPAN
    ]


def test_a_wait_is_written_only_once_no_late_agent_span_can_split_it(work, tmp_path):
    transcript = tmp_path / "projects" / "s-1.jsonl"
    one_window(work, transcript, background_turns(notified=False, retro=False, end=1800))
    fake = FakeLangfuse([*background_spans(), root("r3", "t3", 1800, 1815)])
    assert langfuse.sync("SHOP-412", fake.client(), now=T0 + 2400).open_waits == 2
    fake.stored += [
        observation("bash", "t1", "Bash", 300, 900, "ex", agent_id="a-1"),
        model_call("g2", "t1", 905, 950, "ex", "agent.custom", agent_id="a-1"),
    ]
    assert langfuse.sync("SHOP-412", fake.client(), now=T0 + 2460).open_waits == 3
    assert written_waits(fake) == []
    notice = "<task-notification><tool-use-id>use-a</tool-use-id></task-notification>"
    turns = background_turns(notified=False, retro=False, end=1800)
    write_lines(transcript, [*turns, prompt(2100, notice)])
    final = langfuse.sync("SHOP-412", fake.client(), now=T0 + 3000)
    assert written_waits(fake) == [(60, 100), (110, 300), (950, 1800)]
    assert final.open_waits == 0
    assert final.person_wait_seconds == pytest.approx(sum(b - a for a, b in written_waits(fake)))
    assert langfuse.sync("SHOP-412", fake.client(), now=T0 + 3060).spans == 0


def test_the_retros_own_live_turn_does_not_hold_back_the_waits(work, tmp_path):
    one_window(work, tmp_path / "projects" / "s-1.jsonl", background_turns(True, retro=True))
    live = model_call("g-live", "t-live", 1999.97, 2005, "r-live-not-exported", "repl_main_thread")
    stored = [
        *background_spans(),
        observation("bash", "t1", "Bash", 300, 900, "ex", agent_id="a-1"),
        root("rn", "tn", 1500, 1512),
        live,
    ]
    fake = FakeLangfuse(stored)
    result = langfuse.sync("SHOP-412", fake.client(), now=T0 + 2010)
    assert (result.open_traces, result.open_waits) == (1, 0)
    assert written_waits(fake) == [(60, 100), (1510, 2000)]


def test_an_earlier_turn_without_a_root_holds_back_the_later_waits_only_while_recent(work):
    fake = FakeLangfuse([o for o in observations() if o["id"] != "r2"])
    recent = langfuse.sync("SHOP-412", fake.client(), now=T0 + 5300)
    assert (recent.person_waits, recent.open_waits) == (3, 2)
    assert written_waits(fake) == [(620, 1800)]
    quiet = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert (quiet.open_waits, quiet.rootless_traces) == (0, 2)
    assert written_waits(fake) == [(620, 1800), (1830, 1900), (1961, 3000)]


def test_a_piece_under_thirty_seconds_is_noise_and_a_thirty_second_piece_is_a_wait(work, tmp_path):
    one_window(work, tmp_path / "projects" / "s-1.jsonl", background_turns(True, retro=False))
    stored = [o for o in background_spans() if o["id"] != "g1"]
    stored += [
        model_call("g1", "t1", 59, 70, "ex", "agent.custom", agent_id="a-1"),
        root("rn", "tn", 1500, 1512),
        root("r3", "t3", 2000, 2015),
    ]
    fake = FakeLangfuse(stored)
    result = langfuse.sync("SHOP-412", fake.client(), now=T0 + 3000)
    assert (result.person_waits, result.person_wait_seconds) == (2, 30 + 490)
    assert written_waits(fake) == [(70, 100), (1510, 2000)]


def test_a_quiet_standalone_trace_without_a_root_settles_and_stops_holding_waits(work, tmp_path):
    one_window(work, tmp_path / "projects" / "s-1.jsonl", background_turns(True, retro=False))
    solo = model_call(
        "g-solo",
        "t-solo",
        1700,
        1710,
        None,
        "agent.custom",
        agent_id="a-1",
        **{"llm_request.context": "standalone"},
    )
    stored = [
        *background_spans(),
        root("rn", "tn", 1500, 1512),
        root("r3", "t3", 2000, 2015),
        solo,
    ]
    fake = FakeLangfuse(stored)
    recent = langfuse.sync("SHOP-412", fake.client(), now=T0 + 1900)
    assert (recent.open_waits, written_waits(fake)) == (2, [(60, 100)])
    quiet = langfuse.sync("SHOP-412", fake.client(), now=T0 + 2015 + activetime.IDLE_SECONDS)
    assert (quiet.open_traces, quiet.rootless_traces, quiet.open_waits) == (0, 1, 0)
    assert written_waits(fake) == [(60, 100), (1510, 1700), (1710, 2000)]
    assert ticket_traces(fake, "SHOP-412") == {"t1", "t2", "tn", "t3"}
    assert quiet.agents[IMPLEMENTER].model_calls == 2


def test_a_gap_over_the_away_limit_is_away_even_when_agents_worked_in_it(work, tmp_path):
    away = activetime.AWAY_SECONDS
    turns = background_turns(True, retro=False)
    turns[-2:] = [
        prompt(1510 + away, "Back."),
        reply(1520 + away, {"type": "text", "text": "ok"}),
        prompt(1520 + away + away + 1, "Back again."),
    ]
    one_window(work, tmp_path / "projects" / "s-1.jsonl", turns)
    stored = [
        *background_spans(),
        model_call("g-mid", "t1", 1600, 1600 + 900, "ex", "agent.custom", agent_id="a-1"),
        root("rn", "tn", 1500, 1512),
        root("r3", "t3", 1510 + away, 1525 + away),
        model_call("g-late", "t3", 1620 + away, 2220 + away, "r3", "agent.custom", agent_id="a-1"),
        root("r4", "t4", 1520 + 2 * away + 1, 1530 + 2 * away + 1),
    ]
    fake = FakeLangfuse(stored)
    result = langfuse.sync("SHOP-412", fake.client(), now=T0 + 3 * away + 5000)
    assert (result.away_gaps, result.away_seconds) == (1, away + 1)
    assert result.person_waits == 3
    assert result.person_wait_seconds == pytest.approx(40 + (1600 - 1510) + (1510 + away - 2500))
    assert written_waits(fake) == [(60, 100), (1510, 1600), (2500, 1510 + away)]
    assert "away (gaps over 30 min): 30.0 min in 1 gap(s)" in langfuse.table(result).splitlines()


def test_each_trace_with_a_ticket_span_gets_one_ticket_score(work):
    fake = FakeLangfuse(observations())
    first = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert (first.scores, first.scores_there) == (2, 0)
    assert sorted(fake.scores.values(), key=lambda score: score["traceId"]) == [
        {
            "id": langfuse.span_id("SHOP-412", "ticket", trace),
            "traceId": trace,
            "name": "ticket",
            "value": "SHOP-412",
            "dataType": "CATEGORICAL",
        }
        for trace in ("t1", "t2")
    ]
    (harness_home() / langfuse.SENT_LOG).unlink()
    again = langfuse.sync("SHOP-412", fake.client(), now=LATER)
    assert (again.scores, again.scores_there, len(fake.score_posts)) == (0, 2, 1)


def test_a_score_sent_before_langfuse_ingested_it_is_not_sent_again(work):
    fake = FakeLangfuse(observations())
    fake.ingest = False
    assert langfuse.sync("SHOP-412", fake.client(), now=LATER).scores == 2
    assert langfuse.sync("SHOP-412", fake.client(), now=LATER).scores == 0
    assert len(fake.score_posts) == 1


def test_a_held_back_trace_gets_its_score_only_with_its_span(work):
    recent = LATER - T0 - 60
    late = observation("late1", "t1", "Bash", recent - 30, recent, "exec1", agent_id="a-1")
    fake = FakeLangfuse([*observations(), late])
    assert langfuse.sync("SHOP-412", fake.client(), dry_run=True, now=LATER).scores == 1
    assert fake.score_posts == []


def test_rejected_scores_end_in_one_error_line_and_are_not_logged(configured, capsys):
    message = '[\n  {\n    "message": "Invalid input"\n  }\n]'
    configured.score_answer = (
        207,
        {"accepted": 0, "rejected": 2, "errors": [{"message": message}]},
    )
    assert cli.main(["langfuse-sync", "SHOP-412"]) == 1
    assert capsys.readouterr().err == (
        'error: Langfuse at http://langfuse.test: rejected 2 of 2 scores: [ { "message": '
        '"Invalid input" } ]\n'
    )
    logged = [
        json.loads(line) for line in (harness_home() / langfuse.SENT_LOG).read_text().splitlines()
    ]
    assert [line for line in logged if "score" in line] == []


def test_a_failing_score_read_costs_only_the_scores(configured, monkeypatch, capsys):
    fake: FakeLangfuse = configured

    def no_score_read(request: httpx.Request) -> httpx.Response:
        if request.url.path == langfuse.SCORES_READ_PATH:
            return httpx.Response(404, json={"message": "Not found"})
        return fake.handler(request)

    transport = httpx.MockTransport(no_score_read)
    client = httpx.Client(base_url="http://langfuse.test", transport=transport)
    monkeypatch.setattr(langfuse, "connect", lambda settings: client)
    assert cli.main(["langfuse-sync", "SHOP-412"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("error: Langfuse at http://langfuse.test: Client error '404")
    assert len(configured.spans()) == 5
    log = harness_home() / langfuse.SENT_LOG
    logged = [json.loads(line) for line in log.read_text().splitlines()]
    assert sorted(line["span"] for line in logged) == sorted(
        s["spanId"] for s in configured.spans()
    )
    assert configured.score_posts == []
