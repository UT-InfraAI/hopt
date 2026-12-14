/** One requestAnimationFrame loop shared by everything that moves every frame. */
type FrameFn = (now: number, dtMs: number) => void;

const subscribers = new Set<FrameFn>();
let raf = 0;
let last = 0;

function loop(now: number): void {
  const dt = last ? Math.min(100, now - last) : 16;
  last = now;
  subscribers.forEach((fn) => fn(now, dt));
  raf = subscribers.size ? requestAnimationFrame(loop) : 0;
}

export function onFrame(fn: FrameFn): () => void {
  subscribers.add(fn);
  if (!raf) { last = 0; raf = requestAnimationFrame(loop); }
  return () => { subscribers.delete(fn); };
}
