import { describe, expect, it } from "vitest";
import { advance, goLive, liveNow, retarget, scrub, togglePlay, type ClockModel } from "./clock";

const base: ClockModel = { t: 100, mode: "live", playing: false, speed: 600, epoch: 0, anchor: { t: 100, at: 0 }, end: 1000 };

describe("clock", () => {
  it("advances live time one minute per real minute, capped at the run end", () => {
    expect(liveNow(base, 60000)).toBe(101);
    expect(advance(base, 120000, 16).t).toBe(102);
    expect(liveNow(base, 1e12)).toBe(1000);
  });

  it("starts a replay from zero when play is pressed while live, and bumps the epoch", () => {
    const c = togglePlay(base);
    expect(c).toMatchObject({ mode: "replay", t: 0, playing: true, epoch: 1 });
    expect(togglePlay(c).playing).toBe(false);
  });

  it("plays replay at its speed and returns to live on reaching the live position", () => {
    const c = togglePlay(base);
    expect(advance(c, 0, 1000).t).toBe(10); // 1 s at 600x is 10 minutes
    const caught = advance({ ...c, t: 99.99 }, 0, 1000);
    expect(caught).toMatchObject({ mode: "live", playing: false, t: 100 });
  });

  it("clamps scrubbing to the live position and treats the end as live", () => {
    expect(scrub(base, 50, 0)).toMatchObject({ t: 50, mode: "replay", playing: false, epoch: 1 });
    expect(scrub(base, 5000, 0)).toMatchObject({ t: 100, mode: "live" });
    expect(scrub(base, -5, 0).t).toBe(0);
  });

  it("keeps a replay where it is when a newer snapshot arrives, and moves live time", () => {
    const replay = { ...base, mode: "replay" as const, t: 40, playing: true };
    expect(retarget(replay, { t: 130, at: 5 }, Infinity)).toMatchObject({ t: 40, mode: "replay", playing: true, anchor: { t: 130, at: 5 } });
    expect(retarget(base, { t: 130, at: 5 }, Infinity).t).toBe(130);
    expect(liveNow({ ...base, end: Infinity }, 1e9)).toBeGreaterThan(1000);
  });

  it("jumps back to live", () => {
    expect(goLive({ ...base, mode: "replay", t: 3, playing: true }, 0)).toMatchObject({ t: 100, mode: "live", playing: false, epoch: 1 });
  });
});
