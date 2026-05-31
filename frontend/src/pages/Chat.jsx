import React, { useEffect, useRef, useState } from "react";
import { useParams, useSearchParams, useNavigate, Link } from "react-router-dom";
import api, { API_BASE } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Textarea } from "@/components/ui/textarea";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter } from "@/components/ui/dialog";
import ConfidenceBadge from "@/components/ConfidenceBadge";
import MarkdownMessage from "@/components/MarkdownMessage";
import { toast } from "sonner";
import {
    PaperPlaneRight,
    ThumbsUp,
    ThumbsDown,
    Copy,
    Plus,
    ChatCircle,
    Trash,
    PencilSimple,
    FileText,
    Lightning,
    BookOpen,
    Pause,
    Play,
    StopCircle,
} from "@phosphor-icons/react";

function NewChatDialog({ open, onOpenChange, onPick }) {
    const [tab, setTab] = useState(null); // 'docs' | 'kbs'
    const [docs, setDocs] = useState([]);
    const [kbs, setKbs] = useState([]);
    const [selDocs, setSelDocs] = useState([]);
    const [selKbs, setSelKbs] = useState([]);
    const [loading, setLoading] = useState(false);

    useEffect(() => {
        if (!open) { setTab(null); setSelDocs([]); setSelKbs([]); return; }
        setLoading(true);
        Promise.all([
            api.get("/v2/documents").then(r => setDocs((r.data || []).filter(d => d.status === "ready"))).catch(() => {}),
            api.get("/v2/kb").then(r => setKbs(r.data || [])).catch(() => {}),
        ]).finally(() => setLoading(false));
    }, [open]);

    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent data-testid="new-chat-dialog" className="w-[calc(100vw-1.5rem)] max-w-xl">
                <DialogHeader>
                    <DialogTitle className="font-heading">Start a new chat</DialogTitle>
                    <DialogDescription>Choose a scope. You can switch sources later.</DialogDescription>
                </DialogHeader>
                {!tab ? (
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <button
                            type="button"
                            onClick={() => setTab("docs")}
                            className="border border-border p-5 text-left hover:border-brand-primary hover:bg-secondary/50 transition-colors"
                            data-testid="new-chat-pick-docs"
                        >
                            <FileText size={22} className="text-brand-primary" />
                            <div className="font-heading font-bold mt-2">Chat with Documents</div>
                            <div className="text-xs text-muted-foreground mt-1">Scope chat to one or more specific documents.</div>
                        </button>
                        <button
                            type="button"
                            onClick={() => setTab("kbs")}
                            className="border border-border p-5 text-left hover:border-brand-primary hover:bg-secondary/50 transition-colors"
                            data-testid="new-chat-pick-kbs"
                        >
                            <BookOpen size={22} className="text-brand-primary" />
                            <div className="font-heading font-bold mt-2">Chat with Knowledge Base</div>
                            <div className="text-xs text-muted-foreground mt-1">Scope chat to one or more knowledge bases.</div>
                        </button>
                    </div>
                ) : (
                    <div className="space-y-3">
                        <div className="max-h-72 overflow-y-auto border border-border p-2">
                            {loading && <div className="p-3 text-xs text-muted-foreground">Loading…</div>}
                            {tab === "docs" && docs.length === 0 && !loading && (
                                <div className="p-3 text-xs text-muted-foreground">No documents accessible.</div>
                            )}
                            {tab === "kbs" && kbs.length === 0 && !loading && (
                                <div className="p-3 text-xs text-muted-foreground">No knowledge bases accessible.</div>
                            )}
                            {tab === "docs" && docs.map(d => (
                                <label key={d.id} className="flex items-center gap-2 px-2 py-1.5 hover:bg-secondary/50 cursor-pointer text-sm">
                                    <input
                                        type="checkbox"
                                        className="w-4 h-4 accent-brand-primary"
                                        checked={selDocs.includes(d.id)}
                                        onChange={() => setSelDocs(s => s.includes(d.id) ? s.filter(x => x !== d.id) : [...s, d.id])}
                                        data-testid={`new-chat-doc-${d.id}`}
                                    />
                                    <FileText size={13} className="text-muted-foreground" />
                                    <span className="truncate flex-1">{d.filename}</span>
                                </label>
                            ))}
                            {tab === "kbs" && kbs.map(k => (
                                <label key={k.id} className="flex items-center gap-2 px-2 py-1.5 hover:bg-secondary/50 cursor-pointer text-sm">
                                    <input
                                        type="checkbox"
                                        className="w-4 h-4 accent-brand-primary"
                                        checked={selKbs.includes(k.id)}
                                        onChange={() => setSelKbs(s => s.includes(k.id) ? s.filter(x => x !== k.id) : [...s, k.id])}
                                        data-testid={`new-chat-kb-${k.id}`}
                                    />
                                    <BookOpen size={13} className="text-muted-foreground" />
                                    <span className="truncate flex-1">{k.name}</span>
                                </label>
                            ))}
                        </div>
                    </div>
                )}
                <DialogFooter>
                    {tab && (
                        <Button variant="outline" onClick={() => setTab(null)} data-testid="new-chat-back">Back</Button>
                    )}
                    <Button
                        disabled={!tab || (tab === "docs" ? selDocs.length === 0 : selKbs.length === 0)}
                        onClick={() => {
                            onPick(tab === "docs" ? { docs: selDocs, kbs: [] } : { docs: [], kbs: selKbs });
                            onOpenChange(false);
                        }}
                        data-testid="new-chat-start"
                    >
                        Start chat
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

function SessionList({ current, onPick, refreshKey, onDeleted, onNew }) {
    const [sessions, setSessions] = useState([]);
    useEffect(() => {
        api.get("/v2/sessions").then((r) => setSessions(r.data)).catch(() => {});
    }, [refreshKey]);

    const rename = async (s) => {
        const t = window.prompt("Rename session", s.title);
        if (!t) return;
        await api.patch(`/v2/sessions/${s.id}`, { title: t });
        setSessions((c) => c.map((x) => (x.id === s.id ? { ...x, title: t } : x)));
    };
    const del = async (s) => {
        if (!window.confirm(`Delete "${s.title}"?`)) return;
        await api.delete(`/v2/sessions/${s.id}`);
        setSessions((c) => c.filter((x) => x.id !== s.id));
        onDeleted?.(s.id);
    };

    return (
        /*
         * PANEL 2 — SESSION LIST
         * h-full fills the grid cell (which is 100vh via AppLayout's h-screen grid).
         * The header ("New chat" button) is flex-shrink-0 — never moves.
         * Only the inner <div> (the list) gets overflow-auto and scrolls.
         */
        <div className="h-full flex flex-col overflow-hidden">
            {/* Panel 2 header — fixed, never scrolls */}
            <div className="p-3 border-b border-border flex-shrink-0">
                <Button
                    variant="outline"
                    className="w-full justify-start h-10"
                    data-testid="new-chat-button"
                    onClick={onNew}
                >
                    <Plus size={16} /> New chat
                </Button>
            </div>

            {/*
             * FIX: only THIS div scrolls for Panel 2.
             * min-h-0 is critical — without it a flex child won't shrink
             * below its content size and overflow-auto won't trigger.
             */}
            <div className="flex-1 overflow-y-auto min-h-0">
                {sessions.length === 0 && (
                    <div className="p-4 text-xs text-muted-foreground">No sessions yet.</div>
                )}
                {sessions.map((s) => (
                    <div
                        key={s.id}
                        className={`group flex items-center gap-2 px-3 py-2.5 border-l-2 cursor-pointer transition-colors ${
                            current === s.id ? "border-brand-primary bg-secondary" : "border-transparent hover:bg-secondary/50"
                        }`}
                        onClick={() => onPick(s.id)}
                        data-testid={`session-row-${s.id}`}
                    >
                        <ChatCircle size={16} className="text-muted-foreground shrink-0" />
                        <div className="min-w-0 flex-1">
                            <div className="text-sm truncate">{s.title}</div>
                            <div className="text-[11px] text-muted-foreground font-mono">
                                {new Date(s.updated_at).toLocaleDateString()}
                            </div>
                        </div>
                        <div className="hidden group-hover:flex gap-1">
                            <Button size="icon" variant="ghost" className="h-7 w-7" onClick={(e) => { e.stopPropagation(); rename(s); }} data-testid={`session-rename-${s.id}`}>
                                <PencilSimple size={13} />
                            </Button>
                            <Button size="icon" variant="ghost" className="h-7 w-7" onClick={(e) => { e.stopPropagation(); del(s); }} data-testid={`session-delete-${s.id}`}>
                                <Trash size={13} />
                            </Button>
                        </div>
                    </div>
                ))}
            </div>
        </div>
    );
}

function CitationPanel({ citation, onClose }) {
    return (
        <Dialog open={!!citation} onOpenChange={(o) => !o && onClose()}>
            <DialogContent data-testid="citation-panel" className="w-[calc(100vw-1.5rem)] max-w-md sm:max-w-2xl">
                <DialogHeader>
                    <DialogTitle className="font-heading">{citation?.filename}</DialogTitle>
                    <DialogDescription>Page {citation?.page} · Source [{citation?.index}]</DialogDescription>
                </DialogHeader>
                <div className="border border-border p-4 bg-secondary/50 font-mono text-[13px] leading-relaxed whitespace-pre-wrap">
                    {citation?.text}
                </div>
            </DialogContent>
        </Dialog>
    );
}

export default function Chat() {
    const { sessionId: routeSessionId } = useParams();
    const [searchParams] = useSearchParams();
    const nav = useNavigate();

    const [sessionId, setSessionId] = useState(routeSessionId || null);
    const [messages, setMessages] = useState([]);
    const [input, setInput] = useState("");
    const [streaming, setStreaming] = useState(false);
    const [paused, setPaused] = useState(false);
    const [docIds, setDocIds] = useState(() => {
        const d = searchParams.get("docs");
        return d ? d.split(",") : null;
    });
    const [kbIds, setKbIds] = useState(() => {
        const k = searchParams.get("kb");
        return k ? k.split(",") : [];
    });
    const [activeCite, setActiveCite] = useState(null);
    const [sessionsRefresh, setSessionsRefresh] = useState(0);
    const [followups, setFollowups] = useState([]);
    const [feedbackMap, setFeedbackMap] = useState({});
    const [docCount, setDocCount] = useState(0);
    const [mcpTools, setMcpTools] = useState([]);
    const [selectedToolIds, setSelectedToolIds] = useState([]);
    const [newChatOpen, setNewChatOpen] = useState(false);
    const bottomRef = useRef(null);
    const abortRef = useRef(null);
    const pausedRef = useRef(false);

    useEffect(() => {
        api.get("/v2/documents").then((r) => setDocCount(r.data.filter((d) => d.status === "ready").length)).catch(() => {});
        api.get("/v2/mcp/tools").then(r => setMcpTools((r.data || []).filter(t => t.enabled !== false))).catch(() => {});
    }, []);

    useEffect(() => {
        setSessionId(routeSessionId || null);
        if (routeSessionId) {
            api.get(`/v2/sessions/${routeSessionId}/messages`).then((r) => {
                setMessages(r.data.messages || []);
                const scope = r.data?.session?.scope_doc_ids;
                if (Array.isArray(scope)) {
                    setDocIds(scope.length > 0 ? scope : []);
                } else if (scope === null || scope === undefined) {
                    setDocIds(null);
                }
                const kbScope = r.data?.session?.scope_kb_ids;
                if (Array.isArray(kbScope)) {
                    setKbIds(kbScope);
                } else {
                    setKbIds([]);
                }
            }).catch(() => nav("/app/chat"));
        } else {
            setMessages([]);
            const d = searchParams.get("docs");
            setDocIds(d ? d.split(",") : null);
            const k = searchParams.get("kb");
            setKbIds(k ? k.split(",") : []);
        }
        setFollowups([]);
    }, [routeSessionId, nav, searchParams]);

    useEffect(() => { bottomRef.current?.scrollIntoView({ behavior: "smooth" }); }, [messages, streaming]);

    const send = async (textOverride) => {
        const text = (textOverride ?? input).trim();
        if (!text || streaming) return;
        setInput("");
        setFollowups([]);
        pausedRef.current = false;
        setPaused(false);

        const userMsg = { id: `u-${Date.now()}`, role: "user", content: text };
        setMessages((m) => [...m, userMsg]);

        const assistantDraft = { id: `a-${Date.now()}`, role: "assistant", content: "", citations: [], confidence: null, tool_calls: [], streaming: true };
        setMessages((m) => [...m, assistantDraft]);
        setStreaming(true);

        const ac = new AbortController();
        abortRef.current = ac;

        try {
            const token = localStorage.getItem("dc_access_token");
            const body = {
                query: text,
                session_id: sessionId,
                document_ids: docIds,
                stream: true,
            };
            if (kbIds && kbIds.length) body.kb_ids = kbIds;
            if (selectedToolIds.length) body.mcp_tool_ids = selectedToolIds;
            const resp = await fetch(`${API_BASE}/v2/chat`, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    Authorization: `Bearer ${token}`,
                },
                body: JSON.stringify(body),
                signal: ac.signal,
            });
            if (!resp.ok) {
                const err = await resp.json().catch(() => ({}));
                throw new Error(err.detail || "Chat failed");
            }

            const reader = resp.body.getReader();
            const decoder = new TextDecoder();
            let buffer = "";
            let newSessionId = sessionId;

            while (true) {
                // Honour pause — wait until resumed (or aborted)
                while (pausedRef.current && !ac.signal.aborted) {
                    await new Promise(r => setTimeout(r, 150));
                }
                const { done, value } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                const events = buffer.split("\n\n");
                buffer = events.pop() || "";
                for (const ev of events) {
                    const lines = ev.split("\n");
                    let eventType = "message";
                    let data = "";
                    for (const line of lines) {
                        if (line.startsWith("event:")) eventType = line.slice(6).trim();
                        else if (line.startsWith("data:")) data += line.slice(5).trim();
                    }
                    if (!data) continue;
                    try {
                        const payload = JSON.parse(data);
                        if (eventType === "meta") {
                            newSessionId = payload.session_id;
                            setMessages((m) => m.map((mm) => mm.id === assistantDraft.id
                                ? { ...mm, citations: payload.citations, confidence: payload.confidence }
                                : mm));
                        } else if (eventType === "tool_calls") {
                            setMessages((m) => m.map((mm) => mm.id === assistantDraft.id
                                ? { ...mm, tool_calls: payload.tool_calls || [] }
                                : mm));
                        } else if (eventType === "token") {
                            setMessages((m) => m.map((mm) => mm.id === assistantDraft.id
                                ? { ...mm, content: (mm.content || "") + payload.t }
                                : mm));
                        } else if (eventType === "done") {
                            setMessages((m) => m.map((mm) => mm.id === assistantDraft.id
                                ? { ...mm, id: payload.message_id, streaming: false }
                                : mm));
                            setFollowups(payload.followups || []);
                        }
                    } catch {}
                }
            }

            if (!sessionId && newSessionId) {
                setSessionId(newSessionId);
                nav(`/app/chat/${newSessionId}`, { replace: true });
            }
            setSessionsRefresh((x) => x + 1);
        } catch (e) {
            if (e.name === "AbortError") {
                setMessages((m) => m.map((mm) => mm.id === assistantDraft.id
                    ? { ...mm, content: (mm.content || "") + " _(stopped)_", streaming: false }
                    : mm));
            } else {
                toast.error(e.message || "Chat failed");
                setMessages((m) => m.map((mm) => mm.id === assistantDraft.id
                    ? { ...mm, content: `_Error: ${e.message}_`, streaming: false }
                    : mm));
            }
        } finally {
            setStreaming(false);
            setPaused(false);
            pausedRef.current = false;
            abortRef.current = null;
        }
    };

    const togglePause = () => {
        pausedRef.current = !pausedRef.current;
        setPaused(pausedRef.current);
    };
    const stop = () => {
        if (abortRef.current) abortRef.current.abort();
    };

    const submitFeedback = async (msgId, rating) => {
        try {
            await api.post("/v2/feedback", { message_id: msgId, rating });
            setFeedbackMap((m) => ({ ...m, [msgId]: rating }));
            toast.success("Thanks for the feedback");
        } catch (e) {
            toast.error("Could not submit feedback");
        }
    };

    const copyMsg = (content) => {
        navigator.clipboard.writeText(content);
        toast.success("Copied to clipboard");
    };

    const pickSession = (id) => nav(`/app/chat/${id}`);

    return (
        /*
         * PANEL 2 + PANEL 3 container.
         *
         * FIX 1: h-screen  →  h-full
         *   Chat lives inside AppLayout's <main className="overflow-hidden min-h-0">.
         *   AppLayout's root is already h-screen, so h-full here means
         *   "fill the 100vh cell AppLayout gave me" — no double viewport stacking.
         *   Using h-screen inside an overflow-hidden parent created a second
         *   100vh context that escaped containment.
         */
        <div className="h-full md:grid md:grid-cols-[260px_1fr] flex flex-col overflow-hidden">

            {/*
             * PANEL 2 — SESSION LIST SIDEBAR
             * Hidden on mobile (md+); chat takes full width. Users still reach
             * sessions via the main app sidebar drawer (AppLayout) on small.
             */}
            <aside className="hidden md:block border-r border-border overflow-hidden">
                <SessionList
                    current={sessionId}
                    onPick={pickSession}
                    refreshKey={sessionsRefresh}
                    onDeleted={(id) => { if (id === sessionId) nav("/app/chat"); }}
                    onNew={() => setNewChatOpen(true)}
                />
            </aside>

            {/*
             * PANEL 3 — MAIN CHAT COLUMN
             *
             * FIX 2: h-screen  →  h-full
             *   Same reason as above — h-full fills the grid cell correctly.
             *   overflow-hidden ensures nothing leaks out of this column.
             */}
            <div className="flex flex-col h-full overflow-hidden flex-1 min-h-0">

                {/* Panel 3 header — flex-shrink-0, always visible, never scrolls */}
                <header className="h-14 md:h-16 border-b border-border px-4 md:px-6 flex items-center justify-between flex-shrink-0">
                    <div className="flex items-center gap-2 md:gap-3">
                        <ChatCircle size={22} weight="duotone" className="text-brand-primary" />
                        <div>
                            <div className="dc-overline">Chat</div>
                            <div className="font-heading font-bold text-base md:text-lg">
                                {kbIds && kbIds.length > 0
                                    ? `Knowledge Base · ${kbIds.length} KB${kbIds.length > 1 ? "s" : ""}`
                                    : docIds?.length
                                        ? `Scoped · ${docIds.length} docs`
                                        : `All documents · ${docCount} ready`}
                            </div>
                        </div>
                    </div>
                    {kbIds && kbIds.length > 0 && (
                        <Badge variant="outline" className="text-[10px] font-mono uppercase border-brand-primary text-brand-primary" data-testid="chat-kb-badge">
                            <BookOpen size={11} className="mr-1" /> Chatting with Knowledge Base
                        </Badge>
                    )}
                </header>

                {/*
                 * ✅ ONLY THIS DIV SCROLLS for Panel 3.
                 * flex-1 takes all remaining vertical space between header and input bar.
                 * overflow-y-auto scrolls when content overflows.
                 * min-h-0 lets flex shrink it below its content size.
                 * Scrolling here does NOT affect Panel 1 or Panel 2.
                 */}
                <div className="flex-1 overflow-y-auto min-h-0 px-3 sm:px-6 md:px-10 py-4 md:py-8">
                    <div className="max-w-3xl mx-auto space-y-6">
                        {messages.length === 0 && (
                            <div className="text-center py-16" data-testid="chat-empty-state">
                                <Lightning size={36} weight="duotone" className="mx-auto text-brand-primary" />
                                <h2 className="font-heading font-bold text-2xl mt-4">Ask anything about your documents</h2>
                                <p className="text-sm text-muted-foreground mt-2 max-w-md mx-auto">
                                    Responses are grounded in your documents with inline citations and confidence scoring.
                                </p>
                                <div className="grid sm:grid-cols-2 gap-3 mt-8 max-w-2xl mx-auto">
                                    {[
                                        "Summarize the key points",
                                        "What are the main risks mentioned?",
                                        "Extract all dates and deadlines",
                                        "Compare the main arguments",
                                    ].map((s, i) => (
                                        <button
                                            key={i}
                                            onClick={() => send(s)}
                                            className="border border-border p-4 text-left text-sm hover:border-brand-primary hover:bg-secondary/50 transition-colors"
                                            data-testid={`suggestion-${i}`}
                                        >
                                            {s}
                                        </button>
                                    ))}
                                </div>
                            </div>
                        )}

                        {messages.map((m) => (
                            <div key={m.id} className="animate-fade-in" data-testid={`message-${m.role}`}>
                                {m.role === "user" ? (
                                    <div className="flex justify-end">
                                        <div className="bg-secondary border border-border px-4 py-3 rounded-sm max-w-[90%] sm:max-w-[80%] text-[15px] break-words">
                                            {m.content}
                                        </div>
                                    </div>
                                ) : (
                                    <div className="border-l-2 border-brand-primary pl-3 sm:pl-5 max-w-full">
                                        <div className="flex items-center gap-2 mb-2">
                                            <div className="dc-overline">DocChat</div>
                                            {m.confidence && <ConfidenceBadge level={m.confidence} />}
                                            {(m.citations?.length ?? 0) > 0 && (
                                                <span className="text-xs text-muted-foreground font-mono">
                                                    {m.citations.length} source{m.citations.length === 1 ? "" : "s"}
                                                </span>
                                            )}
                                        </div>
                                        {(m.tool_calls?.length || 0) > 0 && (
                                            <details className="mb-3 border border-border bg-secondary/30" data-testid={`tool-calls-${m.id}`}>
                                                <summary className="px-3 py-1.5 text-xs font-mono cursor-pointer select-none">⚙ {m.tool_calls.length} tool{m.tool_calls.length > 1 ? "s" : ""} used</summary>
                                                <div className="px-3 py-2 space-y-2">
                                                    {m.tool_calls.map((tc, i) => (
                                                        <div key={i} className="text-xs font-mono border-t border-border pt-1.5 first:border-t-0 first:pt-0">
                                                            <div className="flex items-center justify-between flex-wrap gap-2">
                                                                <span className="font-bold">{tc.tool_name}</span>
                                                                <span className="text-muted-foreground">{tc.elapsed_ms || 0}ms</span>
                                                            </div>
                                                            <div className="text-muted-foreground truncate">in: {typeof tc.input === "string" ? tc.input : JSON.stringify(tc.input)}</div>
                                                            <div className="text-muted-foreground truncate">out: {tc.result_preview || (typeof tc.result === "string" ? tc.result : JSON.stringify(tc.result))?.slice(0, 200)}</div>
                                                        </div>
                                                    ))}
                                                </div>
                                            </details>
                                        )}
                                        <MarkdownMessage content={m.content} citations={m.citations || []} onCite={setActiveCite} />
                                        {m.streaming && <span className="dc-cursor" />}

                                        {!m.streaming && m.content && (
                                            <div className="mt-3 flex items-center gap-1">
                                                <Button
                                                    size="icon"
                                                    variant="ghost"
                                                    className={`h-8 w-8 ${feedbackMap[m.id] === 1 ? "text-confidence-high" : ""}`}
                                                    onClick={() => submitFeedback(m.id, 1)}
                                                    data-testid={`feedback-up-${m.id}`}
                                                >
                                                    <ThumbsUp size={14} weight={feedbackMap[m.id] === 1 ? "fill" : "regular"} />
                                                </Button>
                                                <Button
                                                    size="icon"
                                                    variant="ghost"
                                                    className={`h-8 w-8 ${feedbackMap[m.id] === -1 ? "text-confidence-low" : ""}`}
                                                    onClick={() => submitFeedback(m.id, -1)}
                                                    data-testid={`feedback-down-${m.id}`}
                                                >
                                                    <ThumbsDown size={14} weight={feedbackMap[m.id] === -1 ? "fill" : "regular"} />
                                                </Button>
                                                <Button
                                                    size="icon"
                                                    variant="ghost"
                                                    className="h-8 w-8"
                                                    onClick={() => copyMsg(m.content)}
                                                    data-testid={`copy-message-${m.id}`}
                                                >
                                                    <Copy size={14} />
                                                </Button>
                                            </div>
                                        )}

                                        {m.citations?.length > 0 && !m.streaming && (
                                            <div className="mt-4 space-y-1 text-xs">
                                                <div className="dc-overline mb-2">Sources</div>
                                                {m.citations.map((c) => (
                                                    <button
                                                        key={c.chunk_id}
                                                        onClick={() => setActiveCite(c)}
                                                        className="flex items-center gap-2 text-left w-full py-1.5 px-2 hover:bg-secondary/50 border border-border rounded-sm transition-colors"
                                                        data-testid={`source-${c.index}`}
                                                    >
                                                        <span className="font-mono text-[11px] bg-secondary border border-border px-1.5 py-0.5 rounded-sm">[{c.index}]</span>
                                                        <FileText size={13} className="text-muted-foreground" />
                                                        <span className="truncate flex-1">{c.filename}</span>
                                                        <span className="text-muted-foreground font-mono">p.{c.page}</span>
                                                    </button>
                                                ))}
                                            </div>
                                        )}
                                    </div>
                                )}
                            </div>
                        ))}

                        {followups.length > 0 && !streaming && (
                            <div className="ml-5" data-testid="followup-suggestions">
                                <div className="dc-overline mb-2">Follow-ups</div>
                                <div className="flex flex-wrap gap-2">
                                    {followups.map((f, i) => (
                                        <button
                                            key={i}
                                            onClick={() => send(f)}
                                            className="text-sm border border-border px-3 py-1.5 hover:border-brand-primary hover:bg-secondary/50 transition-colors"
                                            data-testid={`followup-${i}`}
                                        >
                                            {f}
                                        </button>
                                    ))}
                                </div>
                            </div>
                        )}

                        <div ref={bottomRef} />
                    </div>
                </div>

                {/* Input bar — flex-shrink-0, always pinned to bottom of Panel 3 */}
                <div className="border-t border-border p-3 md:p-4 flex-shrink-0">
                    <form
                        onSubmit={(e) => { e.preventDefault(); send(); }}
                        className="max-w-3xl mx-auto flex items-end gap-2"
                        data-testid="chat-form"
                    >
                        <Textarea
                            value={input}
                            onChange={(e) => setInput(e.target.value)}
                            onKeyDown={(e) => {
                                if (e.key === "Enter" && !e.shiftKey) {
                                    e.preventDefault();
                                    if (!streaming) send();
                                }
                            }}
                            placeholder={
                                (kbIds && kbIds.length > 0)
                                    ? "Ask about the selected knowledge base…"
                                    : (docCount === 0 ? "Upload a document first…" : "Ask about your documents…")
                            }
                            rows={2}
                            disabled={streaming || (docCount === 0 && (!kbIds || kbIds.length === 0))}
                            className="resize-none font-sans"
                            data-testid="chat-input"
                        />
                        {streaming ? (
                            <div className="flex items-center gap-1.5">
                                <Button
                                    type="button"
                                    variant="outline"
                                    onClick={togglePause}
                                    className="h-11 min-w-[44px]"
                                    data-testid="chat-pause-button"
                                    title={paused ? "Resume" : "Pause"}
                                >
                                    {paused ? <Play size={16} weight="fill" /> : <Pause size={16} weight="fill" />}
                                </Button>
                                <Button
                                    type="button"
                                    variant="outline"
                                    onClick={stop}
                                    className="h-11 min-w-[44px]"
                                    data-testid="chat-stop-button"
                                    title="Stop"
                                >
                                    <StopCircle size={16} weight="fill" />
                                </Button>
                            </div>
                        ) : (
                            <Button
                                type="submit"
                                disabled={!input.trim() || (docCount === 0 && (!kbIds || kbIds.length === 0))}
                                className="h-11 min-w-[44px]"
                                data-testid="chat-send-button"
                            >
                                <PaperPlaneRight size={16} weight="fill" />
                            </Button>
                        )}
                    </form>
                </div>
            </div>

            <CitationPanel citation={activeCite} onClose={() => setActiveCite(null)} />
            <NewChatDialog
                open={newChatOpen}
                onOpenChange={setNewChatOpen}
                onPick={({ docs, kbs }) => {
                    const params = new URLSearchParams();
                    if (docs && docs.length) params.set("docs", docs.join(","));
                    if (kbs && kbs.length) params.set("kb", kbs.join(","));
                    nav(`/app/chat${params.toString() ? `?${params.toString()}` : ""}`);
                }}
            />
        </div>
    );
}

