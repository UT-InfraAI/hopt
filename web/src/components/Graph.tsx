import { ReactFlow, useReactFlow, useViewport, useViewportStore, type Node } from "@xyflow/react";
import { useCallback, useEffect, useMemo, useRef } from "react";
import { useSnap } from "../data/context";
import { columnX, indexOf, LAYOUT, layoutOf, rawStatus, statusOf } from "../model/derive";
import { COLUMN_NAMES } from "../model/labels";
import type { Role, Session } from "../model/types";
import { frameTime, useClock } from "../state/clock";
import { onFrame } from "../motion/frame";
import { useUi } from "../state/ui";
import { FlowEdge, type FlowEdgeType } from "./FlowEdge";
import { BandNode, SessionNode } from "./SessionNode";
import { FitIcon, LocateIcon, RoleIcon } from "./icons";

const nodeTypes = { session: SessionNode, band: BandNode };
const edgeTypes = { flow: FlowEdge };
const ROLES: Role[] = ["explore", "select", "execute", "host", "replicate", "synthesize"];
const fixed = { draggable: false, selectable: false, connectable: false } as const;
/** Below this zoom the graph drops its continuous motion (see the zoomed-out styles). */
export const ZOOMED_OUT = 0.5;

export function Graph() {
  const snap = useSnap();
  const index = indexOf(snap);
  const rf = useReactFlow();
  const box = useRef<HTMLDivElement>(null);
  const { follow, setFollow, select, openSession } = useUi();
  const replaying = useClock((c) => c.mode === "replay" && c.playing);
  const live = useClock((c) => c.mode === "live");
  const layout = layoutOf(snap);
  const { position, world } = layout;
  const byId = useMemo(() => new Map(snap.sessions.map((s) => [s.id, s])), [snap]);
  // At overview scale, use the available width for short labels instead of
  // reducing a full card to a thumbnail. Keep the center of the graph fixed.
  const overview = useViewportStore(st => snap.demo && st.transform[2] < ZOOMED_OUT ? st.transform[2] : 0);
  const width = useViewportStore(st => st.width);
  const columnScale = Math.min(0.76, (width - (width < 600 ? 28 : 110)) / world.width);
  const spread = overview ? Math.max(1, columnScale / overview) : 1;
  const offset = world.width * (1 - spread) / 2;
  const cardWidth = LAYOUT.nodeW * spread;
  const compact = overview > 0;

  // One visibility bit per session keeps the layout stable during playback.
  // Stable data objects, so memoized cards skip re-rendering when another session appears.
  const sessionData = useMemo(() => new Map(snap.sessions.map((s) => [s.id, { session: s, compact, narrow: columnScale < 0.43 }])), [snap, compact, columnScale]);
  const visibility = useClock((c) => snap.sessions.map((s) => (statusOf(index, s.id, c.t) === "hidden" ? "0" : "1")).join(""));
  const nodes = useMemo((): Node[] => {
    const bands: Node[] = layout.rounds.map((r) => ({
      id: `band-${r}`, type: "band", position: { x: offset, y: layout.bandTop(r) }, zIndex: -1, focusable: false, ...fixed,
      data: { round: r, width: world.width * spread, height: layout.bandHeight(r) },
    }));
    const sessions: Node[] = snap.sessions.map((s, i) => {
      const { x, y } = position(s);
      return {
        id: s.id, type: "session", position: { x: offset + x * spread, y },
        hidden: visibility[i] === "0", focusable: false, ...fixed, data: sessionData.get(s.id)!,
      };
    });
    return [...bands, ...sessions];
  }, [snap, visibility, layout, world.width, sessionData, offset, spread]);

  const edges = useMemo((): FlowEdgeType[] => snap.edges.map((e) => {
    const a = byId.get(e.source);
    const b = byId.get(e.target);
    const loop = a && b && b.round > a.round;
    const down = b?.label === "Submit";
    return {
      id: e.id, source: e.source, target: e.target, type: "flow", sourceHandle: loop || down ? "loop-out" : "out", targetHandle: loop || down ? "loop-in" : "in",
      data: { loopY: loop && a ? layout.loopY(a.round) : null }, ...fixed,
    };
  }), [snap, byId, layout]);

  // Six columns fit a 1440 px window; narrower windows keep cards legible and pan instead.
  const zoomFor = useCallback((w: number): number => Math.min(1, Math.max(0.68, (w - 40) / world.width)), [world.width]);

  const fit = useCallback(() => {
    const el = box.current;
    if (!el) return;
    const { width: W, height: H } = el.getBoundingClientRect();
    const k = zoomFor(snap.demo && W > 700 ? W - 46 : W);
    const t = useClock.getState().t;
    const shown = snap.sessions.filter((s) => statusOf(index, s.id, t) !== "hidden");
    if (!shown.length) return;
    const ys = shown.map((s) => position(s).y);
    const top = Math.min(...ys) - 70;
    const bottom = Math.max(...ys) + LAYOUT.nodeH + 40;
    const y = (bottom - top) * k < H ? (H - (bottom + top) * k) / 2 : H - bottom * k - 30;
    void rf.setViewport({ x: world.width * k < W ? (W - world.width * k) / 2 : 12, y: Math.min(y, 30), zoom: k });
  }, [rf, snap, index, world.width, zoomFor, position]);

  const fitAll = useCallback((duration = 400) => {
    const el = box.current;
    if (!el) return;
    const { width: W, height: H } = el.getBoundingClientRect();
    // Every round at once when it fits at a size where the colours still read; otherwise the whole width from the top.
    const top = LAYOUT.top - 24;
    const k = Math.max(snap.demo ? 0.15 : 0.25, Math.min(1, (W - 40) / world.width, (H - (snap.demo ? 108 : 60)) / (world.height - top)));
    const fits = (world.height - top) * k <= H - 40;
    const y = fits ? (H - (world.height - top) * k) / 2 + 20 - top * k : 40 - top * k;
    void rf.setViewport({ x: Math.max(12, (W - world.width * k) / 2), y, zoom: k }, { duration });
  }, [rf, world.width, world.height, snap.demo]);

  // Keep the selected demo result legible at launch. The fit control still shows every round.
  const opened = useRef(false);
  const init = useCallback(() => {
    if (opened.current) return;
    opened.current = true;
    if (snap.done && !snap.demo && useClock.getState().mode === "live") { setFollow(false); fitAll(0); } else fit();
  }, [snap.done, snap.demo, fit, fitAll, setFollow]);

  // Follow the work in progress every frame, easing toward it at the same speed whatever the frame rate.
  useEffect(() => onFrame((now, dt) => {
    const el = box.current;
    // Following also holds while paused, so scrubbing brings the camera to the work at that moment.
    if (!useUi.getState().follow || !el) return;
    const t = frameTime(now);
    const { width: W, height: H } = el.getBoundingClientRect();
    const running = snap.sessions.filter((s) => rawStatus(s, t) === "running");
    const focus: Session[] = running.length ? running : snap.sessions.filter((s) => rawStatus(s, t) !== "hidden").slice(-4);
    if (!focus.length) return;
    const vp = rf.getViewport();
    const k = vp.zoom;
    const ys = focus.map((s) => position(s).y);
    const xs = focus.map((s) => position(s).x);
    // Frame the last three branches together with the end of the preceding round.
    const bottom = Math.max(...ys) + LAYOUT.nodeH;
    const wantY = snap.demo && snap.done && useClock.getState().mode === "live" && W > 700 && H > 520
      ? H - bottom * k - Math.min(120, H * 0.15)
      : H / 2 - ((Math.min(...ys) + bottom) / 2) * k;
    let wantX = vp.x;
    if (world.width * k > W) {
      const cx = (Math.min(...xs) + Math.max(...xs) + LAYOUT.nodeW) / 2;
      wantX = Math.min(12, Math.max(W - world.width * k - 12, W / 2 - cx * k));
    }
    const a = 1 - Math.exp(-dt / 260);
    const dx = (wantX - vp.x) * a;
    const dy = (wantY - vp.y) * a;
    if (Math.abs(dx) + Math.abs(dy) > 0.05) void rf.setViewport({ x: vp.x + dx, y: vp.y + dy, zoom: k });
  }), [rf, snap, world.width, position]);

  // An opened session drawer covers the right of the canvas: move its card into the part still visible.
  const drawerFor = useUi((u) => u.sessionId);
  useEffect(() => {
    const el = box.current;
    const s = drawerFor ? byId.get(drawerFor) : undefined;
    if (!el || !s) return;
    setFollow(false);
    const { width: W, height: H } = el.getBoundingClientRect();
    const visible = W - Math.min(780, W - 48);
    if (visible < 160) return;
    const vp = rf.getViewport();
    const p = position(s);
    void rf.setViewport({ x: visible / 2 - (offset + p.x * spread + cardWidth / 2) * vp.zoom, y: H / 2 - (p.y + LAYOUT.nodeH / 2) * vp.zoom, zoom: vp.zoom }, { duration: 350 });
  }, [drawerFor, byId, position, rf, setFollow, offset, spread, cardWidth]);

  const resumeFollow = () => {
    if (compact) fit();
    setFollow(true);
  };
  const clickable = (n: Node): boolean => n.type === "session" && statusOf(index, n.id, useClock.getState().t) !== "queued";

  // Zoomed far out, every card and edge is on screen at once: drop the endless animations, packets and soft
  // shadows there. Safari on phones otherwise keeps repainting the whole graph and runs out of memory.
  const zoomedOut = useViewportStore((st) => st.transform[2] < ZOOMED_OUT);
  return (
    <div ref={box} className={`graphbox${zoomedOut ? " zoomed-out" : ""}${overview ? " overview" : ""}`} style={{ position: "absolute", inset: 0,
      ["--card-width" as string]: `${cardWidth}px`, ["--overview-font" as string]: `${overview ? Math.min(60, 12 / overview) : 0}px` }}>
      <ReactFlow
        nodes={nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes}
        onInit={() => requestAnimationFrame(init)}
        onNodeClick={(_, n) => { if (clickable(n)) select(n.id); }}
        onNodeDoubleClick={(_, n) => { if (clickable(n)) openSession(n.id); }}
        onPaneClick={() => select(null)}
        onMoveStart={(e) => { if (e) setFollow(false); }}
        nodesDraggable={false} nodesConnectable={false} elementsSelectable={false} edgesFocusable={false}
        panOnScroll zoomOnScroll={false} zoomOnDoubleClick={false} minZoom={snap.demo ? 0.15 : 0.25} maxZoom={1.6}
        proOptions={{ hideAttribution: true }}
      />
      <div className="ctrls">
        <button className="zoom" aria-label="Zoom in" onClick={() => void rf.zoomIn()}>+</button>
        <button className="zoom" aria-label="Zoom out" onClick={() => void rf.zoomOut()}>−</button>
        <button aria-label="Show the whole run" title="Show the whole run" onClick={() => { if (snap.demo && width < 600) select(null); setFollow(false); fitAll(); }}><FitIcon /></button>
        <button className="locate" aria-label="Go to the latest work" title="Go to the latest work" aria-pressed={follow} onClick={resumeFollow}><LocateIcon /></button>
      </div>
      {!follow && (!compact || width > 890) && <button className="follow" onClick={resumeFollow}>{snap.done && live ? "Go to the end of the run" : live || replaying ? "Follow the work in progress" : "Follow the work at this moment"}</button>}
      {visibility.indexOf("1") === -1 && <Setup />}
      <ColumnHeads offset={offset} spread={spread} names={ROLES.map((r) => r === "replicate" && !snap.sessions.some((s) => s.role === "replicate") && snap.sessions.some((s) => s.role === "review") ? COLUMN_NAMES.review : COLUMN_NAMES[r])} />
      <div className="legend"><span><i className="a" />Agent session</span><span><i className="h" />Host check, decided by code</span></div>
    </div>
  );
}

/** Column names pinned to the top of the canvas, following the graph's pan and zoom sideways. */
function ColumnHeads({ names, offset, spread }: { names: string[]; offset: number; spread: number }) {
  const { x, zoom } = useViewport();
  const w = LAYOUT.nodeW * spread * zoom;
  return (
    <div className="colheads" aria-hidden="true">
      {ROLES.map((r, i) => (
        <span key={r} title={names[i]} style={{ left: x + (offset + (columnX(r) + 2) * spread) * zoom, width: w }}><RoleIcon role={r} />{w >= 110 ? <em>{names[i]}</em> : w >= 79 && <em>{["Explore", "Select", "Execute", "Verify", "Re-test", "Synthesis"][i]}</em>}</span>
      ))}
    </div>
  );
}

const SETUP = ["Clone and pin the repository", "Install its dependencies", "Start round 1"];

/** Before the first session: where setup is, as a checklist, instead of an empty canvas. */
function Setup() {
  const phase = useSnap().run.phase;
  const text = phase?.text ?? "";
  const at = /Running the loop|Finished/.test(text) ? 2 : /Installing/.test(text) ? 1 : 0;
  return (
    <div className="setup" role="status">
      <h3>{phase?.failed ? "The run stopped during setup" : phase ? "Setting up the run" : "Waiting for the first session"}</h3>
      {phase?.failed ? <p className="tone-text-hot">{text}</p> : phase ? (
        <ul className="checks">
          {SETUP.map((label, i) => (
            <li key={label} className={i < at ? "ok" : i === at ? "run" : "wait"}><i>{i < at ? "✓" : i === at ? "•" : "–"}</i><span>{label}{i === at && text ? <small className="now">{text}</small> : null}</span></li>
          ))}
        </ul>
      ) : <p className="sub">The loop has not started a session in this folder yet.</p>}
    </div>
  );
}
