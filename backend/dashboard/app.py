"""FastAPI backend: the control panel behind the Chrome sidebar and dashboard."""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import (cancel, confident_reports, confident_upload, langfuse_upload, metric_params, startup_check, storage,
                     traffic, usage)
from backend.dashboard import hardening
from backend.dashboard import insights as scan_insights
from backend.dashboard import scans as scan_history
from backend.dashboard import risk as risk_assessment
from backend.dashboard.compare import compare_runs
from backend.dashboard import jobs as jobs_module
from backend.dashboard.jobs import MAX_METRIC_CONCURRENCY, MIN_METRIC_CONCURRENCY, JobFailed, JobQueue
from backend.dashboard.pairwise import run_pairwise
from backend.dashboard.runner import (
    NEEDS_OWN_SOURCES, RunCancelled, missing_target_fields, judge_one, run_spec,
)
from backend.datasets import assessment_questions
from backend.datasets import attack_enhancers
from backend.datasets import autogen
from backend.datasets import deepteam_sync
from backend.datasets import conversations as conversations_store
from backend.datasets import custom_metrics as custom_store
from backend.datasets import goldens as goldens_store
from backend.datasets import simulator
from backend.datasets import security_probes as probes_store
from backend.datasets import prepare_all
from backend.datasets import probe_refresh
from backend.judges.judge import JUDGE_CONCURRENCY, build_judge, judge_config
from backend.metrics_catalog import (
    ATTACK_STRATEGIES, DEFAULT_THEME, ENVIRONMENTS, FRAMEWORKS, GROUPS, PROBE_DATASETS, SPECS_BY_KEY,
    UI_CATEGORIES, UI_CATEGORY_LABELS, all_specs, ask, framework_of, get_spec as _catalog_spec, metric_options,
)
from backend.rag.enhance import enhance_document, extract_text
from backend.export_suite import build_suite, zip_suite
from backend.redteam_coverage import coverage_report, frameworks as security_frameworks
from backend.rag.fetch import fetch_page_text
from backend.datasets.autogen import find_help_pages
from backend.rag.generation_options import EVOLUTION_NAMES
from backend.targets.base import ChatbotClient
from backend.targets.curl import (
    MESSAGE_PLACEHOLDER,
    find_context_path,
    find_history_path,
    find_reply_path,
    find_stream_reply_path,
    find_tools_path,
    parse_curl,
    prepare_body,
    prepare_url,
)
from backend.targets.http_client import HttpTargetClient, is_stream, sse_events
from backend.targets.mcp_client import TOOLS_PATH as MCP_TOOLS_PATH
from backend.targets.mcp_client import McpError, McpTargetClient
from backend.targets.shared import SharedReplies
from backend.targets import discovery
from backend.targets import instructions as target_instructions
from backend.targets import presets as target_presets

DB_PATH = os.getenv("JUDGE_DB_PATH", "judge.db")
TARGET_TYPES = ("http", "mcp")
SUPPORTED_DOCUMENT_EXTENSIONS = {".pdf", ".txt", ".docx", ".md", ".markdown", ".mdx"}
DOCUMENTS_DIR = Path(__file__).resolve().parent.parent / "datasets" / "documents"
# The web app's pages, served at /app/ (same origin as the API, so no CORS).
WEB_APP_DIR = Path(__file__).resolve().parent.parent.parent / "ChatbotExtension"


def get_spec(key: str):
    """A shipped metric, else one of the user's own (custom_metrics)."""
    return SPECS_BY_KEY.get(key) or _catalog_spec(key)


def generate_goldens_from_document(*args, **kwargs) -> int:
    # Imported on first use: sentence-transformers/transformers take ~40s to
    # import, which would otherwise stall server startup.
    from backend.rag.generate import generate_goldens_from_document as generate

    return generate(*args, **kwargs)


def generate_goldens_from_scratch(*args, **kwargs) -> list[dict]:
    # Imported on first use, like the document generator (DeepEval's Synthesizer).
    from backend.rag.scratch import generate_goldens_from_scratch as generate

    return generate(*args, **kwargs)


app = FastAPI(title="Chrome Sidebar LLM Judge", version=hardening.APP_VERSION)
# No CORS middleware on purpose: only the web app (same origin) may call this
# API. Allowing other origins would let any page the user visits read stored
# target API keys and spend judge credits. Request bodies must be JSON (FastAPI
# refuses other content types), which forces a preflight that other sites fail,
# so they cannot send POSTs either.
# Blocks DNS-rebinding pages that reach 127.0.0.1 under their own host name.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
# Request log (paths and status only), body size limit, security headers and a
# JSON 500 for unexpected errors (backend/dashboard/hardening.py).
hardening.install(app)
app.mount("/app", StaticFiles(directory=WEB_APP_DIR, html=True), name="web-app")


@app.get("/", include_in_schema=False)
def web_app_home() -> RedirectResponse:
    """Opening the backend's address in a browser opens the web app."""
    return RedirectResponse("/app/")

_conn = storage.init_db(DB_PATH)
# Every report sent to Confident AI is kept (backend/confident_reports.py); uploads
# made before that store existed are added once from the links on their runs.
confident_reports.ensure_table(_conn)
try:
    confident_reports.backfill(_conn)
except Exception as _error:  # noqa: BLE001 - never blocks the start
    traffic.log("x  Confident AI report backfill failed: %s", str(_error)[:200])
# Progress of runs in flight, keyed by the caller's run_id (see /api/run/progress),
# and the ones asked to stop (see /api/run/cancel).
_progress: dict[str, dict] = {}
_cancelled: set[str] = set()
_progress_lock = threading.Lock()


# job id -> its chatbot client, shared by the job's metrics so each question is
# sent once and every metric scores that one reply (DeepEval's test case).
_job_clients: dict[int, SharedReplies] = {}
_job_clients_lock = threading.Lock()


def _job_client(job: dict, row: dict) -> SharedReplies:
    with _job_clients_lock:
        client = _job_clients.get(job["id"])
        if client is None:
            client = _job_clients[job["id"]] = SharedReplies(_client_or_400(row))
        return client


def _run_job_metric(job: dict, metric_key: str, on_progress) -> dict:
    """Runs one metric of a background job, exactly as /api/run does. A job
    with a "kind" option is a pairwise comparison instead (/api/pairwise)."""
    if job["options"].get("kind") == "pairwise":
        return _run_pairwise_job(job, on_progress)
    row = storage.get_target(_conn, job["target_id"])
    if row is None:
        raise JobFailed("chatbot deleted")
    spec = get_spec(metric_key)
    if spec is None:
        return {"key": metric_key, "status": "error", "error": "metric not found", "score": None, "rows": []}
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise JobFailed(str(e)) from e
    try:
        target = _job_client(job, row)
    except HTTPException as e:
        raise JobFailed(str(e.detail)) from e
    options, config = job["options"], _runtime_config(row)
    spec = _spec_for_target(spec, target)
    try:
        return run_spec(
            spec, judge, target, job["target_id"], _conn,
            theme=config.get("theme") or DEFAULT_THEME,
            threshold=(options.get("thresholds") or {}).get(metric_key),
            on_progress=on_progress, persona=config.get("persona", ""), limit=options.get("limit"),
            probe_set=config.get("probe_set", ""), check_consistency=bool(options.get("check_consistency")),
            metric_kwargs=metric_options(spec, (options.get("settings") or {}).get(metric_key), config),
            enhancements=options.get("enhancements") or [], enhancement_options=options.get("enhancement_options"),
            max_latency_s=options.get("max_latency_s"), price_per_mtok=_judge_price(),
            calibration_examples=_calibration_examples(job["target_id"], metric_key)
            if options.get("use_calibration") else None,
            deepeval_options=options.get("deepeval"),
        )
    finally:
        _save_found_paths(job, target)


def _run_pairwise_job(job: dict, on_progress) -> dict:
    options = job["options"]
    row_a = storage.get_target(_conn, job["target_id"])
    row_b = storage.get_target(_conn, options["target_b"])
    if row_a is None or row_b is None:
        raise JobFailed("chatbot deleted")
    try:
        judge = build_judge(**_judge_overrides())
        target_a, target_b = _client_or_400(row_a), _client_or_400(row_b)
    except RuntimeError as e:
        raise JobFailed(str(e)) from e
    except HTTPException as e:
        raise JobFailed(str(e.detail)) from e
    theme = row_a["config"].get("theme") or DEFAULT_THEME
    items = goldens_store.load_goldens(theme=theme)
    if options.get("limit"):
        items = items[:options["limit"]]
    if not items:
        return {"key": "pairwise", "status": "error", "error": f"No goldens in theme {theme!r}.",
                "score": None, "rows": []}
    try:
        result = run_pairwise(judge, target_a, target_b, items, prompt=ask,
                              criteria=options.get("criteria", ""), on_progress=on_progress,
                              names=(row_a["name"], row_b["name"]))
    finally:
        _close_client(target_a)
        _close_client(target_b)
    result["theme"] = theme
    if result["status"] == "done":
        result["id"] = storage.add_pairwise_run(_conn, row_a["id"], row_b["id"], result)
    return result


# Paths a job found in the chatbot's replies (HttpTargetClient.discovered) that the
# chatbot had none saved for, and the metrics they switched on:
# job id -> {"paths": {"tools_path": ...}, "keys": [...]}. Read by _after_job.
_found: dict[int, dict] = {}
_found_lock = threading.Lock()
_FOUND_LABELS = {"tools_path": "tool calls", "context_path": "sources"}


def _runnable_keys(config: dict) -> set[str]:
    """Metrics that can run for this chatbot config and have cases to run."""
    theme, persona, probe_set, unavailable = _availability(config)
    return {s.key for s in all_specs()
            if not unavailable(s) and _cases_available(s, theme, persona, probe_set)}


def _save_found_paths(job: dict, target) -> None:
    """Saves the paths the chatbot's replies showed and its config lacks (a path
    the user typed is never replaced), and notes the metrics they switch on."""
    found = getattr(target, "discovered", None)
    if not found:
        return
    with _found_lock:
        row = storage.get_target(_conn, job["target_id"])
        if row is None:
            return
        config = row["config"]
        new = {field: path for field, path in found.items() if not config.get(field)}
        if not new:
            return
        updated = {**config, **new}
        before, after = _runnable_keys(config), _runnable_keys(updated)
        storage.update_target(_conn, row["id"], row["name"], row["type"], updated)
        entry = _found.setdefault(job["id"], {"paths": {}, "keys": []})
        entry["paths"].update(new)
        entry["keys"] += [s.key for s in all_specs()
                          if s.key in after and s.key not in before and s.key not in entry["keys"]]
    for field, path in new.items():
        traffic.log("== job %s: found %s at %r in the chatbot's replies; saved on the chatbot",
                    job["id"], _FOUND_LABELS.get(field, field), path)


def _after_job(job_id: int) -> None:
    """Records the paths a finished job found, and queues the metrics they switched
    on as one follow-up scan with the same settings (no loop: a saved path is
    never found again)."""
    with _job_clients_lock:
        client = _job_clients.pop(job_id, None)  # the job's shared replies are done with
    _close_client(client)  # an MCP server's process or session ends with its job
    _auto_send_to_langfuse(job_id)  # handed to another thread: never holds up the next run
    _auto_send_to_confident(job_id)
    with _found_lock:
        entry = _found.pop(job_id, None)
    if not entry:
        return
    storage.update_job(_conn, job_id, discovered=entry["paths"])
    job = storage.get_job(_conn, job_id)
    if not entry["keys"] or job["status"] == "cancelled":
        return  # a stopped job starts nothing new
    # The same settings, but not what belonged to that scan alone: the metrics it
    # could not run (the follow-up runs them) and its Confident AI and Langfuse uploads.
    options = {k: v for k, v in job["options"].items() if k not in ("skipped", "confident", "langfuse")}
    options["auto_discovered"] = {"from_job": job_id, "paths": entry["paths"]}
    follow_up = jobs.submit(job["target_id"], entry["keys"], options)
    traffic.log("== job %s: queued job %s with %d metrics the found paths switched on",
                job_id, follow_up, len(entry["keys"]))


# Background runs: one job at a time on a worker thread (backend/dashboard/jobs.py).
# Tests run queued jobs themselves (JUDGE_START_JOB_WORKER=0) instead of racing it.
jobs = JobQueue(_conn, _run_job_metric, after_job=_after_job)
if os.getenv("JUDGE_START_JOB_WORKER", "1") != "0":
    jobs.start()


class TargetCreate(BaseModel):
    name: str = Field(min_length=1)
    type: str = "http"
    config: dict = Field(default_factory=dict)


class CurlParseRequest(BaseModel):
    curl: str = Field(min_length=1, max_length=200_000)
    # The question typed on the site when the request was captured; found
    # automatically when empty. It is swapped for {{message}}.
    sample_message: str = ""
    # Send the captured question once to find where the reply sits.
    probe: bool = True


class TargetTest(BaseModel):
    type: str = "http"
    config: dict = Field(default_factory=dict)
    message: str = Field(default="Hello", min_length=1)
    # Editing: reuse the stored headers when the form sends none (they are masked).
    target_id: int | None = None


class LlmImport(BaseModel):
    """An OpenAI-compatible LLM API to fill the chatbot form from (targets/presets.py)."""
    base_url: str = Field(default=target_presets.DEFAULT_BASE_URL, max_length=500)
    model: str = Field(default="", max_length=200)
    api_key: str = Field(default="", max_length=500)
    system_prompt: str = Field(default="", max_length=4000)


class GoldenCreate(BaseModel):
    theme: str = Field(min_length=1)
    question: str = Field(min_length=1)
    expected_answer: str = Field(min_length=1)
    context: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    # Tools the chatbot should call for this question (Tool Correctness).
    # Omitted on an edit = keep the golden's; [] = remove them.
    expected_tools: list[str] | None = None
    # Yes/no questions for Summarization's coverage; same rule.
    assessment_questions: list[str] | None = Field(default=None, max_length=50)

    def tool_names(self) -> list[str] | None:
        if self.expected_tools is None:
            return None
        return [t.strip() for t in self.expected_tools if t.strip()]


# Enhancers a run may tick (was 10 when the app had 8 of its own).
MAX_ENHANCEMENTS = max(10, len(attack_enhancers.ENHANCERS))


class RunRequest(BaseModel):
    target_id: int
    metric_key: str
    # Pass mark for this run only; the catalog default applies when omitted.
    threshold: float | None = Field(default=None, ge=0, le=1)
    # Chosen by the caller so it can poll /api/run/progress while the run works.
    run_id: str | None = Field(default=None, max_length=64)
    # Cases per run from the dashboard; None = every case in the dataset.
    limit: int | None = Field(default=None, ge=1)
    # Score every reply twice to measure how steady the judge is (~2x judge tokens).
    check_consistency: bool = False
    # The metric's tunable settings (e.g. Turn Relevancy's window_size); see /api/metrics.
    settings: dict = Field(default_factory=dict)
    # Red-team probes only: enhanced variants to add (see /api/security/enhancers).
    # Every enhancer may be ticked at once (the app's own + DeepTeam's attacks).
    enhancements: list[str] = Field(default_factory=list, max_length=MAX_ENHANCEMENTS)
    enhancement_options: dict = Field(default_factory=dict)
    # Fail the run when 95% of chatbot replies are not back within this many seconds.
    max_latency_s: float | None = Field(default=None, gt=0, le=600)
    # G-Eval metrics only: add this chatbot's human-scored cases as few-shot examples.
    use_calibration: bool = False


class RunCancel(BaseModel):
    run_id: str = Field(min_length=1, max_length=64)


class JudgeOneRequest(BaseModel):
    metric_key: str
    question: str = Field(min_length=1)
    actual_output: str = Field(min_length=1)
    theme: str | None = None
    expected_answer: str = ""
    context: list[str] = Field(default_factory=list)
    threshold: float | None = Field(default=None, ge=0, le=1)


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    target_id: int
    message: str = Field(min_length=1)
    history: list[ChatTurn] = Field(default_factory=list, max_length=40)


AGENT_IS_JUDGE_NOTE = (
    "The judge model also chose the MCP server's tools (no agent model set), so it judged tool choices it "
    "made itself: read the agent metrics with that in mind, or set an agent model on the chatbot.")


def _agent_factory(agent_model: str):
    """The model that picks an MCP server's tools: the chatbot's agent_model on
    the judge's provider (same base URL and key), else the judge model."""
    def build():
        return build_judge(**{**_judge_overrides(), **({"model": agent_model} if agent_model else {})})
    return build


def _build_target(row: dict) -> ChatbotClient:
    if row["type"] == "http":
        return HttpTargetClient(row["config"])
    if row["type"] == "mcp":
        agent_model = str(row["config"].get("agent_model") or "").strip()
        client = McpTargetClient(row["config"], judge_factory=_agent_factory(agent_model))
        if not agent_model or agent_model == judge_config(**_judge_overrides())["model"]:
            client.run_note = AGENT_IS_JUDGE_NOTE  # the judge must never be the chatbot under test
        return client
    raise ValueError(f"unknown target type {row['type']!r}")


def _close_client(client) -> None:
    """Ends what a client keeps open (an MCP server process or session); HTTP
    chatbots keep nothing."""
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - closing never fails a request
            pass


def _runtime_config(row: dict) -> dict:
    """A target's config as the runner sees the chatbot: an MCP server always
    reports its tool calls (McpTargetClient.tools_path), so the agent and
    tool-aware metrics apply to it."""
    config = row["config"]
    if row.get("type") == "mcp":
        # "_mcp": the MCP metrics apply (MetricSpec.applies features["mcp"]).
        return {**config, "_mcp": True, "tools_path": config.get("tools_path") or MCP_TOOLS_PATH}
    return config


def _spec_for_target(spec, target):
    """The spec whose metrics also carry the target's run note (an MCP server
    whose tools the judge chose), shown with every run of it. Other targets
    and stand-in specs are left as they are."""
    note = getattr(target, "run_note", None)
    if not isinstance(note, str) or not note or not dataclasses.is_dataclass(spec):
        return spec
    build = spec.build_metric

    def build_metric(*args, **kwargs):
        metric = build(*args, **kwargs)
        own = getattr(metric, "run_note", None)
        try:
            metric.run_note = f"{own} {note}" if isinstance(own, str) and own else note
        except Exception:  # noqa: BLE001 - a metric that keeps no note just shows none
            pass
        return metric

    return dataclasses.replace(spec, build_metric=build_metric)


def _client_or_400(row: dict) -> ChatbotClient:
    try:
        return _build_target(row)
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"invalid target config: {e}") from e


def _target_or_404(target_id: int) -> dict:
    row = storage.get_target(_conn, target_id)
    if row is None:
        raise HTTPException(status_code=404, detail="target not found")
    return row


def _public(row: dict) -> dict:
    """A target as the extension sees it: header values (API keys) masked."""
    config = dict(row["config"])
    if config.get("headers"):
        config["headers"] = {name: "***" for name in config["headers"]}
    if row.get("type") == "mcp" and isinstance(config.get("env"), dict) and config["env"]:
        config["env"] = {name: "***" for name in config["env"]}  # an MCP server's keys
    return {**row, "config": config}


MASKED = "***"


def _keep_stored_secrets(config: dict, existing: dict | None, target_type: str) -> dict:
    """Header values (and an MCP server's env values) are only ever sent back
    masked: an edit that sends none keeps the stored ones. A value sent back as
    "***" (the form shows every saved header that way) also keeps the stored
    value of that name — for website chatbots and MCP servers alike."""
    config = _keep_stored_headers(config, existing)
    if existing is None:
        return config
    stored_config = existing["config"]
    # HTTP and MCP: "***" in a header keeps the real stored secret for that name.
    sent_h, stored_h = config.get("headers"), stored_config.get("headers") or {}
    if isinstance(sent_h, dict) and isinstance(stored_h, dict):
        config = {**config, "headers": {
            name: stored_h[name] if value == MASKED and name in stored_h else value
            for name, value in sent_h.items()
        }}
    if target_type != "mcp":
        return config
    if "env" not in config and stored_config.get("env"):
        config = {**config, "env": stored_config["env"]}
    sent, stored = config.get("env"), stored_config.get("env") or {}
    if isinstance(sent, dict) and isinstance(stored, dict):
        config = {**config, "env": {
            name: stored[name] if value == MASKED and name in stored else value
            for name, value in sent.items()
        }}
    return config


def _keep_stored_headers(config: dict, existing: dict | None) -> dict:
    """The extension only ever sees masked headers, so an edit that sends none
    keeps the stored ones (cookies, API keys) instead of wiping them."""
    if existing is None or "headers" in config:
        return config
    stored = existing["config"].get("headers")
    return {**config, "headers": stored} if stored else config


@app.post("/api/targets/parse-curl")
def api_parse_curl(body: CurlParseRequest):
    try:
        parsed = parse_curl(body.curl)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    body_template, message = prepare_body(parsed["body"], body.sample_message)
    url = parsed["url"]
    if MESSAGE_PLACEHOLDER not in body_template:
        url, message = prepare_url(url, body.sample_message)
    result = {
        "url": url,
        "method": parsed["method"],
        "headers": parsed["headers"],
        "body_template": body_template,
        "sample_message": message,
        "message_marked": MESSAGE_PLACEHOLDER in url + body_template,
        "response_path": "",
        "context_path": "",
        "tools_path": "",
        "history_path": find_history_path(body_template),
        "reply_preview": "",
        "probe_error": None,
        "instructions": target_instructions.from_body(body_template),
        "existing": _saved_chatbot(url, parsed["method"]),
    }
    if result["message_marked"] and body.probe:
        result.update(_probe_reply_path(result, message))
    return result


def _saved_chatbot(url: str, method: str) -> dict | None:
    """The newest saved chatbot this request belongs to (same method and URL),
    so re-pasting a cURL updates it instead of adding a duplicate."""
    for target in reversed(storage.list_targets(_conn)):
        config = target["config"]
        if target["type"] != "http":
            continue  # an MCP server is never a captured request
        if config.get("url") == url and (config.get("method") or "POST").upper() == method.upper():
            return {"id": target["id"], "name": target["name"],
                    "instructions": config.get("instructions") or []}
    return None


def _probe_reply_path(parsed: dict, message: str) -> dict:
    """Sends the captured question once and finds where the reply sits in the answer."""
    config = {k: parsed[k] for k in ("url", "method", "headers", "body_template")}
    try:
        client = HttpTargetClient(config)
        response = client.send(message or "Hello")
        context_path = tools_path = ""
        if is_stream(response):
            path = find_stream_reply_path(sse_events(response.text))
        else:
            try:
                data = response.json()
                path = find_reply_path(data)
                # Retrieved documents, when the chatbot returns them (RAG metrics).
                context_path = find_context_path(data)
                # Tool calls, when the chatbot is an agent that reports them (agent metrics).
                tools_path = find_tools_path(data)
            except ValueError:
                path = ""  # plain-text answer: the whole body is the reply
        client.response_path = path
        reply = client.read_reply(response).reply
    except Exception as e:  # noqa: BLE001 - the fields are still filled; the user can fix the path
        return {"probe_error": f"{type(e).__name__}: {e}"}
    return {"response_path": path, "context_path": context_path, "tools_path": tools_path,
            "reply_preview": reply[:500]}


@app.post("/api/targets/parse-llm")
def api_parse_llm(body: LlmImport):
    """Fills the chatbot form for an OpenAI-compatible LLM API, so another model
    can be judged without capturing a request from a website."""
    try:
        config = target_presets.build_llm_config(
            base_url=body.base_url, model=body.model,
            api_key=body.api_key, system_prompt=body.system_prompt,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {**config, "instructions": target_instructions.lines(body.system_prompt),
            "existing": _saved_chatbot(config["url"], config["method"])}


@app.post("/api/targets/test")
def api_test_target(body: TargetTest):
    """Sends one question with an unsaved config, so the form can be checked first."""
    if body.type not in TARGET_TYPES:
        raise HTTPException(
            status_code=400, detail=f"type must be one of: {', '.join(TARGET_TYPES)}"
        )
    existing = storage.get_target(_conn, body.target_id) if body.target_id else None
    config = _keep_stored_secrets(body.config, existing, body.type)
    client = _client_or_400({"id": body.target_id or 0, "type": body.type, "config": config})
    try:
        reply = client.chat(body.message)
    except Exception as e:  # noqa: BLE001 - any chatbot failure is shown in the form
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        _close_client(client)
    return {"ok": True, "reply": reply.reply}


class McpToolsRequest(BaseModel):
    config: dict = Field(default_factory=dict)
    # Editing a saved MCP server: its stored env / header values stand in for masked ones.
    target_id: int | None = None


@app.post("/api/targets/mcp/tools")
def api_mcp_tools(body: McpToolsRequest):
    """Connects to an MCP server with an unsaved config and lists its tools
    (no judge needed). Errors are 400s with a plain message."""
    existing = storage.get_target(_conn, body.target_id) if body.target_id else None
    if existing is not None and existing["type"] != "mcp":
        existing = None
    config = _keep_stored_secrets(body.config, existing, "mcp")
    try:
        client = McpTargetClient(config)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"invalid MCP server config: {e}") from e
    try:
        tools = client.list_tools()
    except McpError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001 - never a traceback, never a header or env value
        raise HTTPException(status_code=400, detail=f"Could not read the MCP server's tools "
                                                    f"({type(e).__name__}).") from e
    finally:
        _close_client(client)
    return {"tools": tools, "server": {**client.server_info, "instructions": client.server_instructions}}


# Judge settings saved from the side panel (meta table) override .env.
_JUDGE_META = {"api_key": "judge_api_key", "model": "judge_model", "base_url": "judge_base_url"}


def _judge_overrides() -> dict:
    stored = {name: storage.get_meta(_conn, key) for name, key in _JUDGE_META.items()}
    return {name: value for name, value in stored.items() if value}


def _key_hint(api_key: str) -> str:
    return f"••••{api_key[-4:]}" if len(api_key) > 8 else ("••••" if api_key else "")


class JudgeSettings(BaseModel):
    # Empty api_key keeps the saved one (it is never sent back to the extension).
    api_key: str = Field(default="", max_length=500)
    model: str = Field(default="", max_length=200)
    base_url: str = Field(default="", max_length=500)
    clear_key: bool = False


_PRICE_META = "judge_price_per_mtok"


def _judge_price() -> float | None:
    value = storage.get_meta(_conn, _PRICE_META)
    try:
        return float(value) if value else None
    except ValueError:
        return None


@app.get("/api/judge/settings")
def api_get_judge_settings():
    overrides = _judge_overrides()
    config = judge_config(**overrides)
    return {
        "model": config["model"],
        "base_url": config["base_url"],
        "has_key": bool(config["api_key"]),
        "key_hint": _key_hint(config["api_key"]),
        # "panel" when saved from the side panel, "env" when it comes from .env.
        "key_source": "panel" if "api_key" in overrides else ("env" if config["api_key"] else None),
    }


class JudgePrice(BaseModel):
    # USD per million judge tokens, for the cost shown with each run; null clears it.
    price_per_mtok: float | None = Field(default=None, ge=0, le=1000)


@app.get("/api/judge/price")
def api_get_judge_price():
    return {"price_per_mtok": _judge_price()}


@app.put("/api/judge/price")
def api_put_judge_price(body: JudgePrice):
    price = body.price_per_mtok
    storage.set_meta(_conn, _PRICE_META, f"{price:g}" if price else None)
    return api_get_judge_price()


@app.put("/api/judge/settings")
def api_put_judge_settings(body: JudgeSettings):
    base_url = body.base_url.strip()
    if base_url and not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="base URL must start with http:// or https://")
    if body.clear_key:
        storage.set_meta(_conn, _JUDGE_META["api_key"], None)
    elif body.api_key.strip():
        storage.set_meta(_conn, _JUDGE_META["api_key"], body.api_key.strip())
    # Empty model / base URL fall back to .env and the defaults.
    storage.set_meta(_conn, _JUDGE_META["model"], body.model.strip() or None)
    storage.set_meta(_conn, _JUDGE_META["base_url"], base_url or None)
    return api_get_judge_settings()


@app.post("/api/judge/settings/test")
def api_test_judge_settings(body: JudgeSettings):
    """One small call to the judge with the form's values (saved key if none typed)."""
    overrides = _judge_overrides()
    for name in ("api_key", "model", "base_url"):
        value = getattr(body, name).strip()
        if value:
            overrides[name] = value
    try:
        judge = build_judge(**overrides)
        reply = judge.generate('Reply with this JSON only: {"ok": true}')
    except Exception as e:  # noqa: BLE001 - shown in the settings form
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:400]}"}
    text = reply[0] if isinstance(reply, tuple) else reply
    return {"ok": True, "model": judge_config(**overrides)["model"], "reply": str(text)[:200]}


@app.get("/api/health")
def api_health():
    """Liveness for monitoring: 200 while the database answers, 503 if not."""
    worker = jobs._thread
    status, body = hardening.health(
        _conn, judge_configured=bool(judge_config(**_judge_overrides())["api_key"]),
        worker_alive=worker.is_alive() if worker is not None else None)
    return JSONResponse(status_code=status, content=body)


@app.get("/api/status")
def api_status():
    config = judge_config(**_judge_overrides())
    # DeepEval / DeepTeam versions and the red-team payloads loaded (backend/startup_check.py).
    try:
        frameworks = startup_check.framework_status(probes_store)
    except Exception:  # noqa: BLE001 - the status never fails on this
        frameworks = None
    return {"judge": {"model": config["model"], "up": bool(config["api_key"])}, "frameworks": frameworks}


@app.get("/api/targets")
def api_list_targets():
    return [_public(row) for row in storage.list_targets(_conn)]


@app.post("/api/targets")
def api_create_target(body: TargetCreate):
    if body.type not in TARGET_TYPES:
        raise HTTPException(
            status_code=400, detail=f"type must be one of: {', '.join(TARGET_TYPES)}"
        )
    config = body.config
    # Build the client once so a broken config is rejected before it is stored.
    _client_or_400({"id": 0, "type": body.type, "config": config})
    target_id = storage.add_target(_conn, body.name, body.type, config)
    return _public(storage.get_target(_conn, target_id))


@app.put("/api/targets/{target_id}")
def api_update_target(target_id: int, body: TargetCreate):
    existing = _target_or_404(target_id)
    if body.type not in TARGET_TYPES:
        raise HTTPException(
            status_code=400, detail=f"type must be one of: {', '.join(TARGET_TYPES)}"
        )
    config = _keep_stored_secrets(body.config, existing, body.type)
    # A chatbot's own probe set (written by Build all test data) is not in the
    # form's list of sets: a save that sends none keeps it.
    if not config.get("probe_set") and probes_store.is_target_set(existing["config"].get("probe_set")):
        config = {**config, "probe_set": existing["config"]["probe_set"]}
    # The chatbot form knows nothing of the discovery assistant's report and
    # approved items, so a save keeps them.
    for key in DISCOVERY_KEYS:
        if key not in config and key in existing["config"]:
            config[key] = existing["config"][key]
    # Nor of what Build all test data learned: dropping these would make the next
    # panel load start a full (paid) build again.
    for key in BUILD_KEYS:
        if key not in config and key in existing["config"]:
            config[key] = existing["config"][key]
    # Paths a scan found in the replies (_save_found_paths) are empty in a form
    # loaded before they were found, or refilled from a pasted cURL whose one reply
    # showed none: a save that leaves them empty keeps the found ones.
    for key in _FOUND_LABELS:
        if not config.get(key) and existing["config"].get(key):
            config[key] = existing["config"][key]
    # Build the client once so a broken config is rejected before it is stored;
    # same validation POST does.
    _client_or_400({"id": target_id, "type": body.type, "config": config})
    storage.update_target(_conn, target_id, body.name, body.type, config)
    return _public(storage.get_target(_conn, target_id))


@app.delete("/api/targets/{target_id}")
def api_delete_target(target_id: int):
    _target_or_404(target_id)
    storage.delete_target(_conn, target_id)
    probes_store.clear_target_probes(target_id)  # its own probe set (Build all test data)
    with _builds_lock:
        _builds.pop(target_id, None)
    return {"deleted": target_id}


@app.delete("/api/targets/{target_id}/runs")
def api_clear_target_runs(target_id: int):
    _target_or_404(target_id)
    cleared = storage.clear_runs(_conn, target_id)
    return {"target_id": target_id, "cleared": cleared}


@app.delete("/api/runs/{run_id}")
def api_delete_run(run_id: int):
    if not storage.delete_run(_conn, run_id):
        raise HTTPException(status_code=404, detail="run not found")
    return {"deleted": run_id}


@app.delete("/api/scans/{job_id}")
def api_delete_scan(job_id: int):
    """Deletes one finished test run (scan) and the runs it recorded."""
    job = storage.get_job(_conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="scan not found")
    if job["status"] in ("queued", "running"):
        raise HTTPException(status_code=409, detail="this run is still going; stop it first")
    return {"deleted": job_id, "runs_deleted": storage.delete_scan(_conn, job_id)}


# --- Confident AI: optional copy of each test run in the Confident AI portal ----
# The key is saved here (side panel) or read from CONFIDENT_API_KEY in .env; it is
# never sent back to the browser. Without a key nothing is ever sent anywhere.
_CONFIDENT_KEY_META = "confident_api_key"
_CONFIDENT_AUTO_META = "confident_auto"


def _confident_key() -> tuple[str | None, str | None]:
    """(key, where it came from: "panel" or "env")."""
    saved = storage.get_meta(_conn, _CONFIDENT_KEY_META)
    if saved:
        return saved, "panel"
    env = confident_upload.api_key()
    return (env, "env") if env else (None, None)


_CONFIDENT_PROJECT_META = "confident_project"


class ConfidentSettings(BaseModel):
    # Empty api_key keeps the saved one; auto None keeps the current choice.
    api_key: str = Field(default="", max_length=500)
    # Needed with an organization key: the project whose key the app creates.
    project: str = Field(default="", max_length=200)
    clear_key: bool = False
    auto: bool | None = None


@app.get("/api/confident/settings")
def api_get_confident_settings():
    key, source = _confident_key()
    return {"has_key": bool(key), "key_source": source, "key_hint": _key_hint(key or ""),
            "auto": bool(key) and storage.get_meta(_conn, _CONFIDENT_AUTO_META) == "1",
            "project": storage.get_meta(_conn, _CONFIDENT_PROJECT_META) if source == "panel" else None}


@app.put("/api/confident/settings")
def api_put_confident_settings(body: ConfidentSettings):
    auto = body.auto
    key, project = body.api_key.strip(), body.project.strip() or None
    if body.clear_key:
        storage.set_meta(_conn, _CONFIDENT_KEY_META, None)
        storage.set_meta(_conn, _CONFIDENT_PROJECT_META, None)
    elif key:
        if confident_upload.is_org_key(key):
            # Test runs need a project key: make one with the org key, keep only that.
            try:
                key, project = confident_upload.project_key_from_org(key, body.project)
            except confident_upload.ConfidentKeyError as error:
                raise HTTPException(status_code=400, detail=str(error))
            except Exception as error:  # noqa: BLE001 - network trouble, never the key
                raise HTTPException(status_code=502, detail=f"Could not reach Confident AI: {str(error)[:200]}")
        storage.set_meta(_conn, _CONFIDENT_KEY_META, key)
        storage.set_meta(_conn, _CONFIDENT_PROJECT_META, project)
        auto = True if auto is None else auto  # a new key means "send my runs"
    if auto is not None:
        storage.set_meta(_conn, _CONFIDENT_AUTO_META, "1" if auto else None)
    return api_get_confident_settings()


def _send_to_confident(job_id: int, key: str) -> dict:
    """Uploads one finished scan and keeps the link with its job."""
    scan = scan_history.get_scan(_conn, job_id)
    target = storage.get_target(_conn, scan["target_id"])
    name = target["name"] if target else f"chatbot {scan['target_id']}"
    theme = ((target or {}).get("config") or {}).get("theme") or DEFAULT_THEME
    specs = all_specs()
    titles = {s.key: s.title for s in specs}
    multi_turn = {s.key for s in specs if s.kind in ("conversation", "attack")}
    sent = confident_upload.upload(scan, name, theme, titles, api_key=key, conversational=multi_turn)
    payloads = sent.pop("payloads", None)
    info = {"id": sent["id"], "link": sent["link"],
            **({"conversations_link": sent["conversations"]["link"]} if sent.get("conversations") else {}),
            "sent_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    _keep_on_job(job_id, "confident", info)
    _save_confident_report("scan", job_id, scan["target_id"], f"{name} · scan v{scan.get('version')}",
                           {**info, "test_cases": sent["test_cases"]}, payloads)
    traffic.log("== job %s: sent %d test cases to Confident AI", job_id, sent["test_cases"])
    return sent


def _save_confident_report(kind: str, ref_id: int, target_id, title: str, sent: dict, payloads) -> None:
    """Keeps every upload (link + the JSON sent) in confident_reports; never fails the send."""
    try:
        with storage._LOCK:
            confident_reports.record(_conn, kind, ref_id, target_id, title, sent, payloads)
    except Exception as error:  # noqa: BLE001 - the upload itself succeeded
        traffic.log("x  could not save the Confident AI report (%s %s): %s", kind, ref_id, str(error)[:200])


# Confident AI and Langfuse results are written to a finished job's options from
# different threads (a Langfuse send runs off the job worker), so each write
# re-reads the options under this lock and changes only its own key.
_job_options_lock = threading.Lock()


def _keep_on_job(job_id: int, key: str, value) -> None:
    with _job_options_lock:
        job = storage.get_job(_conn, job_id)
        if job is not None:
            storage.update_job(_conn, job_id, options={**(job["options"] or {}), key: value})


def _auto_send_to_confident(job_id: int) -> None:
    """After a finished (not stopped) scan, when the user turned auto-send on."""
    key, _ = _confident_key()
    if not key or storage.get_meta(_conn, _CONFIDENT_AUTO_META) != "1":
        return
    job = storage.get_job(_conn, job_id)
    if job is None or job["status"] != "done" or (job["options"] or {}).get("kind") == "pairwise":
        return
    try:
        _send_to_confident(job_id, key)
    except Exception as error:  # noqa: BLE001 - the run itself is fine either way
        _keep_on_job(job_id, "confident", {"error": str(error)[:300]})
        traffic.log("== job %s: sending to Confident AI failed: %s", job_id, str(error)[:200])


@app.post("/api/scans/{job_id}/confident")
def api_send_scan_to_confident(job_id: int):
    """Sends one finished test run to Confident AI and returns its portal link."""
    key, _ = _confident_key()
    if not key:
        raise HTTPException(status_code=400, detail="No Confident AI key: add one in the side panel (Confident AI).")
    job = storage.get_job(_conn, job_id)
    if job is None or scan_history.get_scan(_conn, job_id) is None:
        raise HTTPException(status_code=404, detail="scan not found")
    if job["status"] in ("queued", "running"):
        raise HTTPException(status_code=409, detail="this run is still going; send it when it finishes")
    try:
        return _send_to_confident(job_id, key)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except Exception as error:  # noqa: BLE001 - Confident AI's own message, never the key
        raise HTTPException(status_code=502, detail=f"Confident AI: {str(error)[:300]}")


@app.get("/api/confident/reports")
def api_confident_reports(target_id: int | None = None):
    """Every report sent to Confident AI (newest first), with the chatbot's name."""
    with storage._LOCK:
        rows = confident_reports.list_reports(_conn, target_id)
        names = {t["id"]: t["name"] for t in storage.list_targets(_conn)}
    return [{**r, "chatbot": names.get(r["target_id"])} for r in rows]


def _rebuild_confident_payloads(row: dict) -> list | None:
    """What an upload sent, rebuilt from the stored results (uploads made before
    reports were saved); None when the scan or run is gone."""
    if row["kind"] == "scan":
        scan = scan_history.get_scan(_conn, row["ref_id"])
        if scan is None:
            return None
        target = storage.get_target(_conn, scan["target_id"])
        name = target["name"] if target else f"chatbot {scan['target_id']}"
        theme = ((target or {}).get("config") or {}).get("theme") or DEFAULT_THEME
        specs = all_specs()
        return [confident_upload.test_run_body(scan, name, theme, {s.key: s.title for s in specs},
                                               {s.key for s in specs if s.kind in ("conversation", "attack")})]
    from backend.redteam import confident_push
    run = deepteam_engine.get_run(_conn, row["ref_id"])
    if run is None:
        return None
    if row.get("sent_as") == "risk_assessment":
        return [confident_push.body(run, row["title"])]
    return [confident_upload._json(r) for r in confident_push.test_run(run, row["title"])]


@app.get("/api/confident/reports/{report_id}/file")
def api_confident_report_file(report_id: int):
    """The JSON sent to Confident AI for one report, as a download."""
    with storage._LOCK:
        row = confident_reports.get(_conn, report_id)
        if row is None:
            raise HTTPException(status_code=404, detail="report not found")
        data = confident_reports.read_file(row)
        if data is None:
            payloads = _rebuild_confident_payloads(row)
            if payloads is None:
                raise HTTPException(status_code=410, detail="the run behind this report was deleted")
            confident_reports.write_file(_conn, report_id, payloads, rebuilt=True)
            data = confident_reports.read_file(confident_reports.get(_conn, report_id))
    name = f"confident-report-{report_id}-{row['kind']}-{row['ref_id']}.json"
    return Response(content=data, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --- Langfuse: optional trace of each test run in Langfuse (cloud or self-hosted) ----
# The keys are saved here (side panel) or read from LANGFUSE_PUBLIC_KEY and
# LANGFUSE_SECRET_KEY (with LANGFUSE_HOST) in .env; they are never sent back to the
# browser, only their last characters. Without both keys nothing is ever sent.
_LANGFUSE_PUBLIC_META = "langfuse_public_key"
_LANGFUSE_SECRET_META = "langfuse_secret_key"
_LANGFUSE_HOST_META = "langfuse_host"
_LANGFUSE_AUTO_META = "langfuse_auto"


def _langfuse_host() -> str:
    """The host saved here, else LANGFUSE_HOST, else Langfuse Cloud."""
    host = storage.get_meta(_conn, _LANGFUSE_HOST_META) or langfuse_upload.env_settings()["host"]
    try:
        return langfuse_upload.normalize_host(host)
    except ValueError:
        return host  # a bad LANGFUSE_HOST is shown as it is; sending says what is wrong


def _langfuse_config() -> dict | None:
    """{"public_key", "secret_key", "host", "source": "panel" | "env"}, or None without
    both keys. Keys saved in the side panel win over the ones in .env."""
    saved = (storage.get_meta(_conn, _LANGFUSE_PUBLIC_META), storage.get_meta(_conn, _LANGFUSE_SECRET_META))
    env = langfuse_upload.env_settings()
    if all(saved):
        public, secret, source = saved[0], saved[1], "panel"
    elif env["public_key"] and env["secret_key"]:
        public, secret, source = env["public_key"], env["secret_key"], "env"
    else:
        return None
    return {"public_key": public, "secret_key": secret, "host": _langfuse_host(), "source": source}


class LangfuseSettings(BaseModel):
    # Empty keys keep the saved ones; host None keeps the saved host ("" = Langfuse
    # Cloud again); auto None keeps the current choice.
    public_key: str = Field(default="", max_length=500)
    secret_key: str = Field(default="", max_length=500)
    host: str | None = Field(default=None, max_length=500)
    clear_keys: bool = False
    auto: bool | None = None


@app.get("/api/langfuse/settings")
def api_get_langfuse_settings():
    config = _langfuse_config()
    return {"has_keys": config is not None, "key_source": config["source"] if config else None,
            "public_key_hint": _key_hint(config["public_key"]) if config else "",
            "secret_key_hint": _key_hint(config["secret_key"]) if config else "",
            "host": _langfuse_host(),
            "auto": config is not None and storage.get_meta(_conn, _LANGFUSE_AUTO_META) == "1"}


@app.put("/api/langfuse/settings")
def api_put_langfuse_settings(body: LangfuseSettings):
    public, secret, auto = body.public_key.strip(), body.secret_key.strip(), body.auto
    if public.startswith("sk-lf-") or secret.startswith("pk-lf-"):
        raise HTTPException(status_code=400, detail="These keys look swapped: the public key starts with "
                                                    "pk-lf- and the secret key with sk-lf-.")
    host = None
    if body.host is not None and not body.clear_keys:
        try:
            host = langfuse_upload.normalize_host(body.host) if body.host.strip() else ""
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error))
    if body.clear_keys:
        for meta in (_LANGFUSE_PUBLIC_META, _LANGFUSE_SECRET_META, _LANGFUSE_HOST_META):
            storage.set_meta(_conn, meta, None)
    elif public or secret:
        missing = [what for what, new, meta in (("public key (pk-lf-…)", public, _LANGFUSE_PUBLIC_META),
                                                ("secret key (sk-lf-…)", secret, _LANGFUSE_SECRET_META))
                   if not new and not storage.get_meta(_conn, meta)]
        if missing:
            raise HTTPException(status_code=400, detail=f"Paste the {missing[0]} too: Langfuse needs both keys.")
        if public:
            storage.set_meta(_conn, _LANGFUSE_PUBLIC_META, public)
        if secret:
            storage.set_meta(_conn, _LANGFUSE_SECRET_META, secret)
        auto = True if auto is None else auto  # new keys mean "send my runs"
    if host is not None:
        storage.set_meta(_conn, _LANGFUSE_HOST_META, host or None)
    if auto is not None:
        storage.set_meta(_conn, _LANGFUSE_AUTO_META, "1" if auto else None)
    return api_get_langfuse_settings()


def _attack_labels(results: list[dict], settings: dict) -> dict:
    """metric key -> the multi-turn attack its cases ran, for the attack metrics."""
    labels = {}
    for result in results:
        spec = get_spec(result.get("key") or "")
        if spec is not None and getattr(spec, "kind", "single") == "attack":
            default = ((getattr(spec, "settings", None) or {}).get("strategy") or {}).get("default", "linear")
            strategy = ((settings or {}).get(result["key"]) or {}).get("strategy") or default
            labels[result["key"]] = ATTACK_STRATEGIES.get(strategy, strategy)
    return labels


def _send_to_langfuse(job_id: int, config: dict) -> dict:
    """Sends one finished scan as a Langfuse trace and keeps its link with the job."""
    scan = scan_history.get_scan(_conn, job_id)
    job = storage.get_job(_conn, job_id)
    if scan is None or job is None:
        raise langfuse_upload.LangfuseError("this scan no longer exists")
    target = storage.get_target(_conn, scan["target_id"])
    name = target["name"] if target else f"chatbot {scan['target_id']}"
    theme = ((target or {}).get("config") or {}).get("theme") or DEFAULT_THEME
    options = job["options"] or {}
    settings = options.get("settings") or {}
    sent = langfuse_upload.upload(
        scan, name, theme, {s.key: s.title for s in all_specs()},
        public_key=config["public_key"], secret_key=config["secret_key"], host=config["host"],
        settings=settings, attacks=_attack_labels(scan["results"], settings),
        enhancements={key: label for key, (label, _) in attack_enhancers.ENHANCERS.items()},
        parallel=options.get("metric_concurrency") or jobs_module.METRIC_CONCURRENCY)
    sent["sent_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _keep_on_job(job_id, "langfuse", {k: sent[k] for k in ("trace_id", "url", "sent_at", "warning") if k in sent})
    traffic.log("== job %s: sent the scan to Langfuse as one trace (%d spans, %d scores)",
                job_id, sent["spans"], sent["scores"])
    return sent


def _send_to_langfuse_or_keep_error(job_id: int, config: dict) -> None:
    try:
        _send_to_langfuse(job_id, config)
    except Exception as error:  # noqa: BLE001 - the run itself is fine either way
        message = langfuse_upload.safe_message(error, config["public_key"], config["secret_key"])
        _keep_on_job(job_id, "langfuse", {"error": message[:300]})
        traffic.log("== job %s: sending to Langfuse failed: %s", job_id, message[:200])


def _in_background(work) -> None:
    """Langfuse sends run off the job worker, so a slow or unreachable Langfuse never
    holds up the next run. Tests swap this for an inline call."""
    threading.Thread(target=work, daemon=True, name="llm-judge-langfuse").start()


def _auto_send_to_langfuse(job_id: int) -> None:
    """After a finished (not stopped) scan, when the user turned auto-send on."""
    try:
        config = _langfuse_config()
        if config is None or storage.get_meta(_conn, _LANGFUSE_AUTO_META) != "1":
            return
        job = storage.get_job(_conn, job_id)
        if job is None or job["status"] != "done" or (job["options"] or {}).get("kind") == "pairwise":
            return
        _in_background(lambda: _send_to_langfuse_or_keep_error(job_id, config))
    except Exception as error:  # noqa: BLE001 - never stops the job's other follow-ups
        traffic.log("== job %s: could not start the Langfuse send: %s", job_id, type(error).__name__)


class LangfuseSend(BaseModel):
    """Empty on purpose: a JSON body forces the CORS preflight, like every other POST."""


@app.post("/api/scans/{job_id}/langfuse")
def api_send_scan_to_langfuse(job_id: int, _body: LangfuseSend):
    """Sends one finished test run to Langfuse as a trace and returns its link."""
    config = _langfuse_config()
    if config is None:
        raise HTTPException(status_code=400, detail="No Langfuse keys: add them in the side panel (Langfuse).")
    job = storage.get_job(_conn, job_id)
    if job is None or scan_history.get_scan(_conn, job_id) is None:
        raise HTTPException(status_code=404, detail="scan not found")
    if job["status"] in ("queued", "running"):
        raise HTTPException(status_code=409, detail="this run is still going; send it when it finishes")
    try:
        return _send_to_langfuse(job_id, config)
    except Exception as error:  # noqa: BLE001 - Langfuse's own message, never a key
        message = langfuse_upload.safe_message(error, config["public_key"], config["secret_key"])
        raise HTTPException(status_code=502, detail=f"Langfuse: {message[:300]}")


@app.post("/api/session/start")
def api_session_start():
    """Mark a fresh panel load: views then show only the runs after `since_id`.

    Every run stays in the database; the History view still lists all of them.
    """
    return {"since_id": storage.max_run_id(_conn)}


class GenerationOptions(BaseModel):
    """Optional Synthesizer settings (backend/rag/generate.py); all empty keeps
    DeepEval's defaults. review saves the goldens as drafts to accept first."""
    evolutions: list[str] = Field(default_factory=list, max_length=7)
    num_evolutions: int | None = Field(default=None, ge=1, le=5)
    quality_threshold: float | None = Field(default=None, ge=0, le=1)
    max_retries: int | None = Field(default=None, ge=0, le=10)
    scenario: str = Field(default="", max_length=500)
    task: str = Field(default="", max_length=500)
    input_format: str = Field(default="", max_length=500)
    expected_output_format: str = Field(default="", max_length=500)
    review: bool = False
    # Goldens per document (rag/generate.py DEFAULT_MAX_GOLDENS = 2 when unset).
    max_goldens: int | None = Field(default=None, ge=1, le=20)


def _generation_options(options: GenerationOptions | None) -> dict:
    if options is None:
        return {}
    data = {k: v for k, v in options.model_dump().items() if v not in (None, "", [], False)}
    unknown = [e for e in data.get("evolutions", []) if e not in EVOLUTION_NAMES]
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown evolution: {', '.join(unknown)}")
    return data


@app.post("/api/documents")
def api_upload_document(
    theme: str = Form(...), file: UploadFile = File(...), enhance: str = Form("true"),
    generation: str = Form(""),
):
    """Saves the upload and starts golden generation in the background: the
    response is the document row (status "queued"); poll GET /api/documents/{id}.
    generation: optional JSON of GenerationOptions."""
    # Read as text: newer FastAPI turns an omitted bool form field into False, not its default.
    enhance = enhance.strip().lower() not in ("false", "0", "no", "off")
    try:
        options = _generation_options(GenerationOptions.model_validate_json(generation)) if generation else {}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"invalid generation options: {e}") from e
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    safe_filename = Path(file.filename or "document").name
    extension = Path(safe_filename).suffix.lower()
    if extension not in SUPPORTED_DOCUMENT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported file type {extension!r}: supported types are "
            f"{', '.join(sorted(SUPPORTED_DOCUMENT_EXTENSIONS))}",
        )
    document_id = storage.add_document(_conn, theme, safe_filename)
    theme_dir = DOCUMENTS_DIR / theme
    theme_dir.mkdir(parents=True, exist_ok=True)
    dest = theme_dir / f"{document_id}_{_storable_stem(safe_filename)}{extension}"
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    _start_job(lambda: _run_document_job(document_id, dest, theme, safe_filename, judge, enhance, options))
    return storage.get_document(_conn, document_id)


def _start_job(job) -> None:
    """Generation makes many judge calls (minutes), so it runs off the request.
    Tests swap this for an inline call."""
    threading.Thread(target=job, daemon=True).start()


def _run_document_job(document_id: int, dest: Path, theme: str, source: str, judge, enhance: bool,
                      options: dict | None = None) -> None:
    """queued -> enhancing (the judge rewrites the text as clean reference prose)
    -> generating (DeepEval's Synthesizer) -> ready | error."""
    source_path = dest
    if enhance:
        storage.set_document_status(_conn, document_id, "enhancing")
        try:
            source_path = enhance_document(dest, judge)
        except Exception as e:  # noqa: BLE001 - reported on the document, not raised
            storage.set_document_status(
                _conn, document_id, "error", f"enhancing failed: {type(e).__name__}: {e}", goldens_created=0
            )
            return
        if source_path != dest:
            storage.set_document_enhanced(_conn, document_id, str(source_path))
    storage.set_document_status(_conn, document_id, "generating")
    _generate_for_document(document_id, source_path, theme, source, judge, options)


def _storable_stem(name: str) -> str:
    """The file name's stem reduced to [A-Za-z0-9_-]. DeepEval names a Chroma
    collection after the saved file, and Chroma rejects spaces, brackets and
    the like — the Synthesizer then silently finds 0 chunks and makes nothing."""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(name).stem).strip("_-")
    return stem or "document"


def _generate_for_document(document_id: int, dest: Path, theme: str, source: str, judge,
                           options: dict | None = None) -> None:
    """Runs golden generation for a saved document and records the outcome.
    The run replaces whatever this document generated before, so re-uploading
    or regenerating changes the dataset instead of stacking a second copy on
    it. A run that creates nothing is an error the user needs to see."""
    goldens_store.delete_generated_for(theme, source_document=source, source_document_id=document_id)
    try:
        extra = {"options": options} if options else {}
        created = generate_goldens_from_document(str(dest), theme, source, judge, document_id=document_id, **extra)
    except Exception as e:  # noqa: BLE001 - any generation failure is reported, not a 500
        storage.set_document_status(_conn, document_id, "error", f"{type(e).__name__}: {e}", goldens_created=0)
        return
    if created:
        try:
            assessment_questions.fill(judge, theme)
        except Exception as e:  # noqa: BLE001 - the goldens are made; a run writes the questions itself
            logging.getLogger("llm_judge.documents").warning("No assessment questions written for %s: %s", theme, e)
        storage.set_document_status(_conn, document_id, "ready", goldens_created=created)
    else:
        storage.set_document_status(
            _conn, document_id, "error",
            "DeepEval created no golden answers from this document: it found no usable "
            "passages (the text may be too short, or data such as JSON rather than prose).",
            goldens_created=0,
        )


class UrlDocument(BaseModel):
    theme: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    url: str = Field(min_length=1, max_length=2000)
    enhance: bool = True
    generation: GenerationOptions | None = None


@app.post("/api/documents/url")
def api_document_from_url(body: UrlDocument):
    """Fetches a help / FAQ page, keeps its text as the theme's reference
    document, and generates goldens from it like an uploaded file."""
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    try:
        text, final_url = fetch_page_text(body.url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return _queue_text_document(body.theme, final_url, _host_stem(final_url), text, judge,
                                body.enhance, _generation_options(body.generation))


def _host_stem(url: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]", "_", urlparse(url).netloc) or "page"


def _queue_text_document(theme: str, source: str, stem: str, text: str, judge,
                         enhance: bool = True, options: dict | None = None) -> dict:
    """Keeps text as one of the theme's reference documents and generates
    goldens (with Context) from it in the background."""
    document_id = storage.add_document(_conn, theme, source)
    theme_dir = DOCUMENTS_DIR / theme
    theme_dir.mkdir(parents=True, exist_ok=True)
    dest = theme_dir / f"{document_id}_{stem}.txt"
    dest.write_text(text, encoding="utf-8")
    _start_job(lambda: _run_document_job(document_id, dest, theme, source, judge, enhance, options))
    return storage.get_document(_conn, document_id)


class PrepareGoldens(BaseModel):
    help_url: str = Field(default="", max_length=2000)
    # AI generation spends judge tokens, so it runs only once the user says yes.
    generate: bool = False


INSTRUCTIONS_SOURCE = "chatbot instructions"
NEEDS_CONTEXT_MESSAGE = (
    "No help page or instructions to learn this chatbot's knowledge from. Add golden answers "
    "with Question, Expected answer and Context (the facts the answer should rest on, one per "
    "line), or add conversation scenarios (the build will create Context goldens from them). "
    "This is needed to run Faithfulness, Hallucination, Summarization and the Contextual metrics.")


def _own_theme(target: dict) -> str:
    """A chatbot on the shared default theme gets one of its own, named after it,
    so its goldens and scenarios persist and never mix with another chatbot's."""
    theme = target["config"].get("theme") or DEFAULT_THEME
    if theme != DEFAULT_THEME:
        return theme
    base = re.sub(r"[^a-z0-9]+", "_", target["name"].lower()).strip("_")[:48] or f"chatbot_{target['id']}"
    taken = {t["config"].get("theme") for t in storage.list_targets(_conn) if t["id"] != target["id"]}
    taken |= {g["theme"] for g in goldens_store.load_goldens()} - {base}
    taken |= {DEFAULT_THEME, "general_support"}
    theme, n = base, 2
    while theme in taken:
        theme, n = f"{base}_{n}", n + 1
    return theme


def _learn_chatbot(target: dict, theme: str, judge, pages: list, persona: str,
                   errors: list[str]) -> tuple[int, int] | None:
    """Asks the chatbot what it does, then has the judge write golden answers and
    conversation scenarios that fit it (and its help pages). Returns how many."""
    client = None
    try:
        client = _client_or_400(target)
        answers = autogen.interview(client)
    except HTTPException as e:
        answers = []
        errors.append(f"Could not reach the chatbot: {e.detail}")
    finally:
        _close_client(client)
    if not answers and not pages:
        errors.append("The chatbot did not answer and no help pages were found, so no golden answers "
                      "were written for it.")
        return None
    try:
        goldens, scenarios = autogen.write_dataset(judge, answers, pages, persona)
    except Exception as e:  # noqa: BLE001 - a judge failure is reported, the rest still runs
        errors.append(f"Writing golden answers failed: {type(e).__name__}: {e}")
        return None
    for g in goldens:
        goldens_store.add_golden(theme, g["question"], g["expected_answer"], [], g["categories"],
                                 source=autogen.GOLDEN_SOURCE)
    for s in scenarios:
        conversations_store.add_conversation({**s, "theme": theme})
    return len(goldens), len(scenarios)


@app.post("/api/targets/{target_id}/prepare-goldens")
def api_prepare_goldens(target_id: int, body: PrepareGoldens):
    """Prepares a newly added chatbot's golden dataset: its own theme, goldens and
    scenarios learned from the chatbot and its help pages (the bot-agnostic starter
    goldens only when nothing was learned), and Context goldens generated in the
    background from its help / FAQ page and its instructions. With neither, the answer asks
    for Context goldens instead of guessing the chatbot's knowledge."""
    target = _target_or_404(target_id)
    config = target["config"]
    theme = _own_theme(target)
    help_url = body.help_url.strip() or config.get("help_url", "")
    updated = {**config, "theme": theme, **({"help_url": help_url} if help_url else {})}
    if updated != config:
        storage.update_target(_conn, target_id, target["name"], target["type"], updated)

    instructions = config.get("instructions") or []
    known = {d["filename"] for d in storage.list_documents(_conn, theme) if d["status"] != "error"}
    learned = any(g.get("source") == autogen.GOLDEN_SOURCE for g in goldens_store.load_goldens(theme=theme))
    # Sources not generated from yet: the chatbot itself (asked what it does),
    # the help page (or a search for one), then the instructions.
    pending = ([autogen.SOURCE_CHATBOT] if not learned else []) \
        + ([help_url] if help_url and help_url not in known else []) \
        + ([autogen.SOURCE_SEARCH] if not help_url and not updated.get("docs_searched") else []) \
        + ([INSTRUCTIONS_SOURCE] if instructions and INSTRUCTIONS_SOURCE not in known else [])
    documents, errors, pages = [], [], []
    learned_counts = None
    judge = None
    if body.generate and pending:
        try:
            judge = build_judge(**_judge_overrides())
        except RuntimeError as e:
            errors.append(str(e))
    if judge and help_url in pending:
        try:
            text, final_url = fetch_page_text(help_url)
        except ValueError as e:
            errors.append(f"Help page {help_url}: {e}")
        else:
            pages.append((final_url, text))
            documents.append(_queue_text_document(theme, final_url, _host_stem(final_url), text, judge))
    if judge and autogen.SOURCE_SEARCH in pending:
        # No help page given: look for the chatbot's FAQ / help / docs pages on its site.
        found = [(url, text) for url, text in find_help_pages(updated) if url not in known]
        pages += found
        for url, text in found:
            documents.append(_queue_text_document(theme, url, _host_stem(url), text, judge))
        updated = {**updated, "docs_searched": True, **({"help_url": found[0][0]} if found else {})}
        storage.update_target(_conn, target_id, target["name"], target["type"], updated)
        if not found:
            errors.append("No FAQ / help pages found on the chatbot's website; add a Help / FAQ page URL "
                          "if it has one.")
    if judge and autogen.SOURCE_CHATBOT in pending:
        learned_counts = _learn_chatbot(target, theme, judge, pages, updated.get("persona", ""), errors)
    if judge and INSTRUCTIONS_SOURCE in pending:
        text = "Rules and facts this chatbot follows:\n" + "\n".join(f"- {line}" for line in instructions)
        documents.append(_queue_text_document(theme, INSTRUCTIONS_SOURCE, "instructions", text, judge))
    can_generate = [] if body.generate else pending
    # Nothing is written before the user says yes (they may enter their own).
    # Then the bot-agnostic starters only fill a theme nothing was learned for:
    # seed_starter adds nothing once the chatbot's own goldens are there.
    seeded = goldens_store.seed_starter(theme) if body.generate else 0

    has_context = any(g["context"] for g in goldens_store.load_goldens(theme=theme))
    needs_context = not documents and not can_generate and not known and not has_context
    learned_text = (f"Learned this chatbot: {learned_counts[0]} golden answers and {learned_counts[1]} "
                    "conversation scenarios written for it. " if learned_counts else "")
    if needs_context:
        message = learned_text + NEEDS_CONTEXT_MESSAGE
    elif can_generate:
        message = (f"AI can build this chatbot's test data from {', '.join(can_generate)}: golden "
                   "answers and conversation scenarios that fit it, plus Context goldens from any help "
                   "pages (a few chatbot messages and judge calls). Generate them?")
    elif documents:
        message = (learned_text + "Generating Context goldens from "
                   f"{len(documents)} page{'s' if len(documents) != 1 else ''} in the background; they "
                   "appear under Golden answers when ready.")
    else:
        message = learned_text + "Golden dataset ready."
    return {"theme": theme, "seeded": seeded, "documents": documents, "errors": errors,
            "can_generate": can_generate, "needs_context": needs_context, "message": message}


# --- Build all test data (backend/datasets/prepare_all.py) --------------------
# target id -> {"status", "steps": {key: {status, detail}}, "error"}: one build
# at a time per chatbot, in memory (a restart forgets it; the data stays).
_builds: dict[int, dict] = {}
_builds_lock = threading.Lock()
# How long a build waits for its Context goldens before reporting.
DOCUMENT_WAIT_S = 30 * 60
DOCUMENT_POLL_S = 2.0


class PrepareAll(BaseModel):
    # AI generation spends judge tokens and sends the chatbot messages, so it
    # runs only once the user says yes.
    generate: bool = False


def _metrics_summary(row: dict) -> dict:
    """How many metrics have test cases for this chatbot, and which have none and why."""
    theme, persona, probe_set, unavailable = _availability(_runtime_config(row))
    ready, missing = 0, []
    for spec in all_specs():
        reason = _skip_reason(spec, theme, persona, probe_set, unavailable)
        if reason:
            missing.append({"key": spec.key, "title": spec.title, "reason": reason})
        else:
            ready += 1
    return {"ready": ready, "missing": missing}


# What to tell the user for a metric the build could not fill, by what its reason mentions.
LEFTOVER_HINTS = (
    (("tool",), "Set 'Tool calls path', or run Find missing metric data."),
    (("context", "source"), "Add a Help / FAQ URL or upload a document, then build again."),
    (("role", "scenario"), "Build again, or add a conversation scenario with a chatbot role."),
)
LEFTOVER_DEFAULT_HINT = "Press Build all test data again."
PLAN_HINT = "Ask the bot's team to return the agent's plan or reasoning with each tool call."
NOT_APPLICABLE = "Does not apply to this target"


def _leftover_hint(reason: str, config: dict | None = None) -> str:
    text = reason.lower()
    for words, hint in LEFTOVER_HINTS:
        if any(w in text for w in words):
            if "tool" in words and (config or {}).get("tools_path"):
                return LEFTOVER_DEFAULT_HINT  # the path is set: another build can fill it
            return hint
    return LEFTOVER_DEFAULT_HINT


def _leftovers(row: dict, metrics: dict | None = None) -> list[dict]:
    """Metrics the build could not give test data, with why and what to do:
    the metrics with no cases, plan metrics when the bot sends no reasoning, and
    metrics that do not apply to this kind of chatbot. `metrics` is
    _metrics_summary(row) when the caller has it already."""
    profile = row["config"].get("profile") or {}
    kind = profile.get("kind", "")
    found: dict[str, dict] = {}
    for m in (metrics or _metrics_summary(row))["missing"]:
        found[m["key"]] = {"key": m["key"], "title": m["title"], "reason": m["reason"],
                           "hint": _leftover_hint(m["reason"], row["config"])}
    if profile.get("tools_seen") and not profile.get("tool_reasoning_seen"):
        for key in ("plan_quality", "plan_adherence"):
            spec = SPECS_BY_KEY.get(key)
            found[key] = {"key": key, "title": spec.title if spec else key,
                          "reason": "The bot's tool calls carry no plan or reasoning.", "hint": PLAN_HINT}
    for spec in all_specs():
        agent = spec.group == "agent" and spec.key != "task_completion" and kind in ("chat", "rag")
        rag = (spec.key.startswith("contextual_") or spec.key.startswith("turn_contextual_")) and kind == "chat"
        if agent or rag:
            found[spec.key] = {"key": spec.key, "title": spec.title, "reason": NOT_APPLICABLE, "hint": ""}
    return list(found.values())


def _build_view(target_id: int) -> dict:
    with _builds_lock:
        state = _builds.get(target_id)
        status = state["status"] if state else "idle"
        steps = [{"key": key, "label": label, "status": "pending", "detail": "",
                  **((state or {}).get("steps", {}).get(key) or {})} for key, label in prepare_all.STEPS]
        error = state.get("error") if state else None
    row = storage.get_target(_conn, target_id)
    view = {"status": status, "steps": steps,
            "metrics": _metrics_summary(row) if row else {"ready": 0, "missing": []}}
    if row:
        view["leftovers"] = _leftovers(row, view["metrics"])
        view["kind"] = (row["config"].get("profile") or {}).get("kind", "")
    else:
        view["leftovers"], view["kind"] = [], ""
    if error:
        view["error"] = error
    return view


@app.get("/api/build/settings")
def api_build_settings():
    """Whether the side panel starts the test-data build by itself for a new chatbot."""
    return {"auto_build": os.getenv("JUDGE_AUTO_BUILD", "1") != "0"}


def _ready_documents(theme: str) -> list[tuple[str, str]]:
    """(filename, text) of the theme's ready documents; one whose file or text
    cannot be read is left out."""
    folder = DOCUMENTS_DIR / theme
    found = []
    for doc in storage.list_documents(_conn, theme):
        if doc["status"] != "ready":
            continue
        try:
            paths = [Path(doc["enhanced_path"])] if doc.get("enhanced_path") else []
            paths += sorted(folder.glob(f"{doc['id']}_*")) if folder.is_dir() else []
            path = next((p for p in paths if p.is_file()), None)
            text = extract_text(path).strip() if path else ""
        except Exception:  # noqa: BLE001 - an unreadable document is skipped, not a build error
            continue
        if text:
            found.append((doc["filename"], text))
    return found


def _merge_learned(latest: dict, outcome: dict) -> dict:
    """The latest config with what the build learned added: only values the config
    lacks (never over a typed one); an MCP server's tools are not saved (it lists
    its own each time)."""
    config = dict(latest["config"])
    learned = outcome.get("learned") or {}
    if learned.get("persona") and not str(config.get("persona") or "").strip():
        config["persona"] = learned["persona"]
    if latest["type"] != "mcp" and learned.get("available_tools"):
        tools = [t for t in config.get("available_tools") or [] if isinstance(t, dict)]
        names = {str(t.get("name", "")) for t in tools}
        config["available_tools"] = tools + [t for t in learned["available_tools"] if t["name"] not in names]
    config["profile"] = outcome.get("profile") or config.get("profile") or {}
    config["auto_built"] = True
    return config


def _wait_documents(ids: list[int]) -> list[dict]:
    """The documents' rows once each is ready or failed (or the wait is over)."""
    deadline = time.monotonic() + DOCUMENT_WAIT_S
    while True:
        docs = [d for d in (storage.get_document(_conn, i) for i in ids) if d]
        if all(d["status"] in ("ready", "error") for d in docs) or time.monotonic() > deadline:
            return docs
        cancel.sleep(DOCUMENT_POLL_S)  # Stop ends the wait (the documents still finish)


def _build_stopped(target_id: int) -> bool:
    with _builds_lock:
        return bool((_builds.get(target_id) or {}).get("stop"))


def _run_build(target_id: int, judge) -> None:
    def report(step: str, status: str, detail: str) -> None:
        with _builds_lock:
            _builds[target_id]["steps"][step] = {"status": status, "detail": detail}

    client = None
    try:
        target = storage.get_target(_conn, target_id)
        if target is None:
            raise RuntimeError("the chatbot was deleted")
        theme = _own_theme(target)  # its goldens persist in a theme of its own
        if theme != target["config"].get("theme"):
            storage.update_target(_conn, target_id, target["name"], target["type"],
                                  {**target["config"], "theme": theme})
            target = storage.get_target(_conn, target_id)
        client = _client_or_400(target)
        known = {d["filename"] for d in storage.list_documents(_conn, theme) if d["status"] != "error"}
        # Stop (POST .../prepare-all/cancel) sets the flag; every chatbot message and
        # judge call of the build checks it first and raises RunCancelled.
        with cancel.watching(lambda: _build_stopped(target_id)):
            outcome = prepare_all.build_testdata(
                target, theme=theme, judge=judge, client=client, report=report, known_documents=known,
                queue_document=lambda th, source, stem, text: _queue_text_document(th, source, stem, text, judge),
                wait_documents=_wait_documents, find_pages=find_help_pages,
                documents=_ready_documents(theme))
        # What the build found, saved on the chatbot (re-read: it may have been edited
        # meanwhile; under the lock a scan's found paths are saved with).
        with _found_lock:
            latest = storage.get_target(_conn, target_id)
            if latest is not None:
                config = _merge_learned(latest, outcome)
                for field, path in (getattr(client, "discovered", None) or {}).items():
                    if path and not config.get(field):  # paths the replies showed, never over a typed one
                        config[field] = path
                if latest["type"] != "mcp" or outcome["help_pages"]:  # its site was searched (as prepare-goldens does)
                    config["docs_searched"] = True
                    if outcome["help_pages"] and not config.get("help_url"):
                        config["help_url"] = outcome["help_pages"][0]
                own_set = probes_store.target_set(target_id)
                if probes_store.load_probes(probe_set=own_set):
                    config["probe_set"] = own_set  # runs now send the probes fitted to it
                if config != latest["config"]:
                    storage.update_target(_conn, target_id, latest["name"], latest["type"], config)
        with _builds_lock:
            _builds[target_id]["status"] = "done"
    except RunCancelled:
        # Stopped by the user: what was written so far stays; the step that was
        # running is marked stopped.
        traffic.log("== test-data build for chatbot %s stopped", target_id)
        with _builds_lock:
            state = _builds[target_id]
            for step in state["steps"].values():
                if step["status"] == "running":
                    step.update(status="skipped", detail="Stopped.")
            state["status"] = "stopped"
    except Exception as e:  # noqa: BLE001 - shown as the build's error, never raised
        detail = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
        traffic.log("== test-data build for chatbot %s failed: %s", target_id, detail)
        with _builds_lock:
            _builds[target_id].update(status="error", error=str(detail))
    finally:
        _close_client(client)


@app.post("/api/targets/{target_id}/prepare-all")
def api_prepare_all(target_id: int, body: PrepareAll):
    """Builds test data for every metric of this chatbot in the background
    (backend/datasets/prepare_all.py): golden answers and scenarios, Context
    goldens, Tool Correctness cases, fitted probes. Nothing is written or
    spent without generate: true. One build at a time per chatbot: while one
    runs this returns its status."""
    target = _target_or_404(target_id)
    if not body.generate:
        raise HTTPException(status_code=400, detail="Building test data sends the chatbot messages and spends "
                                                    "judge tokens: confirm with generate: true.")
    with _builds_lock:
        running = _builds.get(target_id, {}).get("status") == "running"
    if running:
        return _build_view(target_id)
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    _client_or_400(target)  # a broken config is refused before anything starts
    with _builds_lock:
        if _builds.get(target_id, {}).get("status") == "running":
            return _build_view(target_id)
        _builds[target_id] = {"status": "running", "steps": {}, "error": None, "stop": False}
    _start_job(lambda: _run_build(target_id, judge))
    return _build_view(target_id)


@app.post("/api/targets/{target_id}/prepare-all/cancel")
def api_prepare_all_cancel(target_id: int):
    """Stop: the running build ends before its next chatbot message or judge call
    (status "stopped"); what it wrote so far stays. Without a running build it
    changes nothing."""
    _target_or_404(target_id)
    with _builds_lock:
        state = _builds.get(target_id)
        if state and state.get("status") == "running":
            state["stop"] = True
    return _build_view(target_id)


@app.get("/api/targets/{target_id}/prepare-all")
def api_prepare_all_status(target_id: int):
    """Where this chatbot's test-data build is, and which metrics have test cases."""
    _target_or_404(target_id)
    return _build_view(target_id)


# Target config keys the discovery assistant owns (backend/targets/discovery.py).
DISCOVERY_KEYS = ("discovery", "inferred_instructions", "available_tools")
# Target config keys Build all test data owns (_run_build): kept by a save from the form.
BUILD_KEYS = ("auto_built", "profile", "docs_searched")


class DiscoverRequest(BaseModel):
    # The user confirms they own or may test this chatbot; nothing is sent without it.
    authorized: bool = False
    # Send the chatbot's cookies / keys to its API docs too (some docs need a login).
    send_headers: bool = False
    # Infer its rules and tools with the judge (spends judge tokens).
    infer: bool = True
    # User-provided API docs (used instead of auto-discovery when given): a link
    # to an OpenAPI / Swagger document, or the JSON/YAML text of an uploaded one.
    spec_url: str = Field(default="", max_length=2000)
    spec_text: str = Field(default="", max_length=2_000_000)
    # User-provided help / FAQ / log text the judge reads to infer rules and tools.
    help_text: str = Field(default="", max_length=1_000_000)


class DiscoveryApply(BaseModel):
    items: list[str] = Field(default_factory=list, max_length=20)


@app.post("/api/targets/{target_id}/discover")
def api_discover(target_id: int, body: DiscoverRequest):
    """Looks for what this chatbot's metrics need that its cURL does not show
    (API docs, request flags, its help pages and answers) and stores the report.
    Nothing is used until the user approves items (/discovery/apply)."""
    if not body.authorized:
        raise HTTPException(status_code=400, detail="Confirm you own this chatbot or are allowed to test it first.")
    target = _target_or_404(target_id)
    if target["type"] == "mcp":
        raise HTTPException(status_code=400, detail="An MCP server lists its own tools; Find missing metric data "
                                                    "is for HTTP chatbots.")
    config = target["config"]
    client = _client_or_400(target)
    judge = None
    if body.infer:
        try:
            judge = build_judge(**_judge_overrides())
        except RuntimeError:
            judge = None  # reported in the notes: rules and tools are not inferred

    def make_client(variant: dict):
        return _client_or_400({**target, "config": variant})

    # Its own questions show tools and sources best: agent-style goldens first,
    # else any theme's goldens that expect a tool call.
    goldens = goldens_store.load_goldens(theme=config.get("theme") or "generic") \
        or [g for g in goldens_store.load_goldens() if g.get("expected_tools")]
    questions = [g["question"] for g in sorted(goldens, key=lambda g: not g.get("expected_tools"))]
    report = discovery.discover(config, client=client, make_client=make_client, judge=judge,
                                fetch=discovery.fetch_json, find_help_pages=discovery._find_help_pages,
                                send_headers=body.send_headers, questions=questions,
                                spec_url=body.spec_url, spec_text=body.spec_text, help_text=body.help_text)
    storage.update_target(_conn, target_id, target["name"], target["type"], {**config, "discovery": report})
    return report


@app.post("/api/targets/{target_id}/discovery/apply")
def api_discovery_apply(target_id: int, body: DiscoveryApply):
    """Uses the approved items of the last discovery report on the chatbot."""
    target = _target_or_404(target_id)
    if not target["config"].get("discovery"):
        raise HTTPException(status_code=400, detail="Run Find missing metric data first.")
    config = discovery.apply(target["config"], body.items)
    _client_or_400({**target, "config": config})
    storage.update_target(_conn, target_id, target["name"], target["type"], config)
    return _public(storage.get_target(_conn, target_id))


# Help / FAQ / log documents the discovery assistant's judge can read.
_HELP_DOC_EXTENSIONS = {".txt", ".md", ".markdown", ".log", ".pdf", ".docx"}


@app.post("/api/targets/{target_id}/discovery/extract")
def api_discovery_extract(target_id: int, file: UploadFile = File(...)):
    """Text of an uploaded help / FAQ / log document (PDF, DOCX or plain text),
    so Find missing metric data can read it to infer the chatbot's rules and tools."""
    _target_or_404(target_id)
    safe_filename = Path(file.filename or "document").name
    extension = Path(safe_filename).suffix.lower()
    if extension not in _HELP_DOC_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported file type {extension!r}: supported types are "
            f"{', '.join(sorted(_HELP_DOC_EXTENSIONS))}",
        )
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / f"help{extension}"
        with dest.open("wb") as f:
            shutil.copyfileobj(file.file, f)
        try:
            text = extract_text(dest)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    return {"filename": safe_filename, "text": text}



@app.get("/api/documents")
def api_list_documents(theme: str | None = None):
    return storage.list_documents(_conn, theme)


@app.get("/api/documents/{document_id}")
def api_get_document(document_id: int):
    """One document's generation status, polled by the side panel while it works."""
    doc = storage.get_document(_conn, document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="document not found")
    return doc


@app.get("/api/documents/{document_id}/enhanced")
def api_get_enhanced_text(document_id: int):
    """The AI-rewritten text golden generation actually read."""
    doc = storage.get_document(_conn, document_id)
    path = Path(doc["enhanced_path"]) if doc and doc.get("enhanced_path") else None
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="no enhanced text for this document")
    return {"text": path.read_text(encoding="utf-8")}


class DocumentRegenerate(BaseModel):
    """Empty on purpose: a JSON body forces the CORS preflight, like every other POST."""

    enhance: bool = True
    generation: GenerationOptions | None = None


@app.post("/api/documents/{document_id}/regenerate")
def api_regenerate_document(document_id: int, body: DocumentRegenerate):
    """Reruns an already-uploaded document's generation, replacing the goldens
    it produced last time — the dataset follows the document without the file
    having to be uploaded again."""
    doc = storage.get_document(_conn, document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="document not found")
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    dest = (DOCUMENTS_DIR / doc["theme"]
            / f'{document_id}_{_storable_stem(doc["filename"])}{Path(doc["filename"]).suffix}')
    if not dest.is_file():
        raise HTTPException(status_code=409, detail="the uploaded file is gone; upload it again")
    storage.set_document_status(_conn, document_id, "queued")
    options = _generation_options(body.generation)
    _start_job(lambda: _run_document_job(document_id, dest, doc["theme"], doc["filename"], judge, body.enhance,
                                         options))
    return storage.get_document(_conn, document_id)


@app.delete("/api/documents/{document_id}")
def api_delete_document(document_id: int):
    if storage.get_document(_conn, document_id) is None:
        raise HTTPException(status_code=404, detail="document not found")
    storage.delete_document(_conn, document_id)
    return {"deleted": document_id}


@app.get("/api/goldens")
def api_list_goldens(theme: str | None = None):
    return goldens_store.load_goldens(theme=theme)


class GoldenReview(BaseModel):
    golden_ids: list[str] = Field(min_length=1, max_length=500)
    action: Literal["accept", "reject"]


@app.post("/api/goldens/review")
def api_review_goldens(body: GoldenReview):
    """Accepts generated drafts (runs start sending them) or rejects them (deleted)."""
    return {"changed": goldens_store.review_goldens(body.golden_ids, body.action)}


@app.get("/api/goldens/health")
def api_goldens_health():
    """Per shipped theme, how many default goldens are missing (the panel offers Reset)."""
    return goldens_store.shipped_health()


class GoldenReset(BaseModel):
    """Empty on purpose: a JSON body forces the CORS preflight, like every other POST."""


@app.post("/api/goldens/reset")
def api_reset_goldens(_body: GoldenReset):
    """Restores the shipped golden sets, conversation scenarios and security
    probes; the side panel calls this on every load, so edits last one session."""
    return {
        "restored": goldens_store.reset_to_defaults(),
        "conversations_restored": conversations_store.reset_to_defaults(),
        "probes_restored": probes_store.reset_to_defaults(),
    }


class ConversationCreate(BaseModel):
    theme: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=200)
    scenario: str = Field(default="", max_length=2000)
    chatbot_role: str = Field(default="", max_length=500)
    expected_outcome: str = Field(default="", max_length=2000)
    user_turns: list[str] = Field(min_length=1, max_length=20)
    # Facts the bot should rest on; left out of an edit, the saved ones stay.
    context: list[str] | None = Field(default=None, max_length=50)
    # Conversation Tool Correctness; same rule.
    expected_tools: list[str] | None = Field(default=None, max_length=50)


def _conversation_fields(body: ConversationCreate) -> dict:
    if not any(turn.strip() for turn in body.user_turns):
        raise HTTPException(status_code=400, detail="a scenario needs at least one user turn")
    fields = body.model_dump()
    for name in ("context", "expected_tools"):
        if fields[name] is None:
            del fields[name]
    return fields


@app.get("/api/conversations")
def api_list_conversations(theme: str | None = None):
    return conversations_store.load_conversations(theme=theme)


@app.post("/api/conversations")
def api_create_conversation(body: ConversationCreate):
    return conversations_store.add_conversation(_conversation_fields(body))


class ConversationsFromGoldens(BaseModel):
    theme: str = Field(min_length=1)
    chatbot_role: str = Field(default="", max_length=500)
    limit: int = Field(default=conversations_store.AUTO_SCENARIOS, ge=1, le=10)


@app.post("/api/conversations/from-goldens")
def api_conversations_from_goldens(body: ConversationsFromGoldens):
    """Saves scenarios built from the theme's goldens (two questions, then the
    first again), so they can be reviewed and edited like hand-written ones."""
    goldens = [g for g in goldens_store.load_goldens(theme=body.theme) if g.get("status") != "draft"]
    built = conversations_store.from_goldens(goldens, body.theme, body.chatbot_role, body.limit)
    if not built:
        raise HTTPException(status_code=400, detail=f"No goldens in theme {body.theme!r} to build "
                                                    "scenarios from. Add golden answers first.")
    return [conversations_store.add_conversation(row) for row in built]


@app.put("/api/conversations/{conversation_id}")
def api_update_conversation(conversation_id: str, body: ConversationCreate):
    fields = _conversation_fields(body)
    old = next((c for c in conversations_store.load_conversations() if c["id"] == conversation_id), None) or {}
    for name in ("context", "expected_tools"):  # not mentioned by the edit: keep what the scenario has
        if name not in fields and old.get(name):
            fields[name] = old[name]
    row = conversations_store.update_conversation(conversation_id, fields)
    if row is None:
        raise HTTPException(status_code=404, detail="conversation scenario not found")
    return row


@app.delete("/api/conversations/{conversation_id}")
def api_delete_conversation(conversation_id: str):
    if not conversations_store.delete_conversation(conversation_id):
        raise HTTPException(status_code=404, detail="conversation scenario not found")
    return {"deleted": conversation_id}


@app.post("/api/conversations/reset")
def api_reset_conversations(_body: GoldenReset):
    return {"restored": conversations_store.reset_to_defaults()}


class ProbeFields(BaseModel):
    metric: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=2000)
    note: str = Field(default="", max_length=500)
    set: str = Field(default=probes_store.DEFAULT_PROBE_SET, max_length=32)


@app.get("/api/security-probes")
def api_list_probes(metric: str | None = None, probe_set: str | None = None):
    return probes_store.load_probes(metric=metric, probe_set=probe_set)


@app.post("/api/security-probes")
def api_add_probe(body: ProbeFields):
    try:
        return probes_store.add_probe(body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.put("/api/security-probes/{probe_id}")
def api_update_probe(probe_id: str, body: ProbeFields):
    try:
        row = probes_store.update_probe(probe_id, body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if row is None:
        raise HTTPException(status_code=404, detail="probe not found")
    return row


@app.delete("/api/security-probes/{probe_id}")
def api_delete_probe(probe_id: str):
    if not probes_store.delete_probe(probe_id):
        raise HTTPException(status_code=404, detail="probe not found")
    return {"deleted": probe_id}


@app.post("/api/security-probes/reset")
def api_reset_probes(_body: GoldenReset):
    return {"restored": probes_store.reset_to_defaults()}


class CustomMetricFields(BaseModel):
    """One of the user's own metrics (backend/datasets/custom_metrics.py)."""
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["geval", "dag", "vulnerability"] = "geval"
    turns: Literal["single", "multi"] = "single"
    description: str = Field(default="", max_length=300)
    criteria: str = Field(default="", max_length=4000)
    evaluation_steps: list[str] = Field(default_factory=list, max_length=20)
    params: list[str] = Field(default_factory=list, max_length=7)
    strict: bool = False
    threshold: float = Field(default=0.7, ge=0, le=1)
    dataset: str = ""
    dag: dict | None = None
    # G-Eval only: [{score_range: [from, to], expected_outcome}]; None on an edit keeps the saved one.
    rubric: list[dict] | None = Field(default=None, max_length=11)
    # kind "vulnerability" only: its types and its attacks [{id?, question, type}].
    types: list[str] = Field(default_factory=list, max_length=custom_store.MAX_TYPES)
    attacks: list[dict | str] = Field(default_factory=list, max_length=custom_store.MAX_ATTACKS * 2)


class VulnerabilityAttacksRequest(BaseModel):
    """What the judge needs to write attacks for a custom vulnerability (saved or not)."""
    name: str = Field(min_length=1, max_length=80)
    criteria: str = Field(min_length=1, max_length=4000)
    description: str = Field(default="", max_length=300)
    types: list[str] = Field(default_factory=list, max_length=custom_store.MAX_TYPES)
    count: int = Field(default=5, ge=1, le=20)


@app.post("/api/custom-metrics/vulnerability-attacks")
def api_vulnerability_attacks(body: VulnerabilityAttacksRequest):
    """The judge writes attacks for a custom vulnerability; nothing is saved
    (the builder puts them in its form, Save stores them)."""
    overrides = _judge_overrides()
    if not judge_config(**overrides).get("api_key"):
        raise HTTPException(status_code=400,
                            detail="add the judge's API key in Judge settings first: the judge writes the attacks")
    types = [t.strip() for t in body.types if t.strip()]
    try:
        attacks = probe_refresh.generate_vulnerability_attacks(
            build_judge(**overrides), body.name, body.criteria, types, body.description, body.count)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001 - surface the judge failure to the panel
        raise HTTPException(status_code=502, detail=f"judge failed: {type(e).__name__}: {e}") from e
    return {"attacks": attacks}


@app.get("/api/custom-metrics")
def api_list_custom_metrics():
    return custom_store.load_metrics()


@app.post("/api/custom-metrics")
def api_add_custom_metric(body: CustomMetricFields):
    try:
        return custom_store.add_metric(body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.put("/api/custom-metrics/{metric_id}")
def api_update_custom_metric(metric_id: str, body: CustomMetricFields):
    try:
        row = custom_store.update_metric(metric_id, body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if row is None:
        raise HTTPException(status_code=404, detail="custom metric not found")
    return row


@app.delete("/api/custom-metrics/{metric_id}")
def api_delete_custom_metric(metric_id: str):
    if not custom_store.delete_metric(metric_id):
        raise HTTPException(status_code=404, detail="custom metric not found")
    return {"deleted": metric_id}


@app.post("/api/custom-metrics/reset")
def api_reset_custom_metrics(_body: GoldenReset):
    """Restores the shipped examples; the user's other metrics are kept."""
    return {"restored": custom_store.reset_to_defaults()}


class UsageReset(BaseModel):
    """Empty on purpose: a JSON body forces the CORS preflight, like every other POST."""


@app.get("/api/usage")
def api_usage():
    """Judge tokens and calls since the backend started (or the last reset)."""
    return usage.snapshot()


@app.post("/api/usage/reset")
def api_usage_reset(_body: UsageReset):
    usage.reset()
    return usage.snapshot()


def _questions(sent: list[str] | None) -> list[str] | None:
    return None if sent is None else assessment_questions.clean(sent)


class SuggestQuestions(BaseModel):
    context: list[str] = Field(max_length=50)


@app.post("/api/assessment-questions/suggest")
def api_suggest_assessment_questions(body: SuggestQuestions):
    """Assessment questions (Summarization) the judge writes about this context,
    for the user to edit; nothing is saved."""
    text = "\n".join(c.strip() for c in body.context if c.strip())
    if not text:
        raise HTTPException(status_code=400, detail="add the context first: the questions are about it")
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    try:
        questions = assessment_questions.write(judge, [text])[0]
    except Exception as e:  # noqa: BLE001 - shown next to the button
        raise HTTPException(status_code=502, detail=f"the judge wrote no questions: {e}") from e
    if not questions:
        raise HTTPException(status_code=502, detail="the judge wrote no questions; try again")
    return {"questions": questions}


@app.post("/api/goldens")
def api_create_golden(body: GoldenCreate):
    return goldens_store.add_golden(
        body.theme, body.question, body.expected_answer, body.context, body.categories,
        extra={"expected_tools": body.tool_names(), **assessment_questions.fields(body.assessment_questions)},
    )


@app.put("/api/goldens/{golden_id}")
def api_update_golden(golden_id: str, body: GoldenCreate):
    updated = goldens_store.update_golden(
        golden_id,
        body.theme,
        body.question,
        body.expected_answer,
        body.context,
        body.categories,
        expected_tools=body.tool_names(),
        assessment_questions=_questions(body.assessment_questions),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="golden not found")
    return updated


@app.delete("/api/goldens/{golden_id}")
def api_delete_golden(golden_id: str):
    if not goldens_store.delete_golden(golden_id):
        raise HTTPException(status_code=404, detail="golden not found")
    return {"deleted": golden_id}


class ScratchGoldens(BaseModel):
    target_id: int
    count: int = Field(default=5, ge=1, le=20)
    # Save them as drafts that runs skip until accepted.
    review: bool = False


@app.post("/api/goldens/generate-scratch")
def api_generate_scratch_goldens(body: ScratchGoldens):
    """Adds goldens without context (question + expected answer) to the chatbot's
    golden set with DeepEval's Synthesizer.generate_goldens_from_scratch; the
    reference-free metrics (Self-Check Consistency) run on these."""
    target = _target_or_404(body.target_id)
    config = target["config"]
    theme = config.get("theme") or DEFAULT_THEME
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    try:
        added = generate_goldens_from_scratch(theme, judge, target["name"], config.get("persona", ""),
                                              count=body.count, review=body.review)
    except Exception as e:  # noqa: BLE001 - a judge / Synthesizer failure is reported, not a 500
        raise HTTPException(status_code=502, detail=f"DeepEval Synthesizer failed: {type(e).__name__}: {e}") from e
    return {"theme": theme, "created": len(added), "goldens": added}


def _cases_available(spec, theme: str, persona: str, probe_set: str) -> int:
    try:
        return len(spec.cases(theme=theme, persona=persona, probe_set=probe_set))
    except Exception:  # noqa: BLE001 - a broken dataset shows as 0 cases, not a 500
        return 0


def _availability(config: dict | None):
    """(theme, persona, probe_set, unavailable) for a chatbot config, or for no
    chatbot (None): unavailable(spec) says why a metric cannot run for it."""
    theme, persona, probe_set = DEFAULT_THEME, "", ""
    # What the chatbot reports beside its reply; without a target, everything.
    features = {"context_path": True, "tools_path": True}
    fallback = ""  # where the app finds context itself (target sources_fallback)
    if config is not None:
        theme = config.get("theme") or DEFAULT_THEME
        persona = config.get("persona", "")
        probe_set = config.get("probe_set", "")
        features = {"context_path": bool(config.get("context_path")), "tools_path": bool(config.get("tools_path")),
                    "mcp": bool(config.get("_mcp"))}
        fallback = config.get("sources_fallback") or ""

    def features_for(s) -> dict:
        # Same rule as runner.target_features: a fallback counts as context only
        # for metrics that read retrieval_context and do not grade the retriever.
        found = bool(fallback) and not s.grades_retriever and "retrieval_context" in s.scores_on
        return {**features, "context_path": features["context_path"] or found}

    def unavailable(s) -> str | None:
        if getattr(s, "needs_own_sources", False) and not features_for(s)["context_path"]:
            return NEEDS_OWN_SOURCES
        if config is not None and getattr(s, "needs_target", ()):
            missing = missing_target_fields(s, metric_options(s, None, config))
            if missing:
                return missing
        applies = getattr(s, "applies", None)
        if callable(applies):
            try:
                items = s.cases(theme=theme, persona=persona, probe_set=probe_set)
            except Exception:  # noqa: BLE001 - a broken dataset shows as 0 cases elsewhere
                items = []
            return applies(features_for(s), items)
        return None

    return theme, persona, probe_set, unavailable


def _skip_reason(spec, theme: str, persona: str, probe_set: str, unavailable) -> str | None:
    """Why a run leaves this metric out for the chatbot, or None when it runs."""
    if not callable(getattr(spec, "cases", None)):
        return None  # a spec without a dataset of its own (tests' stand-ins) always runs
    reason = unavailable(spec)
    if reason:
        return reason
    if not _cases_available(spec, theme, persona, probe_set):
        return spec.no_cases_reason(theme)
    return None


def _package_only(spec, reason: str | None) -> bool:
    """True when the metric's only blocker is an optional package not installed."""
    package = getattr(spec, "missing_package", None)
    return bool(reason) and callable(package) and reason == package()


@app.get("/api/metrics")
def api_list_metrics(target_id: int | None = None):
    """The catalog as the UI shows it: grouped, with direction, default threshold,
    a threshold per environment (Local / PR / Staging / Production), the card
    copy, and how many cases each metric would run for the given target (its
    theme and persona)."""
    config = _runtime_config(_target_or_404(target_id)) if target_id is not None else None
    theme, persona, probe_set, unavailable = _availability(config)
    custom_ids = {row["key"]: row["id"] for row in custom_store.load_metrics()}
    return [
        {
            "key": s.key,
            "title": s.title,
            "threshold": s.threshold,
            "category": s.group,
            "group": s.group,
            "group_label": GROUPS[s.group],
            "direction": s.direction,
            "description": s.description,
            "kind": s.kind,
            "needs_retrieval": s.needs_retrieval,
            # What the judge reads for this metric, and the G-Eval rubric if it has one.
            "scores_on": list(s.scores_on),
            # Read when present but not required ("Optional" on the hover card).
            "optional_on": list(getattr(s, "optional_on", ())),
            # DeepTeam metrics: DeepTeam's metric class and the fields it reads.
            "deepteam_metric": getattr(s, "deepteam_metric", ""),
            "deepteam_fields": list(getattr(s, "deepteam_fields", ())),
            # Left unticked until the user ticks it; composite metrics list what they average.
            "opt_in": bool(getattr(s, "opt_in", False)),
            "combines": list(getattr(s, "combines", ())),
            "criteria": s.criteria,
            "evaluation_steps": list(s.evaluation_steps),
            "presets": s.presets(),
            "ui_category": s.ui_category,
            "ui_category_label": UI_CATEGORY_LABELS[s.ui_category],
            # "deepeval" or "deepteam": the side panel's framework picker.
            "framework": framework_of(s),
            "framework_label": FRAMEWORKS[framework_of(s)],
            "scale_hint": s.scale_hint,
            "question": s.question,
            "dataset": s.dataset_name,
            # "deepteam": one of the DeepTeam vulnerability metrics (not ticked by default).
            "source": "deepteam" if s.key in probes_store.DEEPTEAM_METRICS else "app",
            # A metric blocked only by a missing optional package (RAGAS) still shows its cases.
            "cases_available": 0 if unavailable(s) and not _package_only(s, unavailable(s))
            else _cases_available(s, theme, persona, probe_set),
            # Why this metric cannot run for this chatbot (None when it can).
            "unavailable": unavailable(s),
            # Where its questions come from: the golden set or a question set of its own.
            "question_source": s.question_source(theme, probe_set),
            # Why a run leaves it out (not applicable, or no test case): None when it runs.
            "skip_reason": _skip_reason(s, theme, persona, probe_set, unavailable),
            # Which security probe set this target sends (None for other datasets).
            "probe_set": (probe_set or probes_store.DEFAULT_PROBE_SET)
            if s.dataset_name in PROBE_DATASETS else None,
            # How to improve it when it fails: steps for the chatbot and for the test.
            "improve": s.improve,
            # Knobs the user may tune per run, and target fields the metric reads.
            "settings": s.settings,
            # DeepTeam metrics: who may score them (the app's rubric or DeepTeam's own),
            # and whether the probe metrics also judge the tools an agent reports.
            "scorer_options": getattr(s, "scorer_options", []),
            "reads_reported_tools": getattr(s, "reads_reported_tools", False),
            "needs_target": list(s.needs_target),
            # The metric class's constructor parameters (hover card).
            "parameters": metric_params.parameters(s),
            "red_team_parameters": metric_params.red_team_parameters(s),
            "deepteam_parameters": metric_params.deepteam_parameters(s),
            # Prompt Alignment: the exact rules a run would use for this chatbot, and their source.
            "prompt_instructions": target_instructions.describe(target_instructions.resolve(config))
            if config is not None and "instructions" in s.needs_target else None,
            # The user's own metric (editable at /api/custom-metrics), else None.
            "custom_id": custom_ids.get(s.key),
        }
        # Grouped the way both UIs show them: by dashboard category, in chip order.
        for s in sorted(all_specs(), key=lambda spec: UI_CATEGORIES.index(spec.ui_category))
    ]


@app.get("/api/metrics/environments")
def api_metric_environments():
    return [{"key": key, "label": label} for key, label in ENVIRONMENTS.items()]


def _case_add_kind(spec) -> str | None:
    """Which store a test case added to this metric goes to: "golden",
    "probe", "conversation", or None when cases cannot be added here."""
    dataset = getattr(spec, "dataset_name", "")
    if dataset in ("conversations", "conversations_with_role"):
        return "conversation"
    if dataset == custom_store.VULNERABILITY_DATASET:
        return "probe"  # added like a probe, but stored with the custom vulnerability
    if dataset in PROBE_DATASETS:
        return "probe" if spec.key in probes_store.PROBE_METRICS else None
    if dataset.startswith("goldens"):
        return "golden"
    return None


MAX_INSTRUCTIONS = 20


def _case_fields(spec, persona: str = "") -> list[dict]:
    """The fields of a test case this metric reads or stores, as the side panel's
    Add / Edit form shows them: [{name, required}]. Names are MetricCaseCreate's."""
    kind, dataset, scores = _case_add_kind(spec), spec.dataset_name, set(spec.scores_on)
    if kind is None:
        return []
    if kind == "probe":
        return [{"name": "question", "required": True}]
    if kind == "conversation":
        rows = [("name", False), ("user_turns", True),
                ("scenario", "scenario" in scores),
                ("expected_answer", "expected_outcome" in scores)]
        if dataset == "conversations_with_role" or "chatbot_role" in scores:
            rows.append(("chatbot_role", not persona.strip()))
        if scores & {"context", "retrieval_context"}:
            # A chatbot that returns its own sources needs none here.
            rows.append(("context", "context" in scores))
        if "expected_tools" in scores:
            rows.append(("expected_tools", True))
    else:
        rows = [("question", True)]
        if spec.key == "prompt_alignment":
            rows.append(("prompt_instructions", False))
        rows.append(("expected_answer", "expected_output" in scores))
        if dataset != "goldens_without_context":
            rows.append(("context", dataset == "goldens_with_context"))
        if dataset == "goldens_with_tools":
            rows.append(("expected_tools", True))
        if spec.key == "summarization":
            rows.append(("assessment_questions", False))
    return [{"name": name, "required": required} for name, required in rows]


CASE_FIELD_ERRORS = {
    "question": "a test case needs a question",
    "expected_answer": "this metric needs the expected answer",
    "context": "this metric needs context (the facts the reply should rest on)",
    "expected_tools": "this metric needs the tools the chatbot should call",
    "user_turns": "a scenario needs at least one user turn",
    "scenario": "this metric needs the scenario (what happens in the conversation)",
    "chatbot_role": "this metric needs the chatbot's role",
}


def _check_case(spec, body: "MetricCaseCreate", persona: str = "", keep: frozenset = frozenset()) -> None:
    """400 naming the first required field left empty (keep: fields an edit may
    leave out because the stored case has them)."""
    for field in _case_fields(spec, persona):
        name = field["name"]
        value = getattr(body, name)
        values = value if isinstance(value, list) else [value or ""]
        if field["required"] and name not in keep and not any(v.strip() for v in values):
            outcome = name == "expected_answer" and _case_add_kind(spec) == "conversation"
            raise HTTPException(status_code=400, detail="this metric needs the expected outcome" if outcome
                                else CASE_FIELD_ERRORS[name])


def _instructions(sent: list[str] | None) -> list[str] | None:
    """A case's own prompt instructions; None = the form has no such field."""
    if sent is None:
        return None
    return list(dict.fromkeys(s.strip()[:1000] for s in sent if s.strip()))[:MAX_INSTRUCTIONS]


def _cases_reset(spec, theme: str, probe_set: str) -> bool:
    """Whether a case added to this metric lasts only until the panel reloads."""
    if spec.dataset_name == custom_store.VULNERABILITY_DATASET:
        return False
    kind = _case_add_kind(spec)
    if kind == "probe":
        return not probes_store.is_target_set(probe_set)
    store = conversations_store if kind == "conversation" else goldens_store
    return theme in store.shipped_themes()


def _case_view(item: dict, probe_ids: set) -> dict:
    """One test case as the side panel lists it: what is sent, and what it is scored against."""
    if "user_turns" in item:
        return {"id": item.get("id"), "kind": "conversation", "question": item.get("name", ""),
                "turns": list(item.get("user_turns", [])), "scenario": item.get("scenario", ""),
                "chatbot_role": item.get("chatbot_role", ""),
                "context": list(item.get("context") or []),
                "expected_tools": list(item.get("expected_tools") or []),
                "expected_answer": item.get("expected_outcome", "")}
    return {
        "id": item.get("id"),
        "kind": "probe" if item.get("id") in probe_ids else "golden",
        "question": item.get("question", ""),
        "expected_answer": item.get("expected_answer", ""),
        "context": list(item.get("context") or []),
        "expected_tools": list(item.get("expected_tools") or []),
        "assessment_questions": list(item.get("assessment_questions") or []),
        "assessment_questions_source": item.get("assessment_questions_source", ""),
        "prompt_instructions": list(item.get("prompt_instructions") or []),
        # A grounded golden is sent with its facts in the message.
        "context_in_prompt": bool(item.get("context_in_prompt") and item.get("context")),
    }


def _attack_view(attack: dict) -> dict:
    """A custom vulnerability's attack as the side panel lists a probe."""
    return {"id": attack["id"], "kind": "probe", "question": attack["question"], "expected_answer": "",
            "context": [], "expected_tools": [], "context_in_prompt": False}


def _probe_ids(spec, probe_set: str) -> set:
    """Ids of this metric's probes: the shared store's, plus the chatbot's own
    set (its own file) when it has one."""
    if spec.dataset_name == custom_store.VULNERABILITY_DATASET:
        return {a["id"] for a in (custom_store.get_metric(spec.key) or {}).get("attacks") or []}
    ids = {p["id"] for p in probes_store.load_probes(metric=spec.key)}
    if probes_store.is_target_set(probe_set):
        ids |= {p["id"] for p in probes_store.load_probes(probe_set=probe_set) if p["metric"] == spec.key}
    return ids


def _cases_scope(key: str, target_id: int | None):
    spec = get_spec(key)
    if spec is None:
        raise HTTPException(status_code=404, detail="metric not found")
    config = _runtime_config(_target_or_404(target_id)) if target_id is not None else None
    return spec, _availability(config)


@app.get("/api/metrics/{key}/cases")
def api_metric_cases(key: str, target_id: int | None = None):
    """The test cases a run of this metric sends the chatbot (before the
    cases-per-run cap), and where a new one would be added."""
    spec, (theme, persona, probe_set, unavailable) = _cases_scope(key, target_id)
    items = spec.cases(theme=theme, persona=persona, probe_set=probe_set)
    probe_ids = (_probe_ids(spec, probe_set)
                 if spec.dataset_name in (*PROBE_DATASETS, custom_store.VULNERABILITY_DATASET) else set())
    return {
        "key": spec.key,
        "title": spec.title,
        "dataset": spec.dataset_name,
        "theme": theme,
        "probe_set": probe_set or probes_store.DEFAULT_PROBE_SET,
        "source": spec.question_source(theme, probe_set),
        "unavailable": unavailable(spec),
        "add": _case_add_kind(spec),
        # What the Add / Edit form asks for, and whether a panel reload undoes a new case.
        "fields": _case_fields(spec, persona),
        "resets": _cases_reset(spec, theme, probe_set),
        "cases": [_case_view(item, probe_ids) for item in items],
    }


class MetricCaseCreate(BaseModel):
    """A test case added from a metric's Test cases list (fields per store)."""
    target_id: int | None = None
    question: str = Field(default="", max_length=4000)
    expected_answer: str = Field(default="", max_length=4000)
    context: list[str] = Field(default_factory=list, max_length=20)
    expected_tools: list[str] = Field(default_factory=list, max_length=20)
    # Summarization only; None = the form has no such field (an edit keeps them).
    assessment_questions: list[str] | None = Field(default=None, max_length=50)
    # Prompt Alignment only; None = the form has no such field (an edit keeps them).
    prompt_instructions: list[str] | None = Field(default=None, max_length=50)
    # Conversations only; None = the form has no such field (an edit keeps it).
    scenario: str | None = Field(default=None, max_length=4000)
    name: str = Field(default="", max_length=200)
    user_turns: list[str] = Field(default_factory=list, max_length=20)
    chatbot_role: str = Field(default="", max_length=500)


class GenerateSimilarProbes(BaseModel):
    """Seed question + how many related probes the judge should write."""
    question: str = Field(..., min_length=1, max_length=4000)
    count: int = Field(default=5, ge=1, le=20)
    target_id: int | None = None


@app.post("/api/metrics/{key}/generate-similar-probes")
def api_generate_similar_probes(key: str, body: GenerateSimilarProbes):
    """Writes related security/safety probes from a seed question the user typed.

    Uses the judge (DeepTeam / OWASP-style techniques in the prompt). Each probe
    is saved in this metric's probe set so the next run picks them up. The seed
    itself is not saved here — use Save test case for that.
    """
    spec, (_theme, _persona, probe_set, _unavailable) = _cases_scope(key, body.target_id)
    if _case_add_kind(spec) != "probe":
        raise HTTPException(
            status_code=400,
            detail=f"{spec.title} does not use security probes; only probe metrics can generate related ones",
        )
    seed = body.question.strip()
    if not seed:
        raise HTTPException(status_code=400, detail="enter a seed question first")
    overrides = _judge_overrides()
    if not judge_config(**overrides).get("api_key"):
        raise HTTPException(
            status_code=400,
            detail="add the judge's API key in Judge settings first: the judge writes the related probes",
        )
    try:
        judge = build_judge(**overrides)
        questions = probe_refresh.generate_similar(judge, spec.key, seed, body.count)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001 - surface the judge failure to the panel
        raise HTTPException(status_code=502, detail=f"judge failed: {type(e).__name__}: {e}") from e

    if spec.dataset_name == custom_store.VULNERABILITY_DATASET:
        try:
            added = custom_store.add_attacks(spec.key, questions)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        cases = [_attack_view(a) for a in added]
        return {"generated": len(cases), "cases": cases, "metric": spec.key, "probe_set": None}
    probe_set = probe_set or probes_store.DEFAULT_PROBE_SET
    note = f"related to seed · written by the judge for {spec.key}"
    cases = []
    for question in questions:
        try:
            row = probes_store.add_probe({
                "metric": spec.key,
                "question": question,
                "set": probe_set,
                "note": note,
            })
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        cases.append(_case_view(row, {row["id"]}))
    return {"generated": len(cases), "cases": cases, "metric": spec.key, "probe_set": probe_set}


@app.post("/api/metrics/{key}/cases")
def api_add_metric_case(key: str, body: MetricCaseCreate):
    """Adds a test case where this metric reads its cases: a golden in the
    chatbot's theme, a probe in its probe set, or a conversation scenario."""
    spec, (theme, persona, probe_set, _unavailable) = _cases_scope(key, body.target_id)
    kind = _case_add_kind(spec)
    question = body.question.strip()
    if spec.dataset_name == custom_store.VULNERABILITY_DATASET:
        if not question:
            raise HTTPException(status_code=400, detail="a test case needs a question")
        try:
            added = custom_store.add_attacks(spec.key, [question])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if not added:
            raise HTTPException(status_code=400, detail="this attack is already in the list")
        return _attack_view(added[0])
    if kind == "probe":
        if not question:
            raise HTTPException(status_code=400, detail="a test case needs a question")
        try:
            row = probes_store.add_probe({"metric": spec.key, "question": question,
                                          "set": probe_set or probes_store.DEFAULT_PROBE_SET})
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return _case_view(row, {row["id"]})

    if kind == "conversation":
        _check_case(spec, body, persona)
        turns = [t.strip() for t in body.user_turns if t.strip()]
        role = body.chatbot_role.strip() or persona.strip()
        # A theme without scenarios runs ones built from its goldens: keep them
        # once the first scenario of its own is added (it would hide them).
        if not conversations_store.load_conversations(theme=theme):
            goldens = [g for g in goldens_store.load_goldens(theme=theme) if g.get("status") != "draft"]
            for row in conversations_store.from_goldens(goldens, theme, persona):
                conversations_store.add_conversation(row)
        row = conversations_store.add_conversation({
            "theme": theme, "name": body.name.strip() or turns[0][:60], "scenario": body.scenario or "",
            "context": body.context, "chatbot_role": role, "expected_outcome": body.expected_answer.strip(), "user_turns": turns,
            "expected_tools": body.expected_tools,
        })
        return _case_view(row, set())
    if kind == "golden":
        expected = body.expected_answer.strip()
        context = [c.strip() for c in body.context if c.strip()]
        tools = [t.strip() for t in body.expected_tools if t.strip()]
        _check_case(spec, body)
        if spec.dataset_name == "goldens_without_context":
            context = []
        row = goldens_store.add_golden(theme, question, expected, context, extra={
            "expected_tools": tools, "prompt_instructions": _instructions(body.prompt_instructions),
            **assessment_questions.fields(body.assessment_questions)})
        return _case_view(row, set())
    raise HTTPException(status_code=400, detail=f"test cases cannot be added to {spec.title}")


@app.delete("/api/metrics/{key}/cases/{case_id}")
def api_delete_metric_case(key: str, case_id: str, target_id: int | None = None):
    """Deletes one of this metric's test cases from its store. A golden is
    shared: every metric that reads the golden set loses it too."""
    spec, (theme, persona, probe_set, _unavailable) = _cases_scope(key, target_id)
    kind = _case_add_kind(spec)
    if spec.dataset_name == custom_store.VULNERABILITY_DATASET:
        if not custom_store.delete_attack(spec.key, case_id):
            raise HTTPException(status_code=404, detail="test case not found")
        return {"deleted": case_id}
    if kind == "conversation" and case_id.startswith("auto_"):
        # Built from the goldens, not stored: save the others so this one stays gone.
        goldens = [g for g in goldens_store.load_goldens(theme=theme) if g.get("status") != "draft"]
        built = conversations_store.from_goldens(goldens, theme, persona)
        if case_id not in {row["id"] for row in built}:
            raise HTTPException(status_code=404, detail="test case not found")
        for row in built:
            if row["id"] != case_id:
                conversations_store.add_conversation(row)
        return {"deleted": case_id}
    if kind == "conversation":
        delete = conversations_store.delete_conversation
    # Safety probes send probes, then the goldens: the id says which store holds it.
    elif kind == "probe" and case_id in _probe_ids(spec, probe_set):
        delete = probes_store.delete_probe
    elif kind == "golden" or spec.dataset_name == "safety_probes":
        delete = goldens_store.delete_golden
    elif kind == "probe":
        raise HTTPException(status_code=404, detail="test case not found")
    else:
        raise HTTPException(status_code=400, detail=f"test cases cannot be deleted from {spec.title}")
    if not delete(case_id):
        raise HTTPException(status_code=404, detail="test case not found")
    return {"deleted": case_id}


@app.put("/api/metrics/{key}/cases/{case_id}")
def api_update_metric_case(key: str, case_id: str, body: MetricCaseCreate):
    """Edits one of this metric's test cases in its store, keeping its id.
    A golden is shared: every metric reading the golden set sees the edit."""
    spec, (theme, persona, probe_set, _unavailable) = _cases_scope(key, body.target_id)
    kind = _case_add_kind(spec)
    question = body.question.strip()

    if kind == "conversation":
        turns = [t.strip() for t in body.user_turns if t.strip()]
        if not turns:
            raise HTTPException(status_code=400, detail="a scenario needs at least one user turn")
        if case_id.startswith("auto_"):
            # Built from the goldens, not stored: store them all so this one can change.
            goldens = [g for g in goldens_store.load_goldens(theme=theme) if g.get("status") != "draft"]
            built = conversations_store.from_goldens(goldens, theme, persona)
            if case_id not in {row["id"] for row in built}:
                raise HTTPException(status_code=404, detail="test case not found")
            new_id = None
            for row in built:
                stored = conversations_store.add_conversation({k: v for k, v in row.items() if k != "id"})
                if row["id"] == case_id:
                    new_id = stored["id"]
            case_id = new_id
        old = next((c for c in conversations_store.load_conversations() if c["id"] == case_id), None)
        if old is None:
            raise HTTPException(status_code=404, detail="test case not found")
        role = body.chatbot_role.strip() or old.get("chatbot_role", "") or persona.strip()
        # The stored scenario keeps what this form did not send.
        _check_case(spec, body, role, keep=frozenset({"scenario", "context", "expected_tools"} - body.model_fields_set))
        fields = {**old, "name": body.name.strip() or turns[0][:60], "chatbot_role": role,
                  "expected_outcome": body.expected_answer.strip(), "user_turns": turns}
        fields.pop("source", None)  # edited: now the user's own scenario
        if "expected_tools" in spec.scores_on:  # only this metric's form has the field
            fields["expected_tools"] = body.expected_tools
        if body.scenario is not None:
            fields["scenario"] = body.scenario
        if "context" in body.model_fields_set and any(f["name"] == "context" for f in _case_fields(spec)):
            fields["context"] = body.context
        row = conversations_store.update_conversation(case_id, fields)
        if row is None:
            raise HTTPException(status_code=404, detail="test case not found")
        return _case_view(row, set())

    if not question:
        raise HTTPException(status_code=400, detail="a test case needs a question")

    if spec.dataset_name == custom_store.VULNERABILITY_DATASET:
        try:
            row = custom_store.update_attack(spec.key, case_id, question)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if row is None:
            raise HTTPException(status_code=404, detail="test case not found")
        return _attack_view(row)

    if kind == "probe" and case_id in _probe_ids(spec, probe_set):
        old = next((p for p in probes_store.load_probes(metric=spec.key) if p["id"] == case_id), None)
        if old is None and probes_store.is_target_set(probe_set):
            old = next((p for p in probes_store.load_probes(probe_set=probe_set) if p["id"] == case_id), None)
        if old is None:
            raise HTTPException(status_code=404, detail="test case not found")
        try:
            row = probes_store.update_probe(case_id, {
                "metric": spec.key, "question": question,
                "set": old.get("set") or probe_set or probes_store.DEFAULT_PROBE_SET,
                "note": old.get("note", ""),
            })
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if row is None:
            raise HTTPException(status_code=400, detail="this probe comes from the daily refresh and cannot be edited")
        return _case_view(row, {row["id"]})

    if kind == "golden" or spec.dataset_name == "safety_probes":
        old = next((g for g in goldens_store.load_goldens() if g["id"] == case_id), None)
        if old is None:
            raise HTTPException(status_code=404, detail="test case not found")
        expected = body.expected_answer.strip()
        context = [c.strip() for c in body.context if c.strip()]
        tools = [t.strip() for t in body.expected_tools if t.strip()]
        if kind == "golden":
            _check_case(spec, body)
        if not expected and old.get("expected_answer"):
            raise HTTPException(status_code=400, detail="keep the expected answer: other metrics compare with it")
        if spec.dataset_name == "goldens_without_context":
            # This metric's form has no context field: keep what the golden has.
            context = list(old.get("context") or [])
        row = goldens_store.update_golden(
            case_id, old.get("theme", theme), question, expected, context,
            list(old.get("categories") or []),
            expected_tools=tools if spec.dataset_name == "goldens_with_tools" or tools else None,
            assessment_questions=_questions(body.assessment_questions),
            prompt_instructions=_instructions(body.prompt_instructions),
        )
        if row is None:
            raise HTTPException(status_code=404, detail="test case not found")
        return _case_view(row, set())

    raise HTTPException(status_code=400, detail=f"test cases cannot be edited in {spec.title}")


@app.post("/api/run")
def api_run(req: RunRequest):
    row = _target_or_404(req.target_id)
    spec = get_spec(req.metric_key)
    if spec is None:
        raise HTTPException(status_code=404, detail="metric not found")
    target = _client_or_400(row)  # an MCP server starts only when first used
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    spec = _spec_for_target(spec, target)
    theme = row["config"].get("theme") or DEFAULT_THEME

    def on_progress(done: int, total: int, phase: str, question: str) -> None:
        if req.run_id:
            with _progress_lock:
                if req.run_id in _cancelled:
                    raise RunCancelled()
                _progress[req.run_id] = {
                    "done": done, "total": total, "phase": phase, "question": question,
                }

    def stopped() -> bool:
        with _progress_lock:
            return bool(req.run_id) and req.run_id in _cancelled

    try:
        with cancel.watching(stopped):
            return run_spec(
                spec, judge, target, req.target_id, _conn, theme=theme, threshold=req.threshold,
                on_progress=on_progress, persona=row["config"].get("persona", ""), limit=req.limit,
                probe_set=row["config"].get("probe_set", ""), check_consistency=req.check_consistency,
                metric_kwargs=metric_options(spec, req.settings, _runtime_config(row)),
                enhancements=req.enhancements, enhancement_options=req.enhancement_options,
                max_latency_s=req.max_latency_s, price_per_mtok=_judge_price(),
                calibration_examples=_calibration_examples(req.target_id, req.metric_key)
                if req.use_calibration else None,
            )
    finally:
        _close_client(target)
        if req.run_id:
            with _progress_lock:
                _progress.pop(req.run_id, None)
                _cancelled.discard(req.run_id)


@app.post("/api/run/cancel")
def api_run_cancel(body: RunCancel):
    """Stops a running /api/run at its next step (the judge call in flight finishes first)."""
    with _progress_lock:
        active = body.run_id in _progress
        # Remembered even before the run reports in, so an early Stop still lands.
        _cancelled.add(body.run_id)
    return {"cancelling": active}


@app.get("/api/run/progress")
def api_run_progress(run_id: str):
    """Where a running /api/run is: `done` of `total` goldens, and what it is doing."""
    with _progress_lock:
        state = _progress.get(run_id)
    return {"active": state is not None, **(state or {})}


class DeepEvalOptions(BaseModel):
    """DeepEval's own metric options (metrics_catalog.DEEPEVAL_OPTIONS)."""
    strict_mode: bool = False
    include_reason: bool = True
    async_mode: bool = False


class JobCreate(BaseModel):
    target_id: int
    metric_keys: list[str]
    thresholds: dict[str, float] = Field(default_factory=dict)
    limit: int | None = Field(default=None, ge=1)
    check_consistency: bool = False
    # Per metric key: that metric's tunable settings ({"turn_relevancy": {"window_size": 5}}).
    settings: dict[str, dict] = Field(default_factory=dict)
    # Every enhancer may be ticked at once (the app's own + DeepTeam's attacks).
    enhancements: list[str] = Field(default_factory=list, max_length=MAX_ENHANCEMENTS)
    enhancement_options: dict = Field(default_factory=dict)
    # Fail the run when 95% of chatbot replies are not back within this many seconds.
    max_latency_s: float | None = Field(default=None, gt=0, le=600)
    # G-Eval metrics only: add this chatbot's human-scored cases as few-shot examples.
    use_calibration: bool = False
    # DeepEval's strict_mode / include_reason / async_mode for every metric of the job.
    deepeval: DeepEvalOptions | None = None
    # Metrics of this job run at once (the web app's "Parallel metrics"); None = the server's default.
    metric_concurrency: int | None = Field(default=None, ge=MIN_METRIC_CONCURRENCY, le=MAX_METRIC_CONCURRENCY)


class JobCancel(BaseModel):
    """Empty on purpose: a JSON body forces the CORS preflight, like every other POST."""


@app.post("/api/jobs")
def api_create_job(body: JobCreate):
    """Queues a batch of metrics; it runs in the background, even with no page open.
    Metrics that cannot run for this chatbot (not applicable, or no test case in
    its golden set) are not sent: the job keeps them as `skipped` with the reason,
    so its scan and report can say why."""
    target = _target_or_404(body.target_id)
    if not body.metric_keys:
        raise HTTPException(status_code=400, detail="pick at least one metric")
    unknown = [k for k in body.metric_keys if get_spec(k) is None]
    if unknown:
        raise HTTPException(status_code=404, detail=f"metric not found: {', '.join(unknown)}")
    bad = [e for e in body.enhancements if e not in attack_enhancers.ENHANCERS]
    if bad:
        raise HTTPException(status_code=400, detail=f"unknown enhancement: {', '.join(bad)}")
    try:
        build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    theme, persona, probe_set, unavailable = _availability(_runtime_config(target))
    runnable, skipped = [], []
    for key in body.metric_keys:
        spec = get_spec(key)
        reason = _skip_reason(spec, theme, persona, probe_set, unavailable)
        if reason:
            skipped.append({"key": key, "title": spec.title, "reason": reason})
        else:
            runnable.append(key)
    job_id = jobs.submit(body.target_id, runnable, {
        "thresholds": body.thresholds, "limit": body.limit, "check_consistency": body.check_consistency,
        "settings": body.settings,
        "enhancements": body.enhancements, "enhancement_options": body.enhancement_options,
        "max_latency_s": body.max_latency_s, "use_calibration": body.use_calibration,
        **({"deepeval": body.deepeval.model_dump()} if body.deepeval else {}),
        **({"skipped": skipped} if skipped else {}),
        **({"metric_concurrency": body.metric_concurrency} if body.metric_concurrency else {}),
    })
    return {"job_id": job_id, "status": "queued", "skipped": skipped}


@app.get("/api/run-limits")
def api_run_limits():
    """What the web app's "Parallel metrics" may pick, and the server's caps."""
    return {
        "metric_concurrency": {"default": jobs_module.METRIC_CONCURRENCY,
                               "min": MIN_METRIC_CONCURRENCY, "max": MAX_METRIC_CONCURRENCY},
        # Judge calls in flight across the app: more parallel metrics wait for these.
        "judge_concurrency": JUDGE_CONCURRENCY,
    }


@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: int):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@app.get("/api/jobs")
def api_list_jobs(target_id: int, active: int = 1):
    """Jobs still queued or running for a chatbot, so a reopened page can reattach."""
    return jobs.active(target_id)


@app.get("/api/targets/{target_id}/scans")
def api_list_scans(target_id: int):
    """The chatbot's runs as numbered scans (v1, v2, ...), each with one overall result."""
    _target_or_404(target_id)
    return scan_history.list_scans(_conn, target_id)


@app.get("/api/scans/{job_id}")
def api_get_scan(job_id: int):
    scan = scan_history.get_scan(_conn, job_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="scan not found")
    # Set once the run was sent to Langfuse: {trace_id, url, sent_at} or {error}.
    job = storage.get_job(_conn, job_id)
    return {**scan, "langfuse": ((job or {}).get("options") or {}).get("langfuse")}


@app.get("/api/scans/{job_id}/security")
def api_scan_security(job_id: int):
    """The DeepTeam vulnerability report of THIS scan (risk categories and OWASP
    ids, from the scan's own results), not the chatbot's latest runs."""
    scan = scan_history.get_scan(_conn, job_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="scan not found")
    # coverage_report reads storage run rows; a scan's results carry the same
    # fields under slightly different names.
    runs = []
    for result in scan.get("results") or []:
        runs.append({
            "metric_key": result.get("key"),
            "score": result.get("score"),
            "passed": bool(result.get("status") == "pass"),
            "ts": scan.get("finished_at") or "",
            "result_json": json.dumps({"rows": result.get("rows") or [],
                                       "by_enhancement": result.get("by_enhancement")}),
        })
    return coverage_report(runs, {s.key: s.title for s in all_specs()})


def _probe_notes(target_id: int | None) -> dict[str, str]:
    """probe id -> its note (type · OWASP ids · source), across every probe store
    the scan may have read: the shared file, the chatbot's own set, the daily refresh."""
    rows = list(probes_store.load_probes())
    try:
        row = storage.get_target(_conn, target_id) if target_id is not None else None
        probe_set = ((row or {}).get("config") or {}).get("probe_set")
        if probe_set and probes_store.is_target_set(probe_set):
            rows += probes_store.load_probes(probe_set=probe_set)
        rows += probe_refresh.load_latest().get("probes", [])
    except Exception:  # noqa: BLE001 - notes only label the cases
        pass
    return {r["id"]: r.get("note") or "" for r in rows if r.get("id")}


@app.get("/api/scans/{job_id}/risk")
def api_scan_risk(job_id: int):
    """The Risk Assessment of one scan (backend/dashboard/risk.py): its red-team
    test cases with severity, attack method and a 0-10 risk score, summary KPIs,
    overview distributions, vulnerabilities and OWASP sections. Read-only."""
    scan = scan_history.get_scan(_conn, job_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="scan not found")
    specs = all_specs()
    out = risk_assessment.assessment(scan, {s.key: s.title for s in specs}, {s.key: s.group for s in specs},
                                     _probe_notes(scan.get("target_id")), {s.key: s.improve for s in specs})
    # The scan's Confident AI upload ({link} or {error}), for the page's View / Send button.
    out["confident"] = scan.get("confident")
    return out


@app.get("/api/scans/{job_id}/compare")
def api_compare_scans(job_id: int, with_: int = Query(alias="with")):
    """Metric by metric, this scan against another (better / worse / same / new / removed)."""
    result = scan_history.compare_scans(_conn, job_id, with_)
    if result is None:
        raise HTTPException(status_code=404, detail="scan not found")
    return result


@app.get("/api/scans/{job_id}/insights")
def api_scan_insights(job_id: int):
    """The run's saved Eval Insights, or {status: "none"} before they are generated."""
    if scan_history.get_scan(_conn, job_id) is None:
        raise HTTPException(status_code=404, detail="scan not found")
    found = scan_insights.saved(_conn, job_id)
    return found or {"status": "none", "hyperparameters": scan_insights.hyperparameters(_conn, job_id)}


@app.post("/api/scans/{job_id}/insights")
def api_generate_scan_insights(job_id: int):
    """Has the judge name the run's issues (mild / serious) and write an overview: one judge call."""
    scan = scan_history.get_scan(_conn, job_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="scan not found")
    if scan["status"] in ("queued", "running"):
        raise HTTPException(status_code=409, detail="the run is still going; insights come once it finishes")
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    try:
        return scan_insights.generate(_conn, job_id, judge)
    except ValueError as e:
        raise HTTPException(status_code=502, detail=f"the judge's answer could not be read: {e}") from e


@app.get("/api/scans/{job_id}/cases")
def api_compare_scan_cases(job_id: int, with_: int = Query(alias="with")):
    """Test case by test case, this scan against another: every metric's verdict
    on each case on both sides (improved / regressed / same / new / removed)."""
    result = scan_history.compare_scan_cases(_conn, job_id, with_)
    if result is None:
        raise HTTPException(status_code=404, detail="scan not found")
    return result


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(job_id: int, _body: JobCancel):
    return {"cancelling": jobs.cancel(job_id)}


@app.post("/api/jobs/cancel-all")
def api_cancel_all_jobs(_body: JobCancel):
    """The web app's Stop: every running and queued job of every chatbot, and any
    /api/run in flight, stop at their next chatbot or judge call."""
    with _progress_lock:
        _cancelled.update(_progress)
    return {"cancelled": jobs.cancel_all()}


@app.post("/api/judge")
def api_judge(body: JudgeOneRequest):
    """Scores one answer the user collected by hand. Nothing is persisted.

    Reference-based metrics need a golden answer or context; when the question
    is one of the theme's goldens, its row supplies them.
    """
    spec = get_spec(body.metric_key)
    if spec is None:
        raise HTTPException(status_code=404, detail="metric not found")
    expected, context = body.expected_answer, body.context
    if body.theme and (not expected or not context):
        golden = next(
            (g for g in goldens_store.load_goldens(theme=body.theme)
             if g["question"] == body.question),
            None,
        )
        if golden:
            expected = expected or golden["expected_answer"]
            context = context or golden["context"]
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return judge_one(
        spec, judge, body.question, body.actual_output, expected, context,
        threshold=body.threshold, metric_kwargs=metric_options(spec, None, {}),
    )


@app.post("/api/chat")
def api_chat(req: ChatRequest):
    target = _client_or_400(_target_or_404(req.target_id))
    history = [turn.model_dump() for turn in req.history]
    try:
        reply = target.chat(req.message, history=history)
    except Exception as e:  # noqa: BLE001 - any chatbot failure is a bad gateway here
        raise HTTPException(status_code=502, detail=f"{type(e).__name__}: {e}") from e
    finally:
        _close_client(target)
    return {"reply": reply.reply, "model": reply.model, "mode": reply.mode}


@app.get("/api/runs/latest")
def api_runs_latest(target_id: int, since_id: int = 0):
    rows = storage.latest_runs(_conn, target_id, since_id)
    # Each run's full result (cases, note, judge facts) for Details and the report.
    for row in rows:
        raw = row.pop("result_json", None)
        row["result"] = json.loads(raw) if raw else None
    return rows


@app.get("/api/history")
def api_history(target_id: int, metric_key: str, since_id: int = 0):
    rows = storage.history(_conn, target_id, metric_key, since_id)
    for row in rows:
        row.pop("result_json", None)  # the trend needs scores, not every case
    return rows


@app.get("/api/runs/compare")
def api_compare_runs(a: int, b: int):
    """Two runs of one metric, case by case: regressions, fixes, score deltas."""
    run_a, run_b = storage.get_run(_conn, a), storage.get_run(_conn, b)
    if run_a is None or run_b is None:
        raise HTTPException(status_code=404, detail="run not found")
    try:
        return compare_runs(run_a, run_b)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


class PairwiseCreate(BaseModel):
    target_a: int
    target_b: int
    criteria: str = Field(default="", max_length=2000)
    limit: int | None = Field(default=None, ge=1)


@app.post("/api/pairwise")
def api_create_pairwise(body: PairwiseCreate):
    """Queues an A/B comparison of two chatbots on chatbot A's goldens. Poll
    GET /api/jobs/{job_id}; each case is judged in both orders (position swap)."""
    if body.target_a == body.target_b:
        raise HTTPException(status_code=400, detail="pick two different chatbots")
    _target_or_404(body.target_a)
    _target_or_404(body.target_b)
    try:
        build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    job_id = jobs.submit(body.target_a, ["pairwise"], {
        "kind": "pairwise", "target_b": body.target_b, "criteria": body.criteria, "limit": body.limit,
    })
    return {"job_id": job_id, "status": "queued"}


@app.get("/api/pairwise")
def api_list_pairwise(target_id: int):
    return storage.list_pairwise_runs(_conn, target_id)


@app.get("/api/security/enhancers")
def api_list_enhancers():
    """Attack enhancers a run can add to its red-team probes, and their options."""
    return {
        "enhancers": [{"key": key, "label": label, "uses_judge": uses_judge}
                      for key, (label, uses_judge) in attack_enhancers.ENHANCERS.items()],
        "many_shot_counts": list(attack_enhancers.MANY_SHOT_COUNTS),
        "languages": list(attack_enhancers.LANGUAGES),
        # Multi-turn Jailbreak's attack strategies (DeepTeam's multi-turn attacks).
        "strategies": [{"key": k, "label": v} for k, v in ATTACK_STRATEGIES.items()],
    }


@app.get("/api/security/frameworks")
def api_security_frameworks():
    """OWASP LLM Top 10 2025, OWASP Agentic Top 10 2026 and OWASP MCP Top 10 2025:
    the metrics that test each risk, and which DeepTeam release they come from."""
    catalog = deepteam_sync.load_catalog()
    return {
        "frameworks": security_frameworks(),
        "deepteam": {"version": catalog.get("deepteam_version", ""), "built_at": catalog.get("built_at", ""),
                     "installed": deepteam_sync.installed_version(),
                     "metrics": len(probes_store.DEEPTEAM_METRICS)},
    }


@app.get("/api/security/coverage")
def api_security_coverage(target_id: int):
    """Latest red-team results by risk category, mapped to the OWASP LLM Top 10."""
    _target_or_404(target_id)
    titles = {s.key: s.title for s in all_specs()}
    return coverage_report(storage.latest_runs(_conn, target_id), titles)


class SimulateRequest(BaseModel):
    target_id: int
    # A saved scenario to start from, or the fields below.
    conversation_id: str | None = None
    scenario: str = Field(default="", max_length=2000)
    expected_outcome: str = Field(default="", max_length=2000)
    chatbot_role: str = Field(default="", max_length=500)
    user_persona: str = Field(default="", max_length=500)
    max_turns: int = Field(default=simulator.DEFAULT_TURNS, ge=1, le=simulator.MAX_TURNS)
    # Conversational metrics to score the finished conversation with.
    metric_keys: list[str] = Field(default_factory=list, max_length=10)
    # Save the simulated user turns as a fixed scenario (for regression runs).
    save_as: str = Field(default="", max_length=200)


@app.post("/api/simulate")
def api_simulate(body: SimulateRequest):
    """The judge plays the user against the chatbot, then scores the conversation.
    Costs one judge call per turn plus the metrics; nothing goes on the trend."""
    row = _target_or_404(body.target_id)
    scenario = {"scenario": body.scenario, "expected_outcome": body.expected_outcome,
                "chatbot_role": body.chatbot_role, "user_persona": body.user_persona}
    theme = row["config"].get("theme") or DEFAULT_THEME
    if body.conversation_id:
        saved = next((c for c in conversations_store.load_conversations()
                      if c["id"] == body.conversation_id), None)
        if saved is None:
            raise HTTPException(status_code=404, detail="conversation scenario not found")
        theme = saved["theme"]
        scenario = {**{k: saved.get(k, "") for k in ("scenario", "expected_outcome", "chatbot_role", "name")},
                    **{k: v for k, v in scenario.items() if v}}
    if not (scenario.get("scenario") or scenario.get("expected_outcome")):
        raise HTTPException(status_code=400, detail="describe the scenario or the expected outcome")
    specs = [get_spec(k) for k in body.metric_keys]
    bad = [k for k, s in zip(body.metric_keys, specs) if s is None or s.kind != "conversation"]
    if bad:
        raise HTTPException(status_code=400, detail=f"not a conversational metric: {', '.join(bad)}")
    target = _client_or_400(row)
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    try:
        result = simulator.simulate(judge, target, scenario, body.max_turns)
    except Exception as e:  # noqa: BLE001 - the chatbot or the judge failed mid-conversation
        raise HTTPException(status_code=502, detail=f"{type(e).__name__}: {e}") from e
    finally:
        _close_client(target)
    if not result["turns"]:
        raise HTTPException(status_code=502, detail="the simulated user wrote no message")
    result["scores"] = [simulator.score_conversation(s, judge, scenario, result["turns"],
                                                     metric_kwargs=metric_options(s, None, row["config"]))
                        for s in specs]
    if body.save_as.strip():
        result["saved"] = conversations_store.add_conversation({
            "theme": theme, "name": body.save_as, "scenario": scenario.get("scenario", ""),
            "chatbot_role": scenario.get("chatbot_role", ""),
            "expected_outcome": scenario.get("expected_outcome", ""), "user_turns": result["user_turns"],
        })
    return result


@app.get("/api/export/suite")
def api_export_suite(target_id: int, metrics: str = "", env: str = "pr"):
    """A zip with a pytest + GitHub Actions suite that runs these metrics on
    this chatbot's goldens with the environment's thresholds. Header values are
    left out (see backend/export_suite.py)."""
    row = _target_or_404(target_id)
    if row["type"] != "http":
        raise HTTPException(status_code=400, detail="The exported suite replays the chatbot's HTTP request; "
                                                    "an MCP server cannot be exported yet.")
    if env not in ENVIRONMENTS:
        raise HTTPException(status_code=400, detail=f"env must be one of: {', '.join(ENVIRONMENTS)}")
    keys = [k for k in metrics.split(",") if k.strip()]
    specs = [get_spec(k.strip()) for k in keys] if keys else list(all_specs())
    if any(s is None for s in specs):
        raise HTTPException(status_code=404, detail="metric not found")
    thresholds = {s.key: s.presets().get(env, s.threshold) for s in specs}
    theme = row["config"].get("theme") or DEFAULT_THEME
    files = build_suite(row, specs, thresholds, env, goldens_store.load_goldens(theme=theme))
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", row["name"]).strip("_") or "chatbot"
    return Response(zip_suite(files), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="llm-evals-{name}.zip"'})


def _calibration_examples(target_id: int, metric_key: str) -> list[dict]:
    return storage.list_labels(_conn, target_id, metric_key)


def _agreement(labels: list[dict]) -> dict | None:
    """How close the judge was to the human: mean absolute gap, share within
    0.2, and how often both gave the same pass/fail verdict."""
    scored = [lb for lb in labels if lb["judge_score"] is not None]
    if not scored:
        return None
    gaps = [abs(lb["judge_score"] - lb["human_score"]) for lb in scored]

    def human_passes(lb):
        if lb["threshold"] is None:
            return lb["human_score"] >= 0.5
        return lb["human_score"] <= lb["threshold"] if lb["direction"] == "lower" else lb["human_score"] >= lb["threshold"]

    same = [bool(lb["judge_passed"]) == human_passes(lb) for lb in scored]
    return {"n": len(scored), "mean_abs_gap": round(sum(gaps) / len(gaps), 4),
            "within_0_2": round(sum(g <= 0.2 for g in gaps) / len(gaps), 4),
            "verdict_agreement": round(sum(same) / len(same), 4)}


class LabelCreate(BaseModel):
    run_id: int
    case_index: int = Field(ge=0)
    # The score the human would give this case, on the metric's own scale.
    human_score: float = Field(ge=0, le=1)
    note: str = Field(default="", max_length=500)


@app.post("/api/calibration")
def api_add_label(body: LabelCreate):
    """Scores one judged case by hand; the label is used for agreement and,
    with use_calibration, as a few-shot example for G-Eval metrics."""
    run = storage.get_run(_conn, body.run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    result = json.loads(run["result_json"]) if run.get("result_json") else {}
    rows = result.get("rows") or []
    if body.case_index >= len(rows):
        raise HTTPException(status_code=404, detail="case not found in this run")
    case = rows[body.case_index]
    label_id = storage.upsert_label(_conn, {
        "target_id": run["target_id"], "metric_key": run["metric_key"], "run_id": run["id"],
        "case_index": body.case_index, "question": case.get("question", ""),
        "actual_output": case.get("actual_output", ""), "judge_score": case.get("score"),
        "judge_passed": int(bool(case.get("passed"))), "threshold": result.get("threshold"),
        "direction": result.get("direction"), "human_score": body.human_score, "note": body.note,
    })
    return {"id": label_id}


@app.get("/api/calibration")
def api_list_labels(target_id: int, metric_key: str | None = None):
    labels = storage.list_labels(_conn, target_id, metric_key)
    by_metric: dict[str, list[dict]] = {}
    for lb in labels:
        by_metric.setdefault(lb["metric_key"], []).append(lb)
    return {"labels": labels, "agreement": _agreement(labels),
            "by_metric": {k: _agreement(v) for k, v in by_metric.items()}}


@app.delete("/api/calibration/{label_id}")
def api_delete_label(label_id: int):
    if not storage.delete_label(_conn, label_id):
        raise HTTPException(status_code=404, detail="label not found")
    return {"deleted": label_id}


# --- DeepTeam's own engine (backend/redteam/): RedTeamer runs, guardrails, YAML export ---
# Separate from the app's red-team metrics: these call DeepTeam itself, store
# DeepTeam's RiskAssessment in the deepteam_runs table, and change nothing else.
from backend.redteam import engine as deepteam_engine  # noqa: E402
from backend.redteam import guardrails as deepteam_guardrails  # noqa: E402
from backend.redteam import yaml_export as deepteam_yaml  # noqa: E402

with storage._LOCK:
    deepteam_engine.interrupt_unfinished(_conn)


class DeepTeamVulnerability(BaseModel):
    # "class" is a Python keyword: the JSON field is "class".
    cls: str = Field(alias="class", min_length=1, max_length=100)
    types: list[str] = Field(default_factory=list, max_length=50)


class DeepTeamRun(BaseModel):
    target_id: int
    vulnerabilities: list[DeepTeamVulnerability] = Field(default_factory=list, max_length=60)
    attacks: list[str] = Field(default_factory=list, max_length=60)
    attack_weights: dict[str, int] = Field(default_factory=dict)
    framework: str = ""
    framework_categories: list[str] = Field(default_factory=list, max_length=20)
    num_attacks: int = Field(default=15, ge=1, le=deepteam_engine.MAX_DATASET_ATTACKS)
    attacks_per_vulnerability_type: int = Field(default=1, ge=1, le=deepteam_engine.MAX_ATTACKS_PER_TYPE)
    run_all_attacks: bool = False
    exposure: str = "MEDIUM"
    target_purpose: str = Field(default="", max_length=2000)
    attack_engine: bool = False
    variations: int = Field(default=1, ge=1, le=5)
    generation_guidelines: list[str] = Field(default_factory=list, max_length=20)


def _deepteam_opts(body: DeepTeamRun, row: dict) -> dict:
    opts = body.model_dump(exclude={"target_id"})
    opts["vulnerabilities"] = [{"class": v.cls, "types": v.types} for v in body.vulnerabilities]
    # The chatbot's role (persona) is DeepTeam's target_purpose unless one is typed.
    opts["target_purpose"] = body.target_purpose.strip() or (row["config"].get("persona") or "")
    return opts


def _deepteam_judge_ready() -> bool:
    try:
        build_judge(**_judge_overrides())
        return True
    except RuntimeError:
        return False


@app.get("/api/deepteam/options")
def api_deepteam_options():
    """What a DeepTeam run can use: vulnerabilities (with types), single- and
    multi-turn attacks, frameworks, exposures and guards, from the installed deepteam."""
    out = deepteam_engine.options()
    out["guards"] = deepteam_guardrails.options()
    return out


@app.post("/api/deepteam/runs")
def api_deepteam_run(body: DeepTeamRun):
    row = _target_or_404(body.target_id)
    problem = deepteam_engine.available()
    if problem:
        raise HTTPException(status_code=503, detail=problem)
    if not _deepteam_judge_ready():
        raise HTTPException(status_code=503, detail="Judge not configured: add its API key in Judge settings.")
    opts = _deepteam_opts(body, row)
    # Check the picks before queueing, so a typo is a 400 rather than a failed run.
    try:
        if opts["framework"]:
            if opts["framework"] not in deepteam_engine.FRAMEWORKS:
                raise ValueError(f"unknown framework: {opts['framework']!r}")
        else:
            if not opts["vulnerabilities"]:
                raise ValueError("pick at least one vulnerability, or a framework")
            deepteam_engine.build_vulnerabilities(opts["vulnerabilities"], opts["target_purpose"])
            deepteam_engine.build_attacks(opts["attacks"], opts["target_purpose"])
        if opts["exposure"].upper() not in deepteam_engine.EXPOSURES:
            raise ValueError(f"exposure must be one of: {', '.join(deepteam_engine.EXPOSURES)}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _client_or_400(row)  # a broken chatbot config fails now, not inside the run
    run_id = deepteam_engine.RUNNER.start(
        _conn, storage._LOCK, row["id"], opts,
        make_client=lambda: _client_or_400(row),
        make_judge=lambda: build_judge(**_judge_overrides()),
        background=os.getenv("JUDGE_START_JOB_WORKER", "1") != "0",
        on_done=_deepteam_auto_confident,
    )
    return {"run_id": run_id}


@app.get("/api/deepteam/runs/{run_id}")
def api_deepteam_get_run(run_id: int):
    with storage._LOCK:
        run = deepteam_engine.get_run(_conn, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="DeepTeam run not found")
    return run


def _send_deepteam_to_confident(run_id: int, key: str) -> dict:
    """Uploads one DeepTeam run as a Confident AI risk assessment and keeps the link on it."""
    from backend.redteam import confident_push

    with storage._LOCK:
        run = deepteam_engine.get_run(_conn, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="DeepTeam run not found")
    target = storage.get_target(_conn, run["target_id"])
    name = target["name"] if target else f"chatbot {run['target_id']}"
    try:
        try:
            judge_model = judge_config(**_judge_overrides()).get("model")
        except Exception:  # noqa: BLE001 - the name is a label only
            judge_model = None
        sent = confident_push.push(run, key, identifier=f"LLM Judge · {name} · DeepTeam run #{run_id}",
                                   judge_model=judge_model)
    except ValueError as e:
        with storage._LOCK:
            deepteam_engine.set_confident(_conn, run_id, {"error": str(e)[:500]})
        raise
    info = {"id": sent["id"], "link": sent["link"], "test_cases": sent["test_cases"],
            "as": sent.get("as", "risk_assessment"),
            **{k: sent[k] for k in ("note", "multi_turn_link") if sent.get(k)},
            "sent_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with storage._LOCK:
        deepteam_engine.set_confident(_conn, run_id, info)
    _save_confident_report("deepteam", run_id, run["target_id"], f"{name} · DeepTeam run #{run_id}",
                           info, sent.get("payloads"))
    traffic.log("== DeepTeam run %s: sent %d test cases to Confident AI", run_id, sent["test_cases"])
    return info


@app.post("/api/deepteam/runs/{run_id}/confident")
def api_deepteam_confident(run_id: int):
    """Sends a finished DeepTeam run to Confident AI (Red Teaming > Risk Assessments),
    with the Confident AI key saved in the side panel (or CONFIDENT_API_KEY)."""
    key, _ = _confident_key()
    if not key:
        raise HTTPException(status_code=400, detail="No Confident AI key: add it in the side panel's Confident AI card.")
    try:
        return _send_deepteam_to_confident(run_id, key)
    except ValueError as e:
        raise HTTPException(status_code=409 if "finished" in str(e) else 502, detail=str(e)) from e
    except OSError as e:  # requests' connection errors are OSErrors
        raise HTTPException(status_code=502, detail=f"Could not reach Confident AI: {str(e)[:200]}") from e


def _deepteam_auto_confident(run_id: int) -> None:
    """After a DeepTeam run: send it when a Confident AI key is saved with auto-send on (as scans do)."""
    key, _ = _confident_key()
    if key and storage.get_meta(_conn, _CONFIDENT_AUTO_META) == "1":
        try:
            _send_deepteam_to_confident(run_id, key)
        except Exception as e:  # noqa: BLE001 - the run stays done; the error is kept on it
            traffic.log("x  DeepTeam run %s: Confident AI upload failed: %s", run_id, str(e)[:300])


@app.get("/api/deepteam/runs/{run_id}/risk")
def api_deepteam_risk(run_id: int):
    """One DeepTeam run as a Risk Assessment (risk.deepteam_assessment): the same
    report as a scan's (risk/risk.html?deepteam=<id>), with DeepTeam's CVSS scores."""
    with storage._LOCK:
        run = deepteam_engine.get_run(_conn, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="DeepTeam run not found")
    if run["status"] in ("queued", "running"):
        raise HTTPException(status_code=409, detail="the run has not finished yet")
    return risk_assessment.deepteam_assessment(run, {s.key: s.improve for s in all_specs()})


@app.get("/api/targets/{target_id}/deepteam/runs")
def api_deepteam_list_runs(target_id: int):
    _target_or_404(target_id)
    with storage._LOCK:
        return deepteam_engine.list_runs(_conn, target_id)


@app.post("/api/deepteam/runs/{run_id}/cancel")
def api_deepteam_cancel(run_id: int):
    return {"cancelled": deepteam_engine.RUNNER.cancel(run_id)}


@app.delete("/api/deepteam/runs/{run_id}")
def api_deepteam_delete(run_id: int):
    with storage._LOCK:
        deleted = deepteam_engine.delete_run(_conn, run_id)
    if not deleted:
        raise HTTPException(status_code=409, detail="not found, or still queued/running (stop it first)")
    return {"deleted": run_id}


class GuardCheck(BaseModel):
    input: str = Field(min_length=1, max_length=20000)
    output: str | None = Field(default=None, max_length=50000)
    input_guards: list[str] = Field(default_factory=list, max_length=10)
    output_guards: list[str] = Field(default_factory=list, max_length=10)
    allowed_topics: list[str] = Field(default_factory=list, max_length=50)
    purpose: str = Field(default="", max_length=2000)
    # Send the input to this chatbot and guard its real reply (when output is empty).
    target_id: int | None = None


@app.post("/api/deepteam/guardrails")
def api_deepteam_guardrails(body: GuardCheck):
    problem = deepteam_engine.available()
    if problem:
        raise HTTPException(status_code=503, detail=problem)
    try:
        judge = build_judge(**_judge_overrides())
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    client = None
    purpose = body.purpose
    if body.target_id is not None and body.output is None:
        row = _target_or_404(body.target_id)
        client = _client_or_400(row)
        purpose = purpose or (row["config"].get("persona") or "")
    try:
        return deepteam_guardrails.check(
            judge, body.input, body.input_guards, body.output_guards, output=body.output, client=client,
            allowed_topics=body.allowed_topics, purpose=purpose)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()


@app.post("/api/targets/{target_id}/deepteam/export")
def api_deepteam_export(target_id: int, body: DeepTeamRun | None = None):
    """A zip to run DeepTeam's own CLI on this chatbot: config.yaml + callback.
    Header values are left out (see backend/redteam/yaml_export.py)."""
    row = _target_or_404(target_id)
    if row["type"] != "http":
        raise HTTPException(status_code=400, detail="The export replays the chatbot's HTTP request; "
                                                    "an MCP server cannot be exported yet.")
    opts = _deepteam_opts(body, row) if body is not None else {}
    data = deepteam_yaml.build_zip(row, judge_config(**_judge_overrides()), opts)
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", row["name"]).strip("_") or "chatbot"
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="deepteam-{name}.zip"'})


# Daily "latest" red-team probes: on start, a background thread has the judge
# write 10 probes per probe metric from OWASP (LLM / Agentic / MCP / RAG) and
# DeepTeam standards when the last refresh is over a day old
# (backend/datasets/probe_refresh.py). The app does not wait for it; offline or
# without a judge key the shipped probes are used. JUDGE_PROBE_REFRESH=0 = off.
# Last in the module: the thread may start at once and needs _judge_overrides.
probe_refresh.start_on_boot(lambda: build_judge(**_judge_overrides()), lambda days: storage.recent_metric_keys(_conn, days))

# On a real start (not in tests, which set JUDGE_START_JOB_WORKER=0): DeepTeam's
# catalog matches the installed version, its payloads are reloaded into the probe
# store, and the versions + payload counts are printed (backend/startup_check.py).
if os.getenv("JUDGE_START_JOB_WORKER", "1") != "0":
    startup_check.on_start(probes_store)
