import base64
import io
import json
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

load_dotenv(encoding="utf-8-sig")  # tolerate a BOM in .env

MCP_SERVER_URL = os.getenv("MCP_SERVER_URL")

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from sse_starlette.sse import EventSourceResponse

from agents.citation_guard import LINK_RE, summarize_with_guard
from agents.openrouter import warn_if_model_unavailable
from agents.orchestrator import run_subtask
from agents.planner import run_planner
from agents.summarizer import run_summarizer
from models.schemas import DepthMode, ResearchRequest
from rate_limit import SearchRateLimiter
from session_store import session_store
from tools.exa_search import SearchFailed

# Searches per visitor per hour. 0 (the default) turns the limit off, so a
# self-hosted copy is unlimited; the live demo sets DEMO_SEARCH_LIMIT=3.
search_limiter = SearchRateLimiter(limit=int(os.getenv("DEMO_SEARCH_LIMIT", "0")))

SEARCH_BUSY_MESSAGE = "The demo is busy right now. Try again in a few minutes."
SEARCH_UNAVAILABLE_MESSAGE = "Web search isn't working right now. Try again in a few minutes."


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await warn_if_model_unavailable()
    yield


app = FastAPI(title="Web Research Agent", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── helpers ──────────────────────────────────────────────────────────────────

def _links_to_domain(text: str) -> str:
    """Replace [label](url) with label (domain) for plain-text export, or just the
    domain when the label already is the domain (citation-guard links)."""
    def replace(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        try:
            domain = urlparse(url).netloc.removeprefix("www.")
        except Exception:
            domain = ""
        if not domain or label.lower() == domain.lower():
            return label
        return f"{label} ({domain})"
    return LINK_RE.sub(replace, text)


def _sse(event: str, data: dict) -> dict:
    return {"event": event, "data": json.dumps(data)}


def _generate_pdf(markdown_text: str) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_margins(left=15, top=15, right=15)
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    def safe(text: str) -> str:
        return text.encode("ascii", "ignore").decode("ascii")

    def write(size: int, bold: bool, text: str, line_height: float = 7.0) -> None:
        pdf.set_font("Helvetica", style="B" if bold else "", size=size)
        pdf.multi_cell(0, line_height, safe(text), new_x="LMARGIN", new_y="NEXT")

    for line in markdown_text.split("\n"):
        if line.startswith("# "):
            pdf.ln(2)
            write(18, True, line[2:], 10)
            pdf.ln(1)
        elif line.startswith("## "):
            pdf.ln(2)
            write(14, True, line[3:], 9)
            pdf.ln(1)
        elif line.startswith("### "):
            pdf.ln(1)
            write(12, True, line[4:], 8)
        elif line.startswith(("- ", "* ")):
            text = _links_to_domain(line[2:])
            text = re.sub(r"\*+([^*]+)\*+", r"\1", text)
            write(11, False, "- " + text)
        elif line.strip():
            text = _links_to_domain(line)
            text = re.sub(r"\*+([^*]+)\*+", r"\1", text)
            write(11, False, text)
        else:
            pdf.ln(3)

    return bytes(pdf.output())


def _generate_docx(markdown_text: str) -> bytes:
    from docx import Document

    doc = Document()
    for line in markdown_text.split("\n"):
        if line.startswith("# "):
            doc.add_heading(line[2:], level=1)
        elif line.startswith("## "):
            doc.add_heading(line[3:], level=2)
        elif line.startswith("### "):
            doc.add_heading(line[4:], level=3)
        elif line.startswith(("- ", "* ")):
            text = _links_to_domain(line[2:])
            text = re.sub(r"\*+([^*]+)\*+", r"\1", text)
            doc.add_paragraph(text, style="List Bullet")
        elif line.strip():
            text = _links_to_domain(line)
            text = re.sub(r"\*+([^*]+)\*+", r"\1", text)
            doc.add_paragraph(text)
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf.read()


async def _mcp_export_report(content: str, fmt: str, title: str) -> bytes:
    payload = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "id": 1,
        "params": {
            "name": "export_report",
            "arguments": {
                "content": content,
                "format": fmt,
                "title": title,
            },
        },
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.post(
            f"{MCP_SERVER_URL}/mcp",
            json=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "X-API-Key": os.getenv("MCP_API_KEY"),
            },
        )
        print(f"[mcp] export_report -> HTTP {response.status_code}", flush=True)
        response.raise_for_status()
        data = response.json()

    text = data["result"]["content"][0]["text"]
    parsed = json.loads(text)
    return base64.b64decode(parsed["content_base64"])


# ── endpoints ─────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/research")
async def research(request: ResearchRequest):
    # One accepted request = one search, whatever the depth. The visitor ID
    # outlives the Clear button (which only rotates session_id).
    visitor = request.visitor_id or request.session_id
    allowed, retry_after = search_limiter.check(visitor)
    if not allowed:
        limit = search_limiter.limit
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(retry_after)},
            content={
                "error": "rate_limited",
                "detail": (
                    f"You've used your {limit} demo searches this hour. "
                    "Try again later or run it yourself with your own keys."
                ),
                "limit": limit,
                "retry_after": retry_after,
            },
        )

    async def event_stream():
        session = session_store.get_or_create(request.session_id)
        history = session["history"]
        all_results = []

        try:
            # Stage 1: Planning
            yield _sse("stage", {"stage": "planning", "message": "Planning search strategy..."})

            plan = await run_planner(request.query, request.depth_mode, history)
            subtasks = plan.subtasks

            yield _sse("subtasks", {
                "count": len(subtasks),
                "subtasks": [s.model_dump() for s in subtasks],
            })

            # Stage 2: Searching
            yield _sse("stage", {
                "stage": "searching",
                "message": f"Searching {len(subtasks)} sources...",
            })

            for idx, subtask in enumerate(subtasks):
                results = await run_subtask(subtask, request.depth_mode)
                all_results.extend(results)

                sources = [
                    {"url": r.source, "publish_date": r.publish_date, "title": r.title}
                    for r in results
                    if r.source
                ]
                yield _sse("subtask_complete", {
                    "id": subtask.id,
                    "query": subtask.query,
                    "sources": sources,
                    "index": idx,
                    "total": len(subtasks),
                })

            # Stage 3: Summarizing
            yield _sse("stage", {"stage": "synthesizing", "message": "Synthesizing report..."})

            report_markdown, guard_stats = await summarize_with_guard(
                all_results, request.query, history, run_summarizer
            )

            # Persist to session
            session_sources = [
                {"url": r.source, "publish_date": r.publish_date, "title": r.title}
                for r in all_results
                if r.source
            ]
            session_store.update(
                request.session_id,
                request.query,
                report_markdown,
                session_sources,
            )

            yield _sse("report", {"markdown": report_markdown, "guard": guard_stats})
            yield _sse("done", {})

        except SearchFailed as exc:
            # The visitor did nothing wrong: give the search back.
            search_limiter.refund(visitor)
            busy = exc.status == 429
            yield _sse("error", {
                "code": "search_busy" if busy else "search_unavailable",
                "message": SEARCH_BUSY_MESSAGE if busy else SEARCH_UNAVAILABLE_MESSAGE,
            })
        except Exception as exc:
            yield _sse("error", {"message": str(exc)})

    return EventSourceResponse(event_stream())


@app.get("/session/{session_id}/sources")
async def get_sources(session_id: str):
    return session_store.get_sources(session_id)


@app.get("/session/{session_id}/history")
async def get_history(session_id: str):
    return session_store.get_history(session_id)


@app.delete("/session/{session_id}")
async def delete_session(session_id: str):
    session_store.delete(session_id)
    return {"deleted": session_id}


@app.get("/download-report/{session_id}/{fmt}")
async def download_report(session_id: str, fmt: str):
    history = session_store.get_history(session_id)
    if not history:
        raise HTTPException(status_code=404, detail="No report found for this session")

    report = history[-1]["report"]
    title = history[-1].get("query", "Research Report")

    if fmt == "md":
        return Response(
            content=report,
            media_type="text/markdown",
            headers={"Content-Disposition": "attachment; filename=report.md"},
        )
    elif fmt == "pdf":
        try:
            content = await _mcp_export_report(report, "pdf", title)
        except Exception:
            content = _generate_pdf(report)
        return Response(
            content=content,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=report.pdf"},
        )
    elif fmt == "docx":
        try:
            content = await _mcp_export_report(report, "docx", title)
        except Exception:
            content = _generate_docx(report)
        return Response(
            content=content,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": "attachment; filename=report.docx"},
        )
    else:
        raise HTTPException(status_code=400, detail=f"Unknown format: {fmt}")
