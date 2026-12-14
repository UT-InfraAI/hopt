import { describe, expect, it } from "vitest";
import { DEMO_RUNS } from "./demoRuns";
import { buildDummyRun } from "./dummy";
import { armLabels, fleetOf, liveT, matches, readyAcross, startedAgo, summarize, type RunItem } from "./runs";

const NOW = Date.now();
const item = (id: string, snapshot: RunItem["snapshot"], error: string | null = null): RunItem =>
  ({ id, arm: id.includes(".") ? id.split(".").pop() : "C", startedAt: NOW / 1000 - 3600, snapshot, error });
const demo = (id: string) => summarize(item(id, DEMO_RUNS[id]!().snapshot), NOW);

describe("run summaries", () => {
  it("a running run moves on from its snapshot; a finished one stays at its end", () => {
    const snap = buildDummyRun(NOW - 120_000).snapshot;
    expect(liveT(snap, NOW)).toBeCloseTo(snap.now + 2, 5);
    expect(liveT({ ...snap, done: true }, NOW)).toBe(snap.now);
  });

  it("names each state the way its card shows it", () => {
    expect(demo("demo__paperkite-01").state).toBe("live");
    expect(demo("demo__mapleloop-02").state).toBe("finished");
    expect(demo("demo__bluefinch-04").state).toBe("stopped");
    expect(demo("demo__copperleaf-05").state).toBe("setup");
    const paused = demo("demo__inkwing-03");
    expect(paused.state).toBe("paused");
    expect(paused.sentence).toMatch(/^Paused for the usage limit; resumes at .+\. The wait does not count against the time cap\.$/);
    expect(matches(paused, "live")).toBe(true);
    const broken = summarize(item("HKUDS__nanobot-20261120-201419", null, "OSError: gone"), NOW);
    expect([broken.state, broken.target, broken.sentence]).toEqual(["error", "nanobot", "OSError: gone"]);
  });

  it("counts results like the live page and leads with the largest ready saving", () => {
    const r = demo("demo__mapleloop-02");
    expect(r.ready).toBeGreaterThan(0);
    expect(r.bestReady).toBe(true);
    const ready = r.wins.filter((v) => v.replication === "replicated").map((v) => v.savingPct ?? 0);
    expect(r.best).toBe(Math.min(...ready));
    expect(r.running).toEqual([]);
  });

  it("a running run lists what its sessions are doing", () => {
    const r = demo("demo__paperkite-01");
    expect(r.running.length).toBeGreaterThan(0);
    expect(r.running.every((s) => s.title && s.activity)).toBe(true);
  });

  it("adds the fleet up and sorts ready changes across runs by saving", () => {
    const runs = Object.keys(DEMO_RUNS).map(demo);
    const fleet = fleetOf(runs);
    expect(fleet.live).toBe(4);
    expect(fleet.ready).toBe(runs.reduce((a, r) => a + r.ready, 0));
    const wins = readyAcross(runs);
    expect(wins.length).toBe(fleet.ready);
    expect(wins.map((w) => w.savingPct ?? 0)).toEqual([...wins.map((w) => w.savingPct ?? 0)].sort((a, b) => a - b));
    expect(runs.filter((r) => matches(r, "stopped")).map((r) => r.state)).toEqual(["stopped"]);
  });

  it("says when a run started in words", () => {
    expect(startedAgo(NOW / 1000 - 20, NOW)).toBe("just now");
    expect(startedAgo(NOW / 1000 - 3 * 3600 - 7 * 60, NOW)).toBe("3h 07m ago");
    expect(startedAgo(NOW / 1000 - 3 * 86400, NOW)).toBe("3 days ago");
  });
});

describe("arm labels", () => {
  it("names every arm but a lone C", () => {
    const labels = armLabels([
      { id: "study-1", arm: "C" }, { id: "study-1.B", arm: "B" },
      { id: "HKUDS__nanobot-20261120-201419", arm: "C" }, { id: "my-loop-ab12cd", arm: null },
    ]);
    expect([...labels]).toEqual([["study-1", "Arm C"], ["study-1.B", "Arm B"]]);
  });
});

describe("one-session stages", () => {
  it("count the findings they handed in, not HOpt's checks", () => {
    const disc = demo("demo__mapleloop-02.discovery");
    expect([disc.kind, disc.arm, disc.state, disc.findings, disc.ready]).toEqual(["stage", "discovery", "finished", 5, 0]);
    const a = demo("demo__mapleloop-02.A");
    expect([a.kind, a.state, a.findings, a.running.length]).toEqual(["stage", "live", null, 1]);
    const labels = armLabels(["demo__mapleloop-02", "demo__mapleloop-02.discovery", "demo__mapleloop-02.A"]
      .map(demo));
    expect([...labels.values()]).toEqual(["Arm C", "Discovery", "Arm A"]);
  });
});
