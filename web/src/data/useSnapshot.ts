import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { TranscriptEntry } from "../model/types";
import { useClock } from "../state/clock";
import { createContext, useContext, useEffect, useRef } from "react";
import type { SessionSource } from "./source";

export const SourceContext = createContext<SessionSource | null>(null);
export function useSource(): SessionSource {
  const source = useContext(SourceContext);
  if (!source) throw new Error("Missing session source");
  return source;
}

const POLL_MS = 4000;

/** The run's snapshot, re-read every few seconds while a live run is still going. */
export function useSnapshot() {
  const source = useSource();
  return useQuery({
    queryKey: ["snapshot", source.live],
    queryFn: () => source.load(),
    staleTime: source.live ? 0 : Infinity,
    refetchInterval: (q) => (source.live && !q.state.data?.done ? POLL_MS : false),
  });
}

/**
 * One session's transcript. It is polled only while that session is still open and the clock is live, and each
 * poll fetches just the entries after the last one already held (the last is fetched again, as a running entry
 * may still change).
 */
export function useTranscript(sessionId: string | null, open: boolean, whole = false) {
  const source = useSource();
  const client = useQueryClient();
  const live = useClock((c) => c.mode === "live");
  const key = ["transcript", source.live, sessionId];
  // Fetched once more when its session closes, so nothing is missed; the entries held stay on screen meanwhile.
  const wasOpen = useRef(open);
  useEffect(() => {
    if (wasOpen.current && !open) void client.invalidateQueries({ queryKey: key });
    wasOpen.current = open;
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps
  return useQuery({
    queryKey: key,
    queryFn: async () => {
      // A host log is rebuilt on every read, so it is always fetched whole.
      const held = whole ? [] : client.getQueryData<TranscriptEntry[]>(key) ?? [];
      const since = Math.max(0, held.length - 1);
      const fresh = await source.transcript(sessionId ?? "", since);
      return [...held.slice(0, since), ...fresh];
    },
    enabled: sessionId !== null,
    staleTime: open ? 0 : Infinity,
    refetchInterval: source.live && open && live ? 3000 : false,
  });
}
