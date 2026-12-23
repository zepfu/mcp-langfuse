"""MCP calls against the v4-only API shape with classic reads unavailable."""

import json

import httpx
import pytest
import respx

from mcp_langfuse.client import LangfuseAPIError, LangfuseArgumentError, LangfuseClient
from mcp_langfuse.openapi import load_api_spec
from tests.conftest import make_settings

BASE = "https://langfuse.example"
LEGACY = "c60c88cd-a9ee-454f-8402-19985b14413a"
TRACE = "c60c88cda9ee454f840219985b14413a"
ROOT = {
    "traceId": TRACE,
    "id": "d104cd5ecf58bfb2",
    "projectId": "fixture",
    "type": "GENERATION",
    "traceName": "alpha-test",
    "name": "completion",
    "startTime": "2026-12-23T14:23:00.000Z",
    "endTime": "2026-12-23T14:23:01.000Z",
    "parentObservationId": None,
    "sessionId": "correlation",
    "input": '{"messages":["test"]}',
    "output": "OK",
    "metadata": {"aawm_original_trace_id": LEGACY, "repository": "fixture"},
    "usageDetails": {"input": 2, "output": 1, "total": 3},
    "costDetails": {"total": 0.01},
    "tags": ["alpha"],
}
CHILD = {
    **ROOT,
    "id": "3a1f259f6ecd5400",
    "parentObservationId": ROOT["id"],
    "name": "diagnostic",
    "type": "SPAN",
    "costDetails": {},
}


TAG_EVENT = {
    **CHILD,
    "id": "tag-event",
    "type": "EVENT",
    "name": "aawm.trace.tags",
    "tags": ["alpha", "patched"],
}


def client(**settings):
    return LangfuseClient(make_settings(LANGFUSE_BASE_URL=BASE, LANGFUSE_V4_READS=True, **settings))


def op(name):
    return load_api_spec().by_tool_name["langfuse_" + name]


@respx.mock
async def test_trace_get_follows_cursors_resolves_original_id_and_links_scores():
    def observations(request):
        params = request.url.params
        assert "trace_context" in params["fields"]
        if params["traceId"] == LEGACY:
            return httpx.Response(200, json={"data": [], "meta": {}})
        assert params["traceId"] == TRACE
        if "cursor" not in params:
            return httpx.Response(
                200, json={"data": [CHILD, TAG_EVENT], "meta": {"cursor": "next"}}
            )
        assert params["cursor"] == "next"
        return httpx.Response(200, json={"data": [ROOT], "meta": {}})

    respx.get(BASE + "/api/public/v2/observations").mock(side_effect=observations)
    score = {
        "subject": {"kind": "observation", "traceId": TRACE, "id": ROOT["id"]},
        "value": 1,
        "dataType": "NUMERIC",
    }
    respx.get(
        BASE + "/api/public/v3/scores",
        params={"traceId": TRACE, "limit": 100, "fields": "core,subject,details,annotation"},
    ).respond(200, json={"data": [score], "meta": {"limit": 100}})
    async with client() as api:
        result = (await api.call_operation(op("trace_get"), {"traceId": LEGACY})).data
    assert result["id"] == TRACE
    assert result["input"] == {"messages": ["test"]}
    assert result["output"] == "OK"
    assert result["metadata"]["repository"] == "fixture"
    assert result["latency"] == 1
    assert result["totalCost"] == 0.01
    assert result["tags"] == ["alpha", "patched"]
    child, _, root = result["observations"]
    assert child["parentObservationId"] == root["id"] == result["scores"][0]["observationId"]
    assert root["totalTokens"] == 3
    assert result["sessionId"] == "correlation"


@respx.mock
async def test_trace_list_paginates_unique_roots_and_respects_fields():
    second = {**ROOT, "traceId": "earlier", "startTime": "2026-12-23T14:22:00Z"}
    route = respx.get(BASE + "/api/public/v2/observations").mock(
        side_effect=[
            httpx.Response(200, json={"data": [ROOT, ROOT], "meta": {"cursor": "earlier"}}),
            httpx.Response(200, json={"data": [TAG_EVENT], "meta": {}}),
            httpx.Response(200, json={"data": [second], "meta": {}}),
            httpx.Response(200, json={"data": [{**TAG_EVENT, "traceId": "earlier"}], "meta": {}}),
        ]
    )
    async with client() as api:
        data = (
            await api.call_operation(
                op("trace_list"),
                {
                    "limit": 1,
                    "page": 2,
                    "fields": "core",
                    "sessionId": "correlation",
                    "name": "alpha-test",
                    "tags": ["patched"],
                },
            )
        ).data
    assert data["data"][0]["tags"] == ["alpha", "patched"]
    assert route.calls[0].request.url.params["sessionId"] == "correlation"
    assert route.calls[0].request.url.params["isRootObservation"] == "true"
    assert data["data"][0]["id"] == "earlier"
    assert data["data"][0]["observations"] == []
    assert data["meta"]["totalPages"] == 2


@respx.mock
async def test_keeps_historical_id_and_disabled_observation_tool_boundary():
    route = respx.get(BASE + "/api/public/v2/observations").respond(
        200, json={"data": [{**ROOT, "traceId": LEGACY}], "meta": {}}
    )
    async with client() as api:
        result = await api.call_operation(op("trace_get"), {"traceId": LEGACY, "fields": "core"})
        assert result.data["id"] == LEGACY
    async with client(LANGFUSE_TOOLS_DISABLE="langfuse_observations_get_many") as api:
        with pytest.raises(LangfuseArgumentError, match="requires enabled tool"):
            await api.call_operation(op("trace_get"), {"traceId": LEGACY})
    assert route.call_count == 1


@respx.mock
async def test_partial_batch_failure_preserves_receipts_without_replaying_writes():
    receipts = {
        "successes": [{"id": "one", "status": 201}],
        "errors": [{"id": "two", "status": 400}],
    }
    route = respx.post(BASE + "/api/public/ingestion").respond(207, json=receipts)
    async with client() as api:
        with pytest.raises(LangfuseAPIError) as exc:
            await api.call_operation(op("ingestion_batch"), {"body": {"batch": []}})
    assert exc.value.status_code == 207
    assert exc.value.details["errors"] == receipts["errors"]
    assert exc.value.details["successes"] == receipts["successes"]
    assert route.call_count == 1


@respx.mock
async def test_historical_wrapper_supplies_trace_io_without_changing_generation_parent_or_latency():
    wrapper = {
        **ROOT,
        "traceId": LEGACY,
        "id": "t-" + LEGACY,
        "type": "SPAN",
        "startTime": "2026-12-23T14:23:03.000Z",
        "endTime": None,
        "isRootObservation": True,
        "costDetails": {},
        "input": "trace prompt",
    }
    generation = {
        **ROOT,
        "traceId": LEGACY,
        "id": "historical-generation",
        "parentObservationId": wrapper["id"],
        "model": "alpha-model",
    }
    respx.get(BASE + "/api/public/v2/observations").respond(
        200, json={"data": [wrapper, generation], "meta": {}}
    )
    async with client() as api:
        tr = (
            await api.call_operation(
                op("trace_get"), {"traceId": LEGACY, "fields": "observations,metrics,io"}
            )
        ).data
    assert tr["timestamp"] == wrapper["startTime"]
    assert tr["input"] == "trace prompt"
    assert tr["latency"] == 1
    (observed,) = tr["observations"]
    assert observed["id"] == generation["id"]
    assert observed["parentObservationId"] is None
    assert observed["model"] == generation["model"]
    assert observed["calculatedTotalCost"] == tr["totalCost"] == 0.01


@respx.mock
async def test_detailed_page_retains_each_traces_observations_metadata_and_scores():
    second = {**ROOT, "traceId": "second", "id": "other", "startTime": "2026-12-23T14:22:58Z"}
    first = {**ROOT, "metadata": {**ROOT["metadata"], "usage.cached": 3}}
    obs = respx.get(BASE + "/api/public/v2/observations").mock(
        side_effect=[
            httpx.Response(200, json={"data": [first, second], "meta": {}}),
            httpx.Response(200, json={"data": [second, CHILD], "meta": {"cursor": "next"}}),
            httpx.Response(200, json={"data": [first], "meta": {}}),
        ]
    )
    scores = respx.get(BASE + "/api/public/v3/scores").respond(
        200,
        json={
            "data": [{"id": "quality", "subject": {"kind": "trace", "id": "second"}}],
            "meta": {"limit": 100},
        },
    )
    async with client() as api:
        page = (
            await api.call_operation(op("trace_list"), {"limit": 2, "sessionId": "correlation"})
        ).data
    assert scores.call_count == 1
    assert obs.calls.last.request.url.params["cursor"] == "next"
    one, two = page["data"]
    assert one["id"] == TRACE
    assert one["metadata"]["usage"]["cached"] == 3
    assert one["scores"] == []
    assert set(one["observations"]) == {ROOT["id"], CHILD["id"]}
    assert two["observations"] == ["other"]
    assert two["scores"] == ["quality"]


@respx.mock
async def test_session_get_and_list_group_visible_trace_roots_without_a_classic_route():
    other = {**ROOT, "traceId": "another", "startTime": "2026-12-23T14:22:00Z"}
    route = respx.get(BASE + "/api/public/v2/observations").mock(
        side_effect=[
            httpx.Response(200, json={"data": [ROOT], "meta": {"cursor": "next"}}),
            httpx.Response(200, json={"data": [other], "meta": {}}),
            httpx.Response(200, json={"data": [TAG_EVENT], "meta": {}}),
            httpx.Response(200, json={"data": [ROOT, other], "meta": {}}),
        ]
    )
    async with client() as api:
        session = (await api.call_operation(op("sessions_get"), {"sessionId": "correlation"})).data
        page = (await api.call_operation(op("sessions_list"), {"environment": ["alpha"]})).data
    assert {row["id"] for row in session["traces"]} == {"another", TRACE}
    assert session["traces"][0]["tags"] == ["alpha", "patched"]
    assert session["traces"][1]["tags"] == ["alpha"]
    assert session["traces"][0]["input"] == {"messages": ["test"]}
    assert route.calls.last.request.url.params["environment"] == "alpha"
    assert page["meta"]["totalItems"] == 1
    assert page["data"][0]["createdAt"] == session["createdAt"] == other["startTime"]


@respx.mock
async def test_v3_scores_resolve_subjects_original_trace_filters_and_score_id():
    first = {
        "id": "other",
        "subject": {"kind": "session", "id": "correlation"},
        "dataType": "TEXT",
        "value": "note",
    }
    target = {
        "id": "verified",
        "subject": {"kind": "observation", "id": ROOT["id"], "traceId": TRACE},
        "dataType": "BOOLEAN",
        "value": True,
    }

    def scores(request):
        params = request.url.params
        assert "subject" in params["fields"]
        if "id" in params:
            assert params["id"] == "verified"
            return httpx.Response(200, json={"data": [target], "meta": {}})
        if params["traceId"] == LEGACY:
            return httpx.Response(200, json={"data": [], "meta": {}})
        assert params["traceId"] == TRACE
        if params.get("cursor") == "next":
            return httpx.Response(200, json={"data": [target], "meta": {}})
        return httpx.Response(
            200,
            json={
                "data": [{**first, "subject": {"kind": "trace", "id": TRACE}}],
                "meta": {"cursor": "next"},
            },
        )

    respx.get(BASE + "/api/public/v3/scores").mock(side_effect=scores)
    async with client() as api:
        page = (
            await api.call_operation(
                op("scores_get_many"), {"traceId": LEGACY, "fields": "score", "page": 2, "limit": 1}
            )
        ).data
        detail = (await api.call_operation(op("scores_get_by_id"), {"scoreId": "verified"})).data
    assert page["data"] == [detail]
    assert detail["traceId"] == TRACE
    assert detail["observationId"] == ROOT["id"]
    assert detail["stringValue"] == "True"
    assert detail["value"] == 1


@respx.mock
async def test_score_metadata_and_trace_filters_precede_pagination():
    score = {"subject": {"kind": "trace", "id": TRACE}, "dataType": "NUMERIC", "value": 1}
    respx.get(BASE + "/api/public/v3/scores").respond(
        200,
        json={
            "data": [
                {**score, "id": "other", "metadata": {"kind": "probe"}},
                {**score, "id": "match", "metadata": {"kind": "quality"}},
            ],
            "meta": {},
        },
    )
    respx.get(BASE + "/api/public/v2/observations").respond(200, json={"data": [ROOT], "meta": {}})
    async with client() as api:
        result = (
            await api.call_operation(
                op("scores_get_many"),
                {
                    "traceTags": ["alpha"],
                    "limit": 1,
                    "filter": json.dumps(
                        [
                            {
                                "column": "metadata",
                                "type": "stringObject",
                                "key": "kind",
                                "operator": "=",
                                "value": "quality",
                            }
                        ]
                    ),
                },
            )
        ).data
    assert result["meta"]["totalItems"] == 1
    assert result["data"][0]["id"] == "match"
    assert result["data"][0]["trace"]["sessionId"] == ROOT["sessionId"]
