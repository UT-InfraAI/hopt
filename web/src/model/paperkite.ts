/** Scripted observations for Paperkite, a fictional TypeScript workspace agent.
 * All deltas are changes in weighted input cost. Lower is better. */
export interface Probe {
  subject: string;
  title: string;
  file: string;
  before: string;
  after: string;
  change: string;
  pairs: number;
  minutes: number;
  result:
    | { outcome: "failed"; why: string }
    | { outcome: "rejected"; step: number; why: string }
    | {
      outcome: "verified";
      delta: number;
      // Independent workloads, with their relative baseline costs.
      tests: [name: string, delta: number, weight: number][];
      holds: string;
      retry?: string;
    };
}

interface Round {
  focus: string;
  conclusion: string;
  probes: Probe[];
}

export const rounds: Round[] = [
  {
    focus: "Compare identical tasks after a reconnect",
    conclusion: "Tool order is stable now. A new connection still rewrites the capability list.",
    probes: [
      {
        subject: "System clock", title: "Move the clock out of the system prompt", file: "prompt/brief.ts",
        before: "system.push(clock.now())", after: "turn.push(clock.now())",
        change: "Move the timestamp to the current turn so the project brief stays identical across calls.",
        pairs: 10, minutes: 22,
        result: { outcome: "verified", delta: -34.2, tests: [["Long thread", -25.7, 4], ["Clock queries", 5.8, 1]], holds: "the task does not request a fresh timestamp on every step." },
      },
      {
        subject: "Tool order", title: "Preserve tool order across reconnects", file: "tools/registry.ts",
        before: "return Array.from(active.values())", after: "return sortById(Array.from(active.values()))",
        change: "Sort the active tools by ID after all plug-ins register. Keep the same order when a slow plug-in reconnects.",
        pairs: 12, minutes: 38,
        result: { outcome: "verified", delta: -46.8, tests: [["Slow plug-in", -31.6, 3], ["Reconnect", -12.2, 2]], holds: "the tool set stays the same." },
      },
      {
        subject: "Child registry", title: "Reuse a parent thread's tool registry", file: "threads/fork.ts",
        before: "const tools = registry.forChild(child)", after: "const tools = parent.tools",
        change: "Try sharing the parent registry across a fork.",
        pairs: 0, minutes: 8,
        result: { outcome: "failed", why: "The child thread has a different permission scope" },
      },
    ],
  },
  {
    focus: "Separate tool identity from session metadata",
    conclusion: "The capability list depends on permissions. A fork can share the brief, but needs its own tools.",
    probes: [
      {
        subject: "Clock reads", title: "Read the clock only on time-sensitive tasks", file: "prompt/brief.ts",
        before: "turn.push(clock.now())", after: "if (task.needsTime) turn.push(clock.now())",
        change: "Only attach a timestamp to tasks that request a clock reading. Leave the project brief untouched.",
        pairs: 24, minutes: 45,
        result: { outcome: "verified", delta: -12.7, tests: [["Scheduled tasks", -7.3, 2], ["File review", -16.5, 5]], holds: "a task declares when it needs the current time." },
      },
      {
        subject: "Capabilities", title: "Cache capabilities by tool name", file: "tools/describe.ts",
        before: "return describe(tool, session)", after: "return memo.get(tool.name, () => describe(tool, session))",
        change: "Reuse identical capability descriptions when the same tool reconnects.",
        pairs: 8, minutes: 16,
        result: { outcome: "verified", delta: -6.4, tests: [["Short tasks", 4.3, 3], ["Repeated calls", -2.1, 1]], holds: "" },
      },
      {
        subject: "Plug-in sort", title: "Sort plug-ins by installation time", file: "tools/register.ts",
        before: "return plugins", after: "return plugins.toSorted(byInstallTime)",
        change: "Test whether ordering plug-ins before registration also helps when the tool list is sorted.",
        pairs: 9, minutes: 11,
        result: { outcome: "rejected", why: "Paid replay showed no saving on restarts", step: 5 },
      },
    ],
  },
  {
    focus: "Find the safe boundary for a thread fork",
    conclusion: "Child threads can reuse instructions. The next cache miss starts inside the file preview.",
    probes: [
      {
        subject: "Branch context", title: "Group the clock and current branch together", file: "threads/context.ts",
        before: "return [clock, ...rules, branch]", after: "return [...rules, clock, branch]",
        change: "Move branch information and the clock after the fixed rules.",
        pairs: 16, minutes: 17,
        result: { outcome: "rejected", why: "Swapped-label rerun produced different timestamps", step: 2 },
      },
      {
        subject: "Forked thread", title: "Copy the stable prefix when a thread forks", file: "threads/fork.ts",
        before: "const prefix = render(child)", after: "const prefix = [...parent.rules, ...renderTools(child)]",
        change: "Copy just the immutable instructions. Resolve tool permissions again for the child thread.",
        pairs: 18, minutes: 59,
        result: { outcome: "verified", delta: -29.5, tests: [["Nested fork", -22.3, 5], ["Restricted child", -7.6, 3]], holds: "the child inherits the same project rules.", retry: "The first capture ended before the restricted child made a tool call." },
      },
    ],
  },
  {
    focus: "Trace the first changed block in tool results",
    conclusion: "Editing a file invalidates its preview. Rewriting every earlier preview made the next turn more expensive.",
    probes: [
      {
        subject: "File preview", title: "Reuse previews until the next file edit", file: "preview/text.ts",
        before: "return renderPreview(file)", after: "return previews.read(file.path, file.mtime)",
        change: "Reuse previews between reads and invalidate them whenever the file changes.",
        pairs: 22, minutes: 73,
        result: { outcome: "verified", delta: -16.1, tests: [["Repeated reads", -24.5, 4], ["Edit then read", 11.4, 2]], holds: "the same file is read several times between edits." },
      },
      {
        subject: "Folder digest", title: "Reuse the previous folder summary", file: "preview/folder.ts",
        before: "return summarize(folder)", after: "return summaries.forFolder(folder)",
        change: "Check the folder summary for repeated rendering.",
        pairs: 7, minutes: 55,
        result: { outcome: "rejected", why: "The baseline already reuses this summary", step: 0 },
      },
      {
        subject: "Image retries", title: "Keep image references stable on retries", file: "preview/image.ts",
        before: "const ref = nextId()", after: "const ref = digest(image.bytes)",
        change: "Address each image by content so retrying a read preserves its reference.",
        pairs: 13, minutes: 64,
        result: { outcome: "verified", delta: -9.8, tests: [["Retry after timeout", -8.4, 3], ["New image", -1.3, 1]], holds: "image bytes have not changed." },
      },
    ],
  },
  {
    focus: "Reopen the preview regression after an edit",
    conclusion: "Content hashes fixed the edit case. Switching folders still invalidates the prefix before any preview.",
    probes: [
      {
        subject: "Preview history", title: "Keep old previews when a file changes", file: "preview/history.ts",
        before: "history.replaceAll(path, preview)", after: "history.append({ path, digest, preview })",
        change: "Preserve the version seen by earlier tool calls. Append a fresh preview only when the content hash changes.",
        pairs: 32, minutes: 52,
        result: { outcome: "verified", delta: -20.3, tests: [["Edit then read", -14.6, 3], ["Undo edit", -5.8, 2], ["Repeated reads", -20.1, 1]], holds: "the conversation includes earlier file reads." },
      },
    ],
  },
  {
    focus: "Isolate the folder switch with no file reads",
    conclusion: "The active path appears in every tool description. Removing it entirely broke relative paths.",
    probes: [
      {
        subject: "Shared tree", title: "Reuse a subtask's workspace summary", file: "workspace/summary.ts",
        before: "return renderTree(root)", after: "return treeCache.read(root, version)",
        change: "Keep a versioned directory summary while subtasks share a workspace.",
        pairs: 12, minutes: 19,
        result: { outcome: "verified", delta: -17.4, tests: [["Read only", -19.7, 4], ["Frequent edits", 7.6, 3]], holds: "subtasks share a read-only workspace." },
      },
      {
        subject: "Relative paths", title: "Remove the workspace path from tool descriptions", file: "tools/catalog.ts",
        before: "return describe(tool, cwd)", after: "return describe(tool)",
        change: "Test whether relative tool arguments can rely on the worker's current directory.",
        pairs: 10, minutes: 33,
        result: { outcome: "rejected", why: "A relative file read resolved to the previous workspace", step: 3 },
      },
    ],
  },
  {
    focus: "Keep relative paths correct across switches",
    conclusion: "Pass the folder with the task. Exclude the stale search result and the subtask change that regressed on writes.",
    probes: [
      {
        subject: "Search reuse", title: "Pin the last search after a switch", file: "search/history.ts",
        before: "return lookup(root, query)", after: "return lookup(lastRoot, query)",
        change: "Check whether a previous search can be reused across sibling folders.",
        pairs: 0, minutes: 6,
        result: { outcome: "failed", why: "The two folders returned different matches for the same query" },
      },
      {
        subject: "Tool catalog", title: "Move the active folder out of tool definitions", file: "tools/catalog.ts",
        before: "return { tools: tools.map(t => describe(t, cwd)), task }",
        after: "return { tools: tools.map(describeStatic), task: { ...task, cwd } }",
        change: "Send the active folder once with the current task. The tool catalog stays stable, and relative paths still resolve against the right workspace.",
        pairs: 26, minutes: 40,
        result: { outcome: "verified", delta: -31.7, tests: [["Switching folders", -29.4, 5], ["Resuming a task", -12.6, 3], ["New workspace", -2.3, 2]], holds: "the same tools stay enabled across tasks." },
      },
      {
        subject: "First write", title: "Refresh the summary on the first write", file: "workspace/summary.ts",
        before: "treeCache.clear(root)", after: "treeCache.invalidate(root, changedPaths)",
        change: "Invalidate only the changed paths after a subtask writes to the workspace.",
        pairs: 15, minutes: 24,
        result: { outcome: "verified", delta: -5.6, tests: [["Single write", -10.3, 4], ["Bulk rename", 6.2, 2]], holds: "writes affect a small number of paths." },
      },
    ],
  },
];
