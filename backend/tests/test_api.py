import io
import json

import pytest
from docx import Document
from fastapi.testclient import TestClient

import main
from models.schemas import SearchPlannerOutput
from tests.conftest import fallback_result, make_result, make_subtask

SESSION = "test-session"
# Deliberately cites URLs the orchestrator never returned.
REPORT = "# Report\n- Claim [Other](https://not-a-search-result.com/z)\n"
GUARDED_REPORT = "# Report\n- Claim (unverified)\n"


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def pipeline(monkeypatch):
    """Mock all three agents; returns a dict recording what they received."""
    seen = {}
    subtasks = [make_subtask(i) for i in range(3)]
    results_by_query = {
        "query 0": [make_result("query 0", 1), make_result("query 0", 2)],
        "query 1": [fallback_result("query 1")],
        "query 2": [make_result("query 2", 3)],
    }

    async def fake_planner(query, depth_mode, history):
        seen["planner"] = (query, depth_mode, list(history))
        return SearchPlannerOutput(subtasks=subtasks)

    async def fake_subtask(subtask, depth_mode):
        seen.setdefault("subtask_order", []).append(subtask.id)
        return results_by_query[subtask.query]

    async def fake_summarizer(results, query, history, correction=None):
        seen["summarizer_results"] = results
        seen.setdefault("corrections", []).append(correction)
        return REPORT

    monkeypatch.setattr(main, "run_planner", fake_planner)
    monkeypatch.setattr(main, "run_subtask", fake_subtask)
    monkeypatch.setattr(main, "run_summarizer", fake_summarizer)
    seen["results_by_query"] = results_by_query
    return seen


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        event, data = None, None
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data = json.loads(line[len("data:"):].strip())
        if event:
            events.append((event, data))
    return events


def run_research(client, query="AI chips"):
    response = client.post("/research", json={"query": query, "depth_mode": "standard", "session_id": SESSION})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return parse_sse(response.text)


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_research_streams_expected_events(client, pipeline):
    events = run_research(client)

    assert [e for e, _ in events] == [
        "stage", "subtasks", "stage",
        "subtask_complete", "subtask_complete", "subtask_complete",
        "stage", "report", "done",
    ]
    stages = [d["stage"] for e, d in events if e == "stage"]
    assert stages == ["planning", "searching", "synthesizing"]

    subtasks_event = events[1][1]
    assert subtasks_event["count"] == 3
    assert [s["id"] for s in subtasks_event["subtasks"]] == ["subtask_0", "subtask_1", "subtask_2"]

    completes = [d for e, d in events if e == "subtask_complete"]
    assert [(c["id"], c["index"], c["total"]) for c in completes] == [
        ("subtask_0", 0, 3), ("subtask_1", 1, 3), ("subtask_2", 2, 3),
    ]
    assert len(completes[0]["sources"]) == 2
    assert completes[1]["sources"] == []  # fallback still produces an entry

    # REPORT cites a URL the orchestrator never returned: the guard retries once,
    # then strips the link.
    assert events[-2][1] == {
        "markdown": GUARDED_REPORT,
        "guard": {"citations_checked": 2, "invented_before_retry": 1, "retried": True, "low_coverage_retry": False, "removed": 1},
    }
    assert pipeline["corrections"][0] is None
    assert "Only S1 to S3 exist" in pipeline["corrections"][1]
    assert "http" not in pipeline["corrections"][1]
    assert pipeline["subtask_order"] == ["subtask_0", "subtask_1", "subtask_2"]
    assert [r.query for r in pipeline["summarizer_results"]] == ["query 0", "query 0", "query 1", "query 2"]


def test_research_error_emits_error_event(client, monkeypatch):
    async def failing_planner(query, depth_mode, history):
        raise RuntimeError("planner exploded")

    monkeypatch.setattr(main, "run_planner", failing_planner)

    events = run_research(client)

    assert events[0][0] == "stage"
    assert events[-1] == ("error", {"message": "planner exploded"})


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (429, "search_busy", "The demo is busy right now. Try again in a few minutes."),
        (401, "search_unavailable", "Web search isn't working right now. Try again in a few minutes."),
        (None, "search_unavailable", "Web search isn't working right now. Try again in a few minutes."),
    ],
)
def test_failed_search_sends_error_event_not_empty_report(client, pipeline, monkeypatch, status, code, message):
    async def failing_subtask(subtask, depth_mode):
        pipeline.setdefault("subtask_order", []).append(subtask.id)
        if subtask.id == "subtask_1":
            raise main.SearchFailed("MCP web_search returned HTTP 429", status)
        return pipeline["results_by_query"][subtask.query]

    monkeypatch.setattr(main, "run_subtask", failing_subtask)

    events = run_research(client)

    assert events[-1] == ("error", {"code": code, "message": message})
    assert "report" not in [e for e, _ in events]
    assert "summarizer_results" not in pipeline  # summarizer never ran
    assert pipeline["subtask_order"] == ["subtask_0", "subtask_1"]  # stopped at the failure
    assert client.get(f"/session/{SESSION}/history").json() == []


def test_source_list_built_from_orchestrator_results(client, pipeline):
    run_research(client)

    expected = [
        {"url": r.source, "publish_date": r.publish_date, "title": r.title}
        for results in pipeline["results_by_query"].values()
        for r in results
        if r.source
    ]
    sources = client.get(f"/session/{SESSION}/sources").json()
    assert sources == expected
    assert all("not-a-search-result.com" not in s["url"] for s in sources)


def test_follow_up_receives_history(client, pipeline):
    run_research(client, "first")
    run_research(client, "second")

    assert pipeline["planner"] == ("second", main.DepthMode.standard, [{"query": "first", "report": GUARDED_REPORT}])


def test_delete_session_clears_it(client, pipeline):
    run_research(client)
    assert client.get(f"/session/{SESSION}/history").json() != []

    response = client.delete(f"/session/{SESSION}")

    assert response.status_code == 200
    assert response.json() == {"deleted": SESSION}
    assert client.get(f"/session/{SESSION}/history").json() == []
    assert client.get(f"/session/{SESSION}/sources").json() == []


# ── source-ID citations end to end ───────────────────────────────────────────

ID_REPORT = "# Report\n- Claim one [S1][S3].\n- Claim two [S2].\n"
RESOLVED = (
    "# Report\n"
    "- Claim one [example.com](https://example.com/query-0/1) [example.com](https://example.com/query-2/3).\n"
    "- Claim two [example.com](https://example.com/query-0/2).\n"
)


@pytest.fixture
def id_pipeline(pipeline, monkeypatch):
    async def id_summarizer(results, query, history, correction=None):
        pipeline.setdefault("corrections", []).append(correction)
        return ID_REPORT

    monkeypatch.setattr(main, "run_summarizer", id_summarizer)
    return pipeline


def test_source_ids_are_mapped_to_links_in_stream_history_and_markdown_export(client, id_pipeline):
    events = run_research(client)

    report_event = dict(events)["report"]
    assert report_event["markdown"] == RESOLVED
    assert report_event["guard"]["retried"] is False
    assert id_pipeline["corrections"] == [None]
    assert client.get(f"/session/{SESSION}/history").json()[-1]["report"] == RESOLVED
    assert client.get(f"/download-report/{SESSION}/md").text == RESOLVED


def test_docx_export_renders_cited_domains(client, id_pipeline, monkeypatch):
    async def mcp_down(*args, **kwargs):
        raise RuntimeError("MCP export unavailable")

    monkeypatch.setattr(main, "_mcp_export_report", mcp_down)
    run_research(client)

    response = client.get(f"/download-report/{SESSION}/docx")

    paragraphs = [p.text for p in Document(io.BytesIO(response.content)).paragraphs]
    assert "Claim one example.com example.com." in paragraphs
    assert "Claim two example.com." in paragraphs
    assert not any("http" in p for p in paragraphs)


@pytest.mark.parametrize(
    ("markdown", "plain"),
    [
        ("Claim [example.com](https://www.example.com/a).", "Claim example.com."),
        ("Claim [Reuters](https://reuters.com/x).", "Claim Reuters (reuters.com)."),
        ("Claim [cell.com](https://www.cell.com/S0968-0004(20)30150-X).", "Claim cell.com."),
    ],
)
def test_links_to_domain(markdown, plain):
    assert main._links_to_domain(markdown) == plain
