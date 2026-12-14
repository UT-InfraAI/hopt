import { buildDummyRun, type DummyRun } from "../model/dummy";
import type { Snapshot, TranscriptEntry } from "../model/types";

/** Where a session comes from: the made-up demo run, or a loop folder served by `python3 -m hopt.web serve INV`. */
export interface SessionSource {
  /** Live sources are polled while the run is going. */
  live: boolean;
  load(): Promise<Snapshot>;
  /** Entries from index `since` on; earlier ones do not change while a session runs. */
  transcript(sessionId: string, since?: number): Promise<TranscriptEntry[]>;
  /** Where the top bar's way back leads: the runs dashboard, when the page was opened from it. */
  backHref?: string;
}

async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url, { cache: "no-store" });
  const body: unknown = await res.json().catch(() => null);
  if (!res.ok) {
    const message = body && typeof body === "object" && "error" in body ? String(body.error) : res.statusText;
    throw new Error(message);
  }
  return body as T;
}

export const liveSource: SessionSource = {
  live: true,
  load: () => getJson<Snapshot>("/api/snapshot"),
  transcript: (id, since = 0) => getJson<TranscriptEntry[]>(`/api/transcript?id=${encodeURIComponent(id)}&since=${since}`),
};

/** One run served by the runs dashboard (`python3 -m hopt.web dashboard`). */
export function runSource(id: string): SessionSource {
  const base = `/api/runs/${encodeURIComponent(id)}`;
  return {
    live: true,
    backHref: "/runs",
    load: () => getJson<Snapshot>(`${base}/snapshot`),
    transcript: (sid, since = 0) => getJson<TranscriptEntry[]>(`${base}/transcript?id=${encodeURIComponent(sid)}&since=${since}`),
  };
}

/** `/runs/ID` is one run of the dashboard; null for any other path. */
export function runIdOf(pathname: string): string | null {
  const m = pathname.match(/^\/runs\/([^/]+)\/?$/);
  return m?.[1] ? decodeURIComponent(m[1]) : null;
}

/** `/runs` is the dashboard itself. */
export const isDashboard = (pathname: string): boolean => /^\/runs\/?$/.test(pathname);

let demo: DummyRun | null = null;
const demoRun = (): DummyRun => (demo ??= buildDummyRun(Date.now()));

export const dummySource: SessionSource = {
  live: false,
  load: async () => demoRun().snapshot,
  transcript: async (id, since = 0) => (demoRun().transcripts[id] ?? []).slice(since),
};

function fixtureSource(make: () => DummyRun): SessionSource {
  let run: DummyRun | null = null;
  const get = (): DummyRun => (run ??= make());
  return { live: false, load: async () => get().snapshot, transcript: async (id, since = 0) => (get().transcripts[id] ?? []).slice(since) };
}

// The public site opens at the end so every check and transcript is available immediately.
export const publicDemoSource = fixtureSource(() => buildDummyRun(Date.now(), "finished"));

/** `?demo` shows the made-up run, and in development `?data=worst|empty|one|huge` a stress dataset; otherwise the served folder. */
export async function sourceFromUrl(search: string, pathname = "/"): Promise<SessionSource> {
  const params = new URLSearchParams(search);
  const runId = runIdOf(pathname);
  if (runId !== null) {
    if (!params.has("demo")) return runSource(runId);
    const { DEMO_RUNS } = await import("../model/demoRuns");
    const make = DEMO_RUNS[runId];
    if (make) return { ...fixtureSource(make), backHref: "/runs?demo" };
  }
  const data = params.get("data") ?? (params.has("demo") ? "demo" : "live");
  if (data === "demo") return dummySource;
  if (import.meta.env.DEV && data !== "live") {
    const { FIXTURES } = await import("../model/fixtures");
    const make = FIXTURES[data as keyof typeof FIXTURES];
    if (make) return fixtureSource(make);
  }
  return liveSource;
}
