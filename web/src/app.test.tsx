// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { App } from "./App";
import { SourceContext } from "./data/useSnapshot";
import { publicDemoSource, type SessionSource } from "./data/source";
import { buildDummyRun } from "./model/dummy";
import { useUi } from "./state/ui";

beforeAll(() => {
  // What jsdom lacks and React Flow or the page touch.
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} } as unknown as typeof ResizeObserver;
  window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia;
  Object.assign(SVGElement.prototype, { getTotalLength: () => 100, getPointAtLength: () => ({ x: 0, y: 0 }) });
});

afterEach(() => {
  cleanup();
  useUi.setState({ selectedId: null, sessionId: null, view: "graph" });
});

function mount(source: SessionSource) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><SourceContext.Provider value={source}><App /></SourceContext.Provider></QueryClientProvider>);
  return client;
}

const run = buildDummyRun(Date.now());
const demo: SessionSource = { live: false, load: async () => run.snapshot, transcript: async () => [] };

describe("the page", () => {
  it("offers a finished demo with a readable blind re-test and no live polling", async () => {
    expect(publicDemoSource.live).toBe(false);
    const snap = await publicDemoSource.load();
    expect(snap.done).toBe(true);
    expect(snap.now).toBe(Math.max(...snap.sessions.map((s) => s.end ?? 0)));
    const result = snap.sessions.findLast((s) => s.role === "replicate" && s.final === "replicated")!;
    expect(result.round).toBe(7);
    expect(result.question?.retest?.conditions.length).toBeGreaterThan(1);
    useUi.getState().select(result.id);
    mount(publicDemoSource);
    await screen.findByText("Demo");
    expect(screen.getByText("Paperkite")).toBeTruthy();
    expect(within(screen.getByRole("banner")).getByText("Agent usage")).toBeTruthy();
    expect(within(screen.getByRole("banner")).getByText("Paid measurement")).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "Open the session" }));
    expect(useUi.getState().sessionId).toBe(result.id);
    expect((await publicDemoSource.transcript(result.id)).length).toBeGreaterThan(0);
  });

  it("keeps the entire public session graph and transcripts fictional", async () => {
    const snap = await publicDemoSource.load();
    expect(snap.demo).toBe(true);
    expect(snap.run.repoUrl).toBe("");
    expect(snap.run.commit).toBe("");
    expect(snap.sessions.filter(s => s.role === "explore")).toHaveLength(3);
    const counts = Array.from({ length: 7 }, (_, i) => snap.sessions.filter(s => s.round === i + 1 && s.role === "execute").length);
    expect(counts).toEqual([3, 3, 2, 3, 1, 2, 3]);
    const logs = await Promise.all(snap.sessions.map(s => publicDemoSource.transcript(s.id)));
    for (const log of logs) {
      expect(log[0]?.kind).toBe("task");
      expect(log.at(-1)?.kind).toBe("final");
      expect(log.some(e => e.kind === "shell" || e.kind === "read" || e.kind === "host")).toBe(true);
    }
    expect(JSON.stringify([snap, logs])).not.toMatch(/opencode|anomalyco|d432a06|0811b42|github\.com|\/Users\//i);
    expect(snap.sessions.reduce((sum, s) => sum + s.apiUsd, 0)).toBeLessThan(snap.run.apiCapUsd!);
  });

  it("pins the six column names above the graph and says where the run is", async () => {
    mount(demo);
    await screen.findByText("Round 4 of 8 is running: 3 sessions are working.");
    const heads = document.querySelectorAll(".colheads span");
    expect([...heads].map((h) => h.textContent)).toEqual(
      ["Researchers", "Selector", "Executors", "Host verification", "Blind re-test", "Synthesis"]);
  });

  it("leads the panel with each ready change's measured saving, above what the run is doing", async () => {
    mount(demo);
    await screen.findByText(/3 sessions are working/);
    const wins = await waitFor(() => {
      const el = document.querySelector(".inspector .wins");
      if (!el) throw new Error("no ready change yet");
      return el as HTMLElement;
    });
    const now = document.querySelector(".inspector .now") as HTMLElement;
    expect(wins.compareDocumentPosition(now) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const cards = [...wins.querySelectorAll(".win")];
    expect(cards.length).toBeGreaterThan(0);
    expect(wins.querySelector("h2")?.textContent).toBe(`${cards.length} ${cards.length === 1 ? "change is" : "changes are"} ready`);
    for (const c of cards) expect(c.querySelector(".wn b")?.textContent).toMatch(/^\d+\.\d%$/);
  });

  it("keeps the last snapshot on screen when a refresh fails, and says it is reconnecting", async () => {
    let fail = false;
    const flaky: SessionSource = { ...demo, live: true, load: async () => { if (fail) throw new Error("server down"); return run.snapshot; } };
    const client = mount(flaky);
    await screen.findByText(/3 sessions are working/);
    fail = true;
    await act(async () => { await client.refetchQueries({ queryKey: ["snapshot", true] }); });
    await waitFor(() => expect(screen.getByText("Reconnecting")).toBeTruthy());
    expect(screen.queryByText(/Could not load the session/)).toBeNull();
    expect(screen.getByText(/3 sessions are working/)).toBeTruthy();
  });

  it("selects a card with Enter and opens its session with a second Enter", async () => {
    mount(demo);
    await screen.findByText(/3 sessions are working/);
    const card = await waitFor(() => {
      const el = document.querySelector('[data-id="r01-verify-A2"] .card');
      if (!el) throw new Error("card not rendered yet");
      return el as HTMLElement;
    });
    fireEvent.keyDown(card, { key: "Enter" });
    expect(useUi.getState().selectedId).toBe("r01-verify-A2");
    await screen.findByText("Passed every check: the change cuts weighted input cost by 46.8%.");
    fireEvent.keyDown(card, { key: "Enter" });
    expect(useUi.getState().sessionId).toBe("r01-verify-A2");
  });
});

describe("on a phone", () => {
  it("sums up a tapped card under the graph and switches to its details or opens its session from there", async () => {
    mount(demo);
    await screen.findByText(/3 sessions are working/);
    const main = document.querySelector("main.main") as HTMLElement;
    expect(main.classList.contains("view-graph")).toBe(true);
    // The fit and follow controls are drawn, not font glyphs some phones lack.
    for (const label of ["Show the whole run", "Go to the latest work"]) {
      const button = screen.getByLabelText(label);
      expect(button.querySelector("svg")).toBeTruthy();
      expect(button.textContent).toBe("");
    }
    expect(document.querySelector(".peek")).toBeNull();
    act(() => useUi.getState().select("r01-verify-A2"));
    const peek = await waitFor(() => {
      const el = document.querySelector(".peek");
      if (!el) throw new Error("no peek yet");
      return el as HTMLElement;
    });
    expect(peek.querySelector(".pk-title")?.textContent).toBeTruthy();
    fireEvent.click(within(peek).getByText("Details"));
    expect(useUi.getState().view).toBe("details");
    expect(main.classList.contains("view-details")).toBe(true);
    expect(within(document.querySelector(".viewtabs") as HTMLElement).getByText("Details").getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(within(peek).getByText("Check's log"));
    expect(useUi.getState().sessionId).toBe("r01-verify-A2");
    fireEvent.click(screen.getByLabelText("Clear selection"));
    expect(useUi.getState().selectedId).toBeNull();
  });

  it("clamps a long command in a transcript, with a way to read all of it", async () => {
    const long = `sh .hopt-repro/regression.sh 2>&1 | grep -E "^==|OK" ; ${"python3 - <<EOF import json ok=all(json.load(open(f)) for f in files) EOF ".repeat(4)}`;
    const entries = [{ kind: "shell", at: 0, head: "shell", arg: long, text: "", output: "", usage: null }] as unknown as Awaited<ReturnType<SessionSource["transcript"]>>;
    // jsdom has no layout: a clamped command reports more content than it shows.
    const height = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollHeight");
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", { configurable: true, get() { return (this as HTMLElement).classList.contains("clamp") ? 120 : 0; } });
    try {
      const finished = run.snapshot.sessions.find((x) => x.end !== null && x.kind === "agent")!;
      mount({ ...demo, transcript: async () => entries.map((e) => ({ ...e, at: finished.start })) });
      await screen.findByText(/3 sessions are working/);
      act(() => useUi.getState().openSession(finished.id));
      const arg = await waitFor(() => {
        const el = document.querySelector(".session .arg");
        if (!el) throw new Error("no command yet");
        return el as HTMLElement;
      });
      expect(arg.classList.contains("clamp")).toBe(true);
      fireEvent.click(await screen.findByText("Show the whole command"));
      expect(arg.classList.contains("clamp")).toBe(false);
      expect(screen.getByText("Show less").getAttribute("aria-expanded")).toBe("true");
    } finally {
      if (height) Object.defineProperty(HTMLElement.prototype, "scrollHeight", height);
      else delete (HTMLElement.prototype as { scrollHeight?: number }).scrollHeight;
    }
  });
});

describe("a one-session stage", () => {
  it("opens as one session the live page can show and transcribe", async () => {
    const { DEMO_RUNS } = await import("./model/demoRuns");
    const stage = DEMO_RUNS["demo__mapleloop-02.discovery"]!();
    mount({ live: false, load: async () => stage.snapshot, transcript: async () => [] });
    await screen.findByText("Finished after 1 round in 1h 36m.");
    expect(document.querySelectorAll(".card").length).toBe(1);
  });
});
