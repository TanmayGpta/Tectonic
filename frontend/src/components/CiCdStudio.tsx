"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  FileCode2,
  GitBranch,
  GitMerge,
  GitPullRequest,
  Loader2,
  Play,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Trash2,
  XCircle,
} from "lucide-react";
import {
  apiFetch,
  CreateFaultPRResponse,
  GitHubFaultPreset,
  GitHubPresetsResponse,
  GitHubPRTrackerResponse,
  GitHubStatusResponse,
} from "@/lib/api";

function computeSimpleAddedLines(baseCode: string, brokenCode: string): string[] {
  const baseLines = baseCode.split("\n");
  const brokenLines = brokenCode.split("\n");
  const diff: string[] = [];
  let i = 0;
  while (i < baseLines.length && i < brokenLines.length && baseLines[i] === brokenLines[i]) {
    i++;
  }
  const ctxStart = Math.max(0, i - 2);
  for (let c = ctxStart; c < i; c++) {
    diff.push(`  ${baseLines[c]}`);
  }
  for (let b = i; b < baseLines.length; b++) {
    if (!brokenLines.slice(i).includes(baseLines[b])) {
      diff.push(`- ${baseLines[b]}`);
    }
  }
  for (let k = i; k < brokenLines.length; k++) {
    diff.push(`+ ${brokenLines[k]}`);
  }
  return diff;
}

export function CiCdStudio() {
  const [status, setStatus] = useState<GitHubStatusResponse | null>(null);
  const [presets, setPresets] = useState<GitHubFaultPreset[]>([]);
  const [sources, setSources] = useState<Record<string, string>>({});
  const [selectedPresetId, setSelectedPresetId] = useState<string>("");
  const [targetFile, setTargetFile] = useState<"docker-compose.yml" | "main.tf">("docker-compose.yml");
  const [prTitle, setPrTitle] = useState("");
  const [faultSummary, setFaultSummary] = useState("");
  const [baseCode, setBaseCode] = useState("");
  const [brokenCode, setBrokenCode] = useState("");

  const [loadingInit, setLoadingInit] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [cleaning, setCleaning] = useState(false);
  const [actionBusy, setActionBusy] = useState<number | null>(null);
  const [errorMsg, setErrorMsg] = useState("");
  const [toastMsg, setToastMsg] = useState("");

  const [activeRun, setActiveRun] = useState<CreateFaultPRResponse | null>(null);
  const [tracker, setTracker] = useState<GitHubPRTrackerResponse | null>(null);
  const [polling, setPolling] = useState(false);

  const loadStatus = useCallback(async () => {
    try {
      const s = await apiFetch<GitHubStatusResponse>("/api/github/status");
      setStatus(s);
    } catch (e) {
      setErrorMsg(e instanceof Error ? e.message : "Failed to query GitHub status.");
    }
  }, []);

  const loadPresets = useCallback(async () => {
    setLoadingInit(true);
    setErrorMsg("");
    try {
      const [s, p] = await Promise.all([
        apiFetch<GitHubStatusResponse>("/api/github/status"),
        apiFetch<GitHubPresetsResponse>("/api/github/presets"),
      ]);
      setStatus(s);
      setPresets(p.presets);
      setSources(p.sources);
      if (p.presets.length > 0) {
        const first = p.presets[0];
        setSelectedPresetId(first.id);
        setTargetFile(first.target_file);
        setPrTitle(first.pr_title);
        setFaultSummary(first.fault_summary);
        setBaseCode(first.base_code);
        setBrokenCode(first.broken_code);
      }
      // Auto-attach to most recent open demo PR if one exists
      if (s.open_demo_prs.length > 0 && !activeRun) {
        const latest = s.open_demo_prs[0];
        setActiveRun({
          repo: s.repo,
          pr_number: latest.number,
          pr_url: latest.html_url,
          pr_title: latest.title,
          branch: latest.branch,
          target_file: latest.branch.includes("-tf-") ? "main.tf" : "docker-compose.yml",
          created_at: latest.created_at,
          actions_url: s.actions_url,
        });
      }
    } catch (e) {
      setErrorMsg(e instanceof Error ? e.message : "Failed loading CI/CD presets.");
    } finally {
      setLoadingInit(false);
    }
  }, [activeRun]);

  useEffect(() => {
    loadPresets();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const pollTracker = useCallback(async () => {
    if (!activeRun || !status?.token_configured) return;
    setPolling(true);
    try {
      const qs = new URLSearchParams({
        branch: activeRun.branch,
        pr_number: String(activeRun.pr_number),
        created_after: activeRun.created_at || "",
      });
      const t = await apiFetch<GitHubPRTrackerResponse>(`/api/github/pr-tracker?${qs.toString()}`);
      setTracker(t);
    } catch {
      // transient poll error ignored
    } finally {
      setPolling(false);
    }
  }, [activeRun, status?.token_configured]);

  useEffect(() => {
    if (!activeRun || !status?.token_configured) return;
    pollTracker();
    const id = setInterval(pollTracker, 5000);
    return () => clearInterval(id);
  }, [activeRun, status?.token_configured, pollTracker]);

  const applyPreset = (preset: GitHubFaultPreset) => {
    setSelectedPresetId(preset.id);
    setTargetFile(preset.target_file);
    setPrTitle(preset.pr_title);
    setFaultSummary(preset.fault_summary);
    setBaseCode(preset.base_code);
    setBrokenCode(preset.broken_code);
    setErrorMsg("");
  };

  const handleCreateFaultPR = async () => {
    setSubmitting(true);
    setErrorMsg("");
    setToastMsg("");
    setTracker(null);
    try {
      const res = await apiFetch<CreateFaultPRResponse>("/api/github/create-fault-pr", {
        method: "POST",
        body: JSON.stringify({
          target_file: targetFile,
          broken_code: brokenCode,
          pr_title: prTitle,
          fault_summary: faultSummary,
        }),
      });
      setActiveRun(res);
      setToastMsg(`Opened broken PR #${res.pr_number} on ${res.branch} — GitHub Actions triggered!`);
      loadStatus();
    } catch (e) {
      setErrorMsg(e instanceof Error ? e.message : "Failed to create GitHub PR.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleCleanup = async (closeAll = false) => {
    setCleaning(true);
    setErrorMsg("");
    setToastMsg("");
    try {
      const res = await apiFetch<{ ok: boolean; closed_prs: number[]; deleted_branches: string[] }>(
        "/api/github/cleanup",
        {
          method: "POST",
          body: JSON.stringify(
            closeAll
              ? { close_all_demo: true }
              : { pr_number: activeRun?.pr_number, branch: activeRun?.branch, close_all_demo: false }
          ),
        }
      );
      setToastMsg(
        `Cleaned up ${res.closed_prs.length} demo PR(s) and ${res.deleted_branches.length} branch(es).`
      );
      if (closeAll || res.closed_prs.includes(activeRun?.pr_number ?? -1)) {
        setActiveRun(null);
        setTracker(null);
      }
      loadStatus();
    } catch (e) {
      setErrorMsg(e instanceof Error ? e.message : "Cleanup failed.");
    } finally {
      setCleaning(false);
    }
  };

  const handlePrAction = async (prNumber: number, action: "merge" | "close", deleteBranch?: string) => {
    setActionBusy(prNumber);
    setErrorMsg("");
    setToastMsg("");
    try {
      await apiFetch("/api/github/pr-action", {
        method: "POST",
        body: JSON.stringify({ pr_number: prNumber, action, delete_branch: deleteBranch }),
      });
      setToastMsg(
        action === "merge"
          ? `PR #${prNumber} squash-merged into main!`
          : `PR #${prNumber} closed.`
      );
      await Promise.all([loadStatus(), pollTracker()]);
    } catch (e) {
      setErrorMsg(e instanceof Error ? e.message : `Failed to ${action} PR #${prNumber}.`);
    } finally {
      setActionBusy(null);
    }
  };

  const diffPreview = useMemo(
    () => computeSimpleAddedLines(baseCode, brokenCode),
    [baseCode, brokenCode]
  );

  const workflowStatusBadge = () => {
    const run = tracker?.workflow_run;
    if (!run) {
      return (
        <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-control bg-raised border border-line text-xs font-mono text-fg-muted">
          <Loader2 className="w-3.5 h-3.5 animate-spin text-accent-fg" />
          Waiting for GitHub Runner…
        </span>
      );
    }
    if (run.status !== "completed") {
      return (
        <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-control bg-info/15 border border-info/40 text-xs font-mono text-info">
          <Loader2 className="w-3.5 h-3.5 animate-spin" />
          {run.status === "queued" ? "Queued on ubuntu-latest" : "Running Remediation…"}
        </span>
      );
    }
    if (run.conclusion === "failure") {
      return (
        <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-control bg-danger/15 border border-danger/40 text-xs font-mono text-danger-fg">
          <XCircle className="w-3.5 h-3.5" />
          Fault Intercepted (Red Check)
        </span>
      );
    }
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-control bg-success/15 border border-success/40 text-xs font-mono text-success-fg">
        <CheckCircle2 className="w-3.5 h-3.5" />
        Completed ({run.conclusion})
      </span>
    );
  };

  return (
    <div className="space-y-5">
      {/* Top Status Bar */}
      <div className="bg-surface border border-line rounded-panel p-4 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <div className="w-9 h-9 rounded-panel bg-raised border border-line flex items-center justify-center text-warning-fg">
            <GitPullRequest className="w-4 h-4" />
          </div>
          <div>
            <h1 className="text-base font-semibold text-fg-strong flex items-center gap-2">
              GitHub CI/CD Fault PR Launcher
              {status?.repo && (
                <a
                  href={status.repo_url}
                  target="_blank"
                  rel="noreferrer"
                  className="text-xs font-mono font-normal px-2 py-0.5 rounded-control bg-raised border border-line text-fg-muted hover:text-fg-soft inline-flex items-center gap-1"
                >
                  {status.repo}
                  <ExternalLink className="w-3 h-3" />
                </a>
              )}
            </h1>
            <p className="text-xs text-fg-muted mt-0.5">
              Opens an isolated <span className="font-mono text-fg-soft">demo/ci-fault-*</span> Pull
              Request against <span className="font-mono text-fg-soft">main</span> so GitHub Actions
              runs live self-healing without ever breaking <span className="font-mono text-fg-soft">main</span>.
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          {status && (
            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-control border text-xs font-mono ${
                status.token_ok
                  ? "bg-success/10 border-success/35 text-success-fg"
                  : "bg-danger/10 border-danger/35 text-danger-fg"
              }`}
            >
              <span
                className={`w-2 h-2 rounded-full ${status.token_ok ? "bg-success" : "bg-danger"}`}
              />
              {status.token_ok
                ? "GitHub API Connected"
                : status.token_configured
                ? "GitHub Auth Error"
                : "GITHUB_TOKEN Missing"}
            </span>
          )}

          {status?.actions_url && (
            <a
              href={status.actions_url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-control border border-line bg-raised text-xs font-mono text-fg-soft hover:border-line-strong transition"
            >
              <Play className="w-3.5 h-3.5 text-info" />
              Actions Tab
              <ExternalLink className="w-3 h-3 text-fg-subtle" />
            </a>
          )}

          {(status?.open_demo_prs.length ?? 0) > 0 && (
            <button
              onClick={() => handleCleanup(true)}
              disabled={cleaning}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-control border border-danger/40 bg-danger/10 text-xs font-mono text-danger-fg hover:bg-danger/20 transition cursor-pointer disabled:opacity-50"
            >
              {cleaning ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <Trash2 className="w-3.5 h-3.5" />
              )}
              Cleanup Demo PRs ({status?.open_demo_prs.length})
            </button>
          )}

          <button
            onClick={loadPresets}
            disabled={loadingInit}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-control border border-line bg-raised text-xs font-mono text-fg-muted hover:text-fg-soft transition cursor-pointer"
            title="Refresh from GitHub main"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loadingInit ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      {/* Warning / Toast Alerts */}
      {status && !status.token_ok && (
        <div className="bg-danger/10 border border-danger/35 rounded-panel p-3.5 flex items-start gap-2.5 text-xs text-danger-fg">
          <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" />
          <div>
            <p className="font-semibold">
              {status.token_configured ? "GitHub API authentication failed" : "GITHUB_TOKEN not found in .env"}
            </p>
            <p className="text-fg-muted mt-0.5">
              {status.error ||
                "Add GITHUB_TOKEN (Personal Access Token with Contents: Read & Write and Pull Requests: Read & Write) to .env and restart api_server.py."}
            </p>
          </div>
        </div>
      )}

      {errorMsg && (
        <div className="bg-danger/10 border border-danger/35 rounded-panel p-3 text-xs font-mono text-danger-fg flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span className="break-all">{errorMsg}</span>
        </div>
      )}

      {toastMsg && (
        <div className="bg-success/10 border border-success/35 rounded-panel p-3 text-xs font-mono text-success-fg flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>{toastMsg}</span>
        </div>
      )}

      {/* Main Split Grid: Left Fault PR Builder, Right Live 3-Stage Tracker */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        {/* Left: Preset & Broken Manifest Editor */}
        <div className="lg:col-span-7 bg-surface border border-line rounded-panel p-4 space-y-4">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <FileCode2 className="w-4 h-4 text-accent-fg" />
              <h2 className="text-sm font-semibold text-fg-strong">1. Choose or Edit Fault Payload</h2>
            </div>
            <span className="text-[11px] font-mono text-fg-subtle">
              Base: {targetFile} ({sources[targetFile] || "main"})
            </span>
          </div>

          {/* Preset Pills */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            {presets.map((p) => {
              const active = selectedPresetId === p.id;
              return (
                <button
                  key={p.id}
                  onClick={() => applyPreset(p)}
                  className={`text-left p-2.5 rounded-panel border transition cursor-pointer ${
                    active
                      ? "bg-selected border-accent/45 text-fg-strong"
                      : "bg-raised/60 border-line hover:border-line-strong text-fg-muted"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[10px] font-mono uppercase tracking-wider px-1.5 py-0.5 rounded bg-canvas border border-line text-accent-fg">
                      {p.target_file}
                    </span>
                    {active && <Sparkles className="w-3.5 h-3.5 text-accent-fg" />}
                  </div>
                  <p className="text-xs font-medium mt-1.5 leading-snug">{p.title}</p>
                </button>
              );
            })}
          </div>

          {/* PR Title & Summary */}
          <div className="space-y-2">
            <label className="block text-[11px] font-mono uppercase tracking-wider text-fg-subtle">
              Pull Request Title
            </label>
            <input
              type="text"
              value={prTitle}
              onChange={(e) => setPrTitle(e.target.value)}
              className="w-full px-3 py-2 rounded-control bg-canvas border border-line text-xs font-mono text-fg-strong focus:outline-none focus:border-accent"
            />
            {faultSummary && (
              <p className="text-xs text-fg-muted leading-relaxed">{faultSummary}</p>
            )}
          </div>

          {/* Diff Preview */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-mono uppercase tracking-wider text-fg-subtle">
                Injected Fault Diff Preview (vs main)
              </span>
              <span className="text-[11px] font-mono text-fg-subtle">
                Branch: demo/ci-fault-{targetFile === "docker-compose.yml" ? "compose" : "tf"}-&lt;ts&gt;
              </span>
            </div>
            <pre className="p-3 rounded-panel bg-canvas border border-line text-[11px] font-mono overflow-x-auto max-h-40 leading-relaxed">
              {diffPreview.map((line, idx) => (
                <div
                  key={idx}
                  className={
                    line.startsWith("+")
                      ? "text-success-fg bg-success/5"
                      : line.startsWith("-")
                      ? "text-danger-fg bg-danger/5"
                      : "text-fg-subtle"
                  }
                >
                  {line}
                </div>
              ))}
            </pre>
          </div>

          {/* Full Editable File */}
          <div className="space-y-1.5">
            <label className="block text-[11px] font-mono uppercase tracking-wider text-fg-subtle">
              Full {targetFile} Content (Editable Before Opening PR)
            </label>
            <textarea
              value={brokenCode}
              onChange={(e) => setBrokenCode(e.target.value)}
              rows={10}
              spellCheck={false}
              className="w-full p-3 rounded-panel bg-canvas border border-line text-xs font-mono text-fg leading-relaxed focus:outline-none focus:border-accent resize-y"
            />
          </div>

          {/* Primary Launch Button */}
          <div className="flex items-center justify-between gap-3 pt-1">
            <span className="text-[11px] text-fg-muted">
              Uses pure GitHub REST API — zero local git branch switches.
            </span>
            <button
              onClick={handleCreateFaultPR}
              disabled={submitting || !status?.token_ok || !brokenCode.trim()}
              className="inline-flex items-center gap-2 px-4 py-2.5 rounded-control bg-accent text-canvas font-mono text-xs font-semibold hover:opacity-90 transition cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
            >
              {submitting ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                <GitPullRequest className="w-4 h-4" />
              )}
              {submitting ? "Creating Branch & Opening PR…" : "Inject Fault & Open GitHub PR"}
            </button>
          </div>
        </div>

        {/* Right: Live 3-Stage CI/CD Pipeline Tracker */}
        <div className="lg:col-span-5 space-y-4">
          <div className="bg-surface border border-line rounded-panel p-4 space-y-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <GitBranch className="w-4 h-4 text-info" />
                <h2 className="text-sm font-semibold text-fg-strong">2. Live GitHub Actions Tracker</h2>
              </div>
              {activeRun && (
                <button
                  onClick={pollTracker}
                  disabled={polling}
                  className="inline-flex items-center gap-1 px-2 py-1 rounded-control border border-line bg-raised text-[11px] font-mono text-fg-muted hover:text-fg-soft cursor-pointer"
                >
                  <RefreshCw className={`w-3 h-3 ${polling ? "animate-spin" : ""}`} />
                  Poll
                </button>
              )}
            </div>

            {!activeRun ? (
              <div className="p-6 rounded-panel bg-canvas border border-dashed border-line text-center space-y-2">
                <GitPullRequest className="w-7 h-7 text-fg-subtle mx-auto" />
                <p className="text-xs font-medium text-fg-soft">No active Demo PR yet</p>
                <p className="text-[11px] text-fg-muted max-w-xs mx-auto leading-relaxed">
                  Click <span className="font-mono text-fg-soft">Inject Fault &amp; Open GitHub PR</span> on
                  the left. This panel will automatically track the broken PR, the live{" "}
                  <span className="font-mono text-fg-soft">ubuntu-latest</span> runner steps, and the
                  resulting Tectonic Auto-Heal PR.
                </p>
              </div>
            ) : (
              <div className="space-y-3">
                {/* Stage 1: Broken Demo PR */}
                <div className="p-3 rounded-panel bg-canvas border border-line space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[11px] font-mono uppercase tracking-wider text-fg-subtle">
                      Stage 1 · Broken Demo PR
                    </span>
                    <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-warning/15 border border-warning/35 text-warning-fg">
                      PR #{activeRun.pr_number} ({tracker?.demo_pr.state || "open"})
                    </span>
                  </div>
                  <p className="text-xs font-medium text-fg-strong">{activeRun.pr_title}</p>
                  <div className="flex items-center justify-between gap-2 text-[11px] font-mono text-fg-muted">
                    <span className="truncate">{activeRun.branch} → main</span>
                    <div className="flex items-center gap-2 shrink-0">
                      <a
                        href={activeRun.pr_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-accent-fg hover:underline"
                      >
                        Open PR
                        <ExternalLink className="w-3 h-3" />
                      </a>
                      <button
                        onClick={() => handleCleanup(false)}
                        disabled={cleaning}
                        className="text-danger-fg hover:underline cursor-pointer"
                      >
                        Close
                      </button>
                    </div>
                  </div>
                </div>

                {/* Stage 2: GitHub Actions Workflow Run */}
                <div className="p-3 rounded-panel bg-canvas border border-line space-y-2.5">
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <span className="text-[11px] font-mono uppercase tracking-wider text-fg-subtle">
                      Stage 2 · GitHub Actions Runner
                    </span>
                    {workflowStatusBadge()}
                  </div>

                  {tracker?.workflow_run && (
                    <div className="flex items-center justify-between text-[11px] font-mono text-fg-muted">
                      <span>
                        Run #{tracker.workflow_run.id} · event: {tracker.workflow_run.event}
                      </span>
                      <a
                        href={tracker.workflow_run.html_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-info hover:underline"
                      >
                        Live Logs
                        <ExternalLink className="w-3 h-3" />
                      </a>
                    </div>
                  )}

                  {tracker?.workflow_steps && tracker.workflow_steps.length > 0 && (
                    <div className="space-y-1 pt-1 border-t border-line-subtle max-h-48 overflow-y-auto">
                      {tracker.workflow_steps.map((st, idx) => (
                        <div
                          key={idx}
                          className="flex items-center justify-between gap-2 text-[11px] font-mono py-0.5"
                        >
                          <span className="truncate text-fg-soft">{st.name}</span>
                          <span
                            className={`shrink-0 ${
                              st.conclusion === "success"
                                ? "text-success-fg"
                                : st.conclusion === "failure"
                                ? "text-danger-fg"
                                : st.status === "in_progress"
                                ? "text-info"
                                : "text-fg-subtle"
                            }`}
                          >
                            {st.conclusion || st.status}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                {/* Stage 3: Tectonic Auto-Heal PR */}
                <div
                  className={`p-3 rounded-panel border space-y-2 ${
                    tracker?.heal_pr
                      ? "bg-success/10 border-success/40"
                      : "bg-canvas border-line"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[11px] font-mono uppercase tracking-wider text-fg-subtle">
                      Stage 3 · Tectonic Auto-Heal PR
                    </span>
                    {tracker?.heal_pr ? (
                      <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-success/20 text-success-fg">
                        PR #{tracker.heal_pr.number}{" "}
                        {tracker.heal_pr.merged ? "MERGED" : tracker.heal_pr.state.toUpperCase()}
                      </span>
                    ) : (
                      <span className="text-[11px] font-mono text-fg-subtle">Pending remediation…</span>
                    )}
                  </div>

                  {tracker?.heal_pr ? (
                    <>
                      <p className="text-xs font-medium text-fg-strong">{tracker.heal_pr.title}</p>
                      <p className="text-[11px] font-mono text-fg-muted truncate">
                        {tracker.heal_pr.branch} → main
                      </p>
                      <div className="flex items-center gap-2 pt-1 flex-wrap">
                        <a
                          href={tracker.heal_pr.html_url}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-control bg-raised border border-line text-xs font-mono text-fg-strong hover:border-line-strong"
                        >
                          Inspect Fix Diff
                          <ExternalLink className="w-3 h-3" />
                        </a>
                        {tracker.heal_pr.state === "open" && (
                          <>
                            <button
                              onClick={() =>
                                handlePrAction(tracker.heal_pr!.number, "merge", tracker.heal_pr!.branch)
                              }
                              disabled={actionBusy === tracker.heal_pr.number}
                              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-control bg-success text-canvas text-xs font-mono font-semibold hover:opacity-90 cursor-pointer disabled:opacity-50"
                            >
                              {actionBusy === tracker.heal_pr.number ? (
                                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                              ) : (
                                <GitMerge className="w-3.5 h-3.5" />
                              )}
                              Approve &amp; Merge
                            </button>
                            <button
                              onClick={() =>
                                handlePrAction(tracker.heal_pr!.number, "close", tracker.heal_pr!.branch)
                              }
                              disabled={actionBusy === tracker.heal_pr.number}
                              className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-control border border-line text-xs font-mono text-fg-muted hover:text-danger-fg cursor-pointer"
                            >
                              Close
                            </button>
                          </>
                        )}
                      </div>
                    </>
                  ) : (
                    <p className="text-[11px] text-fg-muted leading-relaxed">
                      Once GitHub Actions intercepts the fault and runs{" "}
                      <span className="font-mono text-fg-soft">cli_remediate.py</span>, Tectonic&apos;s
                      verified Pull Request will appear here automatically (and ping Telegram).
                    </p>
                  )}
                </div>
              </div>
            )}
          </div>

          {/* Open Auto-Heal PRs Quick List */}
          {status && (status.open_heal_prs.length > 0 || status.open_demo_prs.length > 0) && (
            <div className="bg-surface border border-line rounded-panel p-4 space-y-2.5">
              <h3 className="text-xs font-mono uppercase tracking-wider text-fg-subtle">
                Open Tectonic &amp; Demo PRs on GitHub
              </h3>
              <div className="space-y-1.5">
                {status.open_heal_prs.map((pr) => (
                  <div
                    key={pr.number}
                    className="flex items-center justify-between gap-2 p-2 rounded-control bg-canvas border border-success/30 text-xs"
                  >
                    <a
                      href={pr.html_url}
                      target="_blank"
                      rel="noreferrer"
                      className="font-mono text-success-fg hover:underline truncate"
                    >
                      #{pr.number} {pr.title}
                    </a>
                    <button
                      onClick={() => handlePrAction(pr.number, "merge", pr.branch)}
                      disabled={actionBusy === pr.number}
                      className="px-2 py-0.5 rounded bg-success/15 border border-success/40 text-[11px] font-mono text-success-fg hover:bg-success/25 shrink-0 cursor-pointer"
                    >
                      Merge
                    </button>
                  </div>
                ))}
                {status.open_demo_prs.map((pr) => (
                  <div
                    key={pr.number}
                    className="flex items-center justify-between gap-2 p-2 rounded-control bg-canvas border border-line text-xs"
                  >
                    <button
                      onClick={() =>
                        setActiveRun({
                          repo: status.repo,
                          pr_number: pr.number,
                          pr_url: pr.html_url,
                          pr_title: pr.title,
                          branch: pr.branch,
                          target_file: pr.branch.includes("-tf-") ? "main.tf" : "docker-compose.yml",
                          created_at: pr.created_at,
                          actions_url: status.actions_url,
                        })
                      }
                      className="font-mono text-warning-fg hover:underline truncate text-left cursor-pointer"
                    >
                      #{pr.number} {pr.title}
                    </button>
                    <a
                      href={pr.html_url}
                      target="_blank"
                      rel="noreferrer"
                      className="text-fg-subtle hover:text-fg-soft shrink-0"
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                    </a>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
