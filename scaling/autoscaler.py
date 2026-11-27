"""Real Docker Horizontal Auto-Scaler for Tectonic.

Reads genuine Linux cgroup CPU% and memory usage from Docker Engine stats,
scales `demo-app` replicas horizontally via `docker compose up -d --scale`,
pushes live telemetry to Prometheus Pushgateway, writes an inspectable state
snapshot for the FastAPI/Next.js dashboard and Nagios checks, and sends
Telegram alerts on scale-out / scale-in events.
"""
import argparse
import concurrent.futures
import html
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import docker
from prometheus_client import CollectorRegistry, Counter, Gauge, push_to_gateway

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from notifier.telegram import send_message as send_telegram
except Exception:
    send_telegram = None

COMPOSE_FILE = Path(__file__).resolve().parent / "docker-compose.yml"
STATE_FILE = Path(__file__).resolve().parent / "autoscaler_state.json"
PROJECT_NAME = "tectonic-scaling"
SERVICE_NAME = "demo-app"
DEFAULT_CPU_LIMIT = 0.25  # matches scaling/docker-compose.yml cpus: 0.25


def compute_container_metrics(container) -> dict[str, Any]:
    """Computes real cgroup CPU% (Docker CLI formula) and quota-normalized CPU%."""
    stats = container.stats(stream=False)

    cpu_stats = stats.get("cpu_stats", {})
    precpu_stats = stats.get("precpu_stats", {})

    cpu_total = cpu_stats.get("cpu_usage", {}).get("total_usage", 0)
    pre_total = precpu_stats.get("cpu_usage", {}).get("total_usage", 0)
    system_total = cpu_stats.get("system_cpu_usage", 0)
    pre_system = precpu_stats.get("system_cpu_usage", 0)

    online_cpus = (
        cpu_stats.get("online_cpus")
        or len(cpu_stats.get("cpu_usage", {}).get("percpu_usage") or [])
        or 1
    )

    cpu_delta = cpu_total - pre_total
    system_delta = system_total - pre_system
    raw_cpu_pct = 0.0
    if system_delta > 0 and cpu_delta > 0:
        raw_cpu_pct = (cpu_delta / system_delta) * online_cpus * 100.0

    # Derive actual cgroup CPU limit from container HostConfig NanoCpus if set
    host_cfg = container.attrs.get("HostConfig", {})
    nano_cpus = host_cfg.get("NanoCpus") or 0
    cpu_limit = (nano_cpus / 1e9) if nano_cpus > 0 else DEFAULT_CPU_LIMIT
    quota_cpu_pct = min(100.0, (raw_cpu_pct / cpu_limit)) if cpu_limit > 0 else raw_cpu_pct

    mem_stats = stats.get("memory_stats", {})
    mem_usage = mem_stats.get("usage", 0)
    cache = mem_stats.get("stats", {}).get("cache", 0)
    mem_mb = max(0.0, (mem_usage - cache) / (1024 * 1024))
    mem_limit_mb = (mem_stats.get("limit", 0) / (1024 * 1024)) or 128.0

    return {
        "id": container.short_id,
        "hostname": container.attrs.get("Config", {}).get("Hostname", container.short_id),
        "name": container.name,
        "status": container.status,
        "raw_cpu_pct": round(raw_cpu_pct, 2),
        "quota_cpu_pct": round(quota_cpu_pct, 2),
        "cpu_limit_cores": round(cpu_limit, 2),
        "memory_mb": round(mem_mb, 2),
        "memory_limit_mb": round(mem_limit_mb, 1),
    }


def scale_service(target_replicas: int) -> tuple[bool, str]:
    cmd = [
        "docker",
        "compose",
        "-p",
        PROJECT_NAME,
        "-f",
        str(COMPOSE_FILE),
        "up",
        "-d",
        "--scale",
        f"{SERVICE_NAME}={target_replicas}",
        "--no-recreate",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode == 0, output


def push_autoscaler_metrics(
    pushgateway_url: str,
    replicas: int,
    avg_raw_cpu: float,
    avg_quota_cpu: float,
    avg_mem_mb: float,
    scale_up_total: int,
    scale_down_total: int,
) -> None:
    if not pushgateway_url:
        return
    try:
        reg = CollectorRegistry()
        Gauge("tectonic_active_replicas", "Active demo-app container replicas", registry=reg).set(replicas)
        Gauge("tectonic_demo_app_cpu_percent", "Average raw core CPU% across demo-app replicas", registry=reg).set(avg_raw_cpu)
        Gauge("tectonic_demo_app_quota_percent", "Average cgroup CPU quota utilization% across demo-app replicas", registry=reg).set(avg_quota_cpu)
        Gauge("tectonic_demo_app_memory_mb", "Average RAM MiB across demo-app replicas", registry=reg).set(avg_mem_mb)
        c_up = Counter("tectonic_autoscaler_scale_up_total", "Total scale-out actions triggered", registry=reg)
        if scale_up_total > 0:
            c_up.inc(scale_up_total)
        c_down = Counter("tectonic_autoscaler_scale_down_total", "Total scale-in actions triggered", registry=reg)
        if scale_down_total > 0:
            c_down.inc(scale_down_total)
        push_to_gateway(pushgateway_url, job="tectonic_autoscaler", registry=reg)
    except Exception as exc:
        print(f"[AutoScaler] Pushgateway push skipped ({exc})")


def notify_telegram(action: str, prev: int, target: int, quota_cpu: float, raw_cpu: float) -> None:
    if not send_telegram:
        return
    emoji = "📈" if action == "scale_up" else "📉"
    label = "SCALE-OUT" if action == "scale_up" else "SCALE-IN"
    msg = (
        f"{emoji} <b>Tectonic Auto-Scaler: {label}</b>\n\n"
        f"🐳 <b>Service:</b> <code>{html.escape(SERVICE_NAME)}</code>\n"
        f"🔁 <b>Replicas:</b> <code>{prev} → {target}</code>\n"
        f"🔥 <b>Avg CPU Quota:</b> <code>{quota_cpu:.1f}%</code> (raw core: <code>{raw_cpu:.1f}%</code>)"
    )
    send_telegram(msg)


def write_state(payload: dict[str, Any]) -> None:
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def run_loop(args: argparse.Namespace) -> None:
    client = docker.from_env()
    events: list[dict[str, Any]] = []
    last_scale_ts = 0.0
    scale_up_count = 0
    scale_down_count = 0
    low_cpu_streak = 0

    print(
        f"[AutoScaler] Watching '{SERVICE_NAME}' | min={args.min_replicas} max={args.max_replicas} "
        f"| scale_up>{args.scale_up_cpu}% scale_down<{args.scale_down_cpu}% | cooldown={args.cooldown}s"
    )

    while True:
        now = time.time()
        iso_now = datetime.now(timezone.utc).isoformat()
        containers = client.containers.list(
            filters={"label": f"tectonic.service={SERVICE_NAME}", "status": "running"}
        )

        metrics = []
        if containers:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(containers)) as pool:
                futs = [pool.submit(compute_container_metrics, c) for c in containers]
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        metrics.append(fut.result())
                    except Exception:
                        continue
            metrics.sort(key=lambda m: m["name"])

        replica_count = len(metrics)
        avg_raw = round(sum(m["raw_cpu_pct"] for m in metrics) / replica_count, 2) if replica_count else 0.0
        avg_quota = round(sum(m["quota_cpu_pct"] for m in metrics) / replica_count, 2) if replica_count else 0.0
        avg_mem = round(sum(m["memory_mb"] for m in metrics) / replica_count, 2) if replica_count else 0.0

        decision = "steady"
        cooldown_left = max(0, int(args.cooldown - (now - last_scale_ts)))

        if replica_count > 0 and cooldown_left == 0:
            if avg_quota >= args.scale_up_cpu and replica_count < args.max_replicas:
                target = args.max_replicas
                ok, out = scale_service(target)
                decision = f"scaled_up_{replica_count}_to_{target}"
                low_cpu_streak = 0
                if ok:
                    last_scale_ts = time.time()
                    scale_up_count += 1
                    events.insert(
                        0,
                        {
                            "timestamp": iso_now,
                            "action": "scale_up",
                            "from_replicas": replica_count,
                            "to_replicas": target,
                            "avg_quota_cpu_pct": avg_quota,
                            "avg_raw_cpu_pct": avg_raw,
                            "reason": f"Avg cgroup CPU quota {avg_quota:.1f}% >= {args.scale_up_cpu}% threshold",
                        },
                    )
                    events = events[:25]
                    print(f"[AutoScaler] SCALE UP: {replica_count} -> {target} (quota CPU {avg_quota:.1f}%)")
                    notify_telegram("scale_up", replica_count, target, avg_quota, avg_raw)
                else:
                    print(f"[AutoScaler] Scale-up failed: {out}")

            elif avg_quota <= args.scale_down_cpu and replica_count > args.min_replicas:
                low_cpu_streak += 1
                if low_cpu_streak >= 3:
                    target = args.min_replicas
                    ok, out = scale_service(target)
                    decision = f"scaled_down_{replica_count}_to_{target}"
                    low_cpu_streak = 0
                    if ok:
                        last_scale_ts = time.time()
                        scale_down_count += 1
                        events.insert(
                            0,
                            {
                                "timestamp": iso_now,
                                "action": "scale_down",
                                "from_replicas": replica_count,
                                "to_replicas": target,
                                "avg_quota_cpu_pct": avg_quota,
                                "avg_raw_cpu_pct": avg_raw,
                                "reason": f"Avg cgroup CPU quota {avg_quota:.1f}% <= {args.scale_down_cpu}% for 3 ticks",
                            },
                        )
                        events = events[:25]
                        print(f"[AutoScaler] SCALE DOWN: {replica_count} -> {target} (quota CPU {avg_quota:.1f}%)")
                        notify_telegram("scale_down", replica_count, target, avg_quota, avg_raw)
                    else:
                        print(f"[AutoScaler] Scale-down failed: {out}")
            else:
                low_cpu_streak = 0

        state_payload = {
            "updated_at": iso_now,
            "service": SERVICE_NAME,
            "active_replicas": replica_count,
            "min_replicas": args.min_replicas,
            "max_replicas": args.max_replicas,
            "scale_up_threshold_pct": args.scale_up_cpu,
            "scale_down_threshold_pct": args.scale_down_cpu,
            "cooldown_remaining_s": cooldown_left,
            "avg_raw_cpu_pct": avg_raw,
            "avg_quota_cpu_pct": avg_quota,
            "avg_memory_mb": avg_mem,
            "decision": decision,
            "containers": metrics,
            "events": events,
        }
        write_state(state_payload)

        push_autoscaler_metrics(
            args.pushgateway,
            replica_count,
            avg_raw,
            avg_quota,
            avg_mem,
            scale_up_count,
            scale_down_count,
        )

        if args.once:
            break
        time.sleep(args.interval)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Tectonic Real Docker Horizontal Auto-Scaler")
    parser.add_argument("--min-replicas", type=int, default=1)
    parser.add_argument("--max-replicas", type=int, default=3)
    parser.add_argument("--scale-up-cpu", type=float, default=65.0, help="Quota CPU% to trigger scale-out")
    parser.add_argument("--scale-down-cpu", type=float, default=25.0, help="Quota CPU% to trigger scale-in")
    parser.add_argument("--interval", type=float, default=3.0, help="Polling interval in seconds")
    parser.add_argument("--cooldown", type=float, default=20.0, help="Cooldown seconds between scaling events")
    parser.add_argument(
        "--pushgateway",
        default=os.getenv("PROMETHEUS_PUSHGATEWAY_URL", "http://localhost:9091"),
        help="Prometheus Pushgateway URL",
    )
    parser.add_argument("--once", action="store_true", help="Run one metrics/decision tick and exit")
    return parser.parse_args()


if __name__ == "__main__":
    run_loop(parse_args())
