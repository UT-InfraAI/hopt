import { describe, expect, it } from "vitest";
import { activeMinutes, demoLine, nowAt, overviewAt, rawStatus, readyAt, runEnd, runningFor, titleOf, totalsAt } from "./derive";
import type { Session, Snapshot } from "./types";

/** Shaped like hopt/web.py's snapshot of a finished real run: spend series, timed attempts, a late wrap-up. */
const session = (over: Partial<Session> & Pick<Session, "id" | "role" | "start" | "end">): Session => ({
  round: 1, kind: over.role === "host" ? "host" : "agent", who: "", text: "", question: null, open: false, final: "done", row: 0,
  usageUsd: 0, apiUsd: 0, produced: [], read: [], ...over,
});

const host = session({
  id: "r01-verify-A1", role: "host", start: 100, end: 300, final: "verified", replicaId: "r01-replicate-A1",
  attempts: [{ variantId: "R2", status: "rejected", why: "", start: 100, end: 115 }, { variantId: "R3", status: "verified", why: "", start: 280, end: 300 }],
  question: { title: "Insert the reminder", outcome: "verified", recordId: "R1", variantId: "R3", savingPct: -40,
    retest: { savingPct: -87, conditions: [], holds: "The change saved nothing measurable", accepted: false } },
});
const replica = session({ id: "r01-replicate-A1", role: "replicate", start: 310, end: 400, final: "inconclusive" });
const open = session({ id: "r02-execute-A1", role: "execute", round: 2, start: 350, end: null, open: true, usageUsd: 1 });

const server: Snapshot = {
  run: { target: "x", repoUrl: "", commit: "", agentModel: "", agentRoute: "", replayModels: [], maxRounds: 2, apiCapUsd: 10, why: "stopped by the user" },
  sessions: [
    session({ id: "r01-explore-s1", role: "explore", start: 0, end: 50, usageUsd: 2 }),
    session({ id: "r01-select-B", role: "select", start: 60, end: 70, text: "Dispatched R204, R110, R205" }),
    host, replica,
  ],
  edges: [], records: [], now: 520, takenAt: 0, done: true, stopped: false, lastSessionEnd: 400,
  spend: { agent: [[50, 2]], api: [[50, 1], [400, 4], [400, 4.33]], apiInChecks: 2, apiLate: { usd: 0.33, minutes: 120 }, agentUnknown: false },
};

describe("a server-shaped snapshot", () => {
  it("adds an open session's usage once, on top of the finished sessions' series", () => {
    const live = { ...server, done: false, sessions: [...server.sessions, open] };
    expect(totalsAt(live, 360).agentUsd).toBe(3);
  });

  it("shows a host check in line between its attempts, and counts only the time it worked", () => {
    expect(rawStatus(host, 105)).toBe("running");
    expect(rawStatus(host, 200)).toBe("waiting");
    expect(rawStatus(host, 290)).toBe("running");
    expect(activeMinutes(host, 400)).toBe(35);
    expect(runningFor(host, 290)).toBe(10);
    expect(totalsAt(server, 200).running).toBe(0);
    expect(nowAt({ ...server, done: false }, 200).sentence).toBe("Round 1 of 2: 1 check in line for the host.");
  });

  it("ends the timeline with the last session, not the wrap-up spend after it", () => {
    expect(runEnd(server)).toBe(400);
    expect(totalsAt(server, 400).apiUsd).toBeCloseTo(4.33);
  });

  it("does not count a re-test its reviewer rejected as the change's re-test saving", () => {
    const [item] = overviewAt(server, 400).verified;
    expect(item?.retest).toBeNull();
    expect(item?.replication).toBe("inconclusive");
  });

  it("marks the whole row of a change once a blind re-test confirmed it, and not before", () => {
    const confirmed = { ...server, sessions: server.sessions.map((s) => (s.id === replica.id ? { ...s, final: "replicated" as const } : s)) };
    expect([...readyAt(confirmed, 400)].sort()).toEqual(["r01-execute-A1", "r01-replicate-A1", "r01-verify-A1"]);
    expect(readyAt(confirmed, 350).size).toBe(0);
    expect(readyAt(server, 400).size).toBe(0);
  });

  it("says a stopped run stopped, with its reason", () => {
    const now = nowAt({ ...server, stopped: true }, 400);
    expect([now.sentence, now.tone]).toEqual(["Stopped in round 1 after 6h 40m: stopped by the user", "hot"]);
  });

  it("names a selector by how many questions it sent, not their record ids", () => {
    expect(titleOf(server.sessions[1] as Session, "done")).toBe("Sent 3 questions");
  });

  it("gives the card and the panel the same demo line for the same time", () => {
    const lines = ["a", "b", "c"];
    expect(demoLine(lines, open, 360.25)).toBe(demoLine(lines, open, 360.25));
    expect(new Set([0, 2, 4, 6].map((t) => demoLine(lines, open, 350 + t))).size).toBeGreaterThan(1);
  });
});
