import { nameOf } from "./labels";
import { rounds } from "./paperkite";
import type { EntryKind, EvidenceRecord, Session, TranscriptEntry } from "./types";

type Step = readonly [EntryKind, string, string?];
const list = (records: EvidenceRecord[]) => records.map(r => `${r.id}  ${r.text}`).join("\n");

function stepsFor(s: Session, records: EvidenceRecord[]): Step[] {
  const q = s.question;
  const read = records.filter(r => s.read.includes(r.id));
  const written = records.filter(r => r.by === s.id);
  const round = rounds[s.round - 1]!;
  const probe = round.probes[s.row];
  const pairs = q?.pairs ?? 0;
  const scenario = `round-${s.round}-case-${s.row + 1}`;

  if (s.label === "Submit") return [
    ["read", "confirmed.json", list(read)],
    ["shell", "npm run check:submissions", `${read.length} patches passed the host check and the blind re-test`],
    ["write", "production/submission.json", JSON.stringify({ evidence: s.read }, null, 2)],
  ];

  switch (s.role) {
    case "explore": {
      const source = round.probes[s.row]!;
      return [
        ["text", s.text],
        ["read", `src/${source.file}`, source.before],
        ["shell", `npm run capture -- --lens ${s.who.split(" ")[0]} --offline`, "Captured the same task twice in a clean workspace."],
        ["shell", "python3 -m hopt.prefix captures", list(written.filter(r => r.type === "observation"))],
      ];
    }
    case "select": {
      const questions = read.filter(r => r.type === "question");
      return [
        ["read", "open-questions.json", list(read)],
        ["text", round.focus],
        ["write", "dispatch.json", JSON.stringify({ choices: questions.map(r => r.id) }, null, 2)],
      ];
    }
    case "execute": {
      if (!probe) throw new Error("No scenario for " + s.id);
      const path = `src/${probe.file}`;
      const steps: Step[] = [
        ["read", path, probe.before],
        ["text", probe.change],
      ];
      if (s.final === "failed") return [...steps, ["shell", `npm run reproduce -- ${scenario}`, q?.why ?? "Could not reproduce"]];
      return [...steps,
        ["shell", `npm run capture -- --scenario ${scenario} --baseline`, `Captured ${pairs} baseline requests`],
        ["edit", path, `- ${probe.before}\n+ ${probe.after}`],
        ["shell", `npm test -- ${probe.file.replace(".ts", ".test.ts")}`, `${4 + s.round + s.row * 3} passed, 0 failed`],
        ["shell", `npm run capture -- --scenario ${scenario} --patched`, `Captured ${pairs} patched requests`],
        ["write", "submission/summary.md", `${q?.title}\n\n${pairs} pairs ready for host verification.`],
      ];
    }
    case "host": {
      const detail = [
        "The baseline reproduced the prefix change.", "Patch applied to a clean tree.",
        `${pairs} of ${pairs} request pairs match after swapping the labels.`, "The two runs cover the same workload.",
        `Replayed ${pairs} pairs for $${s.apiUsd.toFixed(2)}`,
        `Weighted input cost: 100.0 → ${(100 + (q?.savingPct ?? 0)).toFixed(1)}`, "Ready for a blind re-test.",
      ];
      return (q?.checks ?? []).filter(c => c.ok !== null).map((check, i) =>
        ["host", check.label, check.ok ? detail[i] : q?.why ?? "Failed"]);
    }
    case "replicate": {
      const retest = q?.retest;
      if (!retest) throw new Error("No independent workload for " + s.id);
      const results = retest.conditions.map(c => `${c.name}: ${c.savingPct > 0 ? "+" : ""}${c.savingPct.toFixed(1)}%`).join("\n");
      const steps: Step[] = [
        ["shell", "git apply --check patch.diff && git apply patch.diff", `Applied ${q.variantId} to a clean tree`],
        ["write", "retest/plan.json", JSON.stringify({ conditions: retest.conditions.map(c => c.name) }, null, 2)],
      ];
      if (s.attempts) steps.push(["shell", "npm run capture -- --blind", s.attempts[0]!.why]);
      return [...steps,
        ["shell", `npm run capture -- --blind --scenario ${scenario}${s.attempts ? " --wait-for-child" : ""}`, "Baseline and patched requests captured"],
        ["shell", "python3 -m hopt.measure retest/pairs", `Weighted input change\n${results}\nOverall: ${retest.savingPct.toFixed(1)}%`],
        ["text", retest.holds ? `The saving holds when ${retest.holds}` : "The increase on short tasks outweighed the saving on repeated calls."],
      ];
    }
    case "synthesize":
      return [
        ["read", "round-results.json", list(read)],
        ["text", round.conclusion],
        ["write", "findings.md", list(written)],
      ];
    case "review":
      return [["text", "Check the proposed patch and the paired requests against the claim."]];
  }
}

export function transcriptFor(s: Session, records: EvidenceRecord[]): TranscriptEntry[] {
  let state = [...s.id].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7);
  const random = (): number => (state = (state * 16807) % 2147483647) / 2147483647;
  const steps = stepsFor(s, records);
  const end = s.end ?? s.start;
  const task: TranscriptEntry = {
    kind: "task", at: s.start, head: s.kind === "host" ? "Host verification started" : "Task", arg: "", output: "", usage: null,
    text: `${nameOf(s)} · ${s.who}\n${s.question?.title ?? (s.role === "synthesize" ? "Review the evidence from this round" : s.text)}`,
  };
  const weights = steps.map(([kind]) => (kind === "shell" ? 3 : 1) * (0.5 + random()));
  const total = weights.reduce((a, b) => a + b);
  let elapsed = 0;
  const body = steps.map(([kind, main, output], i): TranscriptEntry => {
    const share = weights[i]! / total;
    elapsed += share;
    // The first three entries belong to the failed capture, the rest to the retry.
    const attempt = s.attempts?.[i < 3 ? 0 : 1];
    const at = attempt
      ? attempt.start! + (attempt.end! - attempt.start!) * (i % 3 + 1) / 3
      : s.start + (end - s.start) * elapsed * 0.96;
    return {
      kind, at, head: kind, arg: kind === "text" ? "" : main, text: kind === "text" ? main : "", output: output ?? "",
      usage: s.kind === "agent" ? {
        input: `${(1 + random() * 7).toFixed(1)}k`, output: Math.round(75 + random() * 390),
        cacheRead: `${(6 + elapsed * 42 + random() * 5).toFixed(1)}k`, costUsd: (s.usageUsd * share).toFixed(4),
      } : null,
    };
  });
  const final: TranscriptEntry = {
    kind: "final", at: end, head: s.kind === "host" ? "Decision" : "Final answer", arg: "", text: "", usage: null,
    output: JSON.stringify({
      status: s.final, records: s.produced,
      weighted_input_change_pct: s.role === "replicate" ? s.question?.retest?.savingPct : s.kind === "host" ? s.question?.savingPct : undefined,
      reason: s.final === "rejected" || s.final === "failed" ? s.question?.why : undefined,
    }, null, 2),
  };
  return [task, ...body, final];
}
