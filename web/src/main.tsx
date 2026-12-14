import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@fontsource/schibsted-grotesk/400.css";
import "@fontsource/schibsted-grotesk/500.css";
import "@fontsource/schibsted-grotesk/600.css";
import "@fontsource/schibsted-grotesk/700.css";
import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/500.css";
import "@xyflow/react/dist/base.css";
import "./styles.css";
import { App } from "./App";
import { SourceContext } from "./data/useSnapshot";
import { isDashboard, publicDemoSource, sourceFromUrl } from "./data/source";
import { useUi } from "./state/ui";
import { Dashboard } from "./components/Dashboard";
import { RunsContext, demoRuns, liveRuns } from "./data/runs";
import { DataToggle } from "./components/DataToggle";

const root = document.getElementById("root");
if (!root) throw new Error("missing #root");
const client = new QueryClient();
const publicDemo = import.meta.env.MODE === "demo";
// /runs is the dashboard of every run; /runs/ID one run's live page; any other path the folder `serve` was given.
if (!publicDemo && isDashboard(location.pathname)) {
  createRoot(root).render(
    <StrictMode>
      <QueryClientProvider client={client}>
        <RunsContext.Provider value={new URLSearchParams(location.search).has("demo") ? demoRuns : liveRuns}>
          <Dashboard />
        </RunsContext.Provider>
      </QueryClientProvider>
    </StrictMode>,
  );
} else {
  const source = publicDemo ? publicDemoSource : await sourceFromUrl(location.search, location.pathname);
  if (publicDemo) {
    const { sessions } = await source.load();
    const result = sessions.findLast((s) => s.role === "replicate" && s.final === "replicated");
    useUi.setState({ selectedId: result?.id ?? null, theme: useUi.getState().theme ?? "dark" });
  }
  createRoot(root).render(
    <StrictMode>
      <QueryClientProvider client={client}>
        <SourceContext.Provider value={source}>
          <App />
          {import.meta.env.DEV && <DataToggle />}
        </SourceContext.Provider>
      </QueryClientProvider>
    </StrictMode>,
  );
}
