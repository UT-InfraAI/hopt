// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { Dashboard } from "./components/Dashboard";
import { RunsContext, demoRuns, type RunsSource } from "./data/runs";
import { runIdOf, isDashboard } from "./data/source";

beforeAll(() => {
  window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia;
});
afterEach(cleanup);

function mount(source: RunsSource) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><RunsContext.Provider value={source}><Dashboard /></RunsContext.Provider></QueryClientProvider>);
}

describe("the runs dashboard", () => {
  it("shows a card per run that opens its live page", async () => {
    mount(demoRuns);
    await screen.findAllByText("Paperkite");
    const links = [...document.querySelectorAll<HTMLAnchorElement>("a.runcard")].map((a) => a.getAttribute("href"));
    expect(links).toHaveLength(7);
    expect(links).toContain("/runs/demo__paperkite-01?demo");
    const states = [...document.querySelectorAll(".runcard .rc-top .live")].map((e) => e.textContent);
    expect(states).toEqual(expect.arrayContaining(["Live", "Paused", "Finished", "Stopped", "Setting up"]));
    expect(document.querySelectorAll(".fleetwins .win").length).toBeGreaterThan(0);
    expect([...document.querySelectorAll(".rc-best b")].map((b) => b.textContent)).toContain("5");
    expect(screen.getAllByText(/Not checked by HOpt/)).toHaveLength(2);
  });

  it("says how to start one when there are none, and why when the list cannot load", async () => {
    mount({ live: true, linkSuffix: "", load: async () => [] });
    await screen.findByText(/No runs yet/);
    cleanup();
    mount({ live: true, linkSuffix: "", load: async () => { throw new Error("this server serves one run, not the dashboard"); } });
    await screen.findByText(/Could not load the runs: this server serves one run/);
  });

  it("routes /runs to the dashboard and /runs/ID to one run", () => {
    expect([isDashboard("/runs"), isDashboard("/runs/"), isDashboard("/")]).toEqual([true, true, false]);
    expect([runIdOf("/runs/a__b-20261120-1"), runIdOf("/runs"), runIdOf("/runs/a/b")]).toEqual(["a__b-20261120-1", null, null]);
  });
});
