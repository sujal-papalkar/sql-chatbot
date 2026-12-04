import React, { useState, useEffect, useRef } from "react";
import {
  Activity,
  Send,
  Database,
  FileText,
  FileSpreadsheet,
  Download,
  Copy,
  Check,
  ChevronDown,
  ChevronUp,
  ShieldCheck,
  User,
  Sparkles,
  RefreshCw,
  AlertCircle,
  Clock,
  Table,
  CheckCircle2,
  Trash2,
} from "lucide-react";
import { DEV_ROLES } from "./tokens";

function renderFormattedAnswer(text) {
  if (!text) return null;
  const cleaned = String(text).replace(/^###\s+/gm, "");
  const parts = cleaned.split(/(\*\*[^*]+\*\*)/g);
  return parts.map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return <strong key={i}>{part.slice(2, -2)}</strong>;
    }
    return part.replace(/\*/g, "");
  });
}

const APP_NAME = import.meta.env.VITE_APP_NAME || "Clinical Analytics";
const EXPORT_POLL_MAX_SECONDS = Number(import.meta.env.VITE_EXPORT_POLL_MAX_SECONDS || 30);

export default function App() {
  const [messages, setMessages] = useState(() => {
    try {
      const saved = sessionStorage.getItem("sql_chatbot_history");
      return saved ? JSON.parse(saved) : [];
    } catch {
      return [];
    }
  });
  const [conversationId, setConversationId] = useState(() => {
    try {
      return sessionStorage.getItem("sql_chatbot_conversation_id") || null;
    } catch {
      return null;
    }
  });
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [selectedRole, setSelectedRole] = useState("doctor");
  const [backendOnline, setBackendOnline] = useState(null);
  const [exportFormat, setExportFormat] = useState(""); // "" | "pdf" | "excel" | "word"
  const [copiedSql, setCopiedSql] = useState(null);
  const [customToken, setCustomToken] = useState("");
  const [devToken, setDevToken] = useState("");
  const [tablesLoaded, setTablesLoaded] = useState(null);
  const [showTokenModal, setShowTokenModal] = useState(false);

  const messagesEndRef = useRef(null);
  const textareaRef = useRef(null);

  // Active token
  const activeToken = customToken.trim() || devToken || "";

  // Fetch dev token when running in Vite dev mode
  useEffect(() => {
    if (!import.meta.env.DEV || customToken.trim()) return;
    let cancelled = false;
    fetch("/api/dev/token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role: selectedRole }),
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!cancelled && data?.token) {
          setDevToken(data.token);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [selectedRole, customToken]);

  // Auto-scroll to bottom
  const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  };

  useEffect(() => {
    scrollToBottom();
    try {
      sessionStorage.setItem("sql_chatbot_history", JSON.stringify(messages.slice(-50)));
    } catch {
      // Ignore storage quota errors
    }
  }, [messages, loading]);

  // Ping backend /health check
  const checkHealth = async () => {
    try {
      const res = await fetch("/health");
      if (res.ok) {
        const body = await res.json().catch(() => null);
        if (body && typeof body.tables_loaded === "number") {
          setTablesLoaded(body.tables_loaded);
        }
        setBackendOnline(true);
      } else {
        setBackendOnline(false);
      }
    } catch {
      setBackendOnline(false);
    }
  };

  useEffect(() => {
    checkHealth();
    const interval = setInterval(checkHealth, 15000);
    return () => clearInterval(interval);
  }, []);

  // Poll an export job with gentle backoff up to EXPORT_POLL_MAX_SECONDS
  const pollExportJob = async (jobId) => {
    const deadline = Date.now() + EXPORT_POLL_MAX_SECONDS * 1000;
    let delayMs = 600;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, delayMs));
      const jobRes = await fetch(`/api/files/jobs/${jobId}`, {
        headers: { Authorization: `Bearer ${activeToken}` },
      });
      if (jobRes.ok) {
        const job = await jobRes.json();
        if (job.status === "done" && job.download_url) {
          return { downloadUrl: job.download_url };
        }
        if (job.status === "failed") {
          throw new Error(job.error || "Export job failed");
        }
      }
      delayMs = Math.min(2500, Math.round(delayMs * 1.25));
    }
    return { pending: true, jobId };
  };

  const handleRetryExportPoll = async (msgId, jobId) => {
    try {
      const res = await pollExportJob(jobId);
      setMessages((prev) =>
        prev.map((m) => {
          if (m.id !== msgId) return m;
          const nextData = { ...m.data };
          if (res.downloadUrl) {
            nextData.file_download_url = res.downloadUrl;
            delete nextData.export_pending_job_id;
          }
          return { ...m, data: nextData };
        })
      );
    } catch (err) {
      setMessages((prev) =>
        prev.map((m) =>
          m.id === msgId
            ? { ...m, data: { ...m.data, export_error: err.message || "Export job failed" } }
            : m
        )
      );
    }
  };

  const handleDownloadFile = async (url) => {
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${activeToken}` },
    });
    if (!res.ok) {
      throw new Error(`Download failed (${res.status})`);
    }
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const urlObj = new URL(url, window.location.origin);
    a.href = objUrl;
    a.download = urlObj.searchParams.get("name") || "Report";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objUrl);
  };

  // Handle Send Question
  const handleSend = async (questionText = input, forcedFormat = exportFormat) => {
    const q = questionText.trim();
    if (!q || loading) return;

    // Build the query text if user requested export format
    let finalQuestion = q;
    if (forcedFormat) {
      finalQuestion = `${q} as ${forcedFormat}`;
    }

    const userMessage = {
      id: Date.now(),
      sender: "user",
      text: finalQuestion,
      role: selectedRole,
      timestamp: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
    };

    setMessages((prev) => [...prev, userMessage]);
    setInput("");
    setLoading(true);

    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 100000);

    try {
      const response = await fetch("/chat/query", {
        method: "POST",
        signal: controller.signal,
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${activeToken}`,
        },
        body: JSON.stringify({ conversation_id: conversationId, message: finalQuestion }),
      });

      const data = await response.json().catch((error) => {
        if (controller.signal.aborted || response.ok) throw error;
        return null;
      });
      clearTimeout(timeout);

      if (!response.ok) {
        throw new Error(data?.detail || `Chat request failed (HTTP ${response.status}).`);
      }

      if (data.conversation_id) {
        setConversationId(data.conversation_id);
        try { sessionStorage.setItem("sql_chatbot_conversation_id", data.conversation_id); } catch {}
      }

      if (data.file_job_id) {
        const pollRes = await pollExportJob(data.file_job_id);
        if (pollRes.downloadUrl) {
          data.file_download_url = pollRes.downloadUrl;
        } else if (pollRes.pending) {
          data.export_pending_job_id = pollRes.jobId;
        }
      }

      const botMessage = {
        id: Date.now() + 1,
        sender: "bot",
        data: data,
        timestamp: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
      };

      setMessages((prev) => [...prev, botMessage]);
    } catch (err) {
      const errorMessage = {
        id: Date.now() + 1,
        sender: "error",
        text: controller.signal.aborted
          ? "The chatbot took too long to respond. Please retry your question."
          : err.message || "An unexpected error occurred",
        timestamp: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
      };
      setMessages((prev) => [...prev, errorMessage]);
    } finally {
      clearTimeout(timeout);
      setLoading(false);
      setExportFormat("");
    }
  };

  const handleKeyDown = (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const copyToClipboard = (text, id) => {
    navigator.clipboard.writeText(text);
    setCopiedSql(id);
    setTimeout(() => setCopiedSql(null), 2000);
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", minHeight: "100vh" }}>
      {/* Top Navigation Bar */}
      <header className="app-header">
        <div
          style={{
            maxWidth: 1200,
            margin: "0 auto",
            padding: "12px 20px",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          {/* Logo & Title */}
          <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
            <div
              style={{
                width: 40,
                height: 40,
                borderRadius: 10,
                background: "linear-gradient(135deg, #0d9488 0%, #0f766e 100%)",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                color: "#fff",
                boxShadow: "0 4px 10px rgba(13, 148, 136, 0.3)",
              }}
            >
              <Activity size={22} />
            </div>
            <div>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <h1 style={{ fontSize: "1.125rem", fontWeight: 700, color: "#0f172a", letterSpacing: "-0.01em" }}>
                  {APP_NAME}
                </h1>
                <span
                  style={{
                    fontSize: "0.7rem",
                    fontWeight: 600,
                    padding: "2px 8px",
                    borderRadius: 9999,
                    backgroundColor: "#ccfbf1",
                    color: "#0f766e",
                  }}
                >
                  {tablesLoaded !== null ? `PostgreSQL ${tablesLoaded} Tables` : "PostgreSQL"}
                </span>
              </div>
              <p style={{ fontSize: "0.75rem", color: "#64748b" }}>
                Natural Language Analytics & Clinical Intelligence
              </p>
            </div>
          </div>

          {/* Right Controls: Status & Role Switcher */}
          <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
            {/* Backend Status indicator */}
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                fontSize: "0.75rem",
                fontWeight: 500,
                color: backendOnline ? "#059669" : "#dc2626",
                padding: "6px 12px",
                borderRadius: 9999,
                backgroundColor: backendOnline ? "#ecfdf5" : "#fef2f2",
                border: `1px solid ${backendOnline ? "#a7f3d0" : "#fecaca"}`,
              }}
            >
              <span
                className="pulse-dot"
                style={{ backgroundColor: backendOnline ? "#10b981" : "#ef4444" }}
              />
              {backendOnline === null ? "Connecting..." : backendOnline ? "API Live" : "API Offline"}
            </div>

            {/* Role Switcher Pill */}
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 4,
                background: "#f1f5f9",
                padding: 4,
                borderRadius: 10,
                border: "1px solid #e2e8f0",
              }}
            >
              {Object.keys(DEV_ROLES).map((key) => {
                const r = DEV_ROLES[key];
                const active = selectedRole === key;
                return (
                  <button
                    key={key}
                    onClick={() => {
                      setSelectedRole(key);
                      setCustomToken("");
                    }}
                    style={{
                      border: "none",
                      padding: "6px 14px",
                      borderRadius: 8,
                      fontSize: "0.78rem",
                      fontWeight: 600,
                      cursor: "pointer",
                      transition: "all 0.15s ease",
                      backgroundColor: active ? "#ffffff" : "transparent",
                      color: active ? r.badgeColor : "#64748b",
                      boxShadow: active ? "0 1px 3px rgba(0,0,0,0.08)" : "none",
                    }}
                  >
                    {r.label}
                  </button>
                );
              })}
            </div>

            {/* Token Inspector Button */}
            <button
              onClick={() => setShowTokenModal(!showTokenModal)}
              title="Inspect or customize JWT Token"
              style={{
                background: "#ffffff",
                border: "1px solid #cbd5e1",
                borderRadius: 8,
                padding: "6px 10px",
                display: "flex",
                alignItems: "center",
                gap: 6,
                fontSize: "0.75rem",
                fontWeight: 600,
                color: "#475569",
                cursor: "pointer",
              }}
            >
              <ShieldCheck size={16} color="#0d9488" />
              Token
            </button>
          </div>
        </div>
      </header>

      {/* Main Content Area */}
      <main
        style={{
          flex: 1,
          maxWidth: 1000,
          width: "100%",
          margin: "0 auto",
          padding: "24px 20px 140px 20px",
          display: "flex",
          flexDirection: "column",
        }}
      >
        {/* Token Modal */}
        {showTokenModal && (
          <div
            style={{
              marginBottom: 20,
              background: "#ffffff",
              border: "1px solid #cbd5e1",
              borderRadius: 12,
              padding: 16,
              boxShadow: "0 10px 25px -5px rgba(0,0,0,0.1)",
            }}
            className="animate-fade-in"
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <ShieldCheck size={18} color="#0d9488" />
                <h3 style={{ fontSize: "0.9rem", fontWeight: 700, color: "#1e293b" }}>
                  Active JWT Token & Role Configuration
                </h3>
              </div>
              <button
                onClick={() => setShowTokenModal(false)}
                style={{ background: "none", border: "none", fontSize: "0.8rem", color: "#94a3b8", cursor: "pointer" }}
              >
                ✕ Close
              </button>
            </div>
            <p style={{ fontSize: "0.75rem", color: "#64748b", marginBottom: 10 }}>
              Current Role: <strong>{DEV_ROLES[selectedRole]?.label}</strong> — {DEV_ROLES[selectedRole]?.subtitle}
            </p>
            <textarea
              value={activeToken}
              onChange={(e) => setCustomToken(e.target.value)}
              placeholder="Paste your custom Bearer token here..."
              style={{
                width: "100%",
                height: 65,
                fontSize: "0.75rem",
                fontFamily: "monospace",
                padding: 8,
                borderRadius: 6,
                border: "1px solid #cbd5e1",
                background: "#f8fafc",
                color: "#334155",
                resize: "vertical",
              }}
            />
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 8 }}>
              <span style={{ fontSize: "0.7rem", color: "#059669", fontWeight: 500 }}>
                ✓ Authorized for: {selectedRole}
              </span>
              {customToken && (
                <button
                  onClick={() => setCustomToken("")}
                  style={{
                    background: "none",
                    border: "none",
                    color: "#dc2626",
                    fontSize: "0.75rem",
                    cursor: "pointer",
                  }}
                >
                  Reset to default token
                </button>
              )}
            </div>
          </div>
        )}

        {/* Empty State / Welcome Hero */}
        {messages.length === 0 && (
          <div style={{ margin: "auto 0", padding: "40px 0", textAlign: "center" }} className="animate-fade-in">
            <div
              style={{
                width: 56,
                height: 56,
                borderRadius: 16,
                background: "linear-gradient(135deg, #ccfbf1 0%, #99f6e4 100%)",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                margin: "0 auto 16px auto",
                color: "#0f766e",
              }}
            >
              <Sparkles size={28} />
            </div>
            <h2 style={{ fontSize: "1.5rem", fontWeight: 700, color: "#0f172a", marginBottom: 8 }}>
              How can I assist your clinical analysis today?
            </h2>
            <p style={{ fontSize: "0.9rem", color: "#64748b", maxWidth: 540, margin: "0 auto 28px auto", lineHeight: 1.5 }}>
              Ask questions in natural language. The service securely generates PostgreSQL queries across{" "}
              <strong>{tablesLoaded !== null ? `${tablesLoaded} ${APP_NAME} tables` : `${APP_NAME} tables`}</strong>.
            </p>
          </div>
        )}

        {/* Messages Stream */}
        <div style={{ display: "flex", flexDirection: "column", gap: 24 }}>
          {messages.map((msg) => (
            <div key={msg.id} className="animate-fade-in">
              {/* User Question */}
              {msg.sender === "user" && (
                <div style={{ display: "flex", justifyContent: "flex-end" }}>
                  <div
                    style={{
                      maxWidth: "80%",
                      backgroundColor: "#0d9488",
                      color: "#ffffff",
                      borderRadius: "16px 16px 4px 16px",
                      padding: "12px 18px",
                      boxShadow: "0 2px 6px rgba(13, 148, 136, 0.25)",
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 6, marginBottom: 4, opacity: 0.9 }}>
                      <User size={13} />
                      <span style={{ fontSize: "0.7rem", fontWeight: 600, textTransform: "capitalize" }}>
                        {msg.role}
                      </span>
                      <span style={{ fontSize: "0.68rem", opacity: 0.75 }}>• {msg.timestamp}</span>
                    </div>
                    <p style={{ fontSize: "0.92rem", lineHeight: 1.45, fontWeight: 500 }}>{msg.text}</p>
                  </div>
                </div>
              )}

              {/* Bot Response */}
              {msg.sender === "bot" && (
                <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                  <div
                    style={{
                      backgroundColor: "#ffffff",
                      border: "1px solid #e2e8f0",
                      borderRadius: 14,
                      padding: 20,
                      boxShadow: "0 2px 8px rgba(0,0,0,0.04)",
                    }}
                  >
                    {/* Bot Header */}
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        marginBottom: 14,
                        paddingBottom: 10,
                        borderBottom: "1px solid #f1f5f9",
                      }}
                    >
                      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                        <div
                          style={{
                            width: 28,
                            height: 28,
                            borderRadius: 8,
                            backgroundColor: "#ccfbf1",
                            color: "#0f766e",
                            display: "flex",
                            alignItems: "center",
                            justifyContent: "center",
                          }}
                        >
                          <Activity size={16} />
                        </div>
                        <span style={{ fontSize: "0.85rem", fontWeight: 700, color: "#0f172a" }}>
                          Clinical Analytics Answer
                        </span>
                      </div>
                      <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
                        {msg.data.truncated && (
                          <span
                            title="Results reached the display row cap"
                            style={{
                              fontSize: "0.7rem",
                              fontWeight: 600,
                              color: "#b45309",
                              backgroundColor: "#fef3c7",
                              border: "1px solid #fde68a",
                              padding: "2px 8px",
                              borderRadius: 6,
                            }}
                          >
                            Capped
                          </span>
                        )}
                        {msg.data.data_as_of && (
                          <span
                            title={`Snapshot: ${msg.data.snapshot_version || ""}`}
                            style={{ fontSize: "0.7rem", color: "#94a3b8" }}
                          >
                            As of {new Date(msg.data.data_as_of).toLocaleTimeString()}
                          </span>
                        )}
                        {msg.data.elapsed_ms && (
                          <span
                            style={{
                              display: "flex",
                              alignItems: "center",
                              gap: 4,
                              fontSize: "0.72rem",
                              color: "#64748b",
                            }}
                          >
                            <Clock size={12} /> {msg.data.elapsed_ms}ms
                          </span>
                        )}
                        {/* Download button if exported */}
                        {msg.data.file_download_url && (
                          <button
                            type="button"
                            onClick={() => handleDownloadFile(msg.data.file_download_url)}
                            style={{
                              display: "flex",
                              alignItems: "center",
                              gap: 5,
                              fontSize: "0.75rem",
                              fontWeight: 600,
                              color: "#0f766e",
                              backgroundColor: "#f0fdfa",
                              border: "1px solid #99f6e4",
                              padding: "4px 10px",
                              borderRadius: 6,
                              cursor: "pointer",
                            }}
                          >
                            <Download size={14} /> Download File
                          </button>
                        )}
                        {msg.data.export_pending_job_id && !msg.data.file_download_url && (
                          <span style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: "0.75rem", color: "#b45309" }}>
                            Still preparing your file (Job {msg.data.export_pending_job_id})
                            <button
                              type="button"
                              onClick={() => handleRetryExportPoll(msg.id, msg.data.export_pending_job_id)}
                              style={{
                                fontSize: "0.72rem",
                                fontWeight: 600,
                                color: "#0f766e",
                                background: "#f0fdfa",
                                border: "1px solid #99f6e4",
                                borderRadius: 6,
                                padding: "2px 8px",
                                cursor: "pointer",
                              }}
                            >
                              Retry
                            </button>
                          </span>
                        )}
                        {msg.data.export_error && (
                          <span style={{ fontSize: "0.75rem", color: "#dc2626" }}>
                            Export failed: {msg.data.export_error}
                          </span>
                        )}
                      </div>
                    </div>

                    {/* Natural Language Summary */}
                    <div
                      style={{
                        fontSize: "0.92rem",
                        lineHeight: 1.6,
                        color: "#1e293b",
                        whiteSpace: "pre-line",
                        marginBottom: 16,
                      }}
                    >
                      {renderFormattedAnswer(msg.data.answer)}
                    </div>

                    {/* Tables Result */}
                    {msg.data.tables && msg.data.tables.length > 0 && (
                      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
                        {msg.data.tables.map((tbl, tIdx) => (
                          <TableBlock
                            key={tIdx}
                            table={tbl}
                            tableIndex={tIdx}
                            onCopy={copyToClipboard}
                            copiedSql={copiedSql}
                          />
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* Error Message */}
              {msg.sender === "error" && (
                <div
                  style={{
                    backgroundColor: "#fef2f2",
                    border: "1px solid #fecaca",
                    color: "#991b1b",
                    padding: "14px 18px",
                    borderRadius: 12,
                    fontSize: "0.85rem",
                    display: "flex",
                    alignItems: "flex-start",
                    gap: 10,
                  }}
                >
                  <AlertCircle size={18} style={{ flexShrink: 0, marginTop: 2 }} />
                  <div>
                    <h5 style={{ fontWeight: 700, marginBottom: 2 }}>Error processing query</h5>
                    <p>{msg.text}</p>
                  </div>
                </div>
              )}
            </div>
          ))}

          {/* Loading Indicator */}
          {loading && (
            <div style={{ display: "flex", alignItems: "center", gap: 10, color: "#64748b", padding: "10px 0" }}>
              <RefreshCw size={18} className="pulse-dot" color="#0d9488" />
              <span style={{ fontSize: "0.85rem", fontStyle: "italic" }}>
                AI is inspecting clinical schema and running PostgreSQL query...
              </span>
            </div>
          )}

          <div ref={messagesEndRef} />
        </div>
      </main>

      {/* Floating Bottom Input Bar */}
      <footer
        style={{
          position: "fixed",
          bottom: 0,
          left: 0,
          right: 0,
          background: "linear-gradient(to top, #f8fafc 80%, rgba(248, 250, 252, 0))",
          padding: "16px 20px 24px 20px",
          zIndex: 30,
        }}
      >
        <div style={{ maxWidth: 1000, margin: "0 auto" }}>
          {/* Format Shortcut Pills & Clear */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              marginBottom: 8,
            }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: "0.75rem" }}>
              <span style={{ color: "#64748b", fontWeight: 600 }}>Format:</span>
              {[
                { label: "Standard View", val: "" },
                { label: "📄 PDF Report", val: "pdf" },
              ].map((f) => (
                <button
                  key={f.val}
                  onClick={() => setExportFormat(f.val)}
                  style={{
                    border: "none",
                    background: exportFormat === f.val ? "#0d9488" : "#ffffff",
                    color: exportFormat === f.val ? "#ffffff" : "#475569",
                    padding: "4px 10px",
                    borderRadius: 6,
                    fontSize: "0.72rem",
                    fontWeight: 600,
                    cursor: "pointer",
                    boxShadow: "0 1px 2px rgba(0,0,0,0.05)",
                    border: `1px solid ${exportFormat === f.val ? "#0d9488" : "#e2e8f0"}`,
                  }}
                >
                  {f.label}
                </button>
              ))}
            </div>

            {messages.length > 0 && (
              <button
                onClick={() => {
                  setMessages([]);
                  setConversationId(null);
                  try {
                    sessionStorage.removeItem("sql_chatbot_history");
                    sessionStorage.removeItem("sql_chatbot_conversation_id");
                  } catch {}
                }}
                style={{
                  background: "none",
                  border: "none",
                  color: "#94a3b8",
                  fontSize: "0.75rem",
                  display: "flex",
                  alignItems: "center",
                  gap: 4,
                  cursor: "pointer",
                }}
              >
                <Trash2 size={13} /> Clear Chat
              </button>
            )}
          </div>

          {/* Textarea Input Container */}
          <div
            style={{
              backgroundColor: "#ffffff",
              border: "1.5px solid #cbd5e1",
              borderRadius: 14,
              padding: "8px 12px",
              display: "flex",
              alignItems: "center",
              gap: 10,
              boxShadow: "0 4px 16px rgba(0,0,0,0.06)",
              transition: "border-color 0.2s ease",
            }}
          >
            <textarea
              ref={textareaRef}
              rows={1}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={`Ask anything about ${APP_NAME} data (as ${DEV_ROLES[selectedRole]?.label})...`}
              style={{
                flex: 1,
                border: "none",
                outline: "none",
                fontSize: "0.92rem",
                color: "#0f172a",
                resize: "none",
                padding: "6px 4px",
                maxHeight: 120,
                fontFamily: "inherit",
              }}
            />

            <button
              onClick={() => handleSend()}
              disabled={loading || !input.trim()}
              style={{
                background: loading || !input.trim() ? "#cbd5e1" : "#0d9488",
                color: "#ffffff",
                border: "none",
                borderRadius: 10,
                width: 38,
                height: 38,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                cursor: loading || !input.trim() ? "not-allowed" : "pointer",
                transition: "background-color 0.15s ease",
                flexShrink: 0,
              }}
            >
              <Send size={18} />
            </button>
          </div>
        </div>
      </footer>
    </div>
  );
}

// Collapsible Table + SQL Viewer Component
function TableBlock({ table, tableIndex, onCopy, copiedSql }) {
  const [showSql, setShowSql] = useState(false);
  const rows = table.rows || [];
  const columns = table.columns || [];

  return (
    <div
      style={{
        border: "1px solid #e2e8f0",
        borderRadius: 10,
        overflow: "hidden",
        backgroundColor: "#ffffff",
      }}
    >
      {/* Table Header / Title */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          padding: "10px 14px",
          backgroundColor: "#f8fafc",
          borderBottom: "1px solid #e2e8f0",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <Table size={15} color="#0d9488" />
          <h4 style={{ fontSize: "0.85rem", fontWeight: 700, color: "#1e293b" }}>
            {table.title || `Result Table ${tableIndex + 1}`}
          </h4>
          <span
            style={{
              fontSize: "0.7rem",
              fontWeight: 600,
              color: "#64748b",
              backgroundColor: "#e2e8f0",
              padding: "1px 6px",
              borderRadius: 4,
            }}
          >
            {table.row_count ?? rows.length} records
          </span>
        </div>

        {/* Toggle SQL */}
        {table.sql && (
          <button
            onClick={() => setShowSql(!showSql)}
            style={{
              background: "none",
              border: "1px solid #cbd5e1",
              borderRadius: 6,
              padding: "4px 8px",
              fontSize: "0.72rem",
              fontWeight: 600,
              color: "#475569",
              cursor: "pointer",
              display: "flex",
              alignItems: "center",
              gap: 4,
            }}
          >
            <Database size={12} />
            {showSql ? "Hide SQL" : "View SQL"}
            {showSql ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
          </button>
        )}
      </div>

      {/* SQL Code Dropdown */}
      {showSql && table.sql && (
        <div
          style={{
            backgroundColor: "#0f172a",
            color: "#e2e8f0",
            padding: 12,
            fontSize: "0.78rem",
            fontFamily: "monospace",
            position: "relative",
            overflowX: "auto",
          }}
        >
          <button
            onClick={() => onCopy(table.sql, `sql-${tableIndex}`)}
            style={{
              position: "absolute",
              top: 8,
              right: 8,
              background: "rgba(255, 255, 255, 0.15)",
              border: "none",
              borderRadius: 4,
              padding: "4px 8px",
              color: "#fff",
              fontSize: "0.7rem",
              cursor: "pointer",
              display: "flex",
              alignItems: "center",
              gap: 4,
            }}
          >
            {copiedSql === `sql-${tableIndex}` ? <Check size={12} /> : <Copy size={12} />}
            {copiedSql === `sql-${tableIndex}` ? "Copied" : "Copy"}
          </button>
          <code>{table.sql}</code>
        </div>
      )}

      {/* Rows Table */}
      {rows.length > 0 ? (
        <div className="data-table-container">
          <table className="data-table">
            <thead>
              <tr>
                {columns.map((col, idx) => (
                  <th key={idx}>{col}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, rIdx) => (
                <tr key={rIdx}>
                  {columns.map((col, cIdx) => {
                    const val = row[col];
                    const displayVal =
                      val === null || val === undefined
                        ? "—"
                        : typeof val === "boolean"
                        ? val ? "True" : "False"
                        : typeof val === "object"
                        ? JSON.stringify(val)
                        : String(val);
                    return <td key={cIdx}>{displayVal}</td>;
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div style={{ padding: "16px", textAlign: "center", color: "#94a3b8", fontSize: "0.82rem" }}>
          No rows returned
        </div>
      )}
    </div>
  );
}
