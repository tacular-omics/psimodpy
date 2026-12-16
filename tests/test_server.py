"""End-to-end MCP + REST shape tests for the psimodpy server.

The MCP tests deliberately *don't* enter ``TestClient`` as a context manager,
so no ASGI lifespan events fire.  This mirrors how Vercel's serverless
runtime invokes the app — every request is a cold ASGI call — and catches
regressions in our per-request session lifecycle handling alongside
structural guarantees about the new typed responses.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("mcp")

from fastapi.testclient import TestClient  # noqa: E402

from psimodpy.server.app import _db, app  # noqa: E402
from psimodpy.server.models import PsiModEntry, PsiModSummary  # noqa: E402
from psimodpy.server.references import parse_definition_ref  # noqa: E402

_MCP_HEADERS = {"accept": "application/json, text/event-stream"}
_INIT_PARAMS = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "pytest", "version": "0"},
}


def _parse_sse(body: str) -> dict[str, Any]:
    for line in body.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise AssertionError(f"no data: line in SSE body: {body!r}")


def _mcp(client: TestClient, method: str, params: dict | None = None, *, req_id: int = 1) -> dict[str, Any]:
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
    r = client.post("/mcp", json=payload, headers=_MCP_HEADERS)
    assert r.status_code == 200, f"{method} returned {r.status_code}: {r.text}"
    return _parse_sse(r.text)


@pytest.fixture
def mcp_client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# References parser
# ---------------------------------------------------------------------------


def test_parse_definition_ref_handles_bracketed_list() -> None:
    refs = parse_definition_ref("[PubMed:18688235, RESID:AA0037, Unimod:21#S]")
    assert [(r.type, r.accession) for r in refs] == [
        ("PubMed", "18688235"),
        ("RESID", "AA0037"),
        ("Unimod", "21#S"),
    ]


def test_parse_definition_ref_empty_returns_empty_list() -> None:
    assert parse_definition_ref("") == []
    assert parse_definition_ref(None) == []
    assert parse_definition_ref("[]") == []


def test_parse_definition_ref_unbracketed_input_still_parses() -> None:
    refs = parse_definition_ref("PubMed:1234")
    assert [(r.type, r.accession) for r in refs] == [("PubMed", "1234")]


# ---------------------------------------------------------------------------
# tools/list — outputSchema is emitted for every tool
# ---------------------------------------------------------------------------


def test_tools_list_includes_output_schema(mcp_client: TestClient) -> None:
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(mcp_client, "tools/list", req_id=2)
    tools = {t["name"]: t for t in resp["result"]["tools"]}
    assert set(tools) == {
        "get_by_id",
        "get_by_name",
        "search",
        "get_parents",
        "get_children",
        "get_by_origin",
    }
    for name, tool in tools.items():
        assert tool.get("outputSchema"), f"{name} is missing outputSchema"


# ---------------------------------------------------------------------------
# tools/call — both content and structuredContent
# ---------------------------------------------------------------------------


def test_get_by_id_returns_structured_content(mcp_client: TestClient) -> None:
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(
        mcp_client,
        "tools/call",
        {"name": "get_by_id", "arguments": {"id": "46"}},
        req_id=2,
    )
    result = resp["result"]
    assert result["content"], "text fallback content missing"
    assert result["content"][0]["type"] == "text"
    sc = result["structuredContent"]
    entry = sc["result"]
    assert entry is not None
    PsiModEntry.model_validate(entry)
    assert entry["accession"] == "MOD:00046"
    assert isinstance(entry["references"], list)
    assert entry["references"], "MOD:00046 should have parsed references"
    assert entry["references"][0]["type"] in {"PubMed", "RESID", "ChEBI", "OMSSA", "DeltaMass", "Unimod"}


def test_get_by_id_missing_returns_null_result(mcp_client: TestClient) -> None:
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(
        mcp_client,
        "tools/call",
        {"name": "get_by_id", "arguments": {"id": "9999999"}},
        req_id=2,
    )
    sc = resp["result"]["structuredContent"]
    assert sc == {"result": None}


def test_search_returns_summaries_not_full_entries(mcp_client: TestClient) -> None:
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(
        mcp_client,
        "tools/call",
        {"name": "search", "arguments": {"query": "phospho", "limit": 3}},
        req_id=2,
    )
    items = resp["result"]["structuredContent"]["result"]
    assert isinstance(items, list)
    assert items, "search should return at least one match for 'phospho'"
    for item in items:
        PsiModSummary.model_validate(item)
        assert "synonyms" not in item
        assert "references" not in item
        assert "is_a" not in item


# ---------------------------------------------------------------------------
# REST shape
# ---------------------------------------------------------------------------


def test_rest_get_entry_shape_matches_pydantic() -> None:
    with TestClient(app) as client:
        r = client.get("/api/entries/46")
        assert r.status_code == 200
        PsiModEntry.model_validate(r.json())


def test_rest_search_returns_summaries() -> None:
    with TestClient(app) as client:
        r = client.get("/api/search", params={"q": "phospho", "limit": 2})
        assert r.status_code == 200
        body = r.json()
        assert {"query", "total", "limit", "items"} <= set(body)
        for item in body["items"]:
            PsiModSummary.model_validate(item)


def test_rest_get_entry_by_name_where_the_name_holds_a_slash() -> None:
    name = "oxazole/thiazole ring crosslinked residues"
    with TestClient(app) as client:
        r = client.get(f"/api/entries/by-name/{name}")
        assert r.status_code == 200
        assert r.json()["accession"] == "MOD:00690"


def test_rest_every_slash_name_is_reachable_by_name() -> None:
    names = [entry.name for entry in _db if "/" in entry.name]
    assert names
    with TestClient(app) as client:
        for name in names:
            r = client.get(f"/api/entries/by-name/{name}")
            assert r.status_code == 200, (name, r.status_code)


def test_rest_get_entry_by_name_percent_encoded_slash() -> None:
    path = "/api/entries/by-name/oxazole%2Fthiazole%20ring%20crosslinked%20residues"
    with TestClient(app) as client:
        r = client.get(path)
        assert r.status_code == 200
        assert r.json()["accession"] == "MOD:00690"


def test_rest_get_entry_by_name_keeps_its_404_for_an_unknown_name() -> None:
    with TestClient(app) as client:
        r = client.get("/api/entries/by-name/O-phospho-L-serine")
        assert r.status_code == 200
        r = client.get("/api/entries/by-name/no such name")
        assert r.status_code == 404
        assert r.json() == {"detail": "No entry for name='no such name'"}


# ---------------------------------------------------------------------------
# Malformed IDs, health version, import cost
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/api/entries/foo", "/api/entries/foo/parents", "/api/entries/foo/children", "/api/entries/MOD:abc"],
)
def test_rest_malformed_id_returns_404(path: str) -> None:
    client = TestClient(app, raise_server_exceptions=False)
    r = client.get(path)
    assert r.status_code == 404
    assert "No entry" in r.json()["detail"]


_EMPTY_PAGE = {"total": 0, "limit": 25, "truncated": False, "items": []}


@pytest.mark.parametrize(
    ("tool", "expected"), [("get_by_id", None), ("get_parents", _EMPTY_PAGE), ("get_children", _EMPTY_PAGE)]
)
def test_mcp_malformed_id_returns_empty_result(mcp_client: TestClient, tool: str, expected: object) -> None:
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(mcp_client, "tools/call", {"name": tool, "arguments": {"id": "foo"}}, req_id=2)
    result = resp["result"]
    assert not result.get("isError")
    sc = result["structuredContent"]
    assert (sc if expected is not None else sc["result"]) == expected


@pytest.mark.parametrize("arguments", [{"query": ""}, {"query": "phospho", "limit": 0}, {"query": "a", "limit": 501}])
def test_mcp_search_rejects_out_of_range_arguments(mcp_client: TestClient, arguments: dict) -> None:
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(mcp_client, "tools/call", {"name": "search", "arguments": arguments}, req_id=2)
    assert resp["result"]["isError"] is True


def test_mcp_search_schema_is_bounded() -> None:
    import asyncio

    from psimodpy.server.app import mcp

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    props = tools["search"].input_schema["properties"]
    assert props["query"]["minLength"] == 1
    assert props["limit"]["minimum"] == 1
    assert props["limit"]["maximum"] == 500


def test_rest_entry_uses_1_0_formula_names() -> None:
    body = TestClient(app).get("/api/entries/46").json()
    assert body["proforma_formula"] == "HO3P"
    assert body["dict_composition"] == {"H": 1, "O": 3, "P": 1}
    assert body["is_a"]


def test_deprecated_formula_wire_fields_removed(mcp_client: TestClient) -> None:
    dropped = {"proforma_diff_formula", "dict_diff_formula"}
    assert dropped.isdisjoint(PsiModEntry.model_fields)
    assert dropped.isdisjoint(TestClient(app).get("/api/entries/46").json())
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(mcp_client, "tools/call", {"name": "get_by_id", "arguments": {"id": "46"}}, req_id=2)
    entry = resp["result"]["structuredContent"]["result"]
    assert entry["accession"] == "MOD:00046"
    assert dropped.isdisjoint(entry)


def test_health_reports_dunder_version(monkeypatch: pytest.MonkeyPatch) -> None:
    import psimodpy

    monkeypatch.setattr(psimodpy, "__version__", "9.9.9-test")
    r = TestClient(app).get("/api/health")
    assert r.status_code == 200
    assert r.json()["version"] == "9.9.9-test"


@pytest.mark.slow
def test_server_import_parses_obo_once() -> None:
    import subprocess
    import sys

    code = (
        "import psimodpy.parser as p\n"
        "calls = []\n"
        "orig = p.parse_obo\n"
        "def counting(*a, **k):\n"
        "    calls.append(1)\n"
        "    return orig(*a, **k)\n"
        "p.parse_obo = counting\n"
        "import psimodpy.server.app\n"
        "print(len(calls))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip().splitlines()[-1] == "1"


def test_health_is_a_pydantic_model() -> None:
    from psimodpy.server.app import health
    from psimodpy.server.models import HealthResponse

    assert isinstance(health(), HealthResponse)


# --- unknown query parameters ------------------------------------------------------------

_SAMPLE_REQUESTS = {
    "/api/health": "/api/health",
    "/api/entries": "/api/entries?limit=2",
    "/api/entries/{id}": "/api/entries/46",
    "/api/entries/by-name/{name:path}": "/api/entries/by-name/alkylated residue",
    "/api/entries/{id}/parents": "/api/entries/46/parents",
    "/api/entries/{id}/children": "/api/entries/46/children",
    "/api/by-origin/{aa}": "/api/by-origin/S",
    "/api/search": "/api/search?q=phospho&limit=2",
}


def _api_route_paths() -> list[str]:
    """Every ``/api`` route the app declares, so a route added later is covered here too."""
    from fastapi.routing import APIRoute

    return sorted(r.path for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api"))


def test_every_api_route_has_a_sample_request() -> None:
    """Guard for the table above: a new API route must be added to it, not silently skipped."""
    assert sorted(_SAMPLE_REQUESTS) == _api_route_paths()


@pytest.mark.parametrize("route_path", sorted(_SAMPLE_REQUESTS))
def test_rest_unknown_query_parameter_is_rejected_on_every_api_route(route_path: str) -> None:
    sample = _SAMPLE_REQUESTS[route_path]
    joiner = "&" if "?" in sample else "?"
    with TestClient(app) as client:
        assert client.get(sample).status_code == 200, sample
        r = client.get(f"{sample}{joiner}bogus=1")
    assert r.status_code == 422, (sample, r.status_code)
    detail = r.json()["detail"]
    assert "unknown query parameter 'bogus'" in detail
    assert route_path in detail, detail


def test_rest_a_misspelled_include_obsolete_is_rejected_instead_of_ignored() -> None:
    """The case that motivates this: the typo used to answer 200 with the other count.

    `include_obsolete=true` gives all 2116 terms and the default gives the 1971 non-obsolete
    ones, so a silently ignored `include_obsolet=true` answered a different question than the
    one asked, with nothing in the response to say so.
    """
    with TestClient(app) as client:
        assert client.get("/api/entries?limit=1&include_obsolete=true").json()["total"] == len(_db)
        assert client.get("/api/entries?limit=1").json()["total"] == len(_db.filter())
        r = client.get("/api/entries?limit=1&include_obsolet=true")
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "unknown query parameter 'include_obsolet'; /api/entries accepts: include_obsolete, limit, offset"
    )


def test_rest_several_unknown_query_parameters_are_all_named() -> None:
    with TestClient(app) as client:
        r = client.get("/api/entries?b=2&a=1")
    assert r.status_code == 422
    assert "unknown query parameters 'a', 'b'" in r.json()["detail"]


def test_rest_a_route_with_no_query_parameters_says_so() -> None:
    with TestClient(app) as client:
        r = client.get("/api/health?x=1")
    assert r.status_code == 422
    assert r.json()["detail"] == "unknown query parameter 'x'; /api/health accepts: no query parameters"


def test_rest_known_query_parameters_still_work() -> None:
    with TestClient(app) as client:
        assert client.get("/api/entries?limit=3&offset=1&include_obsolete=true").status_code == 200
        assert client.get("/api/search?q=phospho&limit=3").status_code == 200
        assert client.get("/api/entries?limit=501").status_code == 422, "the existing bounds still apply"
        assert client.get("/api/search").status_code == 422, "q is still required"


def test_the_dashboard_and_its_payload_ignore_stray_query_parameters() -> None:
    """A shared link may carry a tracking parameter; the page must not 422 over it."""
    with TestClient(app) as client:
        page = client.get("/?utm_source=newsletter")
        data = client.get("/data.json?utm_source=newsletter")
    assert page.status_code == 200
    assert data.status_code == 200
    assert data.headers["cache-control"] == "public, max-age=3600"
    assert data.json() == TestClient(app).get("/data.json").json()


def test_the_mcp_mount_is_untouched_by_the_query_check(mcp_client: TestClient) -> None:
    """A mounted sub-application does not run the parent app's dependencies."""
    _mcp(mcp_client, "initialize", _INIT_PARAMS)
    resp = _mcp(mcp_client, "tools/call", {"name": "get_by_id", "arguments": {"id": "46"}}, req_id=2)
    assert resp["result"]["structuredContent"]["result"]["accession"] == "MOD:00046"


# --- the 422 bodies against the published OpenAPI schema --------------------------------


def _resolve(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        node: Any = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            node = node[part]
        schema = node
    return schema


def _conforms(value: Any, schema: dict[str, Any], root: dict[str, Any]) -> bool:
    """A small JSON Schema check, enough for the shapes FastAPI and pydantic emit here."""
    schema = _resolve(schema, root)
    if "anyOf" in schema:
        return any(_conforms(value, option, root) for option in schema["anyOf"])
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict) or any(key not in value for key in schema.get("required", ())):
            return False
        return all(_conforms(value[k], sub, root) for k, sub in schema.get("properties", {}).items() if k in value)
    if kind == "array":
        return isinstance(value, list) and all(_conforms(item, schema.get("items", {}), root) for item in value)
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return kind is None


def _declared_422(openapi: dict[str, Any], route_path: str) -> dict[str, Any]:
    from fastapi.routing import APIRoute

    # OpenAPI names a path by its format, without converters: {name:path} is {name} there.
    path_format = next(r.path_format for r in app.routes if isinstance(r, APIRoute) and r.path == route_path)
    responses = openapi["paths"][path_format]["get"]["responses"]
    assert "422" in responses, f"{route_path} declares no 422"
    return responses["422"]["content"]["application/json"]["schema"]


def test_the_schema_checker_can_tell_the_two_422_shapes_apart() -> None:
    """Without this the tests below could pass on a checker that accepts anything."""
    with TestClient(app) as client:
        openapi = client.get("/openapi.json").json()
    fastapi_shape = {"$ref": "#/components/schemas/HTTPValidationError"}
    ours = {"$ref": "#/components/schemas/UnknownQueryParameterError"}
    assert not _conforms({"detail": "unknown query parameter 'x'"}, fastapi_shape, openapi)
    assert not _conforms({"detail": [{"loc": ["query", "limit"], "msg": "m", "type": "t"}]}, ours, openapi)
    assert _conforms({"detail": "unknown query parameter 'x'"}, ours, openapi)


@pytest.mark.parametrize("route_path", sorted(_SAMPLE_REQUESTS))
def test_the_unknown_parameter_422_matches_the_published_schema(route_path: str) -> None:
    """A client generated from /openapi.json must be able to decode the 422 it gets back."""
    sample = _SAMPLE_REQUESTS[route_path]
    joiner = "&" if "?" in sample else "?"
    with TestClient(app) as client:
        openapi = client.get("/openapi.json").json()
        r = client.get(f"{sample}{joiner}bogus=1")
    assert r.status_code == 422
    assert _conforms(r.json(), _declared_422(openapi, route_path), openapi), (route_path, r.json())


def test_fastapis_own_validation_422_still_matches_the_published_schema() -> None:
    with TestClient(app) as client:
        openapi = client.get("/openapi.json").json()
        r = client.get("/api/entries?limit=0")
    assert r.status_code == 422
    assert isinstance(r.json()["detail"], list)
    assert _conforms(r.json(), _declared_422(openapi, "/api/entries"), openapi)


def test_the_dashboard_routes_stay_out_of_the_422_schema() -> None:
    with TestClient(app) as client:
        paths = client.get("/openapi.json").json()["paths"]
    for path in ("/", "/data.json"):
        assert "422" not in paths.get(path, {}).get("get", {}).get("responses", {})


def test_the_422_descriptions_match_the_sibling_packages() -> None:
    """unimodpy and uniprotptmpy publish the same wording, so the three schemas read alike."""
    with TestClient(app) as client:
        paths = client.get("/openapi.json").json()["paths"]
    assert paths["/api/health"]["get"]["responses"]["422"]["description"] == "Unknown query parameter"
    assert (
        paths["/api/entries"]["get"]["responses"]["422"]["description"]
        == "Validation Error, or an unknown query parameter"
    )
