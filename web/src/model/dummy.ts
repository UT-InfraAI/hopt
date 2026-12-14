import { HOST_STEPS } from "./labels";
import { rounds, type Probe } from "./paperkite";
import { transcriptFor } from "./transcripts";
import type { Edge, EvidenceRecord, Question, RecordType, Session, Snapshot, TranscriptEntry } from "./types";

export const pad2 = (n: number): string => String(n).padStart(2, "0");
type Scripted = Session & { end: number };
export interface DummyRun { snapshot: Snapshot; transcripts: Record<string, TranscriptEntry[]> }

const lenses = [
  { name: "knowledge", task: "Trace changes to the system prompt", finding: "The wall clock changes on every call, even when the task has no time constraint." },
  { name: "code", task: "Inspect plug-in registration order", finding: "The registry emits tool schemas in the order their connections finish." },
  { name: "execution", task: "Compare parent and child requests", finding: "Forking a thread rebuilds both the project brief and the tool registry." },
];

function questionFor({ title, pairs, result }: Probe): Question {
  const stop = result.outcome === "rejected" ? result.step : Infinity;
  const q: Question = {
    title, pairs, recordId: null, variantId: null, outcome: result.outcome,
    checks: HOST_STEPS.map((label, i) => ({ label, ok: i < stop ? true : i === stop ? false : null })),
  };
  if (result.outcome !== "verified") return { ...q, why: result.why };

  // Weight each condition by its baseline cost, not by the number of scenarios.
  const weight = result.tests.reduce((sum, [, , w]) => sum + w, 0);
  const delta = result.tests.reduce((sum, [, pct, w]) => sum + pct * w, 0) / weight;
  const savingPct = Math.round(delta * 10) / 10;
  const conditions = result.tests.map(([name, pct]) => ({ name, savingPct: pct }));
  const replication = savingPct >= 0 ? "contested" : conditions.some(c => c.savingPct > 0) ? "conditional" : "replicated";
  // A cache read costs one tenth of an uncached unit in the simulated price model.
  const read = 10 + pairs % 13;
  const write = 52 + pairs % 11;
  const miss = 100 - read - write;
  const shift = -result.delta / 0.9;
  return {
    ...q, savingPct: result.delta, replication, retest: { savingPct, conditions, holds: result.holds },
    mix: { before: { read, write, miss }, after: { read: read + shift * 0.1, write: write - shift, miss } },
  };
}

export function buildDummySnapshot(takenAt: number = Date.now()): Snapshot {
  return buildDummyRun(takenAt).snapshot;
}

export function buildDummyRun(takenAt: number = Date.now(), mode: "running" | "finished" = "running"): DummyRun {
  const finished = mode === "finished";
  const plan = finished ? rounds : rounds.slice(0, 4);
  const sessions: Scripted[] = [];
  const edges: Edge[] = [];
  const records: EvidenceRecord[] = [];
  const ready: Scripted[] = [];

  function add(s: Omit<Scripted, "produced" | "read" | "open" | "kind" | "usageUsd" | "apiUsd">, inputs: Scripted[], apiUsd = 0): Scripted {
    const kind = s.role === "host" ? "host" : "agent";
    const rate = kind === "host" ? 0.006 : s.role === "execute" ? 0.058 : 0.039;
    const minutes = s.attempts?.reduce((sum, a) => sum + (a.end! - a.start!), 0) ?? s.end - s.start;
    const usageUsd = Math.round(minutes * rate * 100) / 100;
    const session: Scripted = { ...s, kind, open: false, usageUsd, apiUsd, produced: [], read: [] };
    for (const input of inputs) edges.push({ id: `${input.id}->${s.id}`, source: input.id, target: s.id });
    sessions.push(session);
    return session;
  }
  function record(s: Scripted, type: RecordType, text: string): string {
    const id = `R${records.length + 1}`;
    records.push({ id, type, text, at: s.end, by: s.id });
    s.produced.push(id);
    return id;
  }

  let tail = lenses.map(({ name, task }, row) => add({
    id: `r01-explore-s${row + 1}`, round: 1, role: "explore", who: `${name} lens`, row,
    text: task, question: null, start: 0, end: [19, 34, 27][row]!, final: "done",
  }, []));
  const questions = plan.map(r => r.probes.map(questionFor));
  for (const s of [...tail].sort((a, b) => a.end - b.end)) {
    record(s, "observation", lenses[s.row]!.finding);
    const q = questions[0]![s.row]!;
    q.recordId = record(s, "question", q.title);
  }

  plan.forEach(({ probes, focus, conclusion }, i) => {
    const round = i + 1;
    const prefix = `r${pad2(round)}`;
    const executor = i % 2 ? "B" : "A";
    const selector = i % 2 ? "A" : "B";
    const center = (probes.length - 1) / 2;
    const start = Math.max(...tail.map(s => s.end)) + 0.6;
    const choice = add({
      id: `${prefix}-select-${selector}`, round, role: "select", who: `Investigator ${selector}`, row: center,
      text: focus, question: null, start, end: start + 2.1 + probes.length * 1.3, final: "done",
    }, tail);
    choice.read = tail.flatMap(s => s.produced);

    // Executors work in parallel. The controller collects the batch before it
    // verifies submissions one at a time, including a blind re-test when eligible.
    const batch = probes.map((probe, row) => {
      const q = questions[i]![row]!;
      const slot = executor + (row + 1);
      const begin = choice.end + 0.5 + row * 0.23;
      const run = add({
        id: `${prefix}-execute-${slot}`, round, role: "execute", who: `Executor ${slot}`, row,
        text: probe.subject, question: q, start: begin, end: begin + probe.minutes,
        final: q.outcome === "failed" ? "failed" : "done",
      }, [choice]);
      run.read = [q.recordId!];
      return { run, probe, q, slot };
    });
    for (const { run, probe, q } of [...batch].sort((a, b) => a.run.end - b.run.end)) {
      if (run.final === "failed") record(run, "failure", q.why!);
      else {
        record(run, "observation", `Captured ${q.pairs} pairs for ${probe.file}`);
        q.variantId = record(run, "variant", probe.change);
      }
    }
    let cursor = Math.max(...batch.map(b => b.run.end));
    const ends = batch.map(({ run, probe, q, slot }) => {
      const result = probe.result;
      if (result.outcome === "failed") return run;
      const paid = result.outcome === "verified" || result.step >= 4;
      const duration = paid ? 1.7 + probe.pairs * 0.28 : 0.7 + result.step * 0.51;
      const host = add({
        id: `${prefix}-verify-${slot}`, round, role: "host", who: "Host check", row: run.row, question: q,
        text: q.why ?? `Replayed ${probe.pairs} request pairs`,
        start: cursor + 0.32, end: cursor + 0.32 + duration, final: result.outcome,
      }, [run], paid ? probe.pairs * 0.014 : 0);
      host.read = [q.variantId!];
      cursor = host.end;
      record(host, "observation", result.outcome === "verified"
        ? `${q.variantId} changed weighted input cost by ${result.delta}% across ${probe.pairs} pairs.` : q.why!);
      if (result.outcome !== "verified") return host;

      const begin = cursor + 0.47;
      const end = begin + probe.pairs * 0.55 + result.tests.length * 2.9 + (result.retry ? 14 : 0);
      const rep = add({
        id: `${prefix}-replicate-${slot}`, round, role: "replicate", who: "Blind", row: run.row, question: q,
        start: begin, end, final: q.replication!,
        text: result.tests.map(([name]) => name).join(" · "),
        attempts: result.retry ? [
          { variantId: q.variantId!, status: "inconclusive", why: result.retry, start: begin, end: begin + 9 },
          { variantId: q.variantId!, status: "verified", why: "", start: begin + 14, end },
        ] : undefined,
      }, [host], 0.045 + result.tests.length * 0.061 + probe.pairs * 0.004);
      host.replicaId = rep.id;
      rep.read = [q.variantId!];
      cursor = end;
      record(rep, "observation", `${q.variantId} was ${rep.final}. ${q.retest!.conditions.map(c => `${c.name} ${c.savingPct}%`).join(", ")}.`);
      if (rep.final === "replicated") ready.push(rep);
      return rep;
    });

    const synth = add({
      id: `${prefix}-synthesize-${executor}`, round, role: "synthesize", who: `Investigator ${executor}`, row: center,
      text: conclusion, question: null, start: cursor + 0.6, end: cursor + 3.4 + 1.6 * ends.length, final: "done",
    }, ends);
    synth.read = ends.flatMap(s => s.produced);
    record(synth, "hypothesis", conclusion);
    for (const q of questions[i + 1] ?? []) q.recordId = record(synth, "question", q.title);
    tail = [synth];
  });

  if (finished) {
    const start = tail[0]!.end + 1.2;
    const submit = add({
      id: "production", role: "synthesize", label: "Submit", who: "Production", round: plan.length,
      text: `Packaged ${ready.length} verified changes`, row: tail[0]!.row + 1, question: null,
      start, end: start + 13.8, final: "done",
    }, tail);
    submit.read = ready.flatMap(s => s.produced);
  }
  const live = sessions.find(s => s.id === "r04-execute-B1")!;
  const snapshot: Snapshot = {
    run: {
      target: "Paperkite", repoUrl: "", commit: "",
      agentModel: "Workspace agent", agentRoute: "Paperkite", replayModels: ["Small", "Large"], maxRounds: 8, maxHours: 24, apiCapUsd: 10,
      why: finished ? "The remaining changes failed verification or regressed on the independent workload." : undefined,
    },
    sessions, edges, records, takenAt, done: finished, demo: true,
    now: finished ? sessions.at(-1)!.end : live.start + 52,
  };
  const transcripts = Object.fromEntries(sessions.map(s => [s.id, transcriptFor(s, records)]));
  for (const s of sessions) {
    s.activityLog = transcripts[s.id]!.slice(1, -1).map(e => ({ at: e.at, text: e.arg || e.text }));
  }
  return { snapshot, transcripts };
}
