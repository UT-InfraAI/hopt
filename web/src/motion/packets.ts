import { progress, rawStatus } from "../model/derive";
import type { RecordType, Session, Snapshot, Status } from "../model/types";
import { frameTime, useClock } from "../state/clock";
import { onFrame } from "./frame";

export type PacketKind = RecordType | "good" | "bad" | "caution" | "stream";

/** What a finished session sends down its outgoing edges. */
export function packetKinds(s: Session, records: Snapshot["records"]): PacketKind[] {
  if (s.role === "select") return ["question"];
  if (s.role === "host" || s.role === "replicate") {
    if (s.final === "verified" || s.final === "replicated" || s.final === "done") return ["good"];
    return ["conditional", "inconclusive", "pending", "unchecked", "unmeasured"].includes(s.final) ? ["caution"] : ["bad"];
  }
  const types = new Map(records.map((r) => [r.id, r.type]));
  return s.produced.slice(0, 4).flatMap((id) => {
    const t = types.get(id);
    return t ? [t] : [];
  });
}

/** Motion only shows what time actually moved through: no bursts after a jump or a big step. */
export const isSmooth = (prevT: number, t: number, prevEpoch: number, epoch: number): boolean =>
  prevEpoch === epoch && t >= prevT && t - prevT < 40;

interface Lane { path: SVGPathElement; group: SVGGElement }
interface Packet { lane: string; kind: PacketKind; t0: number; dur: number; el: SVGElement | null }

const NS = "http://www.w3.org/2000/svg";
const lanes = new Map<string, Lane>();
const cards = new Map<string, HTMLElement>();
const pingListeners = new Map<string, () => void>();
let packets: Packet[] = [];

export function registerLane(edgeId: string, path: SVGPathElement, group: SVGGElement): () => void {
  lanes.set(edgeId, { path, group });
  return () => {
    lanes.delete(edgeId);
    packets = packets.filter((p) => { if (p.lane !== edgeId) return true; p.el?.remove(); return false; });
  };
}

/** A running card's progress background is set here every frame, not through React. */
export function registerCard(sessionId: string, el: HTMLElement): () => void {
  cards.set(sessionId, el);
  return () => { if (cards.get(sessionId) === el) cards.delete(sessionId); };
}

export function onFinish(sessionId: string, cb: () => void): () => void {
  pingListeners.set(sessionId, cb);
  return () => { pingListeners.delete(sessionId); };
}

function shape(kind: PacketKind): SVGElement {
  let el: SVGElement;
  if (kind === "stream") {
    el = document.createElementNS(NS, "circle");
    el.setAttribute("r", "2.6");
  } else if (kind === "variant") {
    el = document.createElementNS(NS, "rect");
    for (const [k, v] of [["x", "-5"], ["y", "-5"], ["width", "10"], ["height", "10"], ["rx", "2"]]) el.setAttribute(k as string, v as string);
  } else if (kind === "hypothesis" || kind === "caution") {
    el = document.createElementNS(NS, "path");
    el.setAttribute("d", "M0,-6 L6,0 L0,6 L-6,0Z");
  } else {
    el = document.createElementNS(NS, "circle");
    el.setAttribute("r", kind === "good" || kind === "bad" ? "6" : "5");
  }
  el.setAttribute("class", `pk pk-${kind}`);
  return el;
}

function emit(lane: string, kind: PacketKind, delayMs: number, durMs: number, now: number): void {
  packets.push({ lane, kind, t0: now + delayMs, dur: durMs, el: null });
}

function draw(now: number): void {
  packets = packets.filter((p) => {
    const u = (now - p.t0) / p.dur;
    const lane = lanes.get(p.lane);
    if (u > 1 || !lane) { p.el?.remove(); return false; }
    if (u < 0) return true;
    if (!p.el) { p.el = shape(p.kind); lane.group.appendChild(p.el); }
    const e = p.kind === "stream" ? u : u < 0.5 ? 2 * u * u : 1 - (-2 * u + 2) ** 2 / 2;
    const pt = lane.path.getPointAtLength(e * lane.path.getTotalLength());
    p.el.setAttribute("transform", `translate(${pt.x.toFixed(1)},${pt.y.toFixed(1)})`);
    p.el.style.opacity = String(u < 0.08 ? u / 0.08 : u > 0.88 ? (1 - u) / 0.12 : 1);
    return true;
  });
}

const lookups = new WeakMap<Snapshot, { byId: Map<string, Session>; outgoing: Map<string, string[]> }>();

function lookup(snap: Snapshot): { byId: Map<string, Session>; outgoing: Map<string, string[]> } {
  const hit = lookups.get(snap);
  if (hit) return hit;
  const outgoing = new Map<string, string[]>();
  for (const e of snap.edges) outgoing.set(e.source, [...(outgoing.get(e.source) ?? []), e.id]);
  const made = { byId: new Map(snap.sessions.map((s) => [s.id, s])), outgoing };
  lookups.set(snap, made);
  return made;
}

/** Runs packets, streams and finish pings against the snapshot until the returned stop is called. */
export function startMotion(current: () => Snapshot): () => void {
  const prev = new Map<string, Status>();
  const lastStream = new Map<string, number>();
  let prevT = frameTime(performance.now());
  let prevEpoch = useClock.getState().epoch;

  const tick = (now: number): void => {
    const snap = current();
    const { byId, outgoing } = lookup(snap);
    const t = frameTime(now);
    const epoch = useClock.getState().epoch;
    const smooth = isSmooth(prevT, t, prevEpoch, epoch);
    for (const s of snap.sessions) {
      const st = rawStatus(s, t);
      const was = prev.get(s.id);
      if (was === "running" && st !== "running" && st !== "waiting" && st !== "hidden" && smooth) {
        pingListeners.get(s.id)?.();
        const kinds = packetKinds(s, snap.records);
        for (const lane of outgoing.get(s.id) ?? []) kinds.forEach((k, i) => emit(lane, k, i * 160, 1400, now));
      }
      prev.set(s.id, st);
      const p = st === "running" ? progress(s, t) : null;
      if (p !== null) cards.get(s.id)?.style.setProperty("--p", p.toFixed(4));
    }
    if (smooth) {
      for (const e of snap.edges) {
        const target = byId.get(e.target);
        const source = byId.get(e.source);
        if (!target || !source || rawStatus(target, t) !== "running" || rawStatus(source, t) === "hidden") continue;
        if (now - (lastStream.get(e.id) ?? 0) > 520) { lastStream.set(e.id, now); emit(e.id, "stream", 0, 1500, now); }
      }
    }
    draw(now);
    prevT = t;
    prevEpoch = epoch;
  };
  const stop = onFrame(tick);
  return () => {
    stop();
    packets.forEach((p) => p.el?.remove());
    packets = [];
  };
}
