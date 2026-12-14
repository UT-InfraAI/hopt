import { describe, expect, it } from "vitest";
import { buildDummyRun, buildDummySnapshot } from "./dummy";
import {
  feedAt, formatMinutes, headline, indexOf, layoutOf, nowAt, overviewAt, rawStatus, readyAt, runEnd, savingText, statusesAt, statusOf, storyOf, totalsAt, transcriptAt, usd, visibleSelection,
} from "./derive";
import type { Session } from "./types";

const snap = buildDummySnapshot(0);
const byId = (id: string): Session => {
  const s = snap.sessions.find((x) => x.id === id);
  if (!s) throw new Error(`missing ${id}`);
  return s;
};

describe("dummy snapshot", () => {
  it("opens with three researchers, then dispatches the selected questions each round", () => {
    expect(snap.sessions.filter((s) => s.role === "explore").map((s) => s.id)).toEqual(["r01-explore-s1", "r01-explore-s2", "r01-explore-s3"]);
    for (const r of [1, 2, 3, 4]) {
      expect(snap.sessions.filter((s) => s.round === r && s.role === "select")).toHaveLength(1);
      const selector = snap.sessions.find(s => s.round === r && s.role === "select")!;
      const questions = snap.records.filter(x => x.type === "question" && selector.read.includes(x.id));
      const dispatched = snap.sessions.filter(s => s.round === r && s.role === "execute");
      expect(dispatched.map(s => s.question?.recordId).sort()).toEqual(questions.map(q => q.id).sort());
      expect(snap.sessions.filter((s) => s.round === r && s.role === "synthesize")).toHaveLength(1);
    }
  });

  it("gives a failed executor no host check, and only verified checks a replication", () => {
    expect(byId("r01-execute-A3").final).toBe("failed");
    expect(snap.sessions.some((s) => s.id === "r01-verify-A3")).toBe(false);
    expect(byId("r02-verify-B3").final).toBe("rejected");
    expect(snap.sessions.some((s) => s.id === "r02-replicate-B3")).toBe(false);
    expect(byId("r01-replicate-A2").final).toBe("replicated");
  });

  it("is deterministic and puts the live position 52 minutes into executor B1 of round 4", () => {
    expect(buildDummySnapshot(0).sessions.map((s) => s.end)).toEqual(snap.sessions.map((s) => s.end));
    expect(snap.now).toBeCloseTo(byId("r04-execute-B1").start + 52);
  });

  it("numbers records in the order sessions reported them", () => {
    const ats = snap.records.map((r) => r.at);
    expect(ats).toEqual([...ats].sort((a, b) => a - b));
    expect(snap.records[0]?.id).toBe("R1");
    expect(byId("r02-execute-B1").question?.recordId).toMatch(/^R\d+$/);
  });

  it("links each round's synthesis to the next round's selector", () => {
    expect(snap.edges.some((e) => e.source === "r01-synthesize-A" && e.target === "r02-select-A")).toBe(true);
  });
});

describe("status", () => {
  const exec = byId("r04-execute-B1");
  it("is hidden, running, then the final outcome", () => {
    expect(rawStatus(exec, exec.start - 1)).toBe("hidden");
    expect(rawStatus(exec, exec.start + 1)).toBe("running");
    expect(rawStatus(byId("r02-verify-B3"), 1e6)).toBe("rejected");
  });

  it("shows the next step as queued once its predecessor has started", () => {
    const st = statusesAt(snap, snap.now);
    expect(st.get("r04-execute-B1")).toBe("running");
    expect(st.get("r04-verify-B1")).toBe("queued");
    expect(st.get("r04-replicate-B1")).toBe("hidden");
  });

  it("gives the same status per session as for the whole snapshot", () => {
    const index = indexOf(snap);
    for (const t of [0, 100, snap.now, 2000]) {
      const all = statusesAt(snap, t);
      for (const s of snap.sessions) expect(statusOf(index, s.id, t)).toBe(all.get(s.id));
    }
  });

  it("drops a selection that scrubbing back has hidden", () => {
    expect(visibleSelection(statusesAt(snap, snap.now), "r02-select-A")).toBe("r02-select-A");
    expect(visibleSelection(statusesAt(snap, 10), "r02-select-A")).toBeNull();
    expect(visibleSelection(statusesAt(snap, snap.now), "r04-verify-B1")).toBeNull();
  });
});

describe("layout", () => {
  it("places sessions on a grid by round, role and row", () => {
    const l = layoutOf(snap);
    expect(l.position(byId("r01-explore-s1"))).toEqual({ x: 32, y: 120 });
    expect(l.position(byId("r01-execute-A2"))).toEqual({ x: 32 + 2 * 208, y: 120 + 140 });
    expect(l.position(byId("r02-select-A")).y).toBe(64 + 492 + 56 + 140);
    expect(l.loopY(1)).toBe(64 + 492 + 28);
    expect(l.bandHeight(3)).toBe(2 * 140 + 72);
    expect(l.world).toEqual({ width: 1280, height: 64 + 3 * 492 + 352 + 80 });
  });

  it("makes a band tall enough for five executors and pushes later rounds down", () => {
    const extra = { ...byId("r02-execute-B1"), id: "r02-execute-B5", row: 4 };
    const l = layoutOf({ ...snap, sessions: [...snap.sessions, extra] });
    expect(l.bandHeight(2)).toBe(5 * 140 + 72);
    expect(l.bandTop(3)).toBe(64 + 492 + 5 * 140 + 72);
    expect(l.position(extra).y + 100).toBeLessThan(l.bandTop(3));
  });
});

describe("summaries", () => {
  it("counts the running round, sessions and partial spend", () => {
    const t = totalsAt(snap, snap.now);
    expect(t.round).toBe(4);
    expect(t.running).toBe(3);
    expect(t.apiUsd).toBeGreaterThan(0);
    expect(t.apiUsd).toBeLessThan(snap.run.apiCapUsd ?? 0);
    expect(totalsAt(snap, 0).agentUsd).toBe(0);
  });

  it("lists verified changes with replication state, and rejections with reasons", () => {
    const o = overviewAt(snap, snap.now);
    expect(o.verified.map((v) => v.title)).toContain("Copy the stable prefix when a thread forks");
    expect(o.ready).toBe(o.verified.filter((v) => v.replication === "replicated").length);
    expect(o.rejected.find((r) => r.id === "r03-verify-A1")?.why).toMatch(/Swapped-label/);
    expect(o.stopped.map((s) => s.id)).toEqual(["r01-execute-A3"]);
    expect(overviewAt(snap, 0).verified).toEqual([]);
  });

  it("feeds the latest five events, newest first", () => {
    const f = feedAt(snap, snap.now);
    expect(f).toHaveLength(5);
    expect(f[0]?.at).toBeGreaterThanOrEqual(f[4]?.at ?? 0);
    expect(f.some((e) => e.text.startsWith("Executor B1 started"))).toBe(true);
  });
});

describe("transcript", () => {
  it("shows entries up to t and the next one as pending while running", () => {
    const s = byId("r04-execute-B1");
    const entries = buildDummyRun(0).transcripts[s.id] ?? [];
    expect(entries[0]?.kind).toBe("task");
    expect(entries.at(-1)?.kind).toBe("final");
    const mid = transcriptAt(entries, snap.now, true);
    expect(mid.shown.length).toBeGreaterThan(1);
    expect(mid.shown.length).toBeLessThan(entries.length);
    expect(mid.pending).toBe(entries[mid.shown.length]);
    expect(transcriptAt(entries, s.end ?? 0, false).pending).toBeNull();
  });
});

it("formats money with separators and savings without -0.0 or a made-up zero", () => {
  expect(usd(1284.5)).toBe("$1,284.50");
  expect(savingText(-38.31)).toBe("-38.3%");
  expect(savingText(-0.04)).toBe("0.0%");
  expect(savingText(null)).toBe("—");
});

it("formats minutes as hours and minutes", () => {
  expect(formatMinutes(5.9)).toBe("5m");
  expect(formatMinutes(0.4)).toBe("<1m");
  expect(formatMinutes(125)).toBe("2h 05m");
  expect(formatMinutes(-3)).toBe("0m");
});

describe("open sessions", () => {
  const open: Session = { ...byId("r04-execute-B1"), end: null, open: true };
  const live = { ...snap, sessions: snap.sessions.map((s) => (s.id === open.id ? open : s)) };

  it("run until they report an end, with no progress and their reported cost", () => {
    expect(rawStatus(open, 1e9)).toBe("running");
    expect(statusesAt(live, 1e9).get(open.id)).toBe("running");
    expect(totalsAt(live, open.start + 1).agentUsd).toBeGreaterThanOrEqual(open.usageUsd);
  });

  it("keep the run going and leave the feed without an end event", () => {
    expect(runEnd(live)).toBe(Infinity);
    expect(runEnd({ ...live, done: true })).toBeLessThan(Infinity);
    expect(feedAt(live, 1e9, 500).some((e) => e.key === `${open.id}:end`)).toBe(false);
  });
});

describe("plain language", () => {
  it("makes short titles from long agent summaries", () => {
    expect(headline("Remove the loss under missing-delta-fallback for: Fork instruction state at the fork boundary. The session.forked event carries the parent baseline/epoch (R93 handoff); Session.fork computes the fold"))
      .toBe("Remove the loss under missing-delta-fallback");
    expect(headline("Make the wide-tail anchor budget-aware of a declared instruction boundary, deciding explicitly whether the boundary or the anchor wins instead of letting the system pass silently starve the boundary; verify on a wide turn"))
      .toBe("Make the wide-tail anchor budget-aware of a declared instruction boundary");
    expect(headline("Plan reminder moves on every turn")).toBe("Plan reminder moves on every turn");
    expect(headline("x".repeat(30) + " " + "y".repeat(120)).length).toBeLessThanOrEqual(91);
  });

  it("tells what a check concluded in one sentence", () => {
    const host = byId("r02-verify-B3");
    expect(storyOf(host, "rejected", 1e9, snap.records)).toMatch(/^Rejected at "Saving holds": Paid replay showed no saving/);
    expect(storyOf(byId("r01-verify-A2"), "verified", 1e9, snap.records)).toBe("Passed every check: the change cuts weighted input cost by 46.8%.");
    expect(storyOf(byId("r04-execute-B1"), "running", byId("r04-execute-B1").start + 30, snap.records)).toMatch(/30m so far/);
  });

  it("answers where the run is", () => {
    expect(nowAt(snap, snap.now).sentence).toBe("Round 4 of 8 is running: 3 sessions are working.");
    expect(nowAt({ ...snap, sessions: [], run: { ...snap.run, phase: { text: "Cloning github.com/a/b", failed: false } } }, 0).sentence).toBe("Cloning github.com/a/b…");
    expect(nowAt({ ...snap, done: true }, 1e9).sentence).toMatch(/^Finished after 4 rounds/);
  });
});

describe("Paperkite investigation", () => {
  const run = buildDummyRun(0, "finished");
  const { sessions, records, edges } = run.snapshot;
  const lookup = (id: string) => sessions.find(s => s.id === id)!;

  it("waits for each batch and serializes checks and independent re-tests", () => {
    for (const { source, target } of edges) {
      expect(lookup(source).end!).toBeLessThanOrEqual(lookup(target).start);
    }
    for (const round of layoutOf(run.snapshot).rounds) {
      const rows = sessions.filter(s => s.round === round);
      const checks = rows.filter(s => s.role === "host" || s.role === "replicate");
      let end = Math.max(...rows.filter(s => s.role === "execute").map(s => s.end!));
      for (const check of checks) {
        expect(check.start).toBeGreaterThanOrEqual(end);
        end = check.end!;
        if (check.role === "host") expect(Boolean(check.replicaId)).toBe(check.final === "verified");
      }
    }
  });

  it("links earlier evidence and only submits independently replicated changes", () => {
    for (const s of sessions) {
      for (const id of s.read) expect(records.find(r => r.id === id)!.at).toBeLessThan(s.start);
      const log = run.transcripts[s.id]!;
      expect(log.every((e, i) => i === 0 || log[i - 1]!.at <= e.at)).toBe(true);
      expect(log.at(-1)?.at).toBe(s.end);
    }
    const confirmed = sessions.filter(s => s.final === "replicated");
    expect(lookup("production").read).toEqual(confirmed.flatMap(s => s.produced));
    expect(overviewAt(run.snapshot, run.snapshot.now).ready).toBe(confirmed.length);
    expect(lookup("r05-select-B").read).toContain(lookup("r04-synthesize-B").produced[0]);
  });

  it("shows an interrupted retry as waiting and keeps the final verdict hidden until it completes", () => {
    const s = lookup("r03-replicate-A2");
    const gap = s.attempts![0]!.end! + 1;
    expect(rawStatus(s, gap)).toBe("waiting");
    expect(readyAt(run.snapshot, gap).has(s.id)).toBe(false);
    expect(readyAt(run.snapshot, s.end!).has(s.id)).toBe(true);
    expect(run.transcripts[s.id]!.some(e => e.at > gap && e.at < s.attempts![1]!.start!)).toBe(false);
  });
});
