import { getDiff, getPairs, fetchReport, type Pair, type RunSummary } from "./api";

/* Finished runs are copied into this browser (IndexedDB, as code can outgrow localStorage).
   The server may lose its own copy: on hosts without a persistent disk every deploy clears it. */
export type SavedRun = { run_id: string; savedAt: number; summary: RunSummary; report: any; diff: string; pairs: Pair[] };
const KEEP = 50;

function store<T>(mode: IDBTransactionMode, action: (s: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open("polyglot", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("runs", { keyPath: "run_id" });
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result;
      const tx = db.transaction("runs", mode);
      const req = action(tx.objectStore("runs"));
      tx.oncomplete = () => { db.close(); resolve(req.result); };
      tx.onerror = tx.onabort = () => { db.close(); reject(tx.error); };
    };
  });
}

/** Newest first. Empty if the browser does not allow storage. */
export async function savedRuns(): Promise<SavedRun[]> {
  try {
    const all = await store<SavedRun[]>("readonly", (s) => s.getAll());
    return all.sort((a, b) => b.savedAt - a.savedAt);
  } catch {
    return [];
  }
}

export async function savedRun(id: string): Promise<SavedRun | undefined> {
  try { return await store<SavedRun | undefined>("readonly", (s) => s.get(id)); } catch { return undefined; }
}

/** Copy the runs this browser does not have yet. Oldest first, so savedAt keeps their order. */
export async function backUp(runs: RunSummary[]) {
  const have = new Set((await savedRuns()).map((r) => r.run_id));
  for (const summary of runs.filter((r) => !have.has(r.run_id)).slice(0, KEEP).reverse()) {
    const id = summary.run_id;
    try {
      const run = { run_id: id, summary, report: await fetchReport(id), diff: await getDiff(id), pairs: await getPairs(id) };
      await store("readwrite", (s) => s.put({ ...run, savedAt: Date.now() }));
    } catch { /* try again at the next refresh */ }
  }
  for (const old of (await savedRuns()).slice(KEEP)) {
    try { await store("readwrite", (s) => s.delete(old.run_id)); } catch {}
  }
}
