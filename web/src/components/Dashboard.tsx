import { useEffect, useMemo, useState } from "react";
import { useNow, useRuns, useRunsSource } from "../data/runs";
import { cheaper, formatMinutes, headline, usd } from "../model/derive";
import { armLabels, fleetOf, matches, readyAcross, startedAgo, summarize, type RunFilter, type RunState, type RunSummary } from "../model/runs";
import { useUi } from "../state/ui";
import { Chip } from "./Chip";
import { Equalizer, RoleIcon } from "./icons";
import { Logo } from "./Logo";

const STATE_LABEL: Record<RunState, string> = { setup: "Setting up", live: "Live", paused: "Paused", finished: "Finished", stopped: "Stopped", error: "Unreadable" };
const STATE_CLASS: Record<RunState, string> = { setup: "on", live: "on", paused: "paused", finished: "", stopped: "lost", error: "lost" };
const FILTERS: [RunFilter, string][] = [["all", "All"], ["live", "Running"], ["finished", "Finished"], ["stopped", "Stopped"]];
const SHOWN_RUNNING = 3;

function useTheme(): void {
  const theme = useUi((u) => u.theme);
  useEffect(() => {
    if (theme) document.documentElement.dataset.theme = theme;
    else delete document.documentElement.dataset.theme;
  }, [theme]);
}

function ThemeButton() {
  const toggleTheme = useUi((u) => u.toggleTheme);
  return (
    <button className="iconbtn" aria-label="Switch light or dark theme" onClick={() => toggleTheme(matchMedia("(prefers-color-scheme: dark)").matches)}>
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
        <circle cx="8" cy="8" r="5.5" /><path d="M8 2.5a5.5 5.5 0 0 1 0 11z" fill="currentColor" />
      </svg>
    </button>
  );
}

/** A labelled value with an optional meter against its cap; over the cap it turns hot. */
function Gauge({ label, value, share, over }: { label: string; value: string; share?: number | null; over?: boolean }) {
  return (
    <div className={`gauge${over ? " over" : ""}`}>
      <small>{label}</small>
      <span>{value}</span>
      {share != null && <div className="meter"><i style={{ width: `${Math.min(100, Math.max(0, share * 100))}%` }} /></div>}
    </div>
  );
}

function RunCard({ r, href, nowMs, arm }: { r: RunSummary; href: string; nowMs: number; arm?: string }) {
  const apiOver = r.apiCapUsd !== null && r.apiUsd > r.apiCapUsd;
  const saving = r.best == null ? null : Math.round(-r.best * 10) / 10;
  const repo = r.repoUrl.replace("https://", "");
  return (
    <a className={`runcard st-${r.state}${r.ready ? " ready" : ""}`} href={href}>
      {r.ready > 0 && <span className="readytag">{r.ready} ready</span>}
      <div className="rc-top">
        <div className="rc-name">
          <b>{r.target}{arm && <span className="armtag">{arm}</span>}</b>
          {repo && <span className="mono">{repo}{r.commit ? ` @ ${r.commit}` : ""}</span>}
        </div>
        <span className={`live ${STATE_CLASS[r.state]}`}><i />{STATE_LABEL[r.state]}</span>
      </div>
      <p className="nowline"><i className={`tone-${r.tone}`} /><span>{r.sentence}</span></p>
      <div className="rc-gauges">
        {r.kind === "stage" ? <Gauge label="Runs as" value="One plain agent session" /> : <Gauge label="Round" value={r.round ? (r.maxRounds ? `${r.round} of ${r.maxRounds}` : String(r.round)) : "Not started"}
          share={r.maxRounds ? r.round / r.maxRounds : null} />}
        <Gauge label="Time" value={`${formatMinutes(r.minutes)}${r.maxHours ? ` of ${r.maxHours}h` : ""}`}
          share={r.maxHours ? r.minutes / (r.maxHours * 60) : null} />
        <Gauge label={apiOver ? "Paid, over its cap" : "Paid measurement"} over={apiOver}
          value={`${usd(r.apiUsd)}${r.apiCapUsd !== null ? ` of ${usd(r.apiCapUsd)}` : ""}`}
          share={r.apiCapUsd ? r.apiUsd / r.apiCapUsd : null} />
        <Gauge label="Agent usage" value={`${usd(r.agentUsd)}${r.agentUnknown ? "+" : ""}`} />
      </div>
      {r.kind === "stage" ? (
        <div className="rc-results">
          <div className={`rc-best${r.findings ? "" : " no"}`}>
            <b>{r.findings ?? "–"}</b>
            <small>{r.findings == null ? "no findings handed in yet" : `${r.findings === 1 ? "finding" : "findings"} handed in`}</small>
          </div>
          <p className="rc-note">Not checked by HOpt: this is the plain agent the loop is compared with.</p>
        </div>
      ) : (
      <div className="rc-results">
        <div className={`rc-best${r.bestReady ? "" : " no"}`} title="Weighted input cost of the same workload, measured on the paid API">
          <b>{saving === null ? "–" : `${Math.abs(saving).toFixed(1)}%`}</b>
          <small>{saving === null ? "no saving measured yet" : `${saving > 0 ? "cheaper input" : saving < 0 ? "more expensive input" : "no change in input cost"}${r.bestReady ? "" : ", not yet re-tested"}`}</small>
        </div>
        <dl className="rc-counts">
          <div><dt>Ready</dt><dd className={r.ready ? "good" : ""}>{r.ready}</dd></div>
          <div><dt>Verified</dt><dd>{r.verified}</dd></div>
          <div><dt>Rejected</dt><dd className={r.rejected ? "bad" : ""}>{r.rejected}</dd></div>
          <div><dt>Other</dt><dd>{r.other}</dd></div>
        </dl>
      </div>
      )}
      {r.running.length > 0 && (
        <ul className="rc-running">
          {r.running.slice(0, SHOWN_RUNNING).map((s) => (
            <li key={s.id}>
              <RoleIcon role={s.role} />
              <span className="rt"><b>{headline(s.title, 70)}</b>{s.activity && <span className="ra"><Equalizer /><span>{s.activity}</span></span>}</span>
            </li>
          ))}
          {r.running.length > SHOWN_RUNNING && <li className="more-run">and {r.running.length - SHOWN_RUNNING} more working</li>}
        </ul>
      )}
      <div className="rc-foot"><span>Started {startedAgo(r.startedAt, nowMs)}</span><span className="mono">{r.id}</span></div>
    </a>
  );
}

export function Dashboard() {
  useTheme();
  const source = useRunsSource();
  const { data, error, isRefetchError } = useRuns();
  const nowMs = useNow();
  const [filter, setFilter] = useState<RunFilter>("all");
  const runs = useMemo(() => (data ?? []).map((item) => summarize(item, nowMs)), [data, nowMs]);
  const fleet = fleetOf(runs);
  const wins = readyAcross(runs);
  const arms = armLabels(runs);
  const shown = runs.filter((r) => matches(r, filter));
  const href = (id: string): string => `/runs/${encodeURIComponent(id)}${source.linkSuffix}`;

  useEffect(() => {
    document.title = fleet.live ? `${fleet.live} running - HOpt runs` : "HOpt runs";
  }, [fleet.live]);

  if (error && !data) {
    return (
      <div className="loading"><div>
        <p>Could not load the runs: {error.message}</p>
        <p className="sub">Serve them with <code className="mono">python3 -m hopt.web dashboard</code>, or open <a href="/runs?demo">the demo runs</a>.</p>
      </div></div>
    );
  }
  if (!data) return <div className="loading">Loading the runs…</div>;

  return (
    <div className="dash">
      <header className="topbar">
        <div className="brand"><Logo /></div>
        <div className="target">
          <b>Runs</b>
          <span className="mono">{runs.length} {runs.length === 1 ? "run" : "runs"}{source.live ? "" : " · Simulated data"}</span>
        </div>
        <div className="stats">
          <div className="stat"><small>Running</small><span>{fleet.live} {fleet.live === 1 ? "run" : "runs"}{fleet.sessions ? `, ${fleet.sessions} sessions` : ""}</span></div>
          <div className="stat"><small>Ready changes</small><span className={fleet.ready ? "good" : ""}>{fleet.ready}</span></div>
          <div className="stat hide-sm"><small>Agent usage</small><span>{usd(fleet.agentUsd)}{fleet.agentUnknown ? "+" : ""}</span></div>
          <div className="stat hide-sm"><small>Paid measurement</small><span>{usd(fleet.apiUsd)}</span></div>
          {isRefetchError
            ? <span className="live lost" title="The last refresh failed; showing the last list"><i />Reconnecting</span>
            : <span className={`live${source.live && fleet.live ? " on" : ""}`}><i />{source.live ? (fleet.live ? "Live" : "Idle") : "Demo"}</span>}
          <ThemeButton />
        </div>
      </header>
      <main className="board">
        {wins.length > 0 && (
          <section className="fleetwins" aria-label="Ready changes across runs">
            <h2>Ready across runs <small>checked by the host and confirmed by a blind re-test</small></h2>
            <div className="fw-grid">
              {wins.map((v) => (
                <a key={`${v.runId}:${v.hostId}`} className="win" href={href(v.runId)} title="Weighted input cost of the same workload, measured on the paid API">
                  <span className="wn"><b>{v.savingPct == null ? "–" : `${Math.abs(Math.round(v.savingPct * 10) / 10).toFixed(1)}%`}</b>
                    <small>{v.savingPct == null ? "no saving measured" : v.savingPct < 0 ? "cheaper input" : v.savingPct > 0 ? "more expensive input" : "no change in input cost"}</small></span>
                  <span className="wt">{headline(v.title)}</span>
                  <span className="wm"><Chip status={v.replication} /><span>{v.target}{arms.has(v.runId) ? ` ${arms.get(v.runId)}` : ""}{v.retest != null ? ` · Re-test: ${cheaper(v.retest)}` : ""}</span></span>
                </a>
              ))}
            </div>
          </section>
        )}
        <div className="boardbar">
          <h2>All runs</h2>
          <div className="seg" role="group" aria-label="Show runs">
            {FILTERS.map(([value, label]) => (
              <button key={value} aria-pressed={filter === value} onClick={() => setFilter(value)}>
                {label} <span>{runs.filter((r) => matches(r, value)).length}</span>
              </button>
            ))}
          </div>
        </div>
        {shown.length
          ? <div className="runs">{shown.map((r) => <RunCard key={r.id} r={r} href={href(r.id)} nowMs={nowMs} arm={arms.get(r.id)} />)}</div>
          : <div className="noruns">
              {runs.length
                ? "No runs match this filter."
                : <>No runs yet. Start one with <code className="mono">hopt watch owner/repo</code>; it shows up here as it sets up.</>}
            </div>}
      </main>
    </div>
  );
}
