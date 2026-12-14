import type { EntryKind, Role, Status } from "./types";

export const ROLE_NAMES: Record<Role, string> = {
  explore: "Explore", select: "Select", execute: "Execute", host: "Verify", review: "Review", replicate: "Replicate", synthesize: "Synthesize",
};

export const COLUMN_NAMES: Record<Role, string> = {
  explore: "Researchers", select: "Selector", execute: "Executors", host: "Host verification",
  review: "Review", replicate: "Blind re-test", synthesize: "Synthesis",
};

export const STATUS_LABEL: Record<Exclude<Status, "hidden">, string> = {
  queued: "Waiting", running: "Running", waiting: "In line", done: "Done", failed: "Failed", verified: "Verified", rejected: "Rejected",
  unchecked: "Could not check", replicated: "Replicated", contested: "Contested", conditional: "Conditional", inconclusive: "Inconclusive",
  unmeasured: "Not measured", pending: "Pending",
};

/** The host's checks in the order it applies them (hopt/verification.py decide), as the server sends them. */
export const HOST_STEPS = [
  "Reproduced on the pinned tree",
  "Patch applies alone",
  "Swapped-label rerun matches",
  "Requests comparable and long enough",
  "Paid API cache replay",
  "Saving holds",
  "Independent review",
] as const;

export const ENTRY_NAMES: Record<EntryKind, string> = {
  task: "Task", text: "Assistant", shell: "Shell", read: "Read", grep: "Grep", edit: "Edit", write: "Write", host: "Host", final: "Final answer",
};

/** What each running role shows on its card; the host line follows its checks. */
export const ACTIVITY: Record<Role, readonly string[]> = {
  explore: ["Reading src/prompt/catalog.ts", "Tracing tool registration", "Driving the CLI against a mock provider",
    "Diffing captured requests 3 and 4", "Checking the rulebook for a known pattern", "Writing an observation"],
  select: ["Ranking open questions", "Reviewing earlier captures", "Checking dependencies between questions", "Choosing 3 for parallel executors"],
  execute: ["Reproducing on the pinned tree", "Capturing baseline requests", "Testing request assembly", "Running .hopt-repro/run.sh bug",
    "Applying the patch to a clean copy", "Running .hopt-repro/run.sh fixed", "Writing the PR draft"],
  host: ["Copying the package into a clean checkout", "Checking the patch in isolation", "Rerunning with labels swapped",
    "Replaying paired requests", "Computing breakeven"],
  review: ["Reading the patch", "Checking the captures against the claim", "Writing the verdict"],
  replicate: ["Applying the patch unchanged", "Building an unfavorable workload", "Capturing under long inputs", "Comparing with the original saving"],
  synthesize: ["Reading this round's records", "Linking evidence across variants", "Opening next questions"],
};

/** The name a card shows for its session: its own label, else its role's. */
export const nameOf = (s: { role: Role; label?: string }): string => s.label ?? ROLE_NAMES[s.role];
