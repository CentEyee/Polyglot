export const API = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

/* The API token is typed in by the user and kept in this browser. Never put it in a
   NEXT_PUBLIC_ variable: those are readable by anyone who opens the site. */
const TOKEN_KEY = "pg.token";
export const getToken = () => {
  try { return localStorage.getItem(TOKEN_KEY) ?? ""; } catch { return ""; }
};
export const setToken = (t: string) => {
  try { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY); } catch {}
};

async function request(path: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers);
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const r = await fetch(`${API}${path}`, { ...init, headers });
  if (r.ok) return r;
  const body = await r.text();
  let detail: unknown;
  try { detail = JSON.parse(body).detail; } catch {}
  throw new Error(typeof detail === "string" ? detail : body || `HTTP ${r.status}`);
}
const getJson = async (path: string) => (await request(path)).json();

export type RunEvent = { type: string; ts: number; data: Record<string, any> };

export async function startRun(body: {
  repo_url: string;
  ref: string;
  instruction: string;
  open_pr: boolean;
  include_tests: boolean;
  target_language?: string;
}) {
  const r = await request("/runs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target_language: "rust", ...body }),
  });
  return (await r.json()).run_id as string;
}

/** Follow a run's events until it finishes. Uses fetch because EventSource cannot send the token. */
export async function streamEvents(id: string, onEvent: (e: RunEvent) => void) {
  let seen = 0; // the server replays from the start, so skip what we already have after a reconnect
  for (let attempt = 0; attempt < 5; attempt++) {
    if (attempt) await new Promise((done) => setTimeout(done, 1000 * attempt));
    try {
      const reader = (await request(`/runs/${id}/events`)).body!.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = "";
      let index = 0;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += value;
        const lines = buffer.split(/\r?\n/);
        buffer = lines.pop() ?? "";
        for (const line of lines) {
          if (!line.startsWith("data:")) continue;
          const e = JSON.parse(line.slice(5)) as RunEvent;
          if (index++ < seen) continue;
          seen++;
          attempt = 0;
          onEvent(e);
          if (e.type === "run.finished") return;
        }
      }
    } catch {
      /* connection dropped: retry */
    }
  }
  throw new Error("Lost the connection to the run. It may still be going; check History later.");
}

export const getDiff = async (id: string) =>
  ((await getJson(`/runs/${id}/diff`)).diff as string) ?? "";

export const getPairs = async (id: string) =>
  ((await getJson(`/runs/${id}/pairs`)).pairs as Pair[]) ?? [];

export const getHealth = async () => getJson("/health");

export const getDemo = async () => getJson("/demo") as Promise<{
  repo_url: string;
  ref: string;
  instruction: string;
}>;

export type RunSummary = {
  run_id: string;
  status: string;
  wall_seconds?: number;
  files_changed?: number;
  tests_passed?: number;
  tests_failed?: number;
  repair_iterations?: number;
  unsafe_blocks?: number;
  llm_calls?: number;
  pr_url?: string | null;
  tokens?: number;
  plan_summary?: string;
};

export const listRuns = async () => (await getJson("/runs")).runs as RunSummary[];

export const fetchReport = (id: string) => getJson(`/runs/${id}/report`);

export type Pair = {
  source_files: string[];
  source: string;
  target: string;
  rust: string;
  rejected?: string; // written, but removed because it did not pass
};
