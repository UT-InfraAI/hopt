import { getBezierPath, type Edge, type EdgeProps } from "@xyflow/react";
import { memo, useEffect, useRef } from "react";
import { useSnap } from "../data/context";
import { indexOf, statusOf } from "../model/derive";
import { useClock } from "../state/clock";
import { registerLane } from "../motion/packets";

export type FlowEdgeType = Edge<{ loopY: number | null }, "flow">;

/** Orthogonal path from a synthesis down, across and into the next round's selector. */
function loopPath(x1: number, y1: number, x2: number, y2: number, my: number): string {
  const r = 16;
  return `M${x1},${y1} V${my - r} Q${x1},${my} ${x1 - r},${my} H${x2 + r} Q${x2},${my} ${x2},${my + r} V${y2}`;
}

// Failed branches skip one or two columns. Keep them in their own lane
// until the final gutter so they don't run behind another candidate.
function branchPath(x1: number, y1: number, x2: number, y2: number): string {
  const x = x2 - 10;
  const dy = Math.sign(y2 - y1) * 7;
  return `M${x1},${y1} H${x - 7} Q${x},${y1} ${x},${y1 + dy} V${y2 - dy} Q${x},${y2} ${x + 7},${y2} H${x2}`;
}

function FlowEdgePath(props: EdgeProps<FlowEdgeType>) {
  const { id, source, target, sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, data } = props;
  const index = indexOf(useSnap());
  // Re-renders only when the edge's look changes, not on every clock tick.
  const cls = useClock((c) => {
    const to = statusOf(index, target, c.t);
    const active = to === "running" && statusOf(index, source, c.t) !== "hidden";
    return `edge${active ? " active" : ""}${to === "queued" ? " queued" : ""}`;
  });
  const pathRef = useRef<SVGPathElement>(null);
  const groupRef = useRef<SVGGElement>(null);
  useEffect(() => {
    if (!pathRef.current || !groupRef.current) return undefined;
    return registerLane(id, pathRef.current, groupRef.current);
  }, [id]);

  const d = data?.loopY != null
    ? loopPath(sourceX, sourceY, targetX, targetY, data.loopY)
    : targetX - sourceX > 150 && Math.abs(targetY - sourceY) > 15
    ? branchPath(sourceX, sourceY, targetX, targetY)
    : getBezierPath({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition })[0];
  return (
    <g>
      <path ref={pathRef} d={d} className={cls} />
      <g ref={groupRef} />
    </g>
  );
}

export const FlowEdge = memo(FlowEdgePath);
