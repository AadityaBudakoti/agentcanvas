// Thin typed client for the AgentCanvas control plane (loopback only).
export const API_BASE = "http://127.0.0.1:8000";

export type SocketType = "TEXT" | "DIFF" | "APPROVAL" | "TEST_RESULT";
export interface SocketSchema {
  in: Record<string, { type: SocketType; min: number; max: number | null }>;
  out: Record<string, SocketType>;
}
export type Schema = Record<string, SocketSchema>;

export interface ProviderInfo {
  id: string;
  kind: string;
  available: boolean;
  hint: string;
  models: string[];
  priced_models: string[];
}

export function getToken(): string {
  let t = sessionStorage.getItem("agentcanvas.token") ?? "";
  if (!t) {
    t = (window.prompt("Paste the operator token printed by `agentcanvas serve`:") ?? "").trim();
    sessionStorage.setItem("agentcanvas.token", t);
  }
  return t;
}

export class ApiError extends Error {
  constructor(public status: number, public detail: unknown) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${getToken()}`, ...(init.headers ?? {}) },
  });
  if (res.status === 401) sessionStorage.removeItem("agentcanvas.token");
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(res.status, (body as { detail?: unknown }).detail ?? body);
  return body as T;
}
