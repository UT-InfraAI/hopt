import { useCoarseT, useSnap } from "../data/context";
import { useSnapshot, useSource } from "../data/useSnapshot";
import { formatMinutes, pausedSentence, totalsAt, usd } from "../model/derive";
import { useClock } from "../state/clock";
import { useUi } from "../state/ui";
import { Logo } from "./Logo";

function Status({ done, live, failing, why, stopped, paused }: { done: boolean; live: boolean; failing: boolean; why?: string; stopped: boolean;
  paused?: { until: number; reason: string } | null }) {
  if (failing) return <span className="live lost" title="The last refresh failed; showing the last snapshot"><i />Reconnecting</span>;
  if (stopped && live) return <span className="live lost" title={why}><i />Stopped</span>;
  if (done && live) return <span className="live" title={why}><i />Finished</span>;
  if (paused && live) return <span className="live paused" title={pausedSentence(paused)}><i />Paused</span>;
  return <span className={`live${live ? " on" : ""}`}><i />{live ? "Live" : "Replay"}</span>;
}

export function TopBar() {
  const snap = useSnap();
  const t = useCoarseT();
  const live = useClock((c) => c.mode === "live");
  const failing = useSnapshot().isRefetchError;
  const toggleTheme = useUi((u) => u.toggleTheme);
  const { backHref: back, live: liveSource } = useSource();
  const totals = totalsAt(snap, t);
  const { run } = snap;
  const started = snap.sessions.some((s) => t >= s.start);
  const over = run.apiCapUsd !== null && totals.apiUsd > run.apiCapUsd;
  return (
    <header className="topbar">
      {back && (
        <a className="iconbtn backbtn" href={back} aria-label="All runs" title="All runs">
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M10 3.5L5.5 8l4.5 4.5" />
          </svg>
        </a>
      )}
      <div className="brand"><Logo /></div>
      <div className="target">
        <b>{run.target}</b>
        {run.repoUrl
          ? <a className="mono" href={run.repoUrl} target="_blank" rel="noopener noreferrer">{run.repoUrl.replace("https://", "")}{run.commit ? ` @ ${run.commit}` : ""}</a>
          : (snap.demo || run.commit) && <span className="mono">{snap.demo ? "TypeScript · Simulated workspace" : run.commit}</span>}
      </div>
      <div className="stats">
        <div className="stat"><small>Round</small><span>{started ? (run.maxRounds ? `${totals.round} of ${run.maxRounds}` : totals.round) : "Not started"}</span></div>
        <div className="stat"><small>Time</small><span>{formatMinutes(t)}{run.maxHours ? ` of ${run.maxHours}h` : ""}</span></div>
        <div className="stat hide-sm" title={snap.spend?.agentUnknown ? "Some sessions were interrupted and their exact cost is unknown; this is the reported part." : undefined}>
          <small>Agent usage</small><span>{usd(totals.agentUsd)}{snap.spend?.agentUnknown ? "+" : ""}</span>
        </div>
        <div className={`stat hide-sm${over ? " over" : ""}`} title="Where it went is in the panel, under “Where the paid budget went”.">
          <small>Paid measurement{over ? ", over its cap" : ""}</small>
          <span>{usd(totals.apiUsd)}{run.apiCapUsd !== null && ` of ${usd(run.apiCapUsd)}`}</span>
          {run.apiCapUsd !== null && <div className="meter"><i style={{ width: `${Math.min(100, (totals.apiUsd / run.apiCapUsd) * 100)}%` }} /></div>}
        </div>
        {!liveSource
          ? <span className="live" title="Simulated sessions, results, and costs. No API calls.">Demo</span>
          : <Status done={snap.done} live={live} failing={failing} why={run.why} stopped={Boolean(run.phase?.failed || snap.stopped)} paused={snap.done ? null : run.paused} />}
        <button className="iconbtn" aria-label="Switch light or dark theme" onClick={() => toggleTheme(matchMedia("(prefers-color-scheme: dark)").matches)}>
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
            <circle cx="8" cy="8" r="5.5" /><path d="M8 2.5a5.5 5.5 0 0 1 0 11z" fill="currentColor" />
          </svg>
        </button>
      </div>
    </header>
  );
}
