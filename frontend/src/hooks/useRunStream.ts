// Split-channel run state: lossless per-node status (last write wins, applied in seq order)
// + bounded per-node logs. Incoming events are queued in a ref and applied once per frame.
import { useEffect, useRef, useState } from "react";
import { API_BASE, getToken } from "../lib/api";
import { CircularLog, RunEvent, createVisibilityAwareDrain, subscribeRunEvents } from "../lib/stream";

export interface NodeRuntime {
  status: string;
  meta: Record<string, unknown>;
  logs: string[];
  dropped: number;
}

export interface RunView {
  runStatus: string;
  reason?: string;
  nodes: Record<string, NodeRuntime>;
  connection: "idle" | "live" | "reconnecting" | "closed" | "error";
}

export function useRunStream(runId: string | null): RunView {
  const pending = useRef<RunEvent[]>([]);
  const status = useRef(new Map<string, { status: string; meta: Record<string, unknown> }>());
  const logs = useRef(new Map<string, CircularLog>());
  const [view, setView] = useState<RunView>({ runStatus: "idle", nodes: {}, connection: "idle" });

  useEffect(() => {
    if (!runId) return;
    status.current.clear();
    logs.current.clear();
    pending.current = [];
    const ac = new AbortController();
    let runStatus = "running";
    let reason: string | undefined;
    let connection: RunView["connection"] = "live";

    const flush = () => {
      if (!pending.current.length) return;
      const evs = pending.current;
      pending.current = [];
      for (const ev of evs) {
        if (ev.type === "run") {
          runStatus = ev.status;
          reason = (ev.reason as string) ?? undefined;
          continue;
        }
        const id = ev.node_id!;
        const { seq: _s, type: _t, node_id: _n, status: st, log, ...meta } = ev;
        const prev = status.current.get(id);
        status.current.set(id, { status: st, meta: { ...(prev?.meta ?? {}), ...meta } });
        if (log) {
          let l = logs.current.get(id);
          if (!l) logs.current.set(id, (l = new CircularLog(2000)));
          l.push(log);
        }
      }
      const nodes: Record<string, NodeRuntime> = {};
      for (const [id, s] of status.current) {
        const l = logs.current.get(id);
        nodes[id] = { ...s, logs: l ? l.toArray() : [], dropped: l?.dropped ?? 0 };
      }
      setView({ runStatus, reason, nodes, connection });
    };

    const stopDrain = createVisibilityAwareDrain(flush);
    subscribeRunEvents(API_BASE, runId, getToken(), (b) => pending.current.push(...b), ac.signal)
      .then(() => (connection = "closed"))
      .catch(() => (connection = ac.signal.aborted ? "closed" : "error"))
      .finally(() => setView((v) => ({ ...v, connection })));
    return () => {
      ac.abort();
      stopDrain();
    };
  }, [runId]);

  return view;
}
