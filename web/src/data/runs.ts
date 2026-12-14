import { useQuery } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useState } from "react";
import type { RunItem } from "../model/runs";

/** Where the dashboard's runs come from: the runs server (`python3 -m hopt.web dashboard`), or made-up runs. */
export interface RunsSource {
  live: boolean;
  /** Appended to each run's link, so a demo run opens as a demo. */
  linkSuffix: string;
  load(): Promise<RunItem[]>;
}

export const liveRuns: RunsSource = {
  live: true,
  linkSuffix: "",
  load: async () => {
    const res = await fetch("/api/runs", { cache: "no-store" });
    const body: unknown = await res.json().catch(() => null);
    if (!res.ok) {
      const message = body && typeof body === "object" && "error" in body ? String(body.error) : res.statusText;
      throw new Error(res.status === 404 ? "this server serves one run, not the dashboard" : message);
    }
    return body as RunItem[];
  },
};

export const demoRuns: RunsSource = {
  live: false,
  linkSuffix: "?demo",
  load: async () => {
    const { DEMO_RUNS, DEMO_STARTED } = await import("../model/demoRuns");
    const now = Date.now() / 1000;
    return Object.entries(DEMO_RUNS)
      .map(([id, make]): RunItem => ({ id, arm: id.includes(".") ? id.split(".").pop() : "C", startedAt: now - (DEMO_STARTED[id] ?? 0) * 60,
        snapshot: make().snapshot, error: null }))
      .sort((a, b) => b.startedAt - a.startedAt);
  },
};

export const RunsContext = createContext<RunsSource | null>(null);

const LIVE_MS = 4000;
const IDLE_MS = 20000;

/** Every run, re-read every few seconds while one is going, and now and then otherwise, as new runs may start. */
export function useRuns() {
  const source = useRunsSource();
  return useQuery({
    queryKey: ["runs", source.live],
    queryFn: () => source.load(),
    refetchInterval: (q) => (!source.live ? false : q.state.data?.some((r) => r.snapshot && !r.snapshot.done) ? LIVE_MS : IDLE_MS),
  });
}

export function useRunsSource(): RunsSource {
  const source = useContext(RunsContext);
  if (!source) throw new Error("Missing dashboard source");
  return source;
}

/** Wall-clock milliseconds, ticking every `ms`, so running runs' clocks move between refreshes. */
export function useNow(ms = 5000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(id);
  }, [ms]);
  return now;
}
