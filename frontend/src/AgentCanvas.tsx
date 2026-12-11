import { useCallback, useEffect, useMemo, useState } from "react";
import {
  addEdge, Background, Connection, Controls, Edge, IsValidConnection, ReactFlow,
  useEdgesState, useNodesState,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { api, ApiError, ProviderInfo, Schema } from "./lib/api";
import { CanvasNode, CanvasNodeT, Config, DEFAULT_CONFIG } from "./components/nodes/CanvasNode";
import { ApprovalPanel } from "./components/ApprovalPanel";
import { useRunStream } from "./hooks/useRunStream";

const nodeTypes = { agentNode: CanvasNode, mergeNode: CanvasNode, testNode: CanvasNode, approvalGate: CanvasNode, deliveryNode: CanvasNode };
const PALETTE = ["agentNode", "mergeNode", "testNode", "approvalGate", "deliveryNode"] as const;

function errText(e: unknown): string {
  if (e instanceof ApiError) {
    const d = e.detail as Record<string, unknown>;
    if (d && Array.isArray(d.graph_errors)) return "Graph errors:\n" + (d.graph_errors as string[]).join("\n");
    return JSON.stringify(d);
  }
  return String(e);
}

export default function AgentCanvas() {
  const [schema, setSchema] = useState<Schema>({});
  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [nodes, setNodes, onNodesChange] = useNodesState<CanvasNodeT>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const [repoPath, setRepoPath] = useState(localStorage.getItem("ac.repo") ?? "");
  const [goal, setGoal] = useState("");
  const [name, setName] = useState("my-workflow");
  const [runId, setRunId] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const run = useRunStream(runId);

  useEffect(() => {
    api<{ sockets: Schema }>("/api/schema").then((r) => setSchema(r.sockets)).catch((e) => setMessage(errText(e)));
    api<{ providers: ProviderInfo[] }>("/api/providers").then((r) => setProviders(r.providers)).catch(() => {});
  }, []);

  const onChange = useCallback((id: string, patch: Config) => {
    setNodes((ns) => ns.map((n) => (n.id === id ? { ...n, data: { ...n.data, config: { ...n.data.config, ...patch } } } : n)));
  }, [setNodes]);

  const addNode = (kind: string) => {
    const id = `${kind.replace("Node", "").replace("Gate", "")}-${Math.random().toString(36).slice(2, 7)}`;
    setNodes((ns) => [...ns, {
      id, type: kind, position: { x: 80 + ns.length * 40, y: 80 + ns.length * 30 },
      data: { kind, config: { ...DEFAULT_CONFIG[kind] }, providers, onChange },
    }]);
  };

  // Inject live schema/providers/runtime into node data without losing user edits.
  const viewNodes = useMemo(() => nodes.map((n) => ({
    ...n, data: { ...n.data, schema: schema[n.data.kind], providers, onChange, runtime: run.nodes[n.id] },
  })), [nodes, schema, providers, onChange, run.nodes]);

  const isValidConnection: IsValidConnection = useCallback((c) => {
    const src = nodes.find((n) => n.id === c.source);
    const tgt = nodes.find((n) => n.id === c.target);
    if (!src || !tgt || src.id === tgt.id || !c.sourceHandle || !c.targetHandle) return false;
    const out = schema[src.data.kind]?.out?.[c.sourceHandle];
    const inn = schema[tgt.data.kind]?.in?.[c.targetHandle];
    return Boolean(out && inn && out === inn.type);
  }, [nodes, schema]);

  const onConnect = useCallback((c: Connection) => setEdges((es) => addEdge(c, es)), [setEdges]);

  const graphPayload = () => ({
    nodes: nodes.map((n) => ({ id: n.id, type: n.data.kind, data: n.data.config, position: n.position })),
    edges: edges.map((e) => ({ source: e.source, target: e.target, sourceHandle: e.sourceHandle, targetHandle: e.targetHandle })),
  });

  async function save() {
    try {
      await api(`/api/workflows/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ graph: graphPayload(), repo_path: repoPath || null }) });
      setMessage(`Saved '${name}'.`);
    } catch (e) { setMessage(errText(e)); }
  }

  async function start() {
    localStorage.setItem("ac.repo", repoPath);
    try {
      const r = await api<{ run_id: string; estimated_cost_usd: number }>("/api/runs", {
        method: "POST", body: JSON.stringify({ graph: graphPayload(), goal, repo_path: repoPath || null, workflow_name: name }),
      });
      setRunId(r.run_id);
      setMessage(`Run ${r.run_id.slice(0, 8)} started (worst-case cost $${r.estimated_cost_usd.toFixed(2)}).`);
    } catch (e) { setMessage(errText(e)); }
  }

  async function halt() {
    try { await api("/api/admin/halt", { method: "POST" }); setMessage("System halted. All runs cancelled."); }
    catch (e) { setMessage(errText(e)); }
  }

  const waiting = Object.entries(run.nodes).find(([, r]) => r.status === "awaiting_approval");

  return (
    <div className="app">
      <div className="toolbar">
        <input placeholder="Repo path (inside ALLOWED_REPO_ROOTS)" value={repoPath} onChange={(e) => setRepoPath(e.target.value)} />
        <input placeholder="Goal for this run" value={goal} onChange={(e) => setGoal(e.target.value)} />
        <input placeholder="Workflow name" value={name} onChange={(e) => setName(e.target.value)} />
        <button onClick={save}>Save</button>
        <button className="primary" onClick={start}>Run</button>
        <button className="danger" onClick={halt}>Halt</button>
        <span className="status">{runId ? `${run.runStatus} · ${run.connection}` : "no run"}</span>
      </div>
      <div className="palette">
        {PALETTE.map((k) => <button key={k} onClick={() => addNode(k)}>+ {k.replace("Node", "")}</button>)}
      </div>
      {message && <pre className="message" onClick={() => setMessage("")}>{message}</pre>}
      {run.reason && <pre className="message error">{run.reason}</pre>}
      <div className="main">
        <ReactFlow nodes={viewNodes} edges={edges} nodeTypes={nodeTypes} onNodesChange={onNodesChange}
          onEdgesChange={onEdgesChange} onConnect={onConnect} isValidConnection={isValidConnection} fitView>
          <Background />
          <Controls />
        </ReactFlow>
        {runId && waiting && run.runStatus === "awaiting_approval" && (
          <ApprovalPanel key={String(waiting[1].meta.diff_sha256)} runId={runId} nodeId={waiting[0]}
            meta={waiting[1].meta} onDecided={() => setMessage("Decision recorded; resuming…")} />
        )}
      </div>
    </div>
  );
}
