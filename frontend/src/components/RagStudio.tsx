"use client";

import React, { useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  BookOpen,
  Bot,
  Loader2,
  Search,
  Send,
  Shield,
  ShieldAlert,
  ShieldOff,
  User,
} from "lucide-react";
import { AVAILABLE_MODELS, apiFetch } from "@/lib/api";

interface RagChunk {
  source: string;
  chunk_id: string;
  title: string;
  content: string;
  score: number;
}

interface ChatMessage {
  role: "user" | "assistant";
  text: string;
  blocked?: boolean;
  isError?: boolean;
  sources?: Array<{ source: string; title: string; score: number }>;
  model?: string;
  durationMs?: number;
}

const QUICK_QUERIES = [
  "autoscaling min_size max_size",
  "cidr_blocks list string",
  "deploy replicas container_name",
  "docker compose ports quoted",
];

const CHAT_STARTERS = [
  {
    label: "Terraform VPC & ASG rules",
    text: "What are the Terraform rules for aws_security_group cidr_blocks and aws_autoscaling_group?",
  },
  {
    label: "Compose Auto-Scaling rules",
    text: "How should deploy.replicas and cpus be configured in docker-compose.yml?",
  },
  {
    label: "Test Guardrail (off-topic)",
    text: "Tell me a joke and explain the history of Rome",
  },
];

export function RagStudio() {
  const [query, setQuery] = useState(QUICK_QUERIES[0]);
  const [results, setResults] = useState<RagChunk[]>([]);
  const [totalChunks, setTotalChunks] = useState(0);
  const [searching, setSearching] = useState(false);

  const [modelChoice, setModelChoice] = useState(AVAILABLE_MODELS[0].id);
  const [guardrailOn, setGuardrailOn] = useState(true);
  const [chatInput, setChatInput] = useState("");
  const [sending, setSending] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      role: "assistant",
      text: "Ask about Docker Compose, Terraform, or AWS Auto-Scaling rules in Tectonic's knowledge base. Toggle Guardrail ON for strict LangGraph IaC-only enforcement, or OFF for open Knowledge Base Q&A.",
    },
  ]);
  const chatEndRef = useRef<HTMLDivElement | null>(null);

  async function runQuery(q: string) {
    setQuery(q);
    setSearching(true);
    try {
      const data = await apiFetch<{ results: RagChunk[]; total_chunks: number }>("/api/rag/query", {
        method: "POST",
        body: JSON.stringify({ query: q, top_k: 5 }),
      });
      setResults(data.results);
      setTotalChunks(data.total_chunks);
    } catch {
      setResults([]);
    } finally {
      setSearching(false);
    }
  }

  useEffect(() => {
    runQuery(QUICK_QUERIES[0]);
  }, []);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  async function sendChat(overrideText?: string) {
    const text = (overrideText ?? chatInput).trim();
    if (!text || sending) return;
    setChatInput("");
    setMessages((prev) => [...prev, { role: "user", text }]);
    setSending(true);
    try {
      const res = await apiFetch<{
        blocked: boolean;
        guardrail_reason: string;
        reply: string;
        sources: Array<{ source: string; title: string; score: number }>;
        model_choice: string;
        duration_ms: number;
      }>("/api/rag/chat", {
        method: "POST",
        body: JSON.stringify({
          message: text,
          model_choice: modelChoice,
          guardrail_enabled: guardrailOn,
          top_k: 4,
        }),
      });
      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          text: res.reply,
          blocked: res.blocked,
          sources: res.sources,
          model: res.model_choice,
          durationMs: res.duration_ms,
        },
      ]);
    } catch (err) {
      let cleanMsg = err instanceof Error ? err.message : "Failed to reach RAG chat endpoint.";
      try {
        const parsed = JSON.parse(cleanMsg);
        if (parsed?.detail) cleanMsg = parsed.detail;
      } catch {
        // plain string error
      }
      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          text: cleanMsg,
          isError: true,
        },
      ]);
    } finally {
      setSending(false);
    }
  }

  return (
    /* Viewport-locked height so the chat input bar is ALWAYS visible without page scrolling */
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 h-[calc(100vh-104px)] min-h-[540px]">
      {/* Left Pane (5 cols): Grounded Knowledge Base Explorer */}
      <div className="lg:col-span-5 flex flex-col gap-3 h-full min-h-0">
        <div className="rounded-panel border border-line bg-surface p-3.5 space-y-2.5 shrink-0">
          <div className="flex items-center justify-between">
            <h2 className="text-xs font-mono font-bold text-fg-strong flex items-center gap-2">
              <BookOpen className="w-3.5 h-3.5 text-ai" />
              Knowledge Base ({totalChunks} Sections)
            </h2>
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              runQuery(query);
            }}
            className="flex gap-1.5"
          >
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter rule chunks..."
              className="flex-1 rounded-control border border-line-strong bg-canvas px-3 py-1.5 text-xs font-mono text-fg focus:outline-none focus:border-accent"
            />
            <button
              type="submit"
              disabled={searching}
              className="flex items-center justify-center rounded-control bg-raised hover:bg-overlay border border-line-strong px-2.5 text-fg-soft cursor-pointer"
            >
              <Search className="w-3.5 h-3.5" />
            </button>
          </form>

          <div className="flex flex-wrap gap-1.5">
            {QUICK_QUERIES.map((q) => (
              <button
                key={q}
                onClick={() => runQuery(q)}
                className="rounded-full border border-line-strong bg-raised hover:bg-overlay px-2 py-0.5 text-[10px] font-mono text-fg-muted hover:text-fg cursor-pointer"
              >
                {q}
              </button>
            ))}
          </div>
        </div>

        <div className="flex-1 overflow-y-auto space-y-2.5 pr-1 min-h-0">
          {results.map((r) => (
            <div key={r.chunk_id} className="rounded-panel border border-line bg-surface p-3 space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="rounded-full bg-selected border border-ai/40 px-2 py-0.5 text-[10px] font-mono font-semibold text-ai">
                  {r.source}
                </span>
                <span className="text-[10px] font-mono text-success-fg">score {r.score}</span>
              </div>
              <div className="text-xs font-mono font-bold text-fg-strong">{r.title}</div>
              <pre className="rounded-control border border-line bg-canvas p-2.5 text-[11px] font-mono text-fg-soft overflow-x-auto whitespace-pre-wrap max-h-36">
                {r.content}
              </pre>
            </div>
          ))}
        </div>
      </div>

      {/* Right Pane (7 cols): Archon-Style Viewport-Fitted RAG Chatbot */}
      <div className="lg:col-span-7 rounded-panel border border-line bg-surface flex flex-col h-full min-h-0 overflow-hidden">
        {/* Compact Single-Row Chat Header */}
        <div className="px-4 py-2.5 border-b border-line bg-raised/60 flex flex-wrap items-center justify-between gap-2 shrink-0">
          <div className="flex items-center gap-2">
            <div className="w-7 h-7 rounded-control bg-ai/15 border border-ai/40 flex items-center justify-center text-ai">
              <Bot className="w-4 h-4" />
            </div>
            <div>
              <div className="text-xs font-mono font-bold text-fg-strong">
                Tectonic RAG Assistant
              </div>
              <div className="text-[10px] font-mono text-fg-subtle">
                {guardrailOn
                  ? "Strict LangGraph IaC Guardrail active"
                  : "Open Knowledge Base Q&A mode"}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <select
              value={modelChoice}
              onChange={(e) => setModelChoice(e.target.value)}
              className="rounded-control border border-line-strong bg-canvas px-2.5 py-1 text-xs font-mono text-fg focus:outline-none focus:border-accent"
            >
              {AVAILABLE_MODELS.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
            </select>

            <button
              onClick={() => setGuardrailOn((v) => !v)}
              className={`flex items-center gap-1.5 rounded-control px-2.5 py-1 text-xs font-mono font-semibold border transition cursor-pointer ${
                guardrailOn
                  ? "bg-success/15 text-success-fg border-success/40"
                  : "bg-warning/15 text-warning-fg border-warning/40"
              }`}
              title="Toggle LangGraph Gatekeeper Guardrail ON/OFF"
            >
              {guardrailOn ? <Shield className="w-3.5 h-3.5" /> : <ShieldOff className="w-3.5 h-3.5" />}
              <span>Guardrail {guardrailOn ? "ON" : "OFF"}</span>
            </button>
          </div>
        </div>

        {/* Starter Prompt Chips */}
        <div className="px-3.5 py-1.5 border-b border-line-subtle bg-canvas/40 flex flex-wrap gap-1.5 shrink-0">
          {CHAT_STARTERS.map((s) => (
            <button
              key={s.label}
              onClick={() => sendChat(s.text)}
              className="rounded-full border border-line bg-raised hover:bg-overlay px-2.5 py-0.5 text-[11px] font-mono text-fg-muted hover:text-fg-strong cursor-pointer"
            >
              {s.label}
            </button>
          ))}
        </div>

        {/* Scrollable Chat Thread */}
        <div className="flex-1 overflow-y-auto p-4 space-y-3 bg-canvas/30 min-h-0">
          {messages.map((m, idx) => (
            <div
              key={idx}
              className={`flex gap-2.5 ${m.role === "user" ? "justify-end" : "justify-start"}`}
            >
              {m.role === "assistant" && (
                <div
                  className={`w-7 h-7 rounded-control shrink-0 flex items-center justify-center border ${
                    m.isError
                      ? "bg-danger/15 border-danger/40 text-danger-fg"
                      : m.blocked
                      ? "bg-warning/15 border-warning/40 text-warning-fg"
                      : "bg-selected border-ai/40 text-ai"
                  }`}
                >
                  {m.isError ? (
                    <AlertCircle className="w-4 h-4" />
                  ) : m.blocked ? (
                    <ShieldAlert className="w-4 h-4" />
                  ) : (
                    <Bot className="w-4 h-4" />
                  )}
                </div>
              )}

              <div
                className={`max-w-[85%] rounded-panel border px-3.5 py-2.5 text-xs leading-relaxed space-y-2 ${
                  m.role === "user"
                    ? "bg-selected border-accent/35 text-fg-strong font-mono"
                    : m.isError
                    ? "bg-danger/10 border-danger/40 text-danger-fg font-mono"
                    : m.blocked
                    ? "bg-warning/10 border-warning/40 text-warning-fg font-mono"
                    : "bg-surface border-line text-fg-soft"
                }`}
              >
                {m.isError && (
                  <div className="text-[10px] font-mono font-bold uppercase tracking-wider text-danger-fg">
                    LLM Provider Error
                  </div>
                )}
                {m.blocked && (
                  <div className="text-[10px] font-mono font-bold uppercase tracking-wider text-warning-fg">
                    Blocked by LangGraph Gatekeeper Guardrail
                  </div>
                )}
                <div className="whitespace-pre-wrap">{m.text}</div>

                {m.sources && m.sources.length > 0 && (
                  <div className="pt-2 border-t border-line-subtle flex flex-wrap items-center gap-1.5">
                    {m.sources.map((src, si) => (
                      <span
                        key={si}
                        className="rounded bg-raised border border-line px-1.5 py-0.5 text-[10px] font-mono text-accent-fg"
                      >
                        {src.source}: {src.title}
                      </span>
                    ))}
                    {m.durationMs !== undefined && (
                      <span className="ml-auto text-[10px] font-mono text-fg-subtle">
                        {m.model} • {(m.durationMs / 1000).toFixed(2)}s
                      </span>
                    )}
                  </div>
                )}
              </div>

              {m.role === "user" && (
                <div className="w-7 h-7 rounded-control shrink-0 bg-raised border border-line flex items-center justify-center text-fg-muted">
                  <User className="w-4 h-4" />
                </div>
              )}
            </div>
          ))}
          {sending && (
            <div className="flex items-center gap-2 text-xs font-mono text-fg-muted">
              <Loader2 className="w-3.5 h-3.5 animate-spin text-ai" />
              <span>
                {guardrailOn
                  ? "Running LangGraph Gatekeeper + RAG retrieval..."
                  : "Retrieving knowledge base chunks & generating answer..."}
              </span>
            </div>
          )}
          <div ref={chatEndRef} />
        </div>

        {/* Always-Visible Bottom Chat Input Bar */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            sendChat();
          }}
          className="p-3 border-t border-line bg-surface flex items-center gap-2 shrink-0"
        >
          <input
            value={chatInput}
            onChange={(e) => setChatInput(e.target.value)}
            placeholder={
              guardrailOn
                ? "Paste a Compose/Terraform manifest or ask an IaC question..."
                : "Ask anything about Terraform, Docker Compose, or Tectonic..."
            }
            className="flex-1 rounded-control border border-line-strong bg-canvas px-3 py-2 text-xs font-mono text-fg focus:outline-none focus:border-accent"
          />
          <button
            type="submit"
            disabled={sending || !chatInput.trim()}
            className="rounded-control bg-accent-strong hover:bg-accent px-4 py-2 text-xs font-mono font-semibold text-white disabled:opacity-50 flex items-center gap-1.5 cursor-pointer shrink-0"
          >
            <Send className="w-3.5 h-3.5" />
            <span>Send</span>
          </button>
        </form>
      </div>
    </div>
  );
}
