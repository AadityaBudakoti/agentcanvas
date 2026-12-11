// Review exactly what will ship. The decision carries the diff SHA you looked at; the server
// refuses it if the pending diff is different (409 diff_changed_since_review).
import { useEffect, useState } from "react";
import { api } from "../lib/api";

interface Props {
  runId: string;
  nodeId: string;
  meta: Record<string, unknown>;
  onDecided: () => void;
}

export function ApprovalPanel({ runId, nodeId, meta, onDecided }: Props) {
  const sha = String(meta.diff_sha256 ?? "");
  const [diff, setDiff] = useState("loading…");
  const [feedback, setFeedback] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const flags = (meta.risk_flags as string[]) ?? [];
  const tests = meta.tests as { passed?: boolean } | null;

  useEffect(() => {
    api<{ content: string }>(`/api/artifacts/${sha}`).then((a) => setDiff(a.content)).catch((e) => setDiff(String(e)));
  }, [sha]);

  async function decide(approved: boolean) {
    setBusy(true);
    setError("");
    try {
      await api(`/api/runs/${runId}/decision`, {
        method: "POST",
        body: JSON.stringify({ node_id: nodeId, diff_sha256: sha, approved, feedback }),
      });
      onDecided();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  const lines = diff.split("\n").slice(0, 4000);
  return (
    <aside className="approval">
      <h3>Review: {nodeId}</h3>
      <p className="mono small">diff sha256 {sha.slice(0, 16)}… · {String(meta.diff_bytes ?? "?")} bytes</p>
      <p>Tests: {tests ? (tests.passed ? "passed on this diff" : "FAILED") : "not part of this graph"}</p>
      {flags.length > 0 && (
        <ul className="flags">{flags.map((f) => <li key={f}>⚠ {f}</li>)}</ul>
      )}
      <pre className="diff">
        {lines.map((l, i) => (
          <div key={i} className={l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : ""}>{l || " "}</div>
        ))}
      </pre>
      <textarea placeholder="Feedback (optional)" value={feedback} onChange={(e) => setFeedback(e.target.value)} />
      {error && <p className="error">{error}</p>}
      <div className="row">
        <button disabled={busy} className="approve" onClick={() => decide(true)}>Approve this diff</button>
        <button disabled={busy} className="reject" onClick={() => decide(false)}>Reject</button>
      </div>
    </aside>
  );
}
