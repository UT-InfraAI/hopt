import { buildDummyRun, type DummyRun } from "./dummy";
import type { Snapshot } from "./types";

/**
 * Made-up runs for the dashboard's `?demo`: the demo loop as it runs, finished, stopped, and still setting up, on
 * different targets, so every card state shows. Each opens as its own live page at /runs/ID?demo.
 */

const clone = <T,>(v: T): T => JSON.parse(JSON.stringify(v)) as T;

function variant(target: string, edit: (s: Snapshot) => void): () => DummyRun {
  let made: DummyRun | null = null;
  return () => {
    if (made) return made;
    const run = clone(buildDummyRun(Date.now()));
    run.snapshot.run = { ...run.snapshot.run, target };
    edit(run.snapshot);
    return (made = run);
  };
}

/** The run brought to its end: every session closed, now at the last one. */
function finish(s: Snapshot): void {
  const end = Math.max(...s.sessions.map((x) => x.end ?? s.now));
  for (const x of s.sessions) { x.open = false; x.end ??= end; }
  s.now = end;
  s.lastSessionEnd = end;
  s.done = true;
}

/** Only the sessions that started by minute `at`, the open ones cut there. */
function cutAt(s: Snapshot, at: number): void {
  s.sessions = s.sessions.filter((x) => x.start <= at).map((x) => (x.end !== null && x.end > at ? { ...x, end: null, open: true } : x));
  const ids = new Set(s.sessions.map((x) => x.id));
  s.edges = s.edges.filter((e) => ids.has(e.source) && ids.has(e.target));
  s.records = s.records.filter((r) => r.at <= at);
  s.now = at;
}

const MIN = 60_000;

/** A one-session stage (discovery, arm A) of the made-up Mapleloop study: one plain agent session, no loop. */
function stageRun(name: "discovery" | "A", minutes: number, findings: number | null): () => DummyRun {
  return variant("Mapleloop", (s) => {
    const running = findings === null;
    const base = s.sessions.find((x) => x.role === (name === "A" ? "execute" : "explore"));
    s.sessions = [{
      ...(base ?? s.sessions[0]!), id: `stage-${name}`, round: 1, role: name === "A" ? "execute" : "explore", kind: "agent",
      who: "Single demo agent", question: null, start: 0, end: running ? null : minutes, open: running, final: "done", row: 0,
      text: running ? "Continuing the discovery session into PR-ready submissions" : `Reported ${findings} findings`,
      usageUsd: running ? 0 : 6.4, apiUsd: 0, produced: [], read: [], activity: running ? "Bash: bun test packages/ai" : null, attempts: [],
    }];
    s.edges = []; s.records = [];
    s.now = minutes; s.done = !running; s.lastSessionEnd = running ? 0 : minutes;
    s.takenAt = Date.now();
    s.demo = false;
    s.run.maxRounds = 1;
    s.spend = { agent: running ? [] : [[minutes, 6.4]], api: [[minutes * 0.4, 0.3], [minutes * 0.9, 0.82]], agentUnknown: false };
    s.stage = { name, label: name === "A" ? "Arm A" : "Discovery", findings, capBound: false };
  });
}

export const DEMO_RUNS: Record<string, () => DummyRun> = {
  "demo__paperkite-01": variant("Paperkite", s => { s.now = 48; }),
  "demo__mapleloop-02": variant("Mapleloop", finish),
  "demo__mapleloop-02.discovery": stageRun("discovery", 96, 5),
  "demo__mapleloop-02.A": stageRun("A", 41, null),
  "demo__inkwing-03": variant("Inkwing", (s) => {
    cutAt(s, 85);
    s.takenAt = Date.now() - 3 * MIN;
    // Waiting out the 5-hour usage limit; its sessions resume in 50 minutes.
    s.run.paused = { until: Math.round(Date.now() / 1000) + 50 * 60, reason: "usage limit" };
  }),
  "demo__bluefinch-04": variant("Bluefinch", (s) => {
    cutAt(s, 24);
    finish(s);
    s.stopped = true;
    s.run.why = "Stopped by the user";
    s.run.phase = { text: "Stopped by the user", failed: true };
  }),
  "demo__copperleaf-05": variant("Copperleaf", (s) => {
    s.sessions = []; s.edges = []; s.records = []; s.now = 0;
    s.spend = undefined;
    s.run.phase = { text: "Installing Copperleaf's dependencies", failed: false };
  }),
};

/** When each demo run started, in the same order as the list: now, then hours back. */
export const DEMO_STARTED: Record<string, number> = {
  "demo__copperleaf-05": 2,
  "demo__paperkite-01": 48,
  "demo__inkwing-03": 88,
  "demo__mapleloop-02": 1100,
  "demo__mapleloop-02.discovery": 1000,
  "demo__mapleloop-02.A": 45,
  "demo__bluefinch-04": 2700,
};
