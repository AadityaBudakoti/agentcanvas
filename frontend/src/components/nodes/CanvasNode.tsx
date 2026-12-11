// One schema-driven node component for every node type. Handles come from GET /api/schema,
// so the canvas can never drift from the backend's socket matrix (v0 hand-copied it).
import { memo, useState } from "react";
import { Handle, Node, NodeProps, Position } from "@xyflow/react";
import { FixedSizeList } from "react-window";
import type { ProviderInfo, SocketSchema, SocketType } from "../../lib/api";
import type { NodeRuntime } from "../../hooks/useRunStream";

export type Config = Record<string, unknown>;
export interface CanvasNodeData extends Record<string, unknown> {
  kind: string;
  config: Config;
  schema?: SocketSchema;
  providers: ProviderInfo[];
  runtime?: NodeRuntime;
  onChange: (id: string, patch: Config) => void;
}
export type CanvasNodeT = Node<CanvasNodeData>;

const SOCKET_COLOR: Record<SocketType, string> = {
  TEXT: "#a78bfa", DIFF: "#38bdf8", APPROVAL: "#f59e0b", TEST_RESULT: "#34d399",
};
const TITLES: Record<string, string> = {
  agentNode: "Agent", mergeNode: "Merge (3-way)", testNode: "Tests (sandbox)",
  approvalGate: "Human approval", deliveryNode: "Delivery",
};

export const DEFAULT_CONFIG: Record<string, Config> = {
  agentNode: { provider: "ollama", model: "qwen2.5-coder:7b", prompt: "", contextGlobs: [], maxOutputTokens: 4096 },
  mergeNode: {},
  testNode: { image: "python:3.12-slim", setupCommand: "", testCommand: "python -m pytest -q" },
  approvalGate: {},
  deliveryNode: { mode: "local_branch", branchName: "", requireTests: true, prTitle: "AgentCanvas change" },
};

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="field">
      <span>{label}</span>
      {children}
    </label>
  );
}

function AgentFields({ id, c, providers, onChange }: { id: string; c: Config; providers: ProviderInfo[]; onChange: CanvasNodeData["onChange"] }) {
  const prov = providers.find((p) => p.id === c.provider);
  const models = prov?.models?.length ? prov.models : [String(c.model ?? "")];
  return (
    <>
      <Field label="Provider">
        <select className="nodrag" value={String(c.provider)} onChange={(e) => {
          const next = providers.find((p) => p.id === e.target.value);
          onChange(id, { provider: e.target.value, model: next?.models?.[0] ?? "" });
        }}>
          {(providers.length ? providers : [{ id: "ollama", available: true, hint: "" } as ProviderInfo]).map((p) => (
            <option key={p.id} value={p.id} disabled={!p.available}>{p.id}{p.available ? "" : ` (${p.hint})`}</option>
          ))}
        </select>
      </Field>
      <Field label="Model">
        <select className="nodrag" value={String(c.model)} onChange={(e) => onChange(id, { model: e.target.value })}>
          {models.map((m) => (
            <option key={m} value={m}>{m}{prov && prov.kind !== "ollama" && !prov.priced_models.includes(m) ? " (no price set)" : ""}</option>
          ))}
        </select>
      </Field>
      <Field label="Instruction">
        <textarea className="nodrag" rows={3} value={String(c.prompt ?? "")} onChange={(e) => onChange(id, { prompt: e.target.value })} />
      </Field>
      <Field label="Context files (globs, comma-separated)">
        <input className="nodrag" value={((c.contextGlobs as string[]) ?? []).join(", ")}
          onChange={(e) => onChange(id, { contextGlobs: e.target.value.split(",").map((s) => s.trim()).filter(Boolean) })} />
      </Field>
      <div className="toggles">
        <label><input type="checkbox" checked={Boolean(c.muted)} onChange={(e) => onChange(id, { muted: e.target.checked })} /> mute</label>
        <label><input type="checkbox" checked={Boolean(c.bypassed)} onChange={(e) => onChange(id, { bypassed: e.target.checked })} /> bypass</label>
      </div>
    </>
  );
}

function TextField({ id, c, k, label, onChange }: { id: string; c: Config; k: string; label: string; onChange: CanvasNodeData["onChange"] }) {
  return (
    <Field label={label}>
      <input className="nodrag" value={String(c[k] ?? "")} onChange={(e) => onChange(id, { [k]: e.target.value })} />
    </Field>
  );
}

export const CanvasNode = memo(({ id, data, selected }: NodeProps<CanvasNodeT>) => {
  const [expanded, setExpanded] = useState(false);
  const { kind, config: c, schema, runtime, providers, onChange } = data;
  const status = runtime?.status ?? (c.muted ? "muted" : c.bypassed ? "bypassed" : "idle");
  const inputs = Object.entries(schema?.in ?? {});
  const outputs = Object.entries(schema?.out ?? {});
  const logs = runtime?.logs ?? [];

  return (
    <div className={`node status-${status} ${selected ? "selected" : ""}`}>
      <header>
        <strong>{String(c.label || TITLES[kind] || kind)}</strong>
        <span className="pill">{status.replace("_", " ")}</span>
      </header>
      <div className="sockets">
        <div>
          {inputs.map(([name, s]) => (
            <div key={name} className="socket in">
              <Handle type="target" position={Position.Left} id={name} style={{ background: SOCKET_COLOR[s.type] }} />
              {name}{s.min > 0 ? "*" : ""}
            </div>
          ))}
        </div>
        <div>
          {outputs.map(([name, t]) => (
            <div key={name} className="socket out">
              {name}
              <Handle type="source" position={Position.Right} id={name} style={{ background: SOCKET_COLOR[t] }} />
            </div>
          ))}
        </div>
      </div>
      <div className="body">
        {kind === "agentNode" && <AgentFields id={id} c={c} providers={providers} onChange={onChange} />}
        {kind === "testNode" && (
          <>
            <TextField id={id} c={c} k="image" label="Image (allowlisted)" onChange={onChange} />
            <TextField id={id} c={c} k="setupCommand" label="Setup (network on, base code only)" onChange={onChange} />
            <TextField id={id} c={c} k="testCommand" label="Test command (network off)" onChange={onChange} />
          </>
        )}
        {kind === "deliveryNode" && (
          <>
            <Field label="Mode">
              <select className="nodrag" value={String(c.mode)} onChange={(e) => onChange(id, { mode: e.target.value })}>
                <option value="local_branch">Local branch</option>
                <option value="github_pr">GitHub PR (gh)</option>
              </select>
            </Field>
            <TextField id={id} c={c} k="branchName" label="Branch (auto-prefixed)" onChange={onChange} />
            <div className="toggles">
              <label><input type="checkbox" checked={Boolean(c.requireTests)} onChange={(e) => onChange(id, { requireTests: e.target.checked })} /> require tests</label>
              <label><input type="checkbox" checked={Boolean(c.muted)} onChange={(e) => onChange(id, { muted: e.target.checked })} /> mute</label>
            </div>
          </>
        )}
        {runtime && (
          <div className="logs">
            <div className="logs-head">
              <span>{logs.length} lines{runtime.dropped ? ` · ${runtime.dropped} dropped` : ""}</span>
              <button className="link" onClick={() => setExpanded((v) => !v)}>{expanded ? "collapse" : "expand"}</button>
            </div>
            {expanded ? (
              <FixedSizeList className="nodrag nowheel" height={160} width="100%" itemCount={logs.length} itemSize={16}>
                {({ index, style }) => <div style={style} className="line">{logs[index]}</div>}
              </FixedSizeList>
            ) : (
              logs.slice(-3).map((l, i) => <div key={i} className="line">{l}</div>)
            )}
          </div>
        )}
      </div>
    </div>
  );
});
CanvasNode.displayName = "CanvasNode";
