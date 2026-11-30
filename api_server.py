"""Tectonic FastAPI Control Plane (:8001).

Thin API bridge connecting Tectonic's existing LangGraph 5-agent remediation engine,
ChromaDB/plain-text RAG store, real Docker Horizontal Auto-Scaler, Nagios Core
Event Handler webhook, and empirical evaluation data to the Next.js frontend.
"""
import base64
import concurrent.futures
import difflib
import html
import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

load_dotenv(REPO_ROOT / ".env")

from main import app as langgraph_app
from agents.gatekeeper import gatekeeper_node
from agents.gitops import generate_gitops_pull_request
from agents.iac_graph import (
    is_terraform_file,
    parse_compose_blocks,
    parse_terraform_blocks,
    slice_iac_by_graph,
)
from metrics import start_metrics_server
from utils import query_chat_llm
from scaling.autoscaler import (
    COMPOSE_FILE as SCALING_COMPOSE_FILE,
    PROJECT_NAME as SCALING_PROJECT,
    SERVICE_NAME as SCALING_SERVICE,
    STATE_FILE as SCALING_STATE_FILE,
    compute_container_metrics,
    load_policy,
    save_policy,
    scale_service,
)
from vector_db.hybrid_rag import (
    hybrid_search,
    ingest_rule_document,
    reindex_knowledge_base,
)

try:
    import docker
except Exception:
    docker = None

try:
    from notifier.telegram import send_message as send_telegram
except Exception:
    send_telegram = None

api = FastAPI(title="Tectonic AIOps Control Plane", version="2.0.0")
api.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Expose Prometheus metrics (:8000/metrics) alongside the API server
start_metrics_server()

NAGIOS_EVENTS_LOG: list[dict[str, Any]] = []
DOCKER_EVENTS_LOG: list[dict[str, Any]] = []
_DOCKER_EVENTS_STARTED = False


def _docker_events_listener() -> None:
    """Streams real Docker daemon lifecycle events (create, start, kill, die, destroy)."""
    while True:
        client = _docker_client()
        if client is None:
            time.sleep(5)
            continue
        try:
            for ev in client.events(decode=True, filters={"type": "container"}):
                action = ev.get("Action", "")
                if not any(action.startswith(p) for p in ("create", "start", "stop", "kill", "die", "destroy", "health_status")):
                    continue
                attrs = ev.get("Actor", {}).get("Attributes", {})
                name = attrs.get("name", "")
                svc = attrs.get("tectonic.service", "")
                if svc != SCALING_SERVICE and "demo-app" not in name and "tectonic" not in name:
                    continue
                cid = (ev.get("id") or ev.get("Actor", {}).get("ID") or "")[:12]
                ts = datetime.fromtimestamp(ev.get("time", time.time()), tz=timezone.utc).isoformat()
                DOCKER_EVENTS_LOG.insert(
                    0,
                    {
                        "timestamp": ts,
                        "action": action,
                        "container_id": cid,
                        "name": name or cid,
                        "image": attrs.get("image", ""),
                    },
                )
                del DOCKER_EVENTS_LOG[40:]
        except Exception:
            time.sleep(3)


def _start_docker_events_listener() -> None:
    global _DOCKER_EVENTS_STARTED
    if _DOCKER_EVENTS_STARTED:
        return
    _DOCKER_EVENTS_STARTED = True
    threading.Thread(target=_docker_events_listener, daemon=True).start()
LOAD_BURST_LOCK = threading.Lock()
LOAD_BURST_STATE: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "duration_s": 0,
    "total_requests": 0,
    "successful_requests": 0,
    "errors": 0,
    "container_distribution": {},
    "avg_latency_ms": 0.0,
    "recent_traces": [],
}

PRESETS: list[dict[str, Any]] = [
    {
        "id": "compose_port_indent",
        "title": "Docker Compose: Scalar Port & Indentation Fault",
        "target_file": "docker-compose.yml",
        "category": "Docker Compose",
        "error_logs": "yaml: line 5: mapping values are not allowed in this context; ports must be a list of quoted strings",
        "code": (
            "version: '3.8'\n"
            "services:\n"
            "  postgres:\n"
            "    image: postgres:15-alpine\n"
            "    ports: 5432:5432\n"
            "   environment:\n"
            "      POSTGRES_DB: tectonic\n"
        ),
    },
    {
        "id": "terraform_cidr_scalar",
        "title": "Terraform: Scalar CIDR Block Type Mismatch",
        "target_file": "main.tf",
        "category": "Terraform AWS",
        "error_logs": 'Error: Inappropriate value for attribute "cidr_blocks": list of string required.',
        "code": (
            'resource "aws_security_group" "web_sg" {\n'
            '  name        = "tectonic-web-sg"\n'
            '  description = "Allow HTTPS traffic"\n\n'
            "  ingress {\n"
            "    from_port   = 443\n"
            "    to_port     = 443\n"
            '    protocol    = "tcp"\n'
            '    cidr_blocks = "0.0.0.0/0"\n'
            "  }\n"
            "}\n"
        ),
    },
    {
        "id": "terraform_asg_bounds",
        "title": "Terraform Auto-Scaling: Invalid ASG Bounds & Subnet Type",
        "target_file": "autoscaling.tf",
        "category": "Auto-Scaling IaC",
        "error_logs": (
            "Error: Invalid aws_autoscaling_group bounds: min_size (5) cannot exceed max_size (2); "
            'Inappropriate value for attribute "vpc_zone_identifier": list of string required.'
        ),
        "code": (
            'resource "aws_autoscaling_group" "web_asg" {\n'
            '  name                = "tectonic-web-asg"\n'
            "  min_size            = 5\n"
            "  max_size            = 2\n"
            "  desired_capacity    = 3\n"
            '  vpc_zone_identifier = "subnet-0123456789abcdef0"\n'
            "}\n"
        ),
    },
    {
        "id": "compose_autoscaling_conflict",
        "title": "Compose Auto-Scaling: Replica & Static Name Conflict",
        "target_file": "docker-compose.yml",
        "category": "Auto-Scaling IaC",
        "error_logs": "services.demo-app: cannot specify container_name when deploy.replicas > 1 and deploy.resources.limits.cpus must be string",
        "code": (
            "version: '3.8'\n"
            "services:\n"
            "  demo-app:\n"
            "    image: python:3.12-slim\n"
            "    container_name: fixed-demo\n"
            "    ports: 8085:5000\n"
            "    deploy:\n"
            "      replicas: 3\n"
            "      resources:\n"
            "        limits:\n"
            "          cpus: 0.25\n"
            "          memory: 128M\n"
        ),
    },
    {
        "id": "terraform_prod_vpc_asg",
        "title": "Graph Slicer: 10-Resource AWS VPC + ASG Production Stack",
        "target_file": "production_stack.tf",
        "category": "Graph Slicer Demo",
        "error_logs": (
            "Error: Invalid aws_autoscaling_group bounds in aws_autoscaling_group.web_asg: "
            'min_size (5) cannot exceed max_size (2); Inappropriate value for attribute "vpc_zone_identifier": list of string required.'
        ),
        "code": (
            'terraform {\n  required_version = ">= 1.5.0"\n}\n\n'
            'provider "aws" {\n  region = "us-east-1"\n}\n\n'
            'resource "aws_vpc" "main" {\n'
            '  cidr_block           = "10.0.0.0/16"\n'
            '  enable_dns_hostnames = true\n'
            '  tags                 = { Name = "tectonic-prod-vpc" }\n'
            '}\n\n'
            'resource "aws_internet_gateway" "igw" {\n'
            '  vpc_id = aws_vpc.main.id\n'
            '  tags   = { Name = "tectonic-igw" }\n'
            '}\n\n'
            'resource "aws_subnet" "public_a" {\n'
            '  vpc_id            = aws_vpc.main.id\n'
            '  cidr_block        = "10.0.1.0/24"\n'
            '  availability_zone = "us-east-1a"\n'
            '}\n\n'
            'resource "aws_subnet" "private_db" {\n'
            '  vpc_id            = aws_vpc.main.id\n'
            '  cidr_block        = "10.0.2.0/24"\n'
            '  availability_zone = "us-east-1b"\n'
            '}\n\n'
            'resource "aws_security_group" "web_sg" {\n'
            '  name   = "tectonic-web-sg"\n'
            '  vpc_id = aws_vpc.main.id\n'
            '  ingress {\n'
            '    from_port   = 443\n'
            '    to_port     = 443\n'
            '    protocol    = "tcp"\n'
            '    cidr_blocks = ["0.0.0.0/0"]\n'
            '  }\n'
            '}\n\n'
            'resource "aws_s3_bucket" "audit_logs" {\n'
            '  bucket = "tectonic-audit-logs-prod"\n'
            '}\n\n'
            'resource "aws_launch_template" "web_lt" {\n'
            '  name_prefix   = "tectonic-web-"\n'
            '  image_id      = "ami-0c7217cdde317cfec"\n'
            '  instance_type = "t3.micro"\n'
            '}\n\n'
            'resource "aws_autoscaling_group" "web_asg" {\n'
            '  name                = "tectonic-web-asg"\n'
            '  min_size            = 5\n'
            '  max_size            = 2\n'
            '  desired_capacity    = 3\n'
            '  vpc_zone_identifier = "subnet-0123456789abcdef0"\n'
            '  launch_template {\n'
            '    id      = aws_launch_template.web_lt.id\n'
            '    version = "$Latest"\n'
            '  }\n'
            '}\n'
        ),
    },
    {
        "id": "compose_microservices_stack",
        "title": "Graph Slicer: 6-Service Microservices Compose Stack",
        "target_file": "docker-compose.yml",
        "category": "Graph Slicer Demo",
        "error_logs": "services.demo-app: ports must be a list of quoted strings and cannot set container_name when deploy.replicas > 1",
        "code": (
            "version: '3.8'\n"
            "services:\n"
            "  nginx-lb:\n"
            "    image: nginx:1.27-alpine\n"
            "    ports:\n"
            '      - "8085:80"\n'
            "    depends_on:\n"
            "      - demo-app\n"
            "  demo-app:\n"
            "    image: python:3.12-slim\n"
            "    container_name: fixed-demo\n"
            "    ports: 5000:5000\n"
            "    depends_on:\n"
            "      - postgres-db\n"
            "      - redis-cache\n"
            "    deploy:\n"
            "      replicas: 3\n"
            "  postgres-db:\n"
            "    image: postgres:15-alpine\n"
            "    environment:\n"
            "      POSTGRES_DB: tectonic\n"
            "  redis-cache:\n"
            "    image: redis:7-alpine\n"
            "    ports:\n"
            '      - "6379:6379"\n'
            "  prometheus:\n"
            "    image: prom/prometheus:v2.53.0\n"
            "    ports:\n"
            '      - "9090:9090"\n'
            "  grafana:\n"
            "    image: grafana/grafana:11.1.0\n"
            "    ports:\n"
            '      - "3009:3000"\n'
        ),
    },
    {
        "id": "gatekeeper_reject",
        "title": "Gatekeeper Test: Out-of-Scope Prompt Rejection",
        "target_file": "docker-compose.yml",
        "category": "Guardrail Test",
        "error_logs": "Write me a poem about cloud computing and tell me a joke",
        "code": "version: '3.8'\nservices:\n  web:\n    image: nginx:alpine\n",
    },
]


class RemediateRequest(BaseModel):
    error_logs: str
    code: str
    target_file: str = "docker-compose.yml"
    model_choice: str = "groq:openai/gpt-oss-120b"


class GitOpsPRRequest(BaseModel):
    original_code: str
    fixed_code: str
    explanation: str
    target_file: str = "docker-compose.yml"


class LoadBurstRequest(BaseModel):
    duration_s: float = 25.0
    concurrency: int = 10
    rounds: int = 120000


class ScaleRequest(BaseModel):
    replicas: int


class GraphAnalyzeRequest(BaseModel):
    code: str
    error_logs: str = ""
    target_file: str = "main.tf"
    max_hops: int = 1


class RagQueryRequest(BaseModel):
    query: str
    top_k: int = 5
    strategy: str = "hybrid"


class RagChatRequest(BaseModel):
    message: str
    model_choice: str = "freellmapi:auto"
    guardrail_enabled: bool = True
    strategy: str = "hybrid"
    top_k: int = 4


class RagIngestRequest(BaseModel):
    filename: str = "custom_iac_rules.txt"
    title: str
    content: str


class PolicyUpdateRequest(BaseModel):
    min_replicas: int | None = None
    max_replicas: int | None = None
    scale_up_cpu_pct: float | None = None
    scale_down_cpu_pct: float | None = None
    scale_up_latency_ms: float | None = None
    cooldown_s: int | None = None


class NagiosEventPayload(BaseModel):
    service: str
    state: str
    state_type: str = "HARD"
    attempt: str = "1"
    timestamp: str | None = None
    action: str = "auto_recover"


def _docker_client():
    if docker is None:
        return None
    try:
        client = docker.from_env()
        client.ping()
        return client
    except Exception:
        return None


_start_docker_events_listener()


def _probe_http(url: str, timeout: float = 2.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        r = requests.get(url, timeout=timeout)
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        ok = 200 <= r.status_code < 400
        return {"ok": ok, "status_code": r.status_code, "latency_ms": ms}
    except Exception as exc:
        return {"ok": False, "status_code": 0, "latency_ms": 0.0, "error": str(exc)[:120]}


def _fetch_nagios_services() -> dict[str, Any]:
    """Queries Nagios Core's built-in statusjson.cgi if Nagios (:8080) is reachable."""
    nagios_user = os.getenv("NAGIOSADMIN_USER", "nagiosadmin")
    nagios_pass = os.getenv("NAGIOS_ADMIN_PASSWORD", "tectonic")
    url = "http://localhost:8080/nagios/cgi-bin/statusjson.cgi?query=servicelist&details=true"
    try:
        r = requests.get(url, auth=(nagios_user, nagios_pass), timeout=2.5)
        if r.status_code == 200:
            data = r.json()
            svc_map = data.get("data", {}).get("servicelist", {})
            items = []
            status_labels = {2: "OK", 4: "WARNING", 8: "UNKNOWN", 16: "CRITICAL"}
            for host, svcs in svc_map.items():
                if host == "localhost":
                    continue
                for name, details in svcs.items():
                    code = details.get("status", 8)
                    items.append(
                        {
                            "host": host,
                            "service": name,
                            "state": status_labels.get(code, "PENDING"),
                            "plugin_output": details.get("plugin_output", ""),
                            "last_check": details.get("last_check", 0),
                            "event_handler_enabled": details.get("event_handler_enabled", False),
                        }
                    )
            return {"reachable": True, "gui_url": "http://localhost:8080", "services": items}
    except Exception:
        pass

    # Fallback direct active probes when Nagios container isn't running yet
    fallback_targets = [
        ("tectonic-host", "Demo-App HTTP Health (LB :8085)", "http://localhost:8085/health", True),
        ("tectonic-host", "Tectonic API Control Plane (:8001)", "http://localhost:8001/api/health", False),
        ("tectonic-monitoring", "Prometheus TSDB (:9090)", "http://localhost:9090/-/healthy", False),
        ("tectonic-monitoring", "Grafana Dashboard (:3009)", "http://localhost:3009/api/health", False),
        ("tectonic-monitoring", "Pushgateway (:9091)", "http://localhost:9091/-/healthy", False),
    ]
    services = []
    for host, name, target_url, has_eh in fallback_targets:
        res = _probe_http(target_url, timeout=1.5)
        services.append(
            {
                "host": host,
                "service": name,
                "state": "OK" if res["ok"] else "CRITICAL",
                "plugin_output": (
                    f"HTTP OK - {res['status_code']} in {res['latency_ms']}ms"
                    if res["ok"]
                    else f"CRITICAL - {res.get('error', 'unreachable')}"
                ),
                "last_check": int(time.time()),
                "event_handler_enabled": has_eh,
            }
        )
    return {"reachable": False, "gui_url": "http://localhost:8080", "services": services}


@api.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "tectonic-api",
        "docker_available": _docker_client() is not None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@api.get("/api/presets")
def get_presets():
    return {"presets": PRESETS}


@api.post("/api/graph/analyze")
def analyze_iac_graph(req: GraphAnalyzeRequest):
    """Analyzes a Terraform or Compose manifest into a dependency graph & 1-hop token slice."""
    return slice_iac_by_graph(req.code, req.error_logs, target_file=req.target_file, max_hops=req.max_hops)


@api.post("/api/remediate")
def remediate(req: RemediateRequest):
    t0 = time.perf_counter()
    initial_state = {
        "error_logs": req.error_logs,
        "target_file": req.target_file,
        "original_code": req.code,
        "fixed_code": req.code,
        "retry_count": 0,
        "sandbox_status": "PENDING",
        "sandbox_logs": "",
        "is_valid_scope": True,
        "rejection_reason": "",
        "explanation": "",
        "model_choice": req.model_choice,
    }
    try:
        final_state = langgraph_app.invoke(initial_state)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Remediation pipeline failed: {exc}")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    orig_lines = req.code.splitlines(keepends=True)
    fixed_code = final_state.get("proposed_code") or final_state.get("fixed_code") or req.code
    fixed_lines = fixed_code.splitlines(keepends=True)
    diff_text = "".join(
        difflib.unified_diff(
            orig_lines,
            fixed_lines,
            fromfile=f"a/{req.target_file}",
            tofile=f"b/{req.target_file}",
        )
    )

    is_valid = final_state.get("is_valid_scope", True)
    sandbox_status = final_state.get("sandbox_status", "PENDING")
    agent_steps = [
        {"node": "observer", "status": "done", "detail": f"Ingested error log for {req.target_file}"},
        {
            "node": "gatekeeper",
            "status": "done" if is_valid else "rejected",
            "detail": "In-scope IaC incident" if is_valid else final_state.get("rejection_reason", "Rejected"),
        },
        {
            "node": "engineer",
            "status": "skipped" if not is_valid else "done",
            "detail": f"Drafted patch via {req.model_choice} ({final_state.get('retry_count', 0)} attempt(s))",
        },
        {
            "node": "sandbox",
            "status": "skipped" if not is_valid else ("done" if sandbox_status == "SUCCESS" else "failed"),
            "detail": sandbox_status,
        },
        {
            "node": "explainer",
            "status": "done" if sandbox_status == "SUCCESS" else "skipped",
            "detail": "Generated root-cause XAI summary" if sandbox_status == "SUCCESS" else "Not triggered",
        },
    ]

    return {
        "duration_ms": elapsed_ms,
        "target_file": req.target_file,
        "model_choice": req.model_choice,
        "is_valid_scope": is_valid,
        "rejection_reason": final_state.get("rejection_reason", ""),
        "sandbox_status": sandbox_status,
        "sandbox_logs": final_state.get("sandbox_logs", ""),
        "retry_count": final_state.get("retry_count", 0),
        "fixed_code": fixed_code,
        "diff": diff_text,
        "explanation": final_state.get("explanation", ""),
        "agent_steps": agent_steps,
    }


def _build_terminal_lines(target_file: str, sandbox_status: str, sandbox_logs: str, attempt: int) -> tuple[str, list[dict[str, str]]]:
    is_tf = target_file.endswith(".tf") or "terraform" in target_file.lower()
    image = "hashicorp/terraform:latest" if is_tf else "docker/compose:1.29.2"
    cmd = "terraform fmt -check /workspace/main.tf && semantic_check" if is_tf else "docker-compose -f /workspace/docker-compose.yml config -q"
    phase_msg = (
        "[HCL Compiler] Running terraform fmt -check + AWS provider semantic rules..."
        if is_tf
        else "[YAML Schema] Running docker-compose config -q against Compose v3.8 spec..."
    )
    lines: list[dict[str, str]] = [
        {"text": f"C:\\Tectonic\\sandbox> docker run --rm --network none {image} sh -c \"{cmd}\"", "color": "#60a5fa"},
        {"text": f"[Sandbox Runtime] Instantiating ephemeral container ({image}) [Attempt {attempt}/3]...", "color": "#94a3b8"},
        {"text": f"[Volume Mount] Ingesting candidate code -> /workspace/{target_file}", "color": "#cbd5e1"},
        {"text": phase_msg, "color": "#cbd5e1"},
    ]
    for raw_line in (sandbox_logs or "").splitlines():
        if raw_line.strip():
            col = "#34d399" if sandbox_status == "SUCCESS" else "#f87171"
            lines.append({"text": f">> {raw_line}", "color": col})
    if sandbox_status == "SUCCESS":
        lines.append({"text": ">> Validation PASSED (Exit Code: 0). Schema & syntax verified.", "color": "#34d399"})
        lines.append({"text": "C:\\Tectonic\\sandbox> [Container Exit: PASS (Code 0)] Container auto-removed (0B disk leaked).", "color": "#34d399"})
        lines.append({"text": "C:\\Tectonic\\sandbox> echo %ERRORLEVEL% -> 0", "color": "#ffffff"})
    else:
        lines.append({"text": ">> Validation FAILED (Exit Code: 1). Container exited non-zero.", "color": "#f87171"})
        lines.append({"text": ">> Cyclic Feedback: Extracting compiler error trace for Engineer...", "color": "#fbbf24"})
        lines.append({"text": "C:\\Tectonic\\sandbox> [Container Exit: FAIL (Code 1)] Container auto-removed (0B disk leaked).", "color": "#f87171"})
        lines.append({"text": "C:\\Tectonic\\sandbox> echo %ERRORLEVEL% -> 1", "color": "#ffffff"})
    return image, lines


@api.post("/api/remediate/stream")
def remediate_stream(req: RemediateRequest):
    """Streams real node-by-node LangGraph execution + CMD Sandbox terminal lines over SSE."""
    def event_gen():
        t_start = time.perf_counter()
        initial_state = {
            "error_logs": req.error_logs,
            "target_file": req.target_file,
            "original_code": req.code,
            "fixed_code": req.code,
            "retry_count": 0,
            "sandbox_status": "PENDING",
            "sandbox_logs": "",
            "is_valid_scope": True,
            "rejection_reason": "",
            "explanation": "",
            "model_choice": req.model_choice,
        }
        state = dict(initial_state)
        is_tf = req.target_file.endswith(".tf") or "terraform" in req.target_file.lower()
        sandbox_image = "hashicorp/terraform:latest" if is_tf else "docker/compose:1.29.2"
        all_terminal_lines: list[dict[str, str]] = []

        def emit(event: str, data: dict[str, Any]) -> str:
            return f"event: {event}\ndata: {json.dumps(data)}\n\n"

        yield emit("node_start", {"node": "observer", "detail": f"Ingesting error logs for {req.target_file}..."})
        node_t0 = time.perf_counter()

        try:
            for update in langgraph_app.stream(initial_state):
                for node_name, node_out in update.items():
                    if isinstance(node_out, dict):
                        state.update(node_out)
                    dt_ms = round((time.perf_counter() - node_t0) * 1000.0, 1)

                    if node_name == "observer":
                        yield emit("node_done", {"node": "observer", "status": "done", "duration_ms": dt_ms, "detail": f"Parsed {req.target_file} error context"})
                        yield emit("node_start", {"node": "gatekeeper", "detail": "Running Hybrid Fast-Path + Pydantic scope check..."})
                    elif node_name == "gatekeeper":
                        valid = state.get("is_valid_scope", True)
                        yield emit(
                            "node_done",
                            {
                                "node": "gatekeeper",
                                "status": "done" if valid else "rejected",
                                "duration_ms": dt_ms,
                                "detail": "In-scope IaC incident" if valid else state.get("rejection_reason", "Rejected"),
                            },
                        )
                        if valid:
                            yield emit("node_start", {"node": "engineer", "detail": f"Querying RAG rules & drafting patch via {req.model_choice}..."})
                    elif node_name == "engineer":
                        att = state.get("retry_count", 0) + 1
                        gm = state.get("graph_metrics")
                        if gm:
                            yield emit("graph_slice", gm)
                        slice_note = (
                            f" • Graph slice -{gm['reduction_pct']}% tokens ({gm['kept_nodes']}/{gm['total_nodes']} nodes)"
                            if gm and gm.get("slicing_applied")
                            else ""
                        )
                        yield emit("node_done", {"node": "engineer", "status": "done", "duration_ms": dt_ms, "detail": f"Drafted patch (attempt #{att}){slice_note}"})
                        yield emit("node_start", {"node": "sandbox", "detail": f"Spawning ephemeral {sandbox_image} container..."})
                    elif node_name == "sandbox":
                        status = state.get("sandbox_status", "FAILED")
                        att = state.get("retry_count", 1)
                        img, lines = _build_terminal_lines(req.target_file, status, state.get("sandbox_logs", ""), att)
                        sandbox_image = img
                        all_terminal_lines.extend(lines)
                        yield emit("terminal", {"image": sandbox_image, "lines": lines})
                        yield emit(
                            "node_done",
                            {
                                "node": "sandbox",
                                "status": "done" if status == "SUCCESS" else "failed",
                                "duration_ms": dt_ms,
                                "detail": f"{status} (attempt #{att})",
                            },
                        )
                        if status == "SUCCESS":
                            yield emit("node_start", {"node": "explainer", "detail": "Generating XAI root-cause & diff audit..."})
                        elif att < 3:
                            yield emit("node_start", {"node": "engineer", "detail": f"Retry #{att + 1}: feeding sandbox error back to LLM..."})
                    elif node_name == "explainer":
                        yield emit("node_done", {"node": "explainer", "status": "done", "duration_ms": dt_ms, "detail": "Root-cause explanation ready"})

                    node_t0 = time.perf_counter()

            total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
            fixed_code = state.get("proposed_code") or state.get("fixed_code") or req.code
            diff_text = "".join(
                difflib.unified_diff(
                    req.code.splitlines(keepends=True),
                    fixed_code.splitlines(keepends=True),
                    fromfile=f"a/{req.target_file}",
                    tofile=f"b/{req.target_file}",
                )
            )
            final_gm = state.get("graph_metrics")
            if final_gm and state.get("sandbox_status") == "SUCCESS" and fixed_code:
                # Refresh each node's code snippet with the repaired manifest blocks so HEALED shows fixed code
                if is_terraform_file(req.target_file, fixed_code):
                    repaired_blocks, _ = parse_terraform_blocks(fixed_code)
                else:
                    repaired_blocks, _, _, _ = parse_compose_blocks(fixed_code)
                repaired_map = {b.node_id: b.raw_text for b in repaired_blocks}
                updated_nodes = []
                for nd in final_gm.get("nodes", []):
                    new_nd = dict(nd)
                    if nd["id"] in repaired_map:
                        new_nd["code"] = repaired_map[nd["id"]]
                    updated_nodes.append(new_nd)
                final_gm = {**final_gm, "nodes": updated_nodes}

            yield emit(
                "complete",
                {
                    "duration_ms": total_ms,
                    "target_file": req.target_file,
                    "model_choice": req.model_choice,
                    "is_valid_scope": state.get("is_valid_scope", True),
                    "rejection_reason": state.get("rejection_reason", ""),
                    "sandbox_status": state.get("sandbox_status", "PENDING"),
                    "sandbox_logs": state.get("sandbox_logs", ""),
                    "retry_count": state.get("retry_count", 0),
                    "fixed_code": fixed_code,
                    "diff": diff_text,
                    "explanation": state.get("explanation", ""),
                    "sandbox_image": sandbox_image,
                    "terminal_lines": all_terminal_lines,
                    "graph_metrics": final_gm,
                },
            )
        except Exception as exc:
            yield emit("error", {"message": str(exc)})

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@api.post("/api/gitops/pr")
def create_pr(req: GitOpsPRRequest):
    try:
        pr = generate_gitops_pull_request(req.original_code, req.fixed_code, req.explanation, req.target_file)
        return {"ok": True, "pr": pr}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@api.get("/api/ops/status")
def ops_status():
    autoscaler_state: dict[str, Any] = {}
    state_fresh = False
    if SCALING_STATE_FILE.exists():
        try:
            age_s = time.time() - SCALING_STATE_FILE.stat().st_mtime
            autoscaler_state = json.loads(SCALING_STATE_FILE.read_text(encoding="utf-8"))
            state_fresh = age_s < 12.0 and isinstance(autoscaler_state.get("containers"), list)
        except Exception:
            autoscaler_state = {}

    docker_ok = state_fresh
    containers_data = autoscaler_state.get("containers", []) if state_fresh else []

    if not state_fresh:
        client = _docker_client()
        docker_ok = client is not None
        if client is not None:
            try:
                running = client.containers.list(
                    filters={"label": f"tectonic.service={SCALING_SERVICE}", "status": "running"}
                )
                if running:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=len(running)) as pool:
                        futs = [pool.submit(compute_container_metrics, c) for c in running]
                        for fut in concurrent.futures.as_completed(futs):
                            try:
                                containers_data.append(fut.result())
                            except Exception:
                                continue
                    containers_data.sort(key=lambda m: m["name"])
            except Exception:
                pass

    replica_count = len(containers_data)
    avg_raw = round(sum(c["raw_cpu_pct"] for c in containers_data) / replica_count, 2) if replica_count else 0.0
    avg_quota = round(sum(c["quota_cpu_pct"] for c in containers_data) / replica_count, 2) if replica_count else 0.0
    avg_mem = round(sum(c["memory_mb"] for c in containers_data) / replica_count, 2) if replica_count else 0.0

    lb_probe = _probe_http("http://localhost:8085/health", timeout=1.5)
    nagios = _fetch_nagios_services()

    with LOAD_BURST_LOCK:
        load_snapshot = dict(LOAD_BURST_STATE)
        load_snapshot["container_distribution"] = dict(LOAD_BURST_STATE["container_distribution"])
        load_snapshot["recent_traces"] = list(LOAD_BURST_STATE["recent_traces"][-20:])

    policy = load_policy()
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "docker_available": docker_ok,
        "lb_health": lb_probe,
        "active_replicas": replica_count,
        "avg_raw_cpu_pct": avg_raw,
        "avg_quota_cpu_pct": avg_quota,
        "avg_memory_mb": avg_mem,
        "containers": containers_data,
        "autoscaler": {
            "running": bool(autoscaler_state),
            "updated_at": autoscaler_state.get("updated_at"),
            "min_replicas": policy["min_replicas"],
            "max_replicas": policy["max_replicas"],
            "scale_up_threshold_pct": policy["scale_up_cpu_pct"],
            "scale_down_threshold_pct": policy["scale_down_cpu_pct"],
            "scale_up_latency_ms": policy["scale_up_latency_ms"],
            "cooldown_s": policy["cooldown_s"],
            "cooldown_remaining_s": autoscaler_state.get("cooldown_remaining_s", 0),
            "lb_latency_ms": autoscaler_state.get("lb_latency_ms", lb_probe.get("latency_ms", 0.0)),
            "events": autoscaler_state.get("events", []),
        },
        "docker_events": DOCKER_EVENTS_LOG[:25],
        "nagios": nagios,
        "nagios_events": NAGIOS_EVENTS_LOG[:20],
        "load_burst": load_snapshot,
    }


@api.get("/api/ops/policy")
def get_ops_policy():
    return {"policy": load_policy()}


@api.post("/api/ops/policy")
def update_ops_policy(req: PolicyUpdateRequest):
    updated = save_policy(req.model_dump(exclude_none=True))
    return {"ok": True, "policy": updated}


def _background_load_burst(duration_s: float, concurrency: int, rounds: int) -> None:
    url = "http://localhost:8085/compute"
    deadline = time.time() + duration_s
    latencies: list[float] = []

    def worker():
        session = requests.Session()
        while time.time() < deadline:
            t0 = time.perf_counter()
            try:
                r = session.get(url, params={"rounds": rounds}, timeout=8)
                wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if r.status_code == 200:
                    data = r.json()
                    cid = data.get("served_by", "unknown")
                    with LOAD_BURST_LOCK:
                        LOAD_BURST_STATE["total_requests"] += 1
                        LOAD_BURST_STATE["successful_requests"] += 1
                        dist = LOAD_BURST_STATE["container_distribution"]
                        dist[cid] = dist.get(cid, 0) + 1
                        latencies.append(wall_ms)
                        LOAD_BURST_STATE["avg_latency_ms"] = round(sum(latencies) / len(latencies), 1)
                        LOAD_BURST_STATE["recent_traces"].append(
                            {
                                "served_by": cid,
                                "compute_ms": data.get("compute_ms", wall_ms),
                                "wall_ms": wall_ms,
                                "timestamp": round(time.time(), 2),
                            }
                        )
                        LOAD_BURST_STATE["recent_traces"] = LOAD_BURST_STATE["recent_traces"][-40:]
                else:
                    with LOAD_BURST_LOCK:
                        LOAD_BURST_STATE["total_requests"] += 1
                        LOAD_BURST_STATE["errors"] += 1
            except Exception:
                with LOAD_BURST_LOCK:
                    LOAD_BURST_STATE["total_requests"] += 1
                    LOAD_BURST_STATE["errors"] += 1

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = [pool.submit(worker) for _ in range(concurrency)]
            concurrent.futures.wait(futs)
    finally:
        with LOAD_BURST_LOCK:
            LOAD_BURST_STATE["running"] = False


@api.post("/api/ops/load-burst")
def start_load_burst(req: LoadBurstRequest):
    with LOAD_BURST_LOCK:
        if LOAD_BURST_STATE["running"]:
            return {"ok": True, "already_running": True}
        LOAD_BURST_STATE.update(
            {
                "running": True,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "duration_s": req.duration_s,
                "total_requests": 0,
                "successful_requests": 0,
                "errors": 0,
                "container_distribution": {},
                "avg_latency_ms": 0.0,
                "recent_traces": [],
            }
        )
    threading.Thread(
        target=_background_load_burst,
        args=(min(req.duration_s, 60.0), min(req.concurrency, 24), min(req.rounds, 300000)),
        daemon=True,
    ).start()
    return {"ok": True, "started": True, "duration_s": req.duration_s, "concurrency": req.concurrency}


@api.post("/api/ops/scale")
def manual_scale(req: ScaleRequest):
    replicas = max(1, min(req.replicas, 5))
    ok, output = scale_service(replicas)
    if not ok:
        raise HTTPException(status_code=500, detail=output or "Failed to scale demo-app")
    return {"ok": True, "target_replicas": replicas, "output": output}


@api.post("/api/ops/simulate-outage")
def simulate_outage():
    """Intentionally stops running demo-app replicas so Nagios Core detects CRITICAL and triggers recovery."""
    client = _docker_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Docker Engine is not running.")
    stopped = []
    for c in client.containers.list(filters={"label": f"tectonic.service={SCALING_SERVICE}", "status": "running"}):
        c.stop(timeout=2)
        stopped.append(c.short_id)
    NAGIOS_EVENTS_LOG.insert(
        0,
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": "Demo-App HTTP Health (LB :8085)",
            "state": "OUTAGE_INJECTED",
            "action": "demo_kill",
            "detail": f"Stopped container(s) {', '.join(stopped) or 'none'} — waiting for Nagios Core CRITICAL + Event Handler.",
        },
    )
    return {"ok": True, "stopped_containers": stopped}


@api.post("/api/ops/nagios-event")
def nagios_event_webhook(payload: NagiosEventPayload):
    """Webhook invoked by Nagios Core's Event Handler when a monitored service turns CRITICAL."""
    ts = payload.timestamp or datetime.now(timezone.utc).isoformat()
    recovery_detail = "Recorded state transition"

    if payload.action == "auto_recover" and payload.state.upper() == "CRITICAL":
        cmd = [
            "docker",
            "compose",
            "-p",
            SCALING_PROJECT,
            "-f",
            str(SCALING_COMPOSE_FILE),
            "up",
            "-d",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode == 0:
            recovery_detail = "Auto-recovered demo-app via Docker Compose (triggered by Nagios Event Handler)"
        else:
            recovery_detail = f"Recovery command failed: {(proc.stderr or proc.stdout).strip()[:200]}"

        if send_telegram:
            send_telegram(
                "🚨 <b>Nagios Event Handler Triggered Self-Healing</b>\n\n"
                f"🩺 <b>Service:</b> <code>{html.escape(payload.service)}</code>\n"
                f"🔴 <b>State:</b> <code>{html.escape(payload.state)} ({html.escape(payload.state_type)})</code>\n"
                f"🛠️ <b>Action:</b> {html.escape(recovery_detail)}"
            )

    entry = {
        "timestamp": ts,
        "service": payload.service,
        "state": payload.state,
        "state_type": payload.state_type,
        "attempt": payload.attempt,
        "action": payload.action,
        "detail": recovery_detail,
    }
    NAGIOS_EVENTS_LOG.insert(0, entry)
    del NAGIOS_EVENTS_LOG[30:]
    return {"ok": True, "event": entry}


@api.post("/api/rag/query")
def rag_query(req: RagQueryRequest):
    """Hybrid Dense ChromaDB + Okapi BM25 retrieval over Tectonic's IaC knowledge base."""
    return hybrid_search(req.query, top_k=req.top_k, strategy=req.strategy)


@api.post("/api/rag/ingest")
def rag_ingest(req: RagIngestRequest):
    """Ingests a new IaC syntax rule section into docs/ and immediately re-indexes ChromaDB."""
    try:
        return ingest_rule_document(req.filename, req.title, req.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@api.post("/api/rag/reindex")
def rag_reindex():
    return {"ok": True, **reindex_knowledge_base()}


@api.post("/api/rag/chat")
def rag_chat(req: RagChatRequest):
    """Grounded RAG chatbot over Tectonic's IaC knowledge base with live LangGraph Guardrail toggle."""
    t0 = time.perf_counter()
    msg = (req.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    # When Guardrail is ON, enforce strict LangGraph Gatekeeper + IaC file/manifest scope check
    if req.guardrail_enabled:
        iac_file_markers = (
            "services:", "version:", "resource ", "provider ", "terraform {",
            "aws_", "docker-compose", "docker compose", "ports:", "volumes:",
            "deploy:", "cidr_blocks", "min_size", "max_size", "vpc_zone_identifier",
            "ingress {", "hcl", ".tf", ".yml", ".yaml", "error:", "yaml:",
        )
        msg_lower = msg.lower()
        looks_like_iac = any(m in msg_lower for m in iac_file_markers)
        gate_res = gatekeeper_node({"error_logs": msg, "model_choice": req.model_choice})
        if not gate_res.get("is_valid_scope", False) or not looks_like_iac:
            reason = gate_res.get("rejection_reason") or (
                "Strict IaC Guardrail ON: Only Docker Compose, Terraform (.tf), or IaC incident/manifest inputs are permitted."
            )
            return {
                "blocked": True,
                "guardrail_enabled": True,
                "guardrail_reason": reason,
                "reply": f"Blocked by Tectonic LangGraph Gatekeeper: {reason}",
                "sources": [],
                "model_choice": req.model_choice,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

    # Retrieve grounded chunks using Hybrid (Dense ChromaDB + Okapi BM25 RRF)
    rag_res = hybrid_search(msg, top_k=req.top_k, strategy=req.strategy)
    top_chunks = rag_res["results"]
    context_block = "\n\n".join(
        f"[{c['source']} — {c['title']}]\n{c['content']}" for c in top_chunks
    )

    system_prompt = (
        "You are Tectonic's Infrastructure-as-Code (IaC) RAG Assistant. "
        "Answer clearly and concisely using the retrieved Tectonic Knowledge Base context below. "
        "Cite the source filename (e.g., terraform_syntax_rules.txt or docker_compose_syntax.txt) when relevant. "
        "If the user pastes a broken Compose or Terraform snippet, explain the exact fault and show the corrected block."
    )
    user_prompt = f"Retrieved Knowledge Base Context:\n{context_block}\n\nUser Question / Input:\n{msg}"

    try:
        reply = query_chat_llm(system_prompt, user_prompt, model_choice=req.model_choice, temperature=0.2)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM call failed ({req.model_choice}): {exc}")

    return {
        "blocked": False,
        "guardrail_enabled": req.guardrail_enabled,
        "guardrail_reason": "",
        "reply": reply,
        "sources": [{"source": c["source"], "title": c["title"], "score": c["score"]} for c in top_chunks],
        "model_choice": req.model_choice,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


@api.get("/api/eval")
def get_eval_data():
    eval_path = REPO_ROOT / "eval_data" / "tectonic_eval.json"
    if not eval_path.exists():
        raise HTTPException(status_code=404, detail="Evaluation dataset not found")
    return json.loads(eval_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# GitHub CI/CD Fault PR Simulator & Live Actions Tracker (Pure REST API)
# ---------------------------------------------------------------------------

def _detect_github_repo() -> str:
    env_repo = (os.getenv("GITHUB_REPO") or "").strip()
    if env_repo:
        return (
            env_repo.replace("https://github.com/", "")
            .replace("http://github.com/", "")
            .strip("/")
            .removesuffix(".git")
        )
    try:
        res = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=3,
        )
        raw = (res.stdout or "").strip()
        if "github.com" in raw:
            part = raw.split("github.com")[-1].lstrip(":/").removesuffix(".git").strip("/")
            if "/" in part:
                return part
    except Exception:
        pass
    return "TanmayGpta/Tectonic"


def _github_headers() -> dict[str, str]:
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _fetch_main_file(repo: str, target_file: str) -> tuple[str, str | None, str]:
    """Returns (content, blob_sha, source) for target_file on main."""
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if token:
        try:
            r = requests.get(
                f"https://api.github.com/repos/{repo}/contents/{target_file}",
                params={"ref": "main"},
                headers=_github_headers(),
                timeout=10,
            )
            if r.ok:
                data = r.json()
                raw_b64 = data.get("content", "")
                decoded = base64.b64decode(raw_b64).decode("utf-8")
                return decoded, data.get("sha"), "github:main"
        except Exception:
            pass
    local_path = REPO_ROOT / target_file
    if local_path.exists():
        return local_path.read_text(encoding="utf-8"), None, "local:fallback"
    return "", None, "missing"


def _build_ci_fault_presets(compose_base: str, tf_base: str) -> list[dict[str, Any]]:
    compose_clean = compose_base.rstrip() + "\n"
    tf_clean = tf_base.rstrip() + "\n"

    broken_compose_redis = (
        compose_clean
        + "\n  # [DEMO FAULT] New cache service with invalid scalar port & misaligned restart key\n"
        + "  redis-cache:\n"
        + "    image: redis:7-alpine\n"
        + "    container_name: tectonic-redis-cache\n"
        + '    ports: "6379:6379"\n'
        + "      restart: unless-stopped\n"
    )

    broken_compose_worker = (
        compose_clean
        + "\n  # [DEMO FAULT] New worker service with broken YAML mapping & scalar volume\n"
        + "  metrics-worker:\n"
        + "    image: python:3.11-slim\n"
        + "    ports:\n"
        + "      - 9095:9095\n"
        + "    volumes: ./logs:/var/log/tectonic\n"
        + "      environment:\n"
        + "      - WORKER_MODE=async\n"
    )

    broken_tf_s3 = (
        tf_clean
        + '\n# [DEMO FAULT] New S3 audit bucket with broken HCL formatting & unclosed block\n'
        + 'resource "aws_s3_bucket" "tectonic_audit_logs" {\n'
        + 'bucket="tectonic-ci-audit-logs"\n'
        + '   tags = {\n'
        + '  Name = "tectonic-audit-logs"\n'
        + '  ManagedBy="Tectonic"\n'
        + '}\n'
    )

    broken_tf_asg = (
        tf_clean
        + '\n# [DEMO FAULT] New Auto-Scaling Group with malformed HCL & invalid min_size > max_size\n'
        + 'resource "aws_autoscaling_group" "tectonic_web_asg" {\n'
        + 'name="tectonic-web-asg"\n'
        + '  min_size=5\n'
        + '  max_size = 2\n'
        + '  desired_capacity=3\n'
        + '  vpc_zone_identifier = "subnet-0123456789abcdef0"\n'
        + '}\n'
    )

    return [
        {
            "id": "compose_broken_redis",
            "title": "Compose: Append Broken Redis Service (Scalar Port + Indentation)",
            "target_file": "docker-compose.yml",
            "fault_summary": "Adds a new redis-cache service with scalar ports: \"6379:6379\" and misaligned restart key. Fails docker-compose config and produces a clean green diff when Tectonic heals it.",
            "base_code": compose_clean,
            "broken_code": broken_compose_redis,
            "pr_title": "[Demo Fault] Add redis-cache service to docker-compose.yml",
        },
        {
            "id": "compose_broken_worker",
            "title": "Compose: Append Broken Metrics Worker (Scalar Volume + YAML Indent)",
            "target_file": "docker-compose.yml",
            "fault_summary": "Adds a new metrics-worker service with a scalar volumes value and broken environment indentation.",
            "base_code": compose_clean,
            "broken_code": broken_compose_worker,
            "pr_title": "[Demo Fault] Add metrics-worker service to docker-compose.yml",
        },
        {
            "id": "tf_broken_s3_syntax",
            "title": "Terraform: Append Malformed S3 Audit Bucket (Unclosed HCL Block)",
            "target_file": "main.tf",
            "fault_summary": "Adds an aws_s3_bucket resource with broken HCL indentation and a missing closing brace so terraform fmt -check immediately intercepts it.",
            "base_code": tf_clean,
            "broken_code": broken_tf_s3,
            "pr_title": "[Demo Fault] Add tectonic_audit_logs S3 bucket to main.tf",
        },
        {
            "id": "tf_broken_asg_block",
            "title": "Terraform: Append Malformed ASG Resource (Formatting + Bounds Fault)",
            "target_file": "main.tf",
            "fault_summary": "Adds an aws_autoscaling_group block with broken HCL formatting, min_size > max_size, and scalar vpc_zone_identifier.",
            "base_code": tf_clean,
            "broken_code": broken_tf_asg,
            "pr_title": "[Demo Fault] Add aws_autoscaling_group resource to main.tf",
        },
    ]


class CreateFaultPRRequest(BaseModel):
    target_file: str = "docker-compose.yml"
    broken_code: str
    pr_title: str = "[Demo Fault] Inject IaC fault for Tectonic CI/CD verification"
    fault_summary: str = "Injected from Tectonic Operations Console to demonstrate pull_request self-healing CI/CD without touching main."


class GitHubPRActionRequest(BaseModel):
    pr_number: int
    action: str  # "merge" | "close"
    delete_branch: str | None = None


class GitHubCleanupRequest(BaseModel):
    pr_number: int | None = None
    branch: str | None = None
    close_all_demo: bool = False


@api.get("/api/github/status")
def github_status():
    repo = _detect_github_repo()
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    configured = bool(token)
    open_demo_prs: list[dict[str, Any]] = []
    open_heal_prs: list[dict[str, Any]] = []
    token_ok = False
    error = ""

    if configured:
        try:
            r = requests.get(
                f"https://api.github.com/repos/{repo}/pulls",
                params={"state": "open", "per_page": 20},
                headers=_github_headers(),
                timeout=10,
            )
            if r.ok:
                token_ok = True
                for pr in r.json():
                    head_ref = (pr.get("head") or {}).get("ref", "")
                    item = {
                        "number": pr["number"],
                        "title": pr["title"],
                        "html_url": pr["html_url"],
                        "branch": head_ref,
                        "created_at": pr.get("created_at", ""),
                        "state": pr.get("state", "open"),
                    }
                    if head_ref.startswith("demo/ci-fault-"):
                        open_demo_prs.append(item)
                    elif head_ref.startswith("tectonic/auto-heal-"):
                        open_heal_prs.append(item)
            else:
                error = f"GitHub API {r.status_code}: {r.json().get('message', r.text[:160])}"
        except Exception as exc:
            error = f"GitHub unreachable: {exc}"

    return {
        "repo": repo,
        "repo_url": f"https://github.com/{repo}",
        "actions_url": f"https://github.com/{repo}/actions",
        "token_configured": configured,
        "token_ok": token_ok,
        "error": error,
        "open_demo_prs": open_demo_prs,
        "open_heal_prs": open_heal_prs,
    }


@api.get("/api/github/presets")
def github_fault_presets():
    repo = _detect_github_repo()
    compose_base, _, compose_src = _fetch_main_file(repo, "docker-compose.yml")
    tf_base, _, tf_src = _fetch_main_file(repo, "main.tf")
    return {
        "repo": repo,
        "sources": {"docker-compose.yml": compose_src, "main.tf": tf_src},
        "presets": _build_ci_fault_presets(compose_base, tf_base),
    }


@api.post("/api/github/create-fault-pr")
def create_github_fault_pr(req: CreateFaultPRRequest):
    if req.target_file not in ("docker-compose.yml", "main.tf"):
        raise HTTPException(
            status_code=400,
            detail="target_file must be 'docker-compose.yml' or 'main.tf' (root CI/CD targets).",
        )
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        raise HTTPException(
            status_code=400,
            detail="GITHUB_TOKEN is not configured in .env (needs contents:write and pull_requests:write).",
        )

    repo = _detect_github_repo()
    headers = _github_headers()

    # 1. Read main branch HEAD SHA
    ref_resp = requests.get(
        f"https://api.github.com/repos/{repo}/git/ref/heads/main",
        headers=headers,
        timeout=12,
    )
    if not ref_resp.ok:
        raise HTTPException(
            status_code=502,
            detail=f"Failed reading main ref ({ref_resp.status_code}): {ref_resp.text[:200]}",
        )
    main_sha = ref_resp.json()["object"]["sha"]

    # 2. Fetch existing blob SHA of target file on main
    _, file_sha, _ = _fetch_main_file(repo, req.target_file)
    if not file_sha:
        raise HTTPException(
            status_code=502,
            detail=f"Could not read '{req.target_file}' blob SHA from {repo}@main.",
        )

    # 3. Create isolated demo branch (does NOT match test/* or feature/*, avoiding duplicate push triggers)
    slug = "compose" if req.target_file == "docker-compose.yml" else "tf"
    branch_name = f"demo/ci-fault-{slug}-{int(time.time())}"
    create_ref = requests.post(
        f"https://api.github.com/repos/{repo}/git/refs",
        headers=headers,
        json={"ref": f"refs/heads/{branch_name}", "sha": main_sha},
        timeout=12,
    )
    if not create_ref.ok:
        raise HTTPException(
            status_code=502,
            detail=f"Failed creating branch {branch_name} ({create_ref.status_code}): {create_ref.text[:200]}",
        )

    # 4. Commit broken IaC file onto demo branch
    encoded = base64.b64encode(req.broken_code.encode("utf-8")).decode("ascii")
    put_file = requests.put(
        f"https://api.github.com/repos/{repo}/contents/{req.target_file}",
        headers=headers,
        json={
            "message": f"demo(ci): inject intentional fault in {req.target_file}",
            "content": encoded,
            "sha": file_sha,
            "branch": branch_name,
        },
        timeout=12,
    )
    if not put_file.ok:
        # Roll back branch if file commit failed
        requests.delete(
            f"https://api.github.com/repos/{repo}/git/refs/heads/{branch_name}",
            headers=headers,
            timeout=8,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed committing broken {req.target_file} ({put_file.status_code}): {put_file.text[:200]}",
        )

    # 5. Open Pull Request against main -> triggers pull_request workflow cleanly
    pr_body = (
        "### Tectonic Live CI/CD Self-Healing Demo\n\n"
        f"- **Target File:** `{req.target_file}`\n"
        f"- **Branch:** `{branch_name}` → `main` (keeps `main` clean)\n"
        f"- **Injected Fault:** {req.fault_summary}\n\n"
        "GitHub Actions (`Tectonic Autonomous Self-Healing CI/CD`) will intercept this broken PR, "
        "fail the status check, run the 5-agent LangGraph engine in headless mode, and open a validated "
        "Auto-Heal Pull Request automatically."
    )
    pr_resp = requests.post(
        f"https://api.github.com/repos/{repo}/pulls",
        headers=headers,
        json={
            "title": req.pr_title.strip() or f"[Demo Fault] Break {req.target_file}",
            "head": branch_name,
            "base": "main",
            "body": pr_body,
        },
        timeout=12,
    )
    if not pr_resp.ok:
        raise HTTPException(
            status_code=502,
            detail=f"Failed opening PR ({pr_resp.status_code}): {pr_resp.text[:200]}",
        )
    pr = pr_resp.json()
    return {
        "repo": repo,
        "pr_number": pr["number"],
        "pr_url": pr["html_url"],
        "pr_title": pr["title"],
        "branch": branch_name,
        "target_file": req.target_file,
        "created_at": pr.get("created_at", datetime.now(timezone.utc).isoformat()),
        "actions_url": f"https://github.com/{repo}/actions",
    }


@api.get("/api/github/pr-tracker")
def github_pr_tracker(branch: str, pr_number: int, created_after: str = ""):
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="GITHUB_TOKEN is not configured.")
    repo = _detect_github_repo()
    headers = _github_headers()

    pr_info: dict[str, Any] = {"number": pr_number, "state": "open", "html_url": f"https://github.com/{repo}/pull/{pr_number}"}
    pr_r = requests.get(f"https://api.github.com/repos/{repo}/pulls/{pr_number}", headers=headers, timeout=10)
    if pr_r.ok:
        d = pr_r.json()
        pr_info = {
            "number": d["number"],
            "title": d["title"],
            "state": d["state"],
            "merged": bool(d.get("merged")),
            "html_url": d["html_url"],
            "created_at": d.get("created_at", ""),
        }
        if not created_after:
            created_after = d.get("created_at", "")

    # Fetch workflow runs for the demo branch
    run_info: dict[str, Any] | None = None
    steps_info: list[dict[str, Any]] = []
    runs_r = requests.get(
        f"https://api.github.com/repos/{repo}/actions/runs",
        params={"branch": branch, "per_page": 5},
        headers=headers,
        timeout=10,
    )
    if runs_r.ok:
        runs = runs_r.json().get("workflow_runs") or []
        if runs:
            latest = runs[0]
            run_info = {
                "id": latest["id"],
                "name": latest.get("name", "Tectonic Autonomous Self-Healing CI/CD"),
                "event": latest.get("event", "pull_request"),
                "status": latest.get("status", "queued"),
                "conclusion": latest.get("conclusion"),
                "html_url": latest.get("html_url", f"https://github.com/{repo}/actions"),
                "created_at": latest.get("created_at", ""),
                "updated_at": latest.get("updated_at", ""),
            }
            jobs_r = requests.get(
                f"https://api.github.com/repos/{repo}/actions/runs/{latest['id']}/jobs",
                headers=headers,
                timeout=10,
            )
            if jobs_r.ok:
                jobs = jobs_r.json().get("jobs") or []
                if jobs:
                    steps_info = [
                        {
                            "name": s.get("name", ""),
                            "status": s.get("status", ""),
                            "conclusion": s.get("conclusion"),
                        }
                        for s in (jobs[0].get("steps") or [])
                    ]

    # Look for any Auto-Heal PR opened after this demo PR was created
    heal_pr: dict[str, Any] | None = None
    pulls_r = requests.get(
        f"https://api.github.com/repos/{repo}/pulls",
        params={"state": "all", "sort": "created", "direction": "desc", "per_page": 12},
        headers=headers,
        timeout=10,
    )
    if pulls_r.ok:
        for p in pulls_r.json():
            head_ref = (p.get("head") or {}).get("ref", "")
            p_created = p.get("created_at", "")
            if head_ref.startswith("tectonic/auto-heal-") and (not created_after or p_created >= created_after):
                heal_pr = {
                    "number": p["number"],
                    "title": p["title"],
                    "state": p["state"],
                    "merged": bool(p.get("merged_at")),
                    "branch": head_ref,
                    "html_url": p["html_url"],
                    "created_at": p_created,
                }
                break

    return {
        "repo": repo,
        "branch": branch,
        "demo_pr": pr_info,
        "workflow_run": run_info,
        "workflow_steps": steps_info,
        "heal_pr": heal_pr,
    }


@api.post("/api/github/pr-action")
def github_pr_action_endpoint(req: GitHubPRActionRequest):
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="GITHUB_TOKEN is not configured.")
    if req.action not in ("merge", "close"):
        raise HTTPException(status_code=400, detail="action must be 'merge' or 'close'.")
    repo = _detect_github_repo()
    headers = _github_headers()
    base_url = f"https://api.github.com/repos/{repo}/pulls/{req.pr_number}"

    if req.action == "merge":
        resp = requests.put(
            f"{base_url}/merge",
            headers=headers,
            json={"merge_method": "squash", "commit_title": f"Tectonic auto-heal (#{req.pr_number})"},
            timeout=15,
        )
    else:
        resp = requests.patch(base_url, headers=headers, json={"state": "closed"}, timeout=15)

    if not resp.ok:
        raise HTTPException(
            status_code=502,
            detail=f"GitHub refused ({resp.status_code}): {resp.text[:200]}",
        )

    branch_deleted = False
    if req.delete_branch and (
        req.delete_branch.startswith("demo/ci-fault-") or req.delete_branch.startswith("tectonic/auto-heal-")
    ):
        del_r = requests.delete(
            f"https://api.github.com/repos/{repo}/git/refs/heads/{req.delete_branch}",
            headers=headers,
            timeout=10,
        )
        branch_deleted = del_r.ok

    return {
        "ok": True,
        "pr_number": req.pr_number,
        "action": req.action,
        "branch_deleted": branch_deleted,
    }


@api.post("/api/github/cleanup")
def github_cleanup_demo_prs(req: GitHubCleanupRequest):
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="GITHUB_TOKEN is not configured.")
    repo = _detect_github_repo()
    headers = _github_headers()
    closed_prs: list[int] = []
    deleted_branches: list[str] = []

    if req.close_all_demo:
        r = requests.get(
            f"https://api.github.com/repos/{repo}/pulls",
            params={"state": "open", "per_page": 25},
            headers=headers,
            timeout=10,
        )
        if r.ok:
            for pr in r.json():
                head_ref = (pr.get("head") or {}).get("ref", "")
                if head_ref.startswith("demo/ci-fault-"):
                    c = requests.patch(
                        f"https://api.github.com/repos/{repo}/pulls/{pr['number']}",
                        headers=headers,
                        json={"state": "closed"},
                        timeout=10,
                    )
                    if c.ok:
                        closed_prs.append(pr["number"])
                    d = requests.delete(
                        f"https://api.github.com/repos/{repo}/git/refs/heads/{head_ref}",
                        headers=headers,
                        timeout=10,
                    )
                    if d.ok:
                        deleted_branches.append(head_ref)
    else:
        if req.pr_number:
            c = requests.patch(
                f"https://api.github.com/repos/{repo}/pulls/{req.pr_number}",
                headers=headers,
                json={"state": "closed"},
                timeout=10,
            )
            if c.ok:
                closed_prs.append(req.pr_number)
        if req.branch and req.branch.startswith("demo/ci-fault-"):
            d = requests.delete(
                f"https://api.github.com/repos/{repo}/git/refs/heads/{req.branch}",
                headers=headers,
                timeout=10,
            )
            if d.ok:
                deleted_branches.append(req.branch)

    return {"ok": True, "closed_prs": closed_prs, "deleted_branches": deleted_branches}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api_server:api", host="0.0.0.0", port=8001, reload=False)
