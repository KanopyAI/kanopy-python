"""Check the MCP tool contract through an in-process client and a mock API."""

from __future__ import annotations

import asyncio
import json
import sys
from uuid import UUID

import httpx
import pytest

from kanopy import Kanopy

if sys.version_info < (3, 11):
    pytest.skip("MCP needs Python 3.11", allow_module_level=True)

import mcp

from kanopy.mcp import create_server, main

ORG = "5e390b85-2cd6-4e2b-a3f9-12d28ea53997"
PROJECT = "db172f33-8d49-4c96-a53b-7680fee20ef7"
JOB = "051f709e-ccc4-45b8-9d95-8a6b58f303a2"
SCOPE = {"project_id": PROJECT, "job_id": JOB}
PRIVATE = "sensitive-test-value"


def run_tools(calls, responses):
    requests = []

    def handler(request):
        requests.append(request)
        response = responses[len(requests) - 1]
        if isinstance(response, Exception):
            raise response
        return response

    async def run():
        with Kanopy(
            PRIVATE,
            organization_id=ORG,
            transport=httpx.MockTransport(handler),
            max_retries=0,
        ) as api:
            async with mcp.Client(create_server(api, UUID(ORG))) as client:
                return [await client.call_tool(name, args) for name, args in calls]

    results = asyncio.run(run())
    assert len(requests) == len(responses)
    for request in requests:
        assert request.method == "GET"
        assert request.headers["X-Kanopy-Organization-Id"] == ORG
    for result in results:
        assert PRIVATE not in result.model_dump_json()
        if result.is_error:
            assert result.structured_content is None
        else:
            assert result.structured_content["organization_id"] == ORG
            assert result.structured_content == json.loads(result.content[0].text)
    return results, requests


def test_invalid_arguments_are_rejected_before_any_request():
    results, _ = run_tools(
        [
            ("list_projects", {"limit": 51}),
            ("list_projects", {"skip": -1}),
            ("list_projects", {"organization_id": PROJECT}),
            ("list_jobs", {}),
            ("get_job_status", {"job_id": "../../" + PRIVATE}),
            ("query_trees", {**SCOPE, "search": "  "}),
            ("query_trees", {**SCOPE, "order_by": PRIVATE}),
            ("query_spans", {**SCOPE, PRIVATE: True}),
            ("delete_job", {"job_id": JOB}),
        ],
        [],
    )
    assert all(result.is_error for result in results)


def test_project_job_scope_and_grant_revocation():
    job = {
        "organization_id": ORG,
        "project_id": "legacy-name",
        "project_uuid": PROJECT,
        "id": JOB,
        "title": "North",
        "status": "COMPLETED",
        "published": False,
        "flight_location_title": PRIVATE,
    }
    status = ("get_job_status", {"job_id": JOB})
    (listing, found, revoked), requests = run_tools(
        [("list_jobs", {"project_id": PROJECT}), status, status],
        [
            httpx.Response(200, json=[job]),
            httpx.Response(200, json=job),
            httpx.Response(403, json={"message": PRIVATE}),
        ],
    )
    assert requests[0].url.params["project_id"] == PROJECT
    assert requests[1].url.path == requests[2].url.path == f"/api/v1/jobs/{JOB}"
    assert listing.structured_content["items"][0]["project_id"] == PROJECT
    assert found.structured_content["status"] == "COMPLETED"
    assert not found.structured_content["published"]
    assert revoked.is_error and "denied" in revoked.content[0].text


def test_inventory_filters_rankings_and_partial_coverage():
    (trees, poles, spans), requests = run_tools(
        [
            (
                "query_trees",
                {
                    **SCOPE,
                    "band": "High",
                    "fall_in_risk": "risky",
                    "order_by": "nearest",
                    "skip": 2,
                    "limit": 1,
                },
            ),
            ("query_poles", {**SCOPE, "pole_type": "utility"}),
            ("query_spans", {**SCOPE, "order_by": "critical_tree_count"}),
        ],
        [
            httpx.Response(
                200,
                json={
                    "total": 5,
                    "trees": [{"species_top": "Oak", "frames": [PRIVATE]}],
                },
            ),
            httpx.Response(
                200,
                json={"total": 1, "poles": [{"height_m": 12, "coordinates": PRIVATE}]},
            ),
            httpx.Response(
                200,
                json={
                    "total": 0,
                    "spans": [],
                    "unsynced_job_count": 2,
                    "totals": {"complete": False, "unknown": PRIVATE},
                },
            ),
        ],
    )
    for request, kind in zip(requests, ["trees", "poles", "spans"], strict=True):
        assert request.url.path == f"/api/v1/projects/{PROJECT}/{kind}"
        assert request.url.params["job_id"] == JOB
    tree, pole, span = [dict(r.url.params) for r in requests]
    assert tree == {
        "job_id": JOB,
        "bands": "High",
        "fall_in_risk": "risky",
        "sort": "min_absolute_distance_m",
        "sort_dir": "asc",
        "skip": "2",
        "limit": "1",
    }
    assert trees.structured_content["next_skip"] == 3
    assert trees.structured_content["items"] == [{"species_top": "Oak"}]
    assert (pole["pole_type"], pole["sort"], pole["sort_dir"]) == (
        "utility",
        "risk_score",
        "desc",
    )
    assert poles.structured_content["next_skip"] is None
    assert (span["sort"], span["sort_dir"], span["include_totals"]) == (
        "critical_tree_count",
        "desc",
        "true",
    )
    assert spans.structured_content["totals"] == {"complete": False}
    assert spans.structured_content["unsynced_job_count"] == 2


def test_summary_uses_facets_and_returns_no_partial_data_on_denial():
    trees = {
        "total": 42,
        "band_counts": {"High": 6},
        "fall_in_risk_counts": {"risky": 4},
        "trees": [PRIVATE],
    }
    poles = {"total": 5, "pole_type_counts": {"utility": 3, "other": 2}}
    spans = {"total": 8, "totals": {"complete": True, "length_m": 180}}
    summary = ("summarize_inventory", SCOPE)
    (result, denied), requests = run_tools(
        [summary, summary],
        [
            httpx.Response(200, json=trees),
            httpx.Response(200, json=poles),
            httpx.Response(200, json=spans),
            httpx.Response(200, json=trees),
            httpx.Response(403, json={"detail": PRIVATE}),
        ],
    )
    assert all(request.url.params["job_id"] == JOB for request in requests)
    assert requests[0].url.params["include_facets"] == "true"
    assert "count_only" not in requests[0].url.params
    assert requests[1].url.params["count_only"] == "true"
    assert requests[2].url.params["include_totals"] == "true"
    assert result.structured_content["trees"] == {
        k: v for k, v in trees.items() if k != "trees"
    }
    assert result.structured_content["poles"] == poles
    assert result.structured_content["spans"] == spans
    assert denied.is_error and "42" not in denied.content[0].text


def test_mismatched_scope_unexpected_shapes_and_api_errors_do_not_leak_details():
    results, _ = run_tools(
        [
            ("list_projects", {}),
            ("list_jobs", {"project_id": PROJECT}),
            ("get_job_status", {"job_id": JOB}),
            ("query_trees", SCOPE),
            ("query_trees", SCOPE),
            ("query_poles", SCOPE),
            ("list_projects", {}),
            ("list_projects", {}),
        ],
        [
            httpx.Response(200, json=[{"organization_id": PROJECT, "name": PRIVATE}]),
            httpx.Response(
                200,
                json=[{"organization_id": ORG, "project_id": ORG, "title": PRIVATE}],
            ),
            httpx.Response(
                200, json={"organization_id": ORG, "id": PROJECT, "title": PRIVATE}
            ),
            httpx.Response(
                200,
                json={
                    "total": 1,
                    "trees": [{"project_id": ORG, "species_top": PRIVATE}],
                },
            ),
            httpx.Response(
                200, json={"total": 1, "trees": [{"species_top": [PRIVATE]}]}
            ),
            httpx.Response(200, json={"total": {"detail": PRIVATE}, "poles": []}),
            httpx.Response(429, json={"error": PRIVATE}),
            httpx.ReadTimeout(PRIVATE),
        ],
    )
    assert all(result.is_error for result in results)
    assert "rate limit" in results[-2].content[0].text
    assert "connectivity" in results[-1].content[0].text


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("KANOPY_API_KEY", "key\n" + PRIVATE),
        ("KANOPY_ORGANIZATION_ID", PRIVATE),
        ("KANOPY_BASE_URL", "http://example.com/api/v1"),
        ("KANOPY_BASE_URL", f"https://{PRIVATE}@example.org/api/v1"),
        ("KANOPY_BASE_URL", f"https://example.org/api/v1?token={PRIVATE}"),
        ("KANOPY_BASE_URL", "https://example.org/api/v2"),
    ],
)
def test_invalid_configuration(monkeypatch, variable, value):
    monkeypatch.setattr(sys, "argv", ["kanopy.mcp"])
    monkeypatch.setenv("KANOPY_API_KEY", PRIVATE)
    monkeypatch.setenv("KANOPY_ORGANIZATION_ID", ORG)
    monkeypatch.delenv("KANOPY_BASE_URL", raising=False)
    monkeypatch.setenv(variable, value)
    with pytest.raises(SystemExit, match=variable) as exc:
        main()
    assert PRIVATE not in str(exc.value)
