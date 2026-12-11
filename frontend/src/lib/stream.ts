// Log ring buffer, tab-visibility-aware drain, and a resumable SSE reader.
//
// v1 fixes vs the v0 draft:
// * The SSE reader does NOT stop when a run pauses for approval; it stops only on a terminal
//   run event, so approving in another tab streams straight back in.
// * It sends Last-Event-ID as well as ?after= and de-duplicates by seq.
// * 401/404 are fatal (no infinite reconnect loop), everything else backs off 0.5s -> 30s.

export class CircularLog {
  private buf: string[];
  private head = 0;
  private size = 0;
  dropped = 0;
  version = 0;

  constructor(private readonly cap = 2000) {
    this.buf = new Array(cap);
  }

  push(line: string): void {
    if (this.size === this.cap) this.dropped += 1;
    else this.size += 1;
    this.buf[this.head] = line;
    this.head = (this.head + 1) % this.cap;
    this.version += 1;
  }

  toArray(): string[] {
    const start = (this.head - this.size + this.cap) % this.cap;
    const out = new Array<string>(this.size);
    for (let i = 0; i < this.size; i++) out[i] = this.buf[(start + i) % this.cap];
    return out;
  }
}

export function createVisibilityAwareDrain(flush: () => void): () => void {
  let raf = 0;
  let timer: number | undefined;
  let stopped = false;
  const schedule = () => {
    if (stopped) return;
    if (document.hidden) timer = window.setTimeout(tick, 250);
    else raf = requestAnimationFrame(tick);
  };
  const tick = () => {
    flush();
    schedule();
  };
  const onVis = () => {
    cancelAnimationFrame(raf);
    clearTimeout(timer);
    flush();
    schedule();
  };
  document.addEventListener("visibilitychange", onVis);
  schedule();
  return () => {
    stopped = true;
    cancelAnimationFrame(raf);
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", onVis);
  };
}

export interface RunEvent {
  seq: number;
  type: "node" | "run";
  node_id?: string;
  status: string;
  log?: string;
  terminal?: boolean;
  [k: string]: unknown;
}

export async function subscribeRunEvents(
  baseUrl: string,
  runId: string,
  token: string,
  onEvents: (events: RunEvent[]) => void,
  signal: AbortSignal,
  startAfter = 0,
): Promise<void> {
  let lastSeq = startAfter;
  let backoff = 500;
  while (!signal.aborted) {
    try {
      const res = await fetch(`${baseUrl}/api/runs/${runId}/events?after=${lastSeq}`, {
        headers: { Authorization: `Bearer ${token}`, "Last-Event-ID": String(lastSeq) },
        signal,
      });
      if (res.status === 401 || res.status === 404) throw Object.assign(new Error(`HTTP ${res.status}`), { fatal: true });
      if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
      backoff = 500;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");
        const batch: RunEvent[] = [];
        let idx: number;
        while ((idx = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, idx);
          buffer = buffer.slice(idx + 2);
          const data = frame
            .split("\n")
            .filter((l) => l.startsWith("data:"))
            .map((l) => l.slice(5).trimStart())
            .join("\n");
          if (!data) continue;
          try {
            const ev = JSON.parse(data) as RunEvent;
            if (ev.seq <= lastSeq) continue;
            lastSeq = ev.seq;
            batch.push(ev);
          } catch {
            /* ignore malformed frame */
          }
        }
        if (batch.length) {
          onEvents(batch);
          if (batch.some((e) => e.type === "run" && e.terminal)) return;
        }
      }
    } catch (err) {
      if (signal.aborted || (err as { fatal?: boolean }).fatal) throw err;
    }
    await new Promise((r) => setTimeout(r, backoff));
    backoff = Math.min(backoff * 2, 30_000);
  }
}
