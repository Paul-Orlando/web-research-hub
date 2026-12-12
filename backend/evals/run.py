"""Research quality eval. Run from backend/:

    python -m evals.run [--questions N] [--runs N] [--judge-model M] [--max-cost USD]

Calls the pipeline in-process (planner -> orchestrator -> summarizer) against a
LOCAL MCP server. See evals/README.md for setup.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from dotenv import load_dotenv

from evals import judge, metrics, report

BACKEND_DIR = Path(__file__).resolve().parent.parent
EVALS_DIR = Path(__file__).resolve().parent
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# Exa pricing (exa.ai/pricing, checked 2026-10-22). The MCP server sends no
# search `type`, so Exa uses `auto`; summaries are billed per returned page.
EXA_SEARCH_USD = 7 / 1000
EXA_SUMMARY_PAGE_USD = 1 / 1000
SUPPORT_SAMPLE = 5


class UsageRecorder:
    """Wraps httpx.AsyncClient.send in this process to capture OpenRouter usage.

    The app's agents discard the `usage` block; this records it without
    changing app code. `stage` is set by the runner before each LLM call.
    """

    def __init__(self, prices: dict[str, tuple[float, float]]):
        self.prices = prices
        self.stage = "unknown"
        self.usage: dict[str, dict] = {}

    def reset(self):
        self.usage = defaultdict(lambda: {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "calls": 0})

    def install(self):
        original = httpx.AsyncClient.send
        recorder = self

        async def send(client, request, *args, **kwargs):
            response = await original(client, request, *args, **kwargs)
            if request.url.host == "openrouter.ai" and request.url.path.endswith("/chat/completions"):
                recorder._record(request, response)
            return response

        httpx.AsyncClient.send = send

    def _record(self, request: httpx.Request, response: httpx.Response):
        try:
            model = json.loads(request.content)["model"]
            usage = response.json().get("usage") or {}
        except Exception:
            return
        prompt = usage.get("prompt_tokens", 0)
        completion = usage.get("completion_tokens", 0)
        cost = usage.get("cost")
        if cost is None:
            in_price, out_price = self.prices.get(model, (0.0, 0.0))
            cost = prompt * in_price + completion * out_price
        u = self.usage[self.stage]
        u["prompt_tokens"] += prompt
        u["completion_tokens"] += completion
        u["cost"] += cost
        u["calls"] += 1


def fetch_prices() -> dict[str, tuple[float, float]]:
    data = httpx.get("https://openrouter.ai/api/v1/models", timeout=30).json()["data"]
    return {m["id"]: (float(m["pricing"]["prompt"]), float(m["pricing"]["completion"])) for m in data}


def configure_env(mcp_url: str):
    load_dotenv(BACKEND_DIR / ".env", encoding="utf-8-sig")
    host = urlparse(mcp_url).hostname
    if host not in LOCAL_HOSTS:
        sys.exit(f"Refusing to run against {mcp_url}: evals must use a local MCP server (see evals/README.md).")
    # Forced (not setdefault): backend/.env points at the deployed server.
    # Must happen before tools.exa_search is imported; it reads env at import.
    os.environ["MCP_SERVER_URL"] = mcp_url
    for key in ("OPENROUTER_API_KEY", "MCP_API_KEY"):
        if not os.getenv(key):
            sys.exit(f"{key} is not set. Add it to backend/.env (see evals/README.md).")
    try:
        httpx.get(f"{mcp_url}/health", timeout=5).raise_for_status()
    except Exception as exc:
        sys.exit(f"Local MCP server not reachable at {mcp_url}/health ({exc}). Start it first.")


async def search_works() -> bool:
    """One real search through MCP -> Exa. A failure (dead Exa key, MCP 401 or
    429) raises SearchFailed; a fallback entry for this query also means broken."""
    from tools.exa_search import SearchFailed, exa_search

    try:
        results = await exa_search("Apollo 11 moon landing", None, None, num_results=1)
    except SearchFailed as exc:
        print(f"Search check failed: {exc}")
        return False
    return any(r["source"] for r in results)


async def run_once(q: dict, run_idx: int, recorder: UsageRecorder, judge_model: str, guard: bool = True) -> dict:
    from agents.orchestrator import run_subtask
    from agents.planner import run_planner
    from agents.citation_guard import number_sources, resolve_ids, summarize_with_guard
    from agents.summarizer import run_summarizer
    from models.schemas import DepthMode
    from tools.exa_search import _FALLBACK

    fallback_text = _FALLBACK("")["search_result"]
    depth = DepthMode(q["depth"])
    record = {
        "question_id": q["id"],
        "question": q["question"],
        "category": q["category"],
        "depth": q["depth"],
        "expect": q.get("expect"),
        "run": run_idx,
        "error": None,
    }
    recorder.reset()

    # Mirrors main.py's /research event_stream, minus SSE and session history.
    try:
        t0 = time.perf_counter()
        recorder.stage = "planner"
        plan = await run_planner(q["question"], depth, [])
        t1 = time.perf_counter()

        all_results, fallback_subtasks, returned_pages = [], 0, 0
        for subtask in plan.subtasks:
            results = await run_subtask(subtask, depth)
            all_results.extend(results)
            real = [r for r in results if r.source]
            returned_pages += len(real)
            if not real and all(r.search_result == fallback_text for r in results):
                fallback_subtasks += 1
        t2 = time.perf_counter()

        recorder.stage = "summarizer"
        drafts = []

        async def recording_summarizer(*args, **kwargs):
            draft = await run_summarizer(*args, **kwargs)
            drafts.append(draft)
            return draft

        if guard:
            report_md, guard_stats = await summarize_with_guard(all_results, q["question"], [], recording_summarizer)
        else:
            # No retry or URL check; source IDs still have to become links to be scored.
            draft = await recording_summarizer(all_results, q["question"], [])
            report_md, guard_stats = resolve_ids(draft, number_sources(all_results))[0], None
        t3 = time.perf_counter()
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
        record["usage"] = dict(recorder.usage)
        record["cost_usd"] = {"pipeline": sum(u["cost"] for u in recorder.usage.values()), "judge": 0.0}
        return record

    results_dicts = [r.model_dump() for r in all_results]
    m = metrics.score_run(report_md, results_dicts)
    m["subtasks"] = len(plan.subtasks)
    m["fallback_subtasks"] = fallback_subtasks
    m["all_fallback"] = fallback_subtasks == len(plan.subtasks)
    if guard_stats is not None:
        m["guard"] = guard_stats
    sources = number_sources(all_results)
    failures = metrics.citation_failures(drafts, sources)
    m["first_draft_invented"] = sum(1 for f in failures if f["draft"] == "first")

    recorder.stage = "judge"
    judged = {"claims": [], "no_answer": None, "ambiguity": None, "error": None}
    try:
        claims = metrics.sample_claims(report_md, results_dicts, SUPPORT_SAMPLE, seed=f"{q['id']}:{run_idx}")
        judged["claims"] = await judge.judge_support(judge_model, claims)
        if q.get("expect") == "no_answer" or m["all_fallback"]:
            judged["no_answer"] = await judge.judge_no_answer(judge_model, q["question"], report_md)
        if q.get("expect") == "ambiguous":
            judged["ambiguity"] = await judge.judge_ambiguity(judge_model, q["question"], report_md)
    except Exception as exc:
        judged["error"] = f"{type(exc).__name__}: {exc}"

    labels = [c["label"] for c in judged["claims"]]
    m["judged_claims"] = sum(1 for lbl in labels if lbl != "unlabelled")
    for lbl in ("supported", "partial", "unsupported"):
        m[f"claims_{lbl}"] = labels.count(lbl)
    if judged["no_answer"] is not None:
        m["empty_handling_correct"] = bool(judged["no_answer"].get("flags_missing_info")) and not m["invented_urls"]
    if judged["ambiguity"] is not None:
        m["acknowledges_ambiguity"] = bool(judged["ambiguity"].get("acknowledges_ambiguity"))

    usage = dict(recorder.usage)
    llm_cost = sum(u["cost"] for stage, u in usage.items() if stage != "judge")
    exa_cost = len(plan.subtasks) * EXA_SEARCH_USD + returned_pages * EXA_SUMMARY_PAGE_USD
    record.update({
        "subtasks": [s.model_dump() for s in plan.subtasks],
        "results": results_dicts,
        "report": report_md,
        # Raw summarizer output before ID mapping, so failures can be classified later.
        "source_ids": {source_id: group[0].source for source_id, group in sources.items()},
        "drafts": {"first": drafts[0], "retry": drafts[1] if len(drafts) > 1 else None},
        "citation_failures": failures,
        "latency_s": {
            "planner": round(t1 - t0, 2),
            "search": round(t2 - t1, 2),
            "summarizer": round(t3 - t2, 2),
            "total": round(t3 - t0, 2),
        },
        "usage": usage,
        "cost_usd": {
            "llm": llm_cost,
            "exa": exa_cost,
            "pipeline": llm_cost + exa_cost,
            "judge": usage.get("judge", {}).get("cost", 0.0),
        },
        "metrics": m,
        "judge": judged,
    })
    return record


async def main_async(args):
    from agents.openrouter import model

    GENERATOR_MODEL = model()

    questions = yaml.safe_load((EVALS_DIR / "questions.yaml").read_text(encoding="utf-8"))
    if args.only:
        wanted = args.only.split(",")
        unknown = set(wanted) - {q["id"] for q in questions}
        if unknown:
            sys.exit(f"Unknown question ids: {', '.join(sorted(unknown))}")
        questions = [q for q in questions if q["id"] in wanted]
    if args.questions:
        questions = questions[: args.questions]

    recorder = UsageRecorder(fetch_prices())
    recorder.install()

    if not await search_works():
        sys.exit("Search check failed: the local MCP server returned no results (check EXA_API_KEY / MCP_API_KEY "
                 "in the server log).")
    print("Search check passed.", flush=True)

    started = datetime.now(timezone.utc)
    meta = {
        "date": date.today().isoformat(),
        "started_at": started.isoformat(),
        "finished_at": None,
        "complete": False,
        "questions": len(questions),
        "runs_per_question": args.runs,
        "judge_model": args.judge_model,
        "generator_model": GENERATOR_MODEL,
        "mcp_server_url": os.environ["MCP_SERVER_URL"],
        "total_cost_usd": 0.0,
        "stopped_early": False,
        "citation_guard": not args.no_guard,
        "citations": "ids",
        "label": args.label,
    }
    stem = f"{meta['date']}-{args.tag}" if args.tag else meta["date"]
    meta["results_file"] = f"results/{stem}.json"
    out = EVALS_DIR / "results" / f"{stem}.json"
    out.parent.mkdir(exist_ok=True)

    def save():
        # Rewritten after every run (via a temp file), so an interruption keeps completed runs.
        tmp = out.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"meta": meta, "runs": runs}, indent=2), encoding="utf-8")
        tmp.replace(out)

    runs, spent, stopped_early = [], 0.0, False
    total = len(questions) * args.runs
    for q in questions:
        for i in range(args.runs):
            rec = await run_once(q, i, recorder, args.judge_model, guard=not args.no_guard)
            runs.append(rec)
            spent += rec["cost_usd"]["pipeline"] + rec["cost_usd"]["judge"]
            meta["total_cost_usd"] = spent
            save()
            m = rec.get("metrics", {})
            status = rec["error"] or (
                f"sources={m['sources_returned']} cov={report.pct(m['citation_coverage'])} "
                f"invented={report.pct(m['invented_rate'])} {rec['latency_s']['total']}s"
            )
            print(f"[{len(runs)}/{total}] {q['id']} run {i + 1}: {status}  (spent ${spent:.3f})", flush=True)
            if spent > args.max_cost:
                print(f"Stopping: spend ${spent:.2f} exceeded --max-cost ${args.max_cost:.2f}", flush=True)
                stopped_early = True
                break
            if m.get("all_fallback") and not await search_works():
                print("Stopping: search stopped working mid-run (every subtask fell back and the search check "
                      "failed). Results so far are saved.", flush=True)
                stopped_early = True
                break
        if stopped_early:
            break

    meta.update({"finished_at": datetime.now(timezone.utc).isoformat(), "complete": True, "stopped_early": stopped_early})
    save()

    summary = report.summarize(runs)
    report.write_readme(EVALS_DIR / "README.md", meta, summary)
    if args.compare_to:
        # Earlier runs are cut down to this run's questions, so a subset compares like for like.
        ids = {r["question_id"] for r in runs}
        configs = []
        for entry in args.compare_to:
            label, _, rel = entry.rpartition("=")
            before = json.loads((EVALS_DIR / rel).read_text(encoding="utf-8"))
            before["meta"].setdefault("results_file", rel)
            before_runs = [r for r in before["runs"] if r["question_id"] in ids]
            configs.append((label or rel, before["meta"], report.summarize(before_runs)))
        configs.append((args.label, meta, summary))
        report.write_comparison(EVALS_DIR / "README.md", configs)
        print("\n" + report.comparison_table([(label, s) for label, _, s in configs]))
    print(f"\nRaw results: {out}\nSummary table written to {EVALS_DIR / 'README.md'}")
    print(report.headline(meta, summary))


def main():
    parser = argparse.ArgumentParser(description="Research quality evaluation")
    parser.add_argument("--questions", type=int, default=0, help="only the first N questions (default: all)")
    parser.add_argument("--runs", type=int, default=3, help="runs per question (default: 3)")
    parser.add_argument("--judge-model", default="openai/gpt-4.1-mini", help="OpenRouter model id for the judge")
    parser.add_argument("--max-cost", type=float, default=5.0, help="stop once estimated spend exceeds this (USD)")
    parser.add_argument("--mcp-url", default="http://localhost:8001", help="local MCP server URL")
    parser.add_argument("--no-guard", action="store_true", help="skip the citation guard (raw summarizer output)")
    parser.add_argument("--tag", default="", help="results file suffix: results/<date>-<tag>.json")
    parser.add_argument("--only", default="", help="comma-separated question ids to run (default: all)")
    parser.add_argument("--label", default="ID citations", help="this run's column label in the comparison table")
    parser.add_argument(
        "--compare-to", nargs="+", default=[], metavar="LABEL=FILE",
        help="earlier results files (relative to evals/), oldest first, for the comparison table",
    )
    args = parser.parse_args()

    configure_env(args.mcp_url)
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
