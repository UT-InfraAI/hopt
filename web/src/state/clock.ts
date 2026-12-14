import { create } from "zustand";

export type Mode = "live" | "replay";
export const SPEEDS = [60, 600, 3000] as const;
export type Speed = (typeof SPEEDS)[number];

export interface ClockModel {
  /** Session time in minutes. */
  t: number;
  mode: Mode;
  playing: boolean;
  speed: Speed;
  /** Bumped on every jump (scrub, replay start, back to live) so motion skips what it did not see happen. */
  epoch: number;
  /** Live position `t` at wall-clock `at` ms; live time advances one minute per real minute. */
  anchor: { t: number; at: number };
  end: number;
}

export const liveNow = (c: ClockModel, nowMs: number): number => Math.min(c.end, c.anchor.t + (nowMs - c.anchor.at) / 60000);

/** One frame of `dtMs` real milliseconds. Replay that reaches the live position becomes live again. */
export function advance(c: ClockModel, nowMs: number, dtMs: number): ClockModel {
  const live = liveNow(c, nowMs);
  if (c.mode === "live") return { ...c, t: live };
  if (!c.playing) return c;
  const t = c.t + (dtMs * c.speed) / 60000;
  return t >= live ? { ...c, t: live, mode: "live", playing: false } : { ...c, t };
}

export function togglePlay(c: ClockModel): ClockModel {
  if (c.mode === "live") return { ...c, mode: "replay", t: 0, playing: true, epoch: c.epoch + 1 };
  return { ...c, playing: !c.playing };
}

export function scrub(c: ClockModel, t: number, nowMs: number): ClockModel {
  const live = liveNow(c, nowMs);
  const v = Math.min(Math.max(0, t), live);
  return { ...c, t: v, mode: v >= live - 0.5 ? "live" : "replay", playing: false, epoch: c.epoch + 1 };
}

export const goLive = (c: ClockModel, nowMs: number): ClockModel =>
  ({ ...c, t: liveNow(c, nowMs), mode: "live", playing: false, epoch: c.epoch + 1 });

/** A newer snapshot moves the live position without disturbing a replay in progress. */
export const retarget = (c: ClockModel, anchor: { t: number; at: number }, end: number): ClockModel =>
  ({ ...c, anchor, end, t: c.mode === "live" ? Math.min(end, anchor.t) : Math.min(c.t, end) });

interface ClockStore extends ClockModel {
  start(anchor: { t: number; at: number }, end: number): void;
  retarget(anchor: { t: number; at: number }, end: number): void;
  frame(nowMs: number, dtMs: number): void;
  togglePlay(): void;
  scrub(t: number): void;
  goLive(): void;
  setSpeed(speed: Speed): void;
}

const model = (s: ClockStore): ClockModel =>
  ({ t: s.t, mode: s.mode, playing: s.playing, speed: s.speed, epoch: s.epoch, anchor: s.anchor, end: s.end });

let lastFrameAt = 0;

export const useClock = create<ClockStore>()((set, get) => ({
  t: 0, mode: "live", playing: false, speed: 600, epoch: 0, anchor: { t: 0, at: 0 }, end: 0,
  start: (anchor, end) => set({ anchor, end, t: anchor.t, mode: "live", playing: false, epoch: get().epoch + 1 }),
  retarget: (anchor, end) => set(retarget(model(get()), anchor, end)),
  frame: (nowMs, dtMs) => { lastFrameAt = nowMs; set(advance(model(get()), nowMs, dtMs)); },
  togglePlay: () => set(togglePlay(model(get()))),
  scrub: (t) => set(scrub(model(get()), t, performance.now())),
  goLive: () => set(goLive(model(get()), performance.now())),
  setSpeed: (speed) => set({ speed }),
}));

/** Session time for this animation frame, between the store's throttled updates. */
export function frameTime(nowMs: number): number {
  const c = useClock.getState();
  if (c.mode === "live") return liveNow(c, nowMs);
  if (!c.playing) return c.t;
  return Math.min(liveNow(c, nowMs), c.t + ((nowMs - lastFrameAt) * c.speed) / 60000);
}
