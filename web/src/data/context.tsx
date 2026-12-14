import { createContext, useContext } from "react";
import { indexOf, readyAt, statusesAt, statusOf } from "../model/derive";
import type { Snapshot, Status } from "../model/types";
import { useClock } from "../state/clock";

export const SnapshotContext = createContext<Snapshot | null>(null);

export function useSnap(): Snapshot {
  const snap = useContext(SnapshotContext);
  if (!snap) throw new Error("useSnap outside SnapshotContext");
  return snap;
}

/** Session time, updated a dozen times a second. */
export const useT = (): number => useClock((s) => s.t);

let cache: { snap: Snapshot; t: number; map: Map<string, Status> } | null = null;

/** Every session's status at the current coarse time, computed once per change for all panels that use it. */
export function useStatuses(): Map<string, Status> {
  const snap = useSnap();
  const t = useCoarseT();
  if (!cache || cache.snap !== snap || cache.t !== t) cache = { snap, t, map: statusesAt(snap, t) };
  return cache.map;
}

/** A session's status; the component re-renders only when the status changes. */
export function useSessionStatus(id: string): Status {
  const index = indexOf(useSnap());
  return useClock((c) => statusOf(index, id, c.t));
}

let readyCache: { snap: Snapshot; t: number; ids: Set<string> } | null = null;

/** Whether a session belongs to a row that is ready (checked and confirmed by a blind re-test) at the current time. */
export function useReady(id: string): boolean {
  const snap = useSnap();
  return useClock((c) => {
    const t = coarse(c.t, c.end);
    if (!readyCache || readyCache.snap !== snap || readyCache.t !== t) readyCache = { snap, t, ids: readyAt(snap, t) };
    return readyCache.ids.has(id);
  });
}

/**
 * Session time in quarter minutes, for panels whose text shows minutes: they re-render a few times a minute of
 * session time, not twelve times a second. At the end of the clock it is exact, so the last sessions read finished.
 */
export const coarse = (t: number, end: number): number => (t >= end - 1e-6 ? t : Math.floor(t * 4) / 4);
export const useCoarseT = (): number => useClock((c) => coarse(c.t, c.end));
