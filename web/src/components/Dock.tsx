import { useEffect, useMemo, useRef } from "react";
import { useSnap } from "../data/context";
import { formatMinutes, headline, roundStarts, titleOf } from "../model/derive";
import { STATUS_LABEL } from "../model/labels";
import { onFrame } from "../motion/frame";
import { frameTime, liveNow, SPEEDS, useClock } from "../state/clock";

export function Dock() {
  const snap = useSnap();
  const mode = useClock((c) => c.mode);
  const playing = useClock((c) => c.playing);
  const speed = useClock((c) => c.speed);
  const end = useClock((c) => c.end);
  const scale = useRef(1);
  const ticks = useRef<(HTMLDivElement | null)[]>([]);
  const rounds = useMemo(() => roundStarts(snap), [snap]);
  // Host decisions on the track: what passed and what did not, where it happened.
  const marks = useMemo(() => snap.sessions.filter((s) => s.role === "host" && s.end !== null && s.final !== "done")
    .map((s) => ({ id: s.id, at: s.end as number, tone: s.final === "verified" ? "cold" : s.final === "unchecked" ? "warm" : "hot",
      title: `${STATUS_LABEL[s.final]}: ${headline(titleOf(s), 48)}` })), [snap]);
  const markEls = useRef<(HTMLElement | null)[]>([]);
  const trackWidth = useRef(0);
  const hover = useRef<HTMLDivElement>(null);
  const done = snap.done;
  const { togglePlay, setSpeed, scrub, goLive } = useClock.getState();
  const fill = useRef<HTMLDivElement>(null);
  const knob = useRef<HTMLDivElement>(null);
  const zone = useRef<HTMLDivElement>(null);
  const range = useRef<HTMLInputElement>(null);
  const clock = useRef<HTMLDivElement>(null);

  // The playhead moves every frame; React only re-renders the dock when mode, play state or speed change.
  useEffect(() => onFrame((now) => {
    const c = useClock.getState();
    const t = frameTime(now);
    const live = liveNow(c, now);
    // A finished run spans its whole length; a running one spans up to now.
    const total = Number.isFinite(c.end) ? c.end : Math.max(1, live);
    scale.current = total;
    const pct = `${(t / total) * 100}%`;
    // A label too close to the previous visible one keeps its mark and hides its text.
    const width = trackWidth.current;
    let lastX = -Infinity;
    // A decision is shown once it has happened: a live run's later checks are not on the track yet.
    marks.forEach((m, i) => { const el = markEls.current[i]; if (el) { el.style.left = `${(m.at / total) * 100}%`; el.hidden = m.at > live; } });
    rounds.forEach((r, i) => {
      const el = ticks.current[i];
      if (!el) return;
      const x = (r.start / total) * width;
      el.style.left = `${(r.start / total) * 100}%`;
      const crowded = x - lastX < 26;
      el.classList.toggle("crowded", crowded);
      if (!crowded) lastX = x;
    });
    if (fill.current) fill.current.style.width = pct;
    if (knob.current) knob.current.style.left = pct;
    if (zone.current) zone.current.style.left = `${(live / total) * 100}%`;
    if (range.current && document.activeElement !== range.current) range.current.value = String((t / total) * 1000);
    if (clock.current) clock.current.textContent = c.mode === "live" ? `${done ? "Finished at" : "Live at"} ${formatMinutes(t)}` : `${formatMinutes(t)} of ${formatMinutes(live)}`;
  }), [end, rounds, done, marks]);

  // The track's width is read when it changes, not every frame.
  useEffect(() => {
    const el = range.current;
    if (!el) return undefined;
    const measure = (): void => { trackWidth.current = el.getBoundingClientRect().width; };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  return (
    <footer className="dock">
      <button className="play" aria-label={playing ? "Pause replay" : "Play replay"} onClick={togglePlay}>
        <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
          {playing ? <><rect x="3" y="2" width="3" height="10" fill="currentColor" /><rect x="8" y="2" width="3" height="10" fill="currentColor" /></>
            : <path d="M4 2l8 5-8 5z" fill="currentColor" />}
        </svg>
      </button>
      <div className="speed" role="group" aria-label="Replay speed">
        {SPEEDS.map((s) => <button key={s} aria-pressed={speed === s} onClick={() => setSpeed(s)}>{s}×</button>)}
      </div>
      <div className="track">
        <div className="rail" />
        <div className="livezone" ref={zone} />
        <div className="fill" ref={fill} />
        <div className="knob" ref={knob} />
        {rounds.map((r, i) => <div className="tick" key={r.round} ref={(el) => { ticks.current[i] = el; }}>R{r.round}</div>)}
        {marks.map((m, i) => <i className={`mark tone-${m.tone}`} key={m.id} ref={(el) => { markEls.current[i] = el; }} />)}
        <div className="hovertime" ref={hover} />
        <input ref={range} type="range" min={0} max={1000} step={0.5} aria-label="Session time" defaultValue={0}
          onInput={(e) => scrub((Number(e.currentTarget.value) / 1000) * scale.current)} onPointerUp={(e) => e.currentTarget.blur()}
          onPointerMove={(e) => {
            const box = e.currentTarget.getBoundingClientRect();
            const f = Math.min(1, Math.max(0, (e.clientX - box.left) / box.width));
            // The marks sit under the slider, so the hover label names the host decision nearest the pointer.
            const at = f * scale.current;
            const near = marks.filter((m) => !markEls.current[marks.indexOf(m)]?.hidden && Math.abs(m.at - at) / scale.current * box.width < 6)
              .sort((a, b) => Math.abs(a.at - at) - Math.abs(b.at - at))[0];
            if (hover.current) {
              hover.current.style.left = `${f * 100}%`;
              hover.current.textContent = near ? `${formatMinutes(near.at)} · ${near.title}` : formatMinutes(at);
              hover.current.classList.toggle("decision", Boolean(near));
              hover.current.style.opacity = "1";
            }
          }}
          onPointerLeave={() => { if (hover.current) hover.current.style.opacity = "0"; }} />
      </div>
      <div className="clock" ref={clock} />
      <button className="golive" disabled={mode === "live"} onClick={goLive}>{done ? "Back to the end" : "Back to live"}</button>
    </footer>
  );
}
