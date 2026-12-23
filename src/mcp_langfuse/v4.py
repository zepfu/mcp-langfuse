"""Project-scoped trace reads backed by Langfuse 4 observation cursors."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import datetime
from itertools import batched
from operator import eq, ge, gt, le, lt, ne
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from pydantic import JsonValue

type Row = dict[str, Any]
type Read = Callable[[str, Row], Awaitable[Row]]

OBSERVATIONS = "/api/public/v2/observations"
SCORES = "/api/public/v3/scores"
_CORE = "core,basic,trace_context"
_DETAIL = _CORE + ",time,io,metadata,model,usage,prompt,metrics"
_GROUPS = "core,io,observations,scores,metrics"


class TraceReadError(ValueError):
    """The public API cannot supply the requested trace view."""


def trace_id(original: str) -> str:
    """Apply LiteLLM's OTLP mapping only after checking the historical ID."""
    candidate = original
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", original, re.IGNORECASE):
        candidate = original.replace("-", "")
    if re.fullmatch(r"[0-9a-fA-F]{32}", candidate) and int(candidate, 16):
        return candidate.lower()
    return hashlib.sha256(("litellm-trace:" + original).encode()).hexdigest()[:32]


def _span_id(trace: str, original: str) -> str:
    if re.fullmatch(r"[0-9a-fA-F]{16}", original) and int(original, 16):
        return original.lower()
    return hashlib.sha256(f"litellm-span:{trace}:{original}".encode()).hexdigest()[:16]


def mapped_query(query: Row) -> Row:
    """Retain cursor and filter scope while retrying an original LiteLLM ID."""
    if not query.get("traceId") or query.get("filter"):
        return query
    mapped = trace_id(query["traceId"])
    result = {**query, "traceId": mapped}
    for key in ("parentObservationId", "observationId"):
        if query.get(key):
            result[key] = ",".join(_span_id(mapped, item) for item in query[key].split(","))
    return result


def _decode(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _metadata(row: Row) -> JsonValue:
    # On the direct OTLP path, nested attributes arrive as dotted paths.
    values = row.get("metadata")
    if not isinstance(values, dict) or "aawm_original_trace_id" not in values:
        return values
    result = {key: value for key, value in values.items() if "." not in key}
    for key, value in values.items():
        if "." not in key:
            continue
        *parts, leaf = key.split(".")
        target = result
        for part in parts:
            if part in target and not isinstance(target[part], dict):
                result[key] = value
                break
            target = target.setdefault(part, {})
        else:
            target[leaf] = value
    return result


def _observation(row: Row) -> Row:
    usage = row.get("usageDetails") or {}
    cost = row.get("costDetails") or {}
    counts = {key: usage.get(key) or 0 for key in ("input", "output", "total")}
    return {
        **row,
        **{k: row.get(k) or None for k in ("statusMessage", "version", "promptId", "promptName")},
        **{k: float(row.get(k) or 0) for k in ("inputPrice", "outputPrice", "totalPrice")},
        "model": row.get("model") or row.get("providedModelName"),
        "metadata": _metadata(row),
        "input": _decode(row.get("input")),
        "output": _decode(row.get("output")),
        "promptTokens": counts["input"],
        "completionTokens": counts["output"],
        "totalTokens": counts["total"],
        "unit": "TOKENS",
        "usage": {"unit": "TOKENS", **counts},
        "calculatedInputCost": cost.get("input"),
        "calculatedOutputCost": cost.get("output"),
        "calculatedTotalCost": cost.get("total", row.get("totalCost")),
    }


def _trace_filter(ids: tuple[str, ...]) -> Row:
    if len(ids) == 1:
        return {"traceId": ids[0]}
    condition = {"type": "stringOptions", "column": "traceId", "operator": "any of", "value": ids}
    return {"filter": json.dumps([condition], separators=(",", ":"))}


async def _pages(
    read: Read, query: Row, *, route: str = OBSERVATIONS
) -> AsyncIterator[tuple[list[Row], bool]]:
    seen: set[str] = set()
    while True:
        page = await read(route, query)
        cursor = page["meta"].get("cursor")
        if cursor and cursor in seen:
            message = "Langfuse repeated a result cursor"
            raise TraceReadError(message)
        yield page["data"], bool(cursor)
        if not cursor:
            return
        seen.add(cursor)
        query = {**query, "cursor": cursor}


def _score(row: Row) -> Row:
    subject = row["subject"]
    kind = subject["kind"]
    result: Row = dict.fromkeys(("observationId", "sessionId", "traceId", "datasetRunId"))
    result.update(row)
    result["datasetRunId" if kind == "experiment" else kind + "Id"] = subject["id"]
    if kind == "observation":
        result["traceId"] = subject["traceId"]
    data_type = row.get("dataType")
    if data_type == "BOOLEAN":
        result.update(value=int(row["value"]), stringValue=str(row["value"]))
    elif data_type in {"CATEGORICAL", "CORRECTION", "TEXT"}:
        result["stringValue"] = result.pop("value")
        if data_type == "CORRECTION" or (data_type == "CATEGORICAL" and not row.get("configId")):
            result["value"] = 0
    return result


async def _score_pages(read: Read, query: Row) -> AsyncIterator[tuple[list[Row], bool]]:
    params = {"fields": "core,subject,details,annotation", "limit": 100, **query}
    async for rows, more in _pages(read, params, route=SCORES):
        yield [_score(row) for row in rows], more


async def _scores(read: Read, ids: tuple[str, ...]) -> dict[str, list[Row]]:
    result: dict[str, list[Row]] = defaultdict(list)
    async for rows, _ in _score_pages(read, {"traceId": ",".join(ids)}):
        for row in rows:
            if row.get("traceId") not in ids:
                message = "Score response does not match the requested traces"
                raise TraceReadError(message)
            result[row["traceId"]].append(row)
    return result


def _summary(root: Row) -> Row:
    result = {
        key: root.get(key)
        for key in (
            "projectId",
            "sessionId",
            "userId",
            "tags",
            "release",
            "environment",
            "version",
            "public",
            "bookmarked",
            "createdAt",
            "updatedAt",
        )
    }
    result.update(
        id=root["traceId"],
        htmlPath=f"/project/{root.get('projectId')}/traces/{root['traceId']}",
        name=root.get("traceName") or root.get("name"),
        timestamp=root["startTime"],
        observations=[],
        scores=[],
        totalCost=-1,
        latency=-1,
    )
    for key in ("release", "version", "userId", "sessionId"):
        result[key] = result[key] or None
    return result


def _metrics(rows: list[Row]) -> Row:
    start = min(datetime.fromisoformat(row["startTime"]) for row in rows)
    end = max(datetime.fromisoformat(row.get("endTime") or row["startTime"]) for row in rows)
    return {
        "latency": (end - start).total_seconds(),
        "totalCost": sum(
            row.get("totalCost") or (row.get("costDetails") or {}).get("total") or 0 for row in rows
        ),
    }


def _merge_tag_event(trace: Row, row: Row) -> None:
    if row.get("type") == "EVENT" and row.get("name") == "aawm.trace.tags":
        trace["tags"] = list(dict.fromkeys([*(trace.get("tags") or []), *(row.get("tags") or [])]))


async def _add_trace_tags(read: Read, traces: dict[str, Row]) -> None:
    """Root-only queries omit LiteLLM's additive tag events. Fetch only these children."""
    for batch in batched(traces, 20, strict=False):
        filters = [
            {"column": "traceId", "type": "stringOptions", "operator": "any of", "value": batch},
            {"column": "type", "type": "stringOptions", "operator": "any of", "value": ["EVENT"]},
            {"column": "name", "type": "string", "operator": "=", "value": "aawm.trace.tags"},
        ]
        query = {"fields": _CORE, "filter": json.dumps(filters), "limit": 100}
        async for rows, _ in _pages(read, query):
            for row in rows:
                if row["traceId"] not in batch:
                    message = "Tag event does not match the requested traces"
                    raise TraceReadError(message)
                _merge_tag_event(traces[row["traceId"]], row)


def _render(rows: list[Row], scores: list[Row], groups: set[str], *, listing: bool) -> Row:
    roots = [r for r in rows if r.get("isRootObservation", not r.get("parentObservationId"))]
    root = min(roots or rows, key=lambda row: row["startTime"])
    result = _summary(root)
    for row in rows:
        _merge_tag_event(result, row)
    # Classic trace rollups add a synthetic t-<traceId> parent. Its I/O and
    # timestamp belong to the trace, never the observation list or latency.
    if root["type"] == "SPAN" and root["id"] == "t-" + root["traceId"]:
        rows = [
            {**r, "parentObservationId": None} if r.get("parentObservationId") == root["id"] else r
            for r in rows
            if r["id"] != root["id"]
        ]
    if "io" in groups:
        result.update(
            input=_decode(root.get("input")),
            output=_decode(root.get("output")),
            metadata=_metadata(root),
        )
    if "observations" in groups:
        result["observations"] = [row["id"] if listing else _observation(row) for row in rows]
    if "scores" in groups:
        result["scores"] = [row["id"] for row in scores] if listing else scores
    if "metrics" in groups:
        result.update(_metrics(rows) if rows else {"latency": 0, "totalCost": 0})
    return result


async def _details(
    read: Read, ids: tuple[str, ...], groups: set[str], *, listing: bool
) -> list[Row]:
    fields = _CORE
    if not listing and "observations" in groups:
        fields = _DETAIL
    else:
        if "io" in groups:
            fields += ",io,metadata"
        if "metrics" in groups:
            fields += ",time,usage,metrics"
    query = {**_trace_filter(ids), "limit": 100, "fields": fields}
    by_trace: dict[str, list[Row]] = defaultdict(list)
    async for rows, _ in _pages(read, query):
        for row in rows:
            if row["traceId"] not in ids:
                message = "Observation response does not match the requested traces"
                raise TraceReadError(message)
            by_trace[row["traceId"]].append(row)
    if listing and len(by_trace) != len(ids):
        message = "Trace changed during observation pagination"
        raise TraceReadError(message)
    scores = await _scores(read, ids) if by_trace and "scores" in groups else {}
    return [
        _render(by_trace[key], scores.get(key, []), groups, listing=listing)
        for key in ids
        if key in by_trace
    ]


def _root_query(params: Row) -> Row:
    query: Row = {"isRootObservation": "true", "fields": _CORE, "limit": 100}
    if params.get("filter"):
        try:
            filters = json.loads(params["filter"])
            translated = {"id": "traceId", "name": "traceName", "timestamp": "startTime"}
            for condition in filters:
                name = condition["column"]
                condition["column"] = translated.get(name, name)
        except (TypeError, KeyError, ValueError) as exc:
            message = "Expected an array of trace filter conditions"
            raise TraceReadError(message) from exc
        if not isinstance(filters, list):
            message = "Expected an array of trace filter conditions"
            raise TraceReadError(message)
        filters = [f for f in filters if f["column"] not in {"tags", "traceTags"}]
        filters.append(
            {"column": "isRootObservation", "type": "boolean", "operator": "=", "value": True}
        )
        query["filter"] = json.dumps(filters)
        return query
    for key in ("userId", "sessionId", "version", "environment", "fromTimestamp", "toTimestamp"):
        if key in params:
            query[key.replace("Timestamp", "StartTime")] = params[key]
    return query


def _matches(row: Row, params: Row) -> bool:
    if params.get("filter"):
        return all(
            _condition(row, {**f, "column": "tags"})
            for f in json.loads(params["filter"])
            if f["column"] in {"tags", "traceTags"}
        )
    return all(row.get(k) == params[k] for k in ("release", "name") if k in params) and set(
        params.get("tags") or ()
    ) <= set(row.get("tags") or ())


def _filters_tags(params: Row) -> bool:
    if params.get("filter"):
        return any(f["column"] in {"tags", "traceTags"} for f in json.loads(params["filter"]))
    return bool(params.get("tags"))


async def _roots(read: Read, params: Row, stop: int) -> tuple[list[Row], bool]:
    query = _root_query(params)
    found: dict[str, Row] = {}
    async for rows, more in _pages(read, query):
        summaries: dict[str, Row] = {}
        for row in rows:
            summaries.setdefault(row["traceId"], _summary(row))
        if _filters_tags(params):
            await _add_trace_tags(read, summaries)
        for row in summaries.values():
            if row["id"] and _matches(row, params):
                found.setdefault(row["id"], row)
        if not more or (stop and len(found) > stop):
            return list(found.values()), more
    return [], False


async def _list(read: Read, params: Row, groups: set[str]) -> Row:
    number, limit = params.get("page", 1), params.get("limit", 50)
    order = params.get("orderBy", "timestamp.desc")
    key, _, direction = order.partition(".")
    if (
        number < 1
        or limit < 1
        or direction not in {"desc", "asc"}
        or key
        not in {
            "timestamp",
            "id",
            "userId",
            "name",
            "sessionId",
            "release",
            "version",
            "bookmarked",
            "public",
        }
    ):
        message = "Invalid trace page, limit or sort order"
        raise TraceReadError(message)
    end = number * limit
    roots, more = await _roots(read, params, end if order == "timestamp.desc" else 0)
    roots.sort(key=lambda r: (r.get(key) is not None, r.get(key)), reverse=direction == "desc")
    page = _page(roots, params, more=more)
    data = page["data"]
    if groups & {"io", "observations", "metrics", "scores"}:
        details = []
        for ids in batched((row["id"] for row in data), 20, strict=False):
            details.extend(await _details(read, ids, groups, listing=True))
        page["data"] = details
    elif not _filters_tags(params):
        await _add_trace_tags(read, {row["id"]: row for row in data})
    return page


async def trace_view(read: Read, path: Row, query: Row) -> Row | None:
    """Reconstruct trace detail or a page from observations in the same project."""
    groups = set((query.get("fields") or _GROUPS).split(","))
    if "traceId" not in path:
        return await _list(read, query, groups)
    requested = path["traceId"]
    for candidate in dict.fromkeys([requested, trace_id(requested)]):
        rows = await _details(read, (candidate,), groups, listing=False)
        if rows:
            return rows[0]
    return None


def _page(rows: list[Row], query: Row, *, more: bool = False) -> Row:
    number, limit = query.get("page", 1), query.get("limit", 50)
    if number < 1 or limit < 1:
        message = "Expected a positive page and limit"
        raise TraceReadError(message)
    end = number * limit
    meta = {"page": number, "limit": limit, "hasMore": more or end < len(rows)}
    if not more:
        meta.update(totalItems=len(rows), totalPages=math.ceil(len(rows) / limit))
    return {"data": rows[end - limit : end], "meta": meta}


async def session_view(read: Read, path: Row, query: Row) -> Row | None:
    """Group retained roots by session using the first visible observation time."""
    requested = path.get("sessionId")
    params = _root_query({**query, **path})
    params["limit"] = 500
    sessions: dict[str, Row] = {}
    traces: dict[str, Row] = {}
    if requested:
        params["fields"] += ",io,metadata"
    async for rows, _ in _pages(read, params):
        for row in rows:
            session = row.get("sessionId")
            if not session or (requested and session != requested):
                continue
            started = row.get("createdAt") or row["startTime"]
            if session not in sessions or started < sessions[session]["createdAt"]:
                sessions[session] = {
                    "id": session,
                    "createdAt": started,
                    "projectId": row["projectId"],
                    "environment": row.get("environment"),
                }
            if requested:
                trace = _render([row], [], {"io"}, listing=True)
                for key in ("scores", "observations", "latency", "totalCost"):
                    trace.pop(key)
                traces[trace["id"]] = {**trace, "externalId": None}
    if requested:
        if requested not in sessions:
            return None
        await _add_trace_tags(read, traces)
        return {**sessions[requested], "traces": list(traces.values())}
    ordered = sorted(sessions.values(), key=lambda item: item["createdAt"], reverse=True)
    return _page(ordered, query)


def _score_query(query: Row) -> Row:
    keys = (
        "traceId",
        "observationId",
        "name",
        "source",
        "configId",
        "queueId",
        "dataType",
        "environment",
        "fromTimestamp",
        "toTimestamp",
        "sessionId",
    )
    params = {key: query[key] for key in keys if key in query}
    if "scoreIds" in query:
        params["id"] = query["scoreIds"]
    if "datasetRunId" in query:
        params["experimentId"] = query["datasetRunId"]
    if isinstance(params.get("environment"), list):
        params["environment"] = ",".join(params["environment"])
    return params


_COMPARE = {"=": eq, "<": lt, ">": gt, ">=": ge, "<=": le, "<>": ne}


def _condition(row: Row, condition: Row) -> bool:
    actual = row.get(condition["column"])
    if "key" in condition:
        actual = actual.get(condition["key"]) if isinstance(actual, dict) else None
    expected = condition["value"]
    op = condition["operator"]
    if op in _COMPARE:
        return actual is not None and _COMPARE[op](actual, expected)
    if op in {"any of", "none of", "all of"}:
        values = actual if isinstance(actual, list) else [actual]
        matches = [item in values for item in expected]
        return {"any of": any(matches), "none of": not any(matches), "all of": all(matches)}[op]
    if isinstance(actual, str) and isinstance(expected, str):
        return {
            "contains": expected in actual,
            "does not contain": expected not in actual,
            "starts with": actual.startswith(expected),
            "ends with": actual.endswith(expected),
        }[op]
    return False


def _score_filters(query: Row) -> list[Row]:
    try:
        filters = json.loads(query.get("filter") or "[]")
        if isinstance(filters, list) and all(
            isinstance(f, dict) and {"column", "operator", "value"} <= f.keys() for f in filters
        ):
            return filters
    except ValueError as exc:
        message = "Invalid score filter JSON"
        raise TraceReadError(message) from exc
    message = "Expected an array of score filter conditions"
    raise TraceReadError(message)


def _matches_score(row: Row, query: Row, filters: list[Row]) -> bool:
    try:
        if not all(_condition(row, rule) for rule in filters):
            return False
    except (KeyError, TypeError) as exc:
        message = "Invalid score filter operator or value"
        raise TraceReadError(message) from exc
    trace = row.get("trace") or {}
    if "userId" in query and trace.get("userId") != query["userId"]:
        return False
    if not set(query.get("traceTags") or []) <= set(trace.get("tags") or []):
        return False
    if "value" not in query:
        return True
    compare = _COMPARE.get(query.get("operator", "="))
    if compare is None:
        message = "Unsupported score value operator"
        raise TraceReadError(message)
    return "value" in row and compare(row["value"], query["value"])


async def _link_scores(read: Read, rows: list[Row]) -> None:
    ids = dict.fromkeys(row["traceId"] for row in rows if row.get("traceId"))
    traces = {}
    for batch in batched(ids, 20, strict=False):
        for tr in await _details(read, batch, {"core"}, listing=False):
            traces[tr["id"]] = {k: tr[k] for k in ("userId", "tags", "environment", "sessionId")}
    for row in rows:
        row["trace"] = traces.get(row["traceId"])


async def _score_by_id(read: Read, target: str) -> Row | None:
    async for rows, _ in _score_pages(read, {"id": target}):
        for row in rows:
            if row["id"] == target:
                return row
    return None


async def score_view(read: Read, path: Row, query: Row) -> Row | None:
    """Read scores with subject IDs and cursor pagination on Langfuse 4."""
    if "scoreId" in path:
        return await _score_by_id(read, path["scoreId"])
    fields = (query.get("fields") or "score,trace").split(",")
    if "score" not in fields or (
        "trace" not in fields and (query.get("userId") or query.get("traceTags"))
    ):
        message = "Select score fields and include trace when filtering on trace properties"
        raise TraceReadError(message)
    params = _score_query(query)
    filters = _score_filters(query)
    end = query.get("page", 1) * query.get("limit", 50)
    results: list[Row] = []
    for candidate in (params, mapped_query(params)):
        received = False
        async for rows, more in _score_pages(read, candidate):
            received |= bool(rows)
            if "trace" in fields:
                await _link_scores(read, rows)
            results.extend(row for row in rows if _matches_score(row, query, filters))
            if len(results) > end:
                return _page(results, query, more=more)
        if received or params == mapped_query(params):
            break
    return _page(results, query)
