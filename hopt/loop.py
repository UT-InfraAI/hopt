"""Investigation loop: investigate -> execute -> record evidence -> synthesize -> choose the next investigation.

Two logical investigators, A and B, rotate roles. Round 1 starts with an independent pass by each, or, with
`explore` in investigation.json, with independent Researcher sessions whose findings go through
hopt.verification when a key is given. In each round, a Selector picks open questions and Executors
run the selected experiments. With `explore`, new variants go through the same host verification as
Researcher findings. The legacy mode uses its own cross-review and measurement. Synthesis can add or
reopen questions. Host code enforces budgets and prerequisites and runs provider measurements.

Usage:
  python3 -m hopt.loop init DIR --harness H --repo PATH --language L --goal TEXT [--seed RUN_DIR[=HARNESS]]...
                                [--explore-sessions K]
  python3 -m hopt.loop run DIR --rounds N [--anthropic-key-file PATH] [--budget USD] [--model M]
  python3 -m hopt.loop status DIR"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from hopt import (attention, deps, events, executor, measure, meter, pairs, patch_identity, records, registry, repro,
                  vanilla, verification)
from hopt import upstream as upstream_check
from hopt import ingestion_journal as journal
from hopt.measure import breakeven  # noqa: F401  (kept for callers of loop.breakeven)
from hopt.agents import AgentProcessError, agent_options, ask, session_cost, tree_cost
from hopt.prompts import BOOLEAN, PINNED_ONLY, STRING, array, obj

READ_TIMEOUT = 1200
RULEBOOK = Path(__file__).resolve().parent.parent / "knowledge" / "rulebook.json"
ACTIONS = ("inspect", "scenario", "variant", "measure")
# v1 defaults: executing sessions with the measure command and the harness-neutral instruction, no starting material.
FOCUS = {  # each Researcher's starting point; all also get the harness-neutral entry-point instruction
    "knowledge": "Start from the rulebook and the evidence from other harnesses: for each mechanism or recorded defect, "
                 "check whether this harness has the same weakness, then drive the harness to confirm or rule it out.",
    "code": "Start from the code: trace how each request is assembled (system prompt, tools, history, attachments, "
            "helper calls) and list where its bytes can change between requests; then drive the harness to confirm the "
            "suspicious places.",
    "execution": "Start by running the harness: drive each entry point, capture the requests it sends, and compare "
                 "consecutive requests for prefix changes; then read the code behind each difference.",
}
EXPLORE_DEFAULTS = {"sessions": 3, "parallel": 3, "assets": "none", "measure_tool": True, "instruction": "default",
                    "executors": 3, "replicate": True, "research_usd": 3.0,
                    "attention": False,  # a shared registry of where each Researcher looks (hopt.attention)
                    # lenses: one entry per Researcher; null makes all sessions alike (the all-plain comparison arm)
                    "lenses": [{"focus": "knowledge", "assets": "both"}, {"focus": "code"}, {"focus": "execution"}]}
REFS = array(STRING)
RECORD_REFS = executor.RECORD_REFS

ACTION = obj(kind={"type": "string", "enum": list(ACTIONS)}, goal=STRING, rationale=STRING, target=STRING,
             rule_conditions=REFS, consumed=RECORD_REFS)
INVESTIGATE_SCHEMA = obj(
    hypotheses=array(obj(claim=STRING, evidence=REFS, rule_ids=REFS, open_questions=REFS, consumed=RECORD_REFS)),
    actions=array(ACTION), consumed=RECORD_REFS, decision_changed=STRING)
LEVEL = {"type": "string", "enum": ["high", "medium", "low"]}
JUDGMENT = obj(live={"type": "string", "enum": ["yes", "no", "unclear"]},
               intended={"type": "string", "enum": ["no", "possibly", "yes"]},
               reach={"type": "string", "enum": ["default", "opt-in", "unclear", "unreachable"]}, note=STRING)
# The Selector's reading of the host's upstream check (hopt.upstream): items are "#123" from the host's list only.
UPSTREAM_JUDGMENT = obj(covered={"type": "string", "enum": ["yes", "no", "unchecked"]}, items=REFS, why=STRING,
                        exception=STRING)
KEYWORDS_SCHEMA = obj(candidates=array(obj(id=STRING, queries=REFS)))
SELECT_SCHEMA = obj(ranking=array(obj(id=STRING, impact=LEVEL, likelihood=LEVEL, cost=LEVEL, upstream=UPSTREAM_JUDGMENT,
                                      judgment=JUDGMENT, depends_on=REFS, why=STRING)),
                    choices=REFS, why=STRING, consumed=RECORD_REFS, decision_changed=STRING, done=BOOLEAN)
EXECUTE_SCHEMA = executor.SCHEMA  # the one Executor role; it also builds the experiment package VERIFY checks
REVIEW_SCHEMA = obj(verdict={"type": "string", "enum": ["supported", "not supported", "needs evidence"]},
                    why=STRING, issues=REFS, consumed=RECORD_REFS, decision_changed=STRING)
SYNTHESIZE_SCHEMA = obj(connections=array(obj(records=REFS, insight=STRING, prediction=STRING, test=STRING,
                                              consumed=RECORD_REFS)), actions=array(ACTION),
                        reopen=REFS, consumed=RECORD_REFS, decision_changed=STRING, done=BOOLEAN, why=STRING)

COMMON = """You are investigator {who} in a two-investigator loop. The loop looks for prompt-cache inefficiencies
and optimizations in the harness {harness}. Its repository is at {repo}.
Goal: {goal}

Rulebook. These are general mechanisms. Their preconditions, counterexamples and minimal_validation say what
must be checked before a change is accepted:
{rules}

Evidence records so far. Record ids are stable, and you can read the files they name:
{digest}

Ground every claim in a record id, a repository file:line, or a capture. A record marked "from <harness>" comes
from another harness: check that its preconditions hold here before you rely on it. A superseded record is no
longer valid. Each hypothesis, observation, connection and action has its own consumed list: only the record
ids that item rests on, not everything you read. The top-level consumed lists what the whole assignment used.
In decision_changed, name the records that changed your choice and say what they changed, or write "none".
"""

INVESTIGATE = """Task: investigate the target on your own. Propose hypotheses, each with its mechanism and evidence,
and up to 3 next actions. The action kinds are:
- inspect: read code only, with no execution.
- scenario: run the harness's real request-building code in the sandbox and capture the requests it sends.
- variant: implement a design change, then capture the baseline and the variant on the same workload.
- measure: replay an existing variant's captures against the provider. Set target to the variant's record id.
For each action, list the rule conditions it checks (for example, minimal_validation items)."""

SELECT = """Task: you are the Selector. Rank every open question below, best first, then choose the top {n} to execute this
round, in parallel. You decide priority only; the Executors run the experiments.
Rank by impact (how many users and how much repeated input it affects on default settings), likelihood (how well
the evidence supports the hypothesis: a claim a Researcher reproduced is likelier than one read from code), and cost
(how expensive the experiment is). Prefer questions that resolve an OBLIGATION, test a rule condition nobody has
checked, or discriminate between competing hypotheses. {upstream}
Judge each question from the code before ranking it: is the code live (not dead or behind a removed flag), is the
behavior intended by the maintainers (comments, docs, PR history), and is it reachable on default settings? Record
this in judgment. Use the judgment only to lower a question's rank, never to drop it: only evidence from an execution
rejects a hypothesis. An intended-design conflict also lowers the odds that a fix is merged, so say so in note.
Set choices to the record ids of the top {n} questions, in rank order. They run at the same time, so pick experiments
that do not depend on each other's result. In each ranking entry, list in depends_on the open questions whose result
it needs first (for example, a fix whose effect only shows once another fix is in place); the host never runs a
question before its prerequisites. Or set done to true with empty choices when the goal is met or nothing
worthwhile remains.
Open questions:
{options}"""
UPSTREAM = """
Upstream check. The host searched the issues and pull requests of {slug} that were created before the pinned commit
({cutoff}) with the keywords given for each candidate; its results are below, and you cannot search yourself. For
each candidate set upstream.covered to "yes" when an item listed below, under any candidate or among those closed in
earlier rounds, describes the same mechanism (the same cause in the same code path, whether or not a fix is merged)
and name those items in upstream.items (for example "#123"); to "no" when none does; to "unchecked" when the host
says its check could not run. Give the reason in upstream.why. Judge every candidate that has items: one you leave
unjudged, or call covered without naming a listed item, is held.
The host does not dispatch a covered candidate: it is closed as already tracked upstream and the next candidate of
your ranking runs in its place, so do not choose it. The one exception is evidence in the records that the upstream
fix is wrong or incomplete: name that evidence (record ids or file:line) in upstream.exception and the candidate may
run; leave upstream.exception empty otherwise. A candidate whose check could not run is held this round.
{results}{earlier}
"""
NO_UPSTREAM = ('No upstream repository is known; set upstream.covered to "unchecked" and leave its items, why and '
               'exception empty.')
KEYWORDS = """You are investigator {who} in a loop that looks for prompt-cache inefficiencies in the harness {harness}.
Its repository is at {repo}.
Before the Selector ranks the open questions below, the host checks the upstream repository {slug} for an issue or
pull request, created before the pinned commit, that already covers each of them. You cannot search upstream
yourself: give the host the keywords.
Task: for each question give up to {queries} search queries of 2 to 5 plain words each: the words an upstream issue or
PR about the same mechanism would most likely contain, such as the name of the feature, function, file, option or
prompt part involved and the symptom (for example: goal reminder cache breakpoint). The search matches every word of
a query, so prefer few distinctive words and vary the wording between queries. No qualifiers, quotes or operators.
You may read the repository to find the right names. Return every question id exactly once.
Questions:
{options}
"""

EXECUTE_TASK = """Task: you are the Executor. Carry out this action. The repository is mounted at /work in the
sandbox container `{container}`.
Action {qid} ({kind}): {goal}
Rationale: {rationale}
{parent}
Start from the evidence the records above cite (a Researcher's reproduction, captures, logs). For a variant, the
experiment package you leave is what host code checks and measures and a separate reviewer judges; nobody captures
it again."""

EXECUTE_INSPECT = """Task: carry out this inspection by reading code only. Do not edit anything.
Action {qid} ({kind}): {goal}
Rationale: {rationale}
Report observations with file:line. Set reproduced to "not applicable", variant.made to false, captures to "none"
with empty lists, package fields empty, and failure.class to "none" unless the inspection refutes a record. Then use
counterexample or unreached-trigger and set failure.about to that record's id."""

REVIEW = """Task: review the execution below, which proposes variant {vid}. You did not run it. Check two things:
whether the test assertion and the captured requests show what its summary claims, and whether the comparison
isolates the variant (same workload, same request count, nothing else changed). Captures and drivers are in
{folder}.
Execution result:
{result}"""

SYNTHESIZE = """Task: synthesize. Read the accumulated evidence: findings, experiments, measurements, reviews and
counterexamples, across records and harnesses. Each connection is a new hypothesis: in records, the evidence it rests
on; in insight, the explanation; in prediction, something it implies that nobody has checked yet and that could turn
out false (for example, a condition outside where a change was shown to work, or a shared mechanism in another code
path); in test, the experiment that would confirm or refute it. Restating a confirmed result is a summary, not a
hypothesis. Propose up to 3 actions, one per test worth running, including new directions, not only re-checks of
known conditions. If new evidence bears on a rejected or failed branch, reopen it by record id. Set done when the
goal is met or no worthwhile action remains."""


def _json(path, default):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else default


STATE_DEFAULTS = {"round": 0, "executed": [], "ingested": [], "spent_usd": 0.0,
                  "agent_cost_usd": 0.0, "done": False, "why": ""}


class State(dict):
    def __init__(self, value, expected):
        super().__init__(value)
        self.expected = expected


def _snapshot(inv, include_notes=False):
    inv = Path(inv)
    if (inv / '.ingestion').exists():
        return journal.Journal(inv).snapshot(include_notes=include_notes)
    # Reading historical evidence must not migrate or modify it.
    raw = (inv / 'records.jsonl').read_bytes() if (inv / 'records.jsonl').exists() else b''
    state = (inv / 'state.json').read_bytes() if (inv / 'state.json').exists() else None
    notes = {p.relative_to(inv).as_posix():p.read_bytes() for p in (inv / 'assignments').glob('*/assignment.json')} if include_notes else {}
    return {'records_bytes': raw, 'state_bytes': state, 'notes':notes,
            'expected': {'records_sha256': journal.digest(raw),
                         'state_sha256': journal.digest(state) if state is not None else None}}


def _state(view):
    if view['state_bytes'] is None and view['records_bytes']:
        raise journal.Conflict('missing state for existing evidence; costs are unknown')
    if view['state_bytes'] is not None:
        journal.state_value(view['state_bytes'])
    return State({**STATE_DEFAULTS, "ingested": [], "executed": [], **(journal.decode(view['state_bytes']) if view['state_bytes'] is not None else {})},
                 view['expected'])


def load_state(inv):
    return _state(_snapshot(inv))


def save_state(inv, state):
    """Compare-and-swap a state loaded through the recovery barrier."""
    if not isinstance(state, State):
        raise journal.Conflict('save_state requires the State returned by load_state; do not discard its snapshot')
    inv = Path(inv)
    if not (inv / '.ingestion').exists() and any((inv / x).exists() for x in ('state.json', 'records.jsonl')):
        raise journal.Conflict('legacy investigation needs explicit reconciliation before mutation')
    store = journal.Journal(inv)
    with store.locked():
        for pending in store.pending():
            store._publish(pending)
        raw = journal.read_file(journal.safe(store.root, 'state.json'))
        graph = journal.read_file(journal.safe(store.root, 'records.jsonl')) or b''
        if state.expected != {'records_sha256':journal.digest(graph),
                              'state_sha256':journal.digest(raw) if raw is not None else None}:
            raise journal.Conflict('stale state writer; recover and reload before mutating')
        journal.state_value(journal.encode(state))
        journal.atomic_write(store.root / 'state.json', journal.encode(state))
        state.expected = {'records_sha256':journal.digest(graph), 'state_sha256':journal.digest(journal.encode(state))}


class IngestionBatch:
    """Only explicit local effects; never runs an agent or provider during recovery."""
    def __init__(self, inv, store, view):
        self.source_root = Path(inv).absolute()
        self.inv, self.store = Path(inv).resolve(), store
        self.graph = records.Batch(view['records_bytes'])
        self.state, self.expected = _state(view), view['expected']
        self.notes, self.inputs = {}, {}

    def bind(self, path):
        path = Path(path).absolute()
        if path.is_relative_to(self.source_root):
            path = self.inv / path.relative_to(self.source_root)
        root = next((r for r in sorted(self.store.input_roots, key=lambda r:len(r.parts), reverse=True)
                     if path.is_relative_to(r)), None)
        if root is None:
            raise journal.Conflict(f'input root not authorized: {path}')
        name = path.relative_to(root).as_posix()
        raw = journal.read_file(journal.safe(root, name))
        if raw is None:
            raise journal.Conflict(f'missing input: {path}')
        value = journal.digest(raw)
        if (root, name) in self.inputs and self.inputs[(root, name)] != value:
            raise journal.Conflict('input changed during planning')
        self.inputs[(root, name)] = value
        return raw

    def bind_folder(self, folder):
        folder = Path(folder)
        # Bind actual inputs, not output notes or temporary files from another writer.
        for name in ('result.json', 'failed.json', 'usage.json', 'session.json', 'process.json', 'patch.diff', 'meter.jsonl'):
            if (folder / name).exists():
                self.bind(folder / name)
        for capture in sorted((folder / 'requests').glob('*.json')):
            self.bind(capture)
        if (folder / 'format-repair').exists():
            self.bind_folder(folder / 'format-repair')

    def note(self, path, value):
        name = Path(path).absolute().relative_to(self.source_root).as_posix()
        self.notes[name] = journal.encode(value)


def _once(inv, key, build, *, usage_folder=None, agent_amount=None, api_amount=0, api_source=None, inputs=(), input_roots=()):
    """Plan a pure batch once; replay of a prepared batch never calls build."""
    inv = Path(inv)
    if not (inv / '.ingestion').exists() and any((inv / x).exists() for x in ('state.json', 'records.jsonl')):
        raise journal.Conflict('legacy investigation needs explicit reconciliation before ingestion')
    store = journal.Journal(inv, input_roots=input_roots)
    view = store.snapshot()
    batch = IngestionBatch(inv, store, view)
    batch.graph.operation_key = key
    folder = Path(usage_folder) if usage_folder is not None else inv / 'assignments' / key
    batch.bind_folder(folder)
    usage_key = None
    if agent_amount is None:
        total = _usage(folder, required=True)
        usage_key = str(folder.resolve())
        previous = batch.state.get('assignment_costs', {}).get(usage_key, 0)
        if total < previous:
            raise journal.Conflict('assignment usage decreased')
        amount = round(total - previous, 6)
    else:
        amount = agent_amount
    journal.money(amount); journal.money(api_amount)
    api_key = str(Path(api_source).resolve()) if api_source is not None else None
    if api_key is not None:
        if meter.spent(Path(api_source)) != api_amount:
            raise journal.Conflict('research API usage changed before planning')
        api_total = api_amount
        api_previous = batch.state.get('research_costs', {}).get(api_key, 0)
        if api_total < api_previous:
            raise journal.Conflict('research API usage decreased')
        api_amount = round(api_total - api_previous, 6)
    if key in batch.state['ingested']:
        if not (store.location(key) / 'prepared.json').exists():
            raise journal.Conflict('legacy marker without prepared evidence')
        if (usage_key is not None and amount) or (api_key is not None and api_amount):
            token = 'usage-adjustment:' + journal.digest(journal.encode(
                [usage_key, total if usage_key else None, api_key, api_total if api_key else None]))
            def charge(b):
                if usage_key is not None:
                    if b.state.get('assignment_costs', {}).get(usage_key, 0) != previous:
                        raise journal.Conflict('assignment usage changed during planning')
                    b.state.setdefault('assignment_costs', {})[usage_key] = total
                if api_key is not None:
                    if b.state.get('research_costs', {}).get(api_key, 0) != api_previous:
                        raise journal.Conflict('research API usage changed during planning')
                    b.state.setdefault('research_costs', {})[api_key] = api_total
            _once(inv, token, charge, usage_folder=folder, agent_amount=amount, api_amount=api_amount)
        return None
    if usage_key is not None:
        batch.state.setdefault('assignment_costs', {})[usage_key] = total
    if api_key is not None:
        batch.state.setdefault('research_costs', {})[api_key] = api_total
    if (inv / 'investigation.json').exists():
        batch.bind(inv / 'investigation.json')
    for path in inputs:
        batch.bind(path)
    result = build(batch)
    batch.state['agent_cost_usd'] = round(batch.state['agent_cost_usd'] + amount, 6)
    batch.state['spent_usd'] = round(batch.state['spent_usd'] + api_amount, 6)
    batch.state['ingested'].append(key)
    store.prepare(key, bytes(batch.graph.tail), journal.encode(batch.state),
                  expected=batch.expected, charges={'agent_cost_usd':amount, 'spent_usd':api_amount},
                  notes=batch.notes, inputs=[(r,n,h) for (r,n),h in batch.inputs.items()])
    store.commit(key)
    return result


def init(inv, harness, repo, language, goal, seeds=(), rulebook=RULEBOOK, explore=None):
    """Publish configuration only together with the complete seed graph and state."""
    inv = Path(inv); inv.mkdir(parents=True, exist_ok=True)
    conf = {"harness": harness, "repo": str(Path(repo).resolve()), "language": language, "goal": goal,
            "rulebook": str(rulebook)}
    if explore is not None:
        conf['explore'] = {**EXPLORE_DEFAULTS, **explore}
    seeds = list(seeds)
    conf['seed_sources'] = [[str(Path(path).resolve()),source] for path,source in seeds]
    if (inv / 'investigation.json').exists() and not (inv / '.ingestion').exists():
        raise journal.Conflict('legacy initialization cannot be silently resumed')
    if (inv / '.ingestion').exists():
        journal.Journal(inv).recover()
        existing = _json(inv / 'investigation.json', None)
        if existing is not None:
            if existing != conf:
                raise journal.Conflict('initialization configuration changed')
            journal.Journal(inv).commit('initialize')
            return
    def build(batch):
        for run_dir, source in seeds:
            root = Path(run_dir).resolve()
            for name in ('single+deep/candidates.json','single/candidates.json','verify.json','repro.json','measure.json'):
                if (root / name).exists():
                    batch.bind(root / name)
            for row in _json(root / 'repro.json', []):
                patch = root / row['folder'] / 'patch.diff'
                if patch.exists():
                    batch.bind(patch)
            records.seed(batch.graph, root, source, origin=None if source == harness else source)
        batch.note(inv / 'investigation.json', conf)
    _once(inv, 'initialize', build, agent_amount=0, input_roots=[Path(r).resolve() for r,_ in seeds])


def _recs(inv):
    return records.load(Path(inv) / 'records.jsonl')


def ingest_packet_rows(inv, packet, findings):
    """Adapter for three_arm.ingest_packet; no discovery, seed or treatment changes."""
    packet = Path(packet).resolve()
    def build(batch):
        saved = journal.decode(batch.bind(packet / 'discovery.json'))['findings']
        bound = [{**f, 'source_id':f'finding-{i}'} for i,f in enumerate(saved, 1)]
        if findings != bound:
            raise journal.Conflict('packet findings changed before ingestion planning')
        for f in bound:
            hyp = records.append(batch.graph, 'hypothesis', {'summary':f['title'] + '. ' + f['mechanism'],
                'evidence':f['evidence'], 'source_id':f['source_id'], 'measurement':f['measurement'], 'reach':f['reach']},
                scope={'run':str(packet)})
            records.append(batch.graph, 'question', {'summary':'Reproduce and complete a PR-ready change for: ' + f['title'],
                'action':'variant', 'rationale':f['mechanism'], 'target':hyp['id'], 'rule_conditions':[]},
                links={'about':[hyp['id']]}, scope={'run':str(packet)})
    return _once(inv, 'paired-packet', build, agent_amount=0,
                 inputs=[packet / 'discovery.json'], input_roots=[packet])


def _rules(conf):
    keep = ("id", "name", "preconditions", "constraints", "counterexamples", "minimal_validation")
    path = Path(conf.get("rulebook") or RULEBOOK)
    rules = vanilla.rulebook_for(path, conf["harness"] if conf.get("agent") else None)["rules"]
    return json.dumps([{k: r.get(k) for k in keep} for r in rules], ensure_ascii=False)


def _prompt(conf, who, task, digest):
    return COMMON.format(who=who, harness=conf["harness"], repo=conf["repo"], goal=conf["goal"],
                         rules=_rules(conf), digest=digest) + "\n" + task + "\n" + conf.get("production_contract", "")


def _read_dirs(inv, recs):
    dirs = {str(Path(inv).resolve())} | {r["scope"]["run"] for r in recs if r["scope"].get("run")}
    # Findings cite the original diagnostic workspace; snapshots alone do not rewrite those paths.
    dirs.update(meta["workspace"] for path in (Path(inv) / "assignments").glob("r01-explore-*/run.json")
                if (meta := _json(path, {})).get("workspace"))
    conf = _json(Path(inv) / "investigation.json", {})
    if conf.get("continuation_packet"):
        dirs.add(conf["continuation_packet"])
    return sorted(d for d in dirs if Path(d).is_dir())


def _valid(ids, recs):
    known = {r["id"] for r in recs}
    return [i for i in ids if i in known]


def _folder(inv, r, kind, who):
    name = f"r{r:02d}-{kind}-{who}"
    return name, Path(inv) / "assignments" / name


def _read_only(inv, conf, name, folder, prompt, schema, binaries, model, tools=None, allowed=None):
    events.emit("progress", stage="loop", item=name)
    cli, options = agent_options(model)
    readable = [conf["repo"], *_read_dirs(inv, _recs(inv))]
    return ask(cli, prompt, schema, folder, conf["repo"], READ_TIMEOUT, binaries=binaries,
               add_dirs=readable, **options, tools=tools, allowed=allowed)


def _upstream(conf):
    """The GitHub owner/repo of the target, from its origin remote; None when it has none."""
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", vanilla.entry_for(conf["repo"])["url"])
    return match.group(1) if match else None


def _note(batch, folder, name, kind, who, r, result, question=None):
    batch.note(Path(folder) / 'assignment.json',
               {"name": name, "kind": kind, "who": who, "round": r, "question": question,
                "consumed": result.get("consumed", []), "decision_changed": result.get("decision_changed", "")})


def _add_actions(path, actions, r, name, recs):
    for a in actions:
        target = a.get("target") or ""
        records.append(path, "question", {"summary": a["goal"], "action": a["kind"], "rationale": a["rationale"],
                                          "target": target, "rule_conditions": a["rule_conditions"]},
                       round=r, assignment=name,
                       links={"consumed": _valid(a["consumed"], recs), "about": _valid([target], recs)})


def _ingest_investigation(inv, name, folder, who, r, result, batch):
    path, recs = batch.graph, records.load(batch.graph)
    for h in result["hypotheses"]:
        records.append(path, "hypothesis", {"summary": h["claim"], "evidence": h["evidence"], "rule_ids": h["rule_ids"],
                                            "open_questions": h["open_questions"]},
                       round=r, assignment=name, links={"consumed": _valid(h.get("consumed", []), recs)})
    _add_actions(path, result["actions"], r, name, recs)
    _note(batch, folder, name, "investigate", who, r, result)


def _open_questions(inv, measurable):
    view = _snapshot(inv)
    recs, state = records.load(records.Batch(view['records_bytes'])), _state(view)
    v1 = bool(_json(Path(inv) / "investigation.json", {}).get("explore"))
    gone = set(state["executed"]) | set(records.superseded(recs)) | set(state.get("upstream_excluded", []))
    rejected = {i for r in recs if r["body"].get("verdict") == "not supported" for i in r["links"].get("about", [])}
    variants = {r["id"]: r for r in recs if r["type"] == "variant"}

    def ok(q):
        if q["body"].get("action") != "measure":
            return True
        target = variants.get(q["body"].get("target"))
        if target is None:
            return False
        ready = target["body"].get("requests") or (v1 and target["body"].get("patch"))
        return measurable and bool(ready) and target["id"] not in rejected

    return [q for q in recs if q["type"] == "question" and q["id"] not in gone and ok(q)]


def _stage_parent(repo, target, reuse=False):
    """Copy a parent variant's patch and drivers into the sandbox's work folder so the executor can build on them.
    reuse: the action re-tests that same change, staged as variant.diff, instead of building on it."""
    if not target or target["type"] != "variant":
        return ""
    work = Path(repo) / repro.WORK
    patch = Path(target["body"].get("patch") or "")
    if reuse and patch.is_file():
        shutil.copy(patch, work / "variant.diff")
        return (f"This action re-tests the change of variant {target['id']}, /work/{repro.WORK}/variant.diff: apply it "
                "exactly as the variant and do not edit it; the baseline is the tree without it.")
    notes = []
    patch = Path(target["body"].get("patch") or "")
    if patch.is_file():
        shutil.copy(patch, work / "parent.diff")
        notes.append(f"The parent variant {target['id']} is at /work/{repro.WORK}/parent.diff. "
                     f"Apply it with git apply to build on it.")
    drivers = patch.parent / "work" if patch.name else None
    if drivers and drivers.is_dir():
        shutil.copytree(drivers, work / "parent-work", dirs_exist_ok=True)
        notes.append(f"Its drivers are in /work/{repro.WORK}/parent-work/.")
    return " ".join(notes)


def _ingest_execution(inv, name, folder, who, r, question, result, batch):
    path, recs = batch.graph, records.load(batch.graph)
    qid, consumed = question["id"], _valid(result["consumed"], recs)
    try:
        for arm in ("bug", "fixed"):
            for capture in measure.captures(Path(folder) / "requests", arm):
                if not isinstance(json.loads(capture.read_text()), dict):
                    raise ValueError(f"{capture.name}: expected a JSON request object")
    except (OSError, ValueError) as error:
        result = {**result, "reproduced": "blocked", "variant": {**result["variant"], "made": False},
                  "captures": {**result["captures"], "bug_requests": [], "fixed_requests": []},
                  "failure": {"class": "infrastructure", "summary": f"Invalid capture package: {error}", "about": qid}}
    for o in result["observations"]:
        records.append(path, "observation", {"summary": o["summary"], "files": o["files"]},
                       round=r, assignment=name, links={"about": [qid], "consumed": _valid(o.get("consumed", []), recs)})
    reproduced = result.get("reproduced")
    if reproduced in ("yes", "no", "blocked"):
        records.append(path, "observation", {
            "summary": f"Reproduction {reproduced}: {question['body']['summary']}", "reproduced": reproduced,
            "package": result.get("package") or {}}, round=r, assignment=name,
            links={"about": _valid([question["body"].get("target", "")], recs) or [qid]})
    if reproduced in ("no", "blocked"):  # the Executor may not test a change on a claim that did not hold
        result = {**result, "variant": {**result["variant"], "made": False}}
    caps, requests = result["captures"], Path(folder) / "requests"
    if caps["bug_requests"]:
        check = repro.prefix_check(requests, caps["wire_format"])
        records.append(path, "observation", {
            "summary": f"Captured {len(caps['bug_requests'])} baseline and {len(caps['fixed_requests'])} variant requests",
            "requests": str(requests), "wire_format": caps["wire_format"],
            "prefix_check": (check or {}).get("verdict")}, round=r, assignment=name, links={"about": [qid]})
    made = None
    target = next((x for x in recs if x["id"] == question["body"].get("target")), None)
    reuse = question["body"].get("reuse_patch", False)
    stacked = target["id"] if target and target["type"] == "variant" and not reuse \
        and Path(target["body"].get("patch") or "").is_file() else None
    if result["variant"]["made"]:
        made = records.append(path, "variant", {
            "summary": result["variant"]["summary"], "patch": str(Path(folder) / "patch.diff"),
            "requests": str(requests) if caps["bug_requests"] else "", "wire_format": caps["wire_format"],
            **({"stacked_on": stacked} if stacked else {}), **({"retest_of": target["id"]} if reuse and target else {})},
            round=r, assignment=name,
            links={"parent": _valid([result["variant"]["parent"]], recs) or [qid], "consumed": consumed})
    failure = result["failure"]
    if failure["class"] != "none":
        about = _valid([failure["about"]], recs) or ([made["id"]] if made else [qid])
        records.append(path, "failure", {"summary": failure["summary"], "class": failure["class"]},
                       round=r, assignment=name, links={"about": about, "consumed": consumed})
    if reproduced != "blocked":  # an environment failure is not an answer: the question stays open
        if qid not in batch.state["executed"]:
            batch.state["executed"].append(qid)
    _note(batch, folder, name, "execute", who, r, result, qid)
    return made


def _executors(conf):
    """How many Executors run at once: v1 runs several, each in its own checkout; the legacy loop runs one."""
    return max(1, int(conf["explore"].get("executors", EXPLORE_DEFAULTS["executors"]))) if conf.get("explore") else 1


def _tag(inv, conf):
    """A container tag unique to this investigation, so two investigations of one harness never remove each other's
    containers."""
    suffix = hashlib.sha256(str(Path(inv).resolve()).encode()).hexdigest()[:12]
    return f"{conf['harness']}-{Path(inv).name}-{suffix}"


def _slot_repo(inv, conf, slot):
    """A fresh private checkout for one Executor run (a clone of the main checkout, sharing its dependencies), so
    concurrent changes never collide and no build output of an earlier run leaks into the next baseline."""
    return deps.clone(conf["repo"], Path(inv) / "executors" / f"x{slot}" / Path(conf["repo"]).name, fresh=True)


def _run_execution(inv, conf, r, who, question, binaries, model, repo=None, tag=None):
    """The agent part of an execution, safe to run in parallel: it writes only its own assignment folder and its own
    checkout. Returns (name, folder, result, error)."""
    name, folder = _folder(inv, r, "execute", who)
    recs = _recs(inv)
    body = question["body"]
    repo = repo or conf["repo"]
    fields = {"qid": question["id"], "kind": body["action"], "goal": body["summary"], "rationale": body["rationale"]}
    try:
        if body["action"] == "inspect":
            result = _read_only(inv, conf, name, folder, _prompt(conf, who, EXECUTE_INSPECT.format(**fields),
                                                                 records.digest(recs, 60)),
                                EXECUTE_SCHEMA, binaries, model)
        else:
            target = next((x for x in recs if x["id"] == body.get("target")), None)
            staged = {}

            def stage(work):
                staged["parent"] = _stage_parent(repo, target, reuse=body.get("reuse_patch", False))

            def task(container):
                return _prompt(conf, who, EXECUTE_TASK.format(container=container, parent=staged.get("parent", ""),
                                                              **fields), records.digest(recs, 60))
            result = executor.run(repo, conf["harness"], conf["language"], folder, task, binaries, model,
                                  add_dirs=_read_dirs(inv, recs), stage=stage, tag=tag or conf["harness"], item=name)
    except (AgentProcessError, ValueError, subprocess.TimeoutExpired) as error:
        return name, folder, None, error
    return name, folder, result, None


def _record_execution(inv, r, who, question, name, folder, result, error):
    """The bookkeeping part of an execution; always sequential."""
    if error is not None:
        _once(inv, f"{name}:failure", lambda batch: records.append(
            batch.graph, "failure", {"summary": str(error), "class": "infrastructure"},
            round=r, assignment=name, links={"about": [question["id"]]}), usage_folder=folder)
        return None, None
    made = {}
    _once(inv, name, lambda batch: made.setdefault("v", _ingest_execution(inv, name, folder, who, r, question, result, batch)))
    variant = made.get("v") or next((x for x in _recs(inv) if x["assignment"] == name and x["type"] == "variant"), None)
    return result, variant


def _execute(inv, conf, r, who, question, binaries, model):
    return _record_execution(inv, r, who, question, *_run_execution(inv, conf, r, who, question, binaries, model))


def _lineage(recs, question):
    """The records a question builds on: its target and about links, then each variant's or question's parents. Two
    questions whose lineages meet work on the same line of evidence and must not run in the same round."""
    by_id, seen = {r["id"]: r for r in recs}, set()
    todo = [question["body"].get("target") or "", *question["links"].get("about", [])]
    while todo:
        rid = todo.pop()
        if not rid or rid in seen or rid not in by_id:
            continue
        seen.add(rid)
        record = by_id[rid]
        todo += record["links"].get("parent", []) + (record["links"].get("about", []) if record["type"] == "question"
                                                     else [])
    return seen


def _dispatch(folder, recs, candidates, open_ids, ranking, n):
    """Pick at most n of the Selector's candidates to run at once, in rank order. A candidate waits when its lineage
    meets one already picked, or while a prerequisite the Selector named is still open; an open prerequisite is run in
    its place. The decision is saved, so a resumed round runs the same questions."""
    saved = Path(folder) / "dispatch.json"
    by_id = {r["id"]: r for r in recs} | open_ids
    if saved.exists():
        return [by_id[i] for i in json.loads(saved.read_text())["run"] if i in by_id]
    needs = {item["id"]: [p for p in item.get("depends_on", []) if p in open_ids] for item in ranking}
    picked, lines, postponed = [], set(), []

    def fits(question):
        return not (_lineage(recs, question) & lines) and question["id"] not in {q["id"] for q in picked}

    def take(question):
        picked.append(question)
        lines.update(_lineage(recs, question))

    for question in candidates:
        if question["id"] in {q["id"] for q in picked}:  # already run in place of a question that needs it
            continue
        if len(picked) >= n:
            postponed.append({"id": question["id"], "reason": "no free Executor"})
            continue
        prerequisites = [open_ids[p] for p in needs.get(question["id"], []) if p != question["id"]]
        if prerequisites:
            for prerequisite in prerequisites:
                if len(picked) < n and fits(prerequisite) and not needs.get(prerequisite["id"]):
                    take(prerequisite)
            postponed.append({"id": question["id"], "reason": "waits for " + ", ".join(p["id"] for p in prerequisites)})
        elif fits(question):
            take(question)
        else:
            postponed.append({"id": question["id"], "reason": "same line of evidence as a question already running"})
    if not picked and candidates:  # a dependency cycle or an all-conflicting choice: run the top one rather than stall
        take(candidates[0])
    Path(folder).mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps({"run": [q["id"] for q in picked], "postponed": postponed}, indent=1) + "\n")
    return picked


def _execute_many(inv, conf, r, who, questions, binaries, model):
    """Run up to _executors(conf) Executors at once, each in its own checkout and container; record in order."""
    if len(questions) == 1 and _executors(conf) == 1:
        return [(questions[0], *_execute(inv, conf, r, who, questions[0], binaries, model))]

    def one(slot_question):
        slot, question = slot_question
        try:
            slot_repo = _slot_repo(inv, conf, slot)
        except (OSError, subprocess.SubprocessError) as error:
            name, folder = _folder(inv, r, "execute", f"{who}{slot}")
            return name, folder, None, error
        return _run_execution(inv, conf, r, f"{who}{slot}", question, binaries, model,
                              repo=slot_repo, tag=f"{_tag(inv, conf)}-x{slot}")
    with ThreadPoolExecutor(max_workers=len(questions)) as pool:
        runs = list(pool.map(one, enumerate(questions, 1)))
    return [(question, *_record_execution(inv, r, f"{who}{slot}", question, *run))
            for (slot, question), run in zip(enumerate(questions, 1), runs)]


def _instruction(spec, lens=None):
    value = spec.get("instruction", "default")
    base = vanilla.NEUTRAL if value == "default" else None if value == "none" else value
    focus = FOCUS.get((lens or {}).get("focus"))
    return "\n".join(part for part in (base, focus) if part) or None


def _lenses(spec):
    """One lens per Researcher session: its starting material (assets) and starting point (focus)."""
    lenses = spec.get("lenses")
    if not lenses:
        return [{"assets": spec["assets"]}] * spec["sessions"]
    return [{"assets": spec["assets"], **lenses[i % len(lenses)]} for i in range(spec["sessions"])]


def _ingest_session(inv, name, folder, batch=None):
    """A session's findings become hypotheses; a finding it did not fix becomes a variant question."""
    if batch is None:
        return _once(inv, name, lambda b: _ingest_session(inv, name, folder, b), agent_amount=0)
    path = batch.graph
    result = _json(Path(folder) / "result.json", None)
    if result is None:
        error = _json(Path(folder) / "failed.json", {}).get("error", "no result")
        records.append(path, "failure", {"summary": f"explore session failed: {error}", "class": "infrastructure"},
                       round=1, assignment=name)
        return
    for i, f in enumerate(result["findings"], 1):
        hyp = records.append(path, "hypothesis", {
            "summary": f"{f['title']}. {f['mechanism']}", "evidence": f["evidence"], "finding": i,
            "fixed": f.get("fixed", False), "reproduced": f["reproduced"],
            "own_saving_pct": f.get("measured_saving_percent"),
            "measurement": f["measurement"], "diagnostics": f.get("diagnostics", ""), "reach": f["reach"],
            "patch": str(Path(folder) / "patch.diff")},
            round=1, assignment=name)
        if not f.get("fixed", False):
            records.append(path, "question", {
                "summary": f"Reproduce, then test a fix for: {f['title']}", "action": "variant",
                "rationale": f"{name} reported it without a fix. {f['mechanism']}", "target": hyp["id"],
                "rule_conditions": []}, round=1, assignment=name, links={"about": [hyp["id"]]})
    _note(batch, folder, name, "explore", name, 1, {"consumed": [], "decision_changed": ""})


def _usage(folder, required=False):
    usage = _json(Path(folder) / "usage.json", {})
    if usage or any((Path(folder) / name).exists() for name in ("session.json", "process.json")):
        amount = session_cost(folder)
    elif required:
        from hopt.production import UnknownUsage
        raise UnknownUsage(f"Missing agent usage: {folder}")
    else:
        amount = 0
    journal.money(amount)
    adapter = Path(folder) / "format-repair"
    return amount + (_usage(adapter, required=True) if any((adapter / name).exists()
                     for name in ("usage.json", "session.json", "process.json")) else 0)


def _verification_cost(inv, once, where, report):
    """Publish cumulative usage deltas atomically, including interrupted review usage."""
    from hopt.production import ProductionStop
    measured = (report or {}).get('measurement')
    charges = []
    if measured:
        if measured.get('cost_usd') is None:
            raise ProductionStop(f'unknown measurement cost: {where}')
        charges.append(('measure', 'spent_usd', measured['cost_usd'], None))
    if (report or {}).get('partial_cost_usd'):  # replays that left no measurement, summed by verification
        charges.append(('replay-partial', 'spent_usd', report['partial_cost_usd'], None))
    for stage in ('execute', 'review'):
        folder = Path(where) / stage
        if any((folder / name).exists() for name in ('usage.json', 'session.json', 'process.json')):
            charges.append((stage, 'agent_cost_usd', _usage(folder, required=True), folder))
    for stage, field, amount, folder in charges:
        journal.money(amount)
        state = load_state(inv)
        marker = f'{once}:cost-{stage}'
        accounted = state.get('verification_costs', {})
        if marker in state['ingested'] and marker not in accounted:
            raise ProductionStop(f'legacy verification cost needs reconciliation: {marker}')
        previous = accounted.get(marker, 0)
        if amount < previous:
            raise ProductionStop(f'verification cost decreased; reconcile before continuing: {marker}')
        if marker in accounted and amount == previous:
            continue
        delta = round(amount - previous, 6)
        token = marker + ':' + journal.digest(journal.encode(amount))[:16]
        def build(batch, marker=marker, amount=amount, previous=previous, stage=stage):
            if folder is not None and _usage(folder, required=True) != amount:
                raise journal.Conflict('verification usage changed before planning')
            if folder is None and report_path.exists():
                saved = _json(report_path, {})
                saved_amount = (saved.get('partial_cost_usd') if stage == 'replay-partial'
                                else (saved.get('measurement') or {}).get('cost_usd'))
                if saved_amount != amount:
                    raise journal.Conflict('verification measurement changed before planning')
            if batch.state.get('verification_costs', {}).get(marker, 0) != previous:
                raise journal.Conflict('cumulative charge changed during planning')
            batch.state.setdefault('verification_costs', {})[marker] = amount
        report_path = Path(where) / 'report.json'
        _once(inv, token, build, usage_folder=folder,
              agent_amount=delta if field == 'agent_cost_usd' else 0,
              api_amount=delta if field == 'spent_usd' else 0,
              inputs=[report_path] if folder is None and report_path.exists() else [])


REPLICATION_ATTEMPTS = 2


def replication_outcome(report):
    """replicated (and no condition loses), conditional (a net saving, but a loss under some condition), contested
    (no saving, or the claim did not reproduce), not run (infrastructure, or captures the replay cannot measure),
    inconclusive (the replicator slipped: an edited patch, a short or incomparable package, no adverse condition, an
    unconvinced review), or pending."""
    if report["status"] == "verified":
        return "conditional" if verification.losing_conditions(report.get("measurement")) else "replicated"
    if report["status"] in ("prepared", "measured"):
        return "pending"
    return {"saving": "contested", "reproduction": "contested", "infrastructure": "not run",
            "unmeasurable": "not run"}.get(report["reason_kind"], "inconclusive")


UNJUDGED = ("unmeasurable", "infrastructure")  # the check could not run: no verdict, no follow-up question


def _verify_record(inv, conf, name, subject, finding, verify, out, index, at_round, key, budget, kind="verify"):
    """Run verify(out, index) once, account its stages, and record the verdict. A verified package becomes a verified
    variant; a review that needs evidence becomes the question it names. kind "replication" records whether an
    independent replication of a verified variant held (replicated) or not (contested) instead."""
    path, where = Path(inv) / "records.jsonl", Path(out) / f"{index:02d}"
    once = f"{name}:verify-{index:02d}"
    cached = _json(where / "report.json", None)
    if once in load_state(inv)["ingested"]:
        return cached
    _verification_cost(inv, once, where, cached)
    needs_replay = cached is None or cached["status"] == "prepared"
    # shortcut: checked between verifications; use per-call reservations before promising a hard API ceiling.
    if key is not None and load_state(inv)["spent_usd"] >= budget and needs_replay:
        return None
    report = None
    try:
        report = verify(out, index)
    finally:
        _verification_cost(inv, once, where, report or _json(where / "report.json", None))

    def ingest(batch):
        path = batch.graph
        measured = report.get("measurement") or {}
        outcome = replication_outcome(report)
        unjudged = report["status"] == "rejected" and report["reason_kind"] in UNJUDGED
        kinds = verification.loss_kinds(measured) if kind == "replication" else {}
        removable = [c for c, k in kinds.items() if k != "write_premium"]  # the write premium is the fix's price
        label = (f"REPLICATION {outcome}" if kind == "replication"
                 else f"VERIFY not judged ({report['reason_kind']})" if unjudged else f"VERIFY {report['status']}")
        obs = records.append(path, "observation", {
            "summary": f"{label}: {finding['title']}", "status": report["status"],
            **({"replication": outcome, "losing_conditions": verification.losing_conditions(measured),
                "loss_kinds": kinds, "loss_kind": ("other" if removable else "write_premium") if kinds else None}
               if kind == "replication" else {}),
            "reason_kind": report["reason_kind"], "reasons": report["reasons"],
            "saving_pct": measured.get("saving_pct"), "own_saving_pct": report["claims"]["own"],
            "basis_mismatch": report["claims"]["basis_mismatch"], "report": str(where / "report.json"),
            "files": [str(where / "report.json")]},
            round=at_round, assignment=name, links={"about": [subject["id"]]})
        review = report.get("review") or {}
        follow = review.get("next_experiment") or {}
        retest = None
        if unjudged:
            pass  # a report the check could not judge asks for no retest
        elif kind == "verify" and review.get("verdict") == "needs evidence" and follow.get("kind") in (
                "scenario", "variant") and follow.get("goal"):
            retest = (follow["goal"], f"The reviewer of {subject['id']} needs this evidence. {review.get('why', '')}")
        elif kind == "verify" and report["reason_kind"] in ("isolation", "workload") and subject["type"] == "variant" \
                and not subject["body"].get("retest_of"):
            retest = (f"Rebuild the experiment package for: {finding['title']}", "; ".join(report["reasons"]))
        if kind == "replication" and outcome == "conditional" and not unjudged and removable:
            # Built on the verified change, so its baseline is that change: it measures only the repair. No question
            # when every loss is the write premium (loss_kind): pilot B ran three and each concluded just that.
            losing = ", ".join(removable)
            records.append(path, "question", {
                "summary": f"Remove the loss under {losing} for: {finding['title']}", "action": "variant",
                "rationale": f"An independent replication of {subject['id']} saved overall but cost more under {losing}.",
                "target": subject["id"], "rule_conditions": []},
                round=at_round, assignment=name, links={"about": [subject["id"]], "consumed": [obs["id"]]})
        if retest and subject["type"] == "variant":
            # The same change again, under the missing condition: a re-test, not a new change stacked on it.
            records.append(path, "question", {
                "summary": retest[0], "action": "variant", "rationale": retest[1], "target": subject["id"],
                "reuse_patch": True, "rule_conditions": []},
                round=at_round, assignment=name, links={"about": [subject["id"]], "consumed": [obs["id"]]})
        if report["status"] == "verified" and kind == "verify":
            package = Path(report["package"])
            variant = records.append(path, "variant", {
                "summary": f"Verified: {finding['title']}", "patch": str(package / "patch.diff"),
                "requests": str(package / "requests"), "verified": True,
                "verification_report": str(where / "report.json"), "conditions": review.get("conditions", ""),
                **({"stacked_on": finding["stacked_on"]} if finding.get("stacked_on") else {}),
                "wire_format": report.get("wire_format") or "anthropic-messages"},
                round=at_round, assignment=name, links={"parent": [subject["id"]], "consumed": [obs["id"]]})
            reasons = (report.get("scope") or {}).get("second_regime_reasons") or []
            if reasons:
                records.append(path, "question", {
                    "summary": f"Measure on a second thinking regime: {finding['title']}", "action": "scenario",
                    "rationale": "; ".join(reasons), "target": variant["id"], "rule_conditions": []},
                    round=at_round, assignment=name, links={"about": [variant["id"]]})
        if unjudged or (measured.get("saving_pct") is not None and measured["saving_pct"] < -100 * measure.NEGLIGIBLE):
            # records.FAILURE_CLASSES has no "unmeasurable" yet: the class says the check could not run, the kind why.
            records.append(path, "failure", {
                "summary": "; ".join(report["reasons"]),
                "class": "infrastructure" if unjudged else "counterexample",
                **({"reason_kind": report["reason_kind"]} if unjudged else {})},
                round=at_round, assignment=name, links={"about": [subject["id"]], "consumed": [obs["id"]]})
    # Prepared/measured checkpoints can advance later; only terminal verdicts close verification.
    token = once + ":" + report["status"] if report["status"] in ("prepared", "measured") else once
    _once(inv, token, ingest, agent_amount=0, inputs=[where / "report.json"])
    return report


def _verify_session(inv, conf, name, folder, key, post, budget, binaries, model):
    """Each exploration finding uses the same verifier and bookkeeping as follow-up variants."""
    folder = Path(folder)
    result = _json(folder / "result.json", None)
    if result is None:
        return
    for hyp in [r for r in _recs(inv) if r["assignment"] == name and r["type"] == "hypothesis"
                and "finding" in r["body"] and r["body"].get("fixed")]:  # unfixed findings wait for an Executor
        i, finding = hyp["body"]["finding"], result["findings"][hyp["body"]["finding"] - 1]
        _verify_record(inv, conf, name, hyp, finding, lambda out, index, finding=finding: verification.verify_finding(
            index, finding, folder / "patch.diff", conf["repo"], conf["harness"], conf["language"], out, key, post,
            binaries, model, rerun=_rerun(inv, conf)), folder / "verification", i, 1, key, budget)


def _change_key(recs, variant):
    """(source_change_sha256 of the variant's patch, that of the variant it is stacked on), or None when its patch
    changes no non-test file (patch_identity). A stacked patch holds its parent and is measured against it, so the same
    patch on another parent, or on none, is another change."""
    own = patch_identity.file_source_change_sha256(variant["body"].get("patch"))
    if own is None or not variant["body"].get("stacked_on"):
        return (own, None) if own else None
    parent = next((r for r in recs if r["id"] == variant["body"]["stacked_on"]), None)
    base = patch_identity.file_source_change_sha256((parent or {}).get("body", {}).get("patch"))
    return (own, base) if base else None


def verify_verdict(report):
    """The verdict of a VERIFY report that closes the change itself, or None: only "verified". A rejection never
    closes a change, because the loop's own re-tests turn rejections into verifications: in the pilot's arm C the
    same source change was rejected by a reviewer for its claim and workload (R20, 35.3% measured against 40%
    claimed) and verified on a realistic workload (R44, 25.1%). Skipping the second as a duplicate of the first
    would have cost the arm a mechanism that an arm without the loop would have kept. What decision D5 is about is
    paying again for a change already verified (pilot B: three verified variants of one attachment-tail change)."""
    return "verified" if report.get("status") == "verified" else None


def _judged(inv, variant):
    """find() for _skip_duplicate: the first other follow-up variant with the same change key whose terminal VERIFY
    gave a verdict (verify_verdict). Only follow-up verdicts count: three_arm._harvest submits follow-up reports, so
    the judged change stays in the submission when its duplicate writes none."""
    def find(recs, state):
        mine = _change_key(recs, variant)
        for other in (r for r in recs if mine and r["type"] == "variant" and r["id"] != variant["id"]
                      and not r["body"].get("verified")):
            index = int(other["id"][1:])
            path = Path(inv) / "verification" / "followup" / f"{index:02d}" / "report.json"
            if f"followup:verify-{index:02d}" not in state["ingested"] or not path.exists():
                continue
            verdict = verify_verdict(_json(path, {}))
            if verdict and _change_key(recs, other) == mine:
                return other, verdict, path, mine
        return None
    return find


REPLICATION_FINAL = ("replicated", "conditional", "contested")  # inconclusive and not run keep their retry


def _replicated(inv, verified):
    """find() for _skip_duplicate: the first other verified variant with the same change key whose replication
    reached a final outcome (REPLICATION_FINAL) in any attempt."""
    def find(recs, state):
        mine = _change_key(recs, verified)
        for other in (r for r in recs if mine and r["type"] == "variant" and r["id"] != verified["id"]
                      and r["body"].get("verified")):
            index = int(other["id"][1:])
            for attempt in range(1, REPLICATION_ATTEMPTS + 1):
                name = "replication" + ("" if attempt == 1 else f"-a{attempt}")
                path = Path(inv) / "verification" / name / f"{index:02d}" / "report.json"
                if f"{name}:verify-{index:02d}" not in state["ingested"] or not path.exists():
                    continue
                outcome = replication_outcome(_json(path, {}))
                if outcome in REPLICATION_FINAL and _change_key(recs, other) == mine:
                    return other, outcome, path, mine
        return None
    return find


def _skip_duplicate(inv, name, label, subject, title, find, at_round, **fields):
    """The recorded skip of subject's check when find(recs, state) names another variant whose same source change
    already has a final result; None when the check must run. Recorded once (journaled): every later call, including
    _verify_pending at each start and round, returns the same record without hashing anything. The skip runs nothing,
    spawns no question and writes no report, so it never counts as a verdict."""
    once = f"{name}:skip-{int(subject['id'][1:]):02d}"
    recs, state = _recs(inv), load_state(inv)
    if once in state["ingested"]:
        return next((r["body"] for r in recs if r["type"] == "observation" and r["assignment"] == name
                     and r["links"].get("about") == [subject["id"]] and r["body"].get("reason_kind") == "duplicate"),
                    {"status": "skipped", "reason_kind": "duplicate"})
    found = find(recs, state)
    if found is None:
        return None
    judged, result, evidence, (sha, base) = found
    body = {"summary": f"{label} skipped: same source change as {judged['id']} ({result}): {title}",
            "status": "skipped", **fields, "reason_kind": "duplicate", "duplicate_of": judged["id"],
            "source_change_sha256": sha, **({"stacked_on_source_change_sha256": base} if base else {})}
    _once(inv, once, lambda batch: records.append(batch.graph, "observation", body, round=at_round, assignment=name,
                                                  links={"about": [subject["id"]]}),
          agent_amount=0, inputs=[evidence])
    return body


def _verify_variant(inv, conf, variant, key, post, budget, binaries, model):
    if variant["body"].get("verification_report"):
        return _json(variant["body"]["verification_report"], None)
    if f"followup:verify-{int(variant['id'][1:]):02d}" not in load_state(inv)["ingested"]:  # no verdict of its own
        skipped = _skip_duplicate(inv, "followup", "VERIFY", variant, variant["body"]["summary"],
                                  _judged(inv, variant), variant["round"])
        if skipped:
            return skipped
    body = variant["body"]
    folder = Path(inv) / "assignments" / (variant["assignment"] or "")
    assignment = _json(folder / "assignment.json", {})
    question = next((r for r in _recs(inv) if r["id"] == assignment.get("question")), None)
    finding = {"title": body["summary"],
               "mechanism": (question or {}).get("body", {}).get("rationale") or body["summary"],
               "evidence": [str(folder / "result.json"), *variant["links"].get("consumed", [])],
               "fixed": Path(body.get("patch") or "").is_file(), "measured_saving_percent": None,
               "measurement": "Pending uniform VERIFY", "reach": "See the execution record; VERIFY must establish scope.",
               "origin": (question or {}).get("assignment") or "", "stacked_on": body.get("stacked_on")}
    package = Path(body.get("patch") or folder / "patch.diff").parent  # the Executor's experiment package
    execution = _json(package / "result.json", {})
    original = next((r for r in _recs(inv) if r["id"] == body.get("retest_of")), None)
    expected = (original or {}).get("body", {}).get("patch")
    parent = next((r for r in _recs(inv) if r["id"] == body.get("stacked_on")), None)
    out, index = Path(inv) / "verification" / "followup", int(variant["id"][1:])
    report = _verify_record(inv, conf, "followup", variant, finding, lambda out, index: verification.check_package(
        index, finding, execution, package, conf["repo"], conf["harness"], out, key, post, binaries, model,
        expected_patch=expected, rerun=_rerun(inv, conf, parent)), out, index, variant["round"], key, budget)
    if report and report["status"] == "verified":
        where = str(out / f"{index:02d}" / "report.json")
        verified = next((r for r in _recs(inv) if r["type"] == "variant"
                         and r["body"].get("verification_report") == where), None)
        if verified:
            _replicate_variant(inv, conf, verified, key, post, budget, binaries, model)
    return report


def _rerun(inv, conf, parent=None):
    """Every package is rebuilt from its patch by code before any spend (verification.rerun_package)."""
    return verification.rerun_spec(inv, conf["repo"], conf["language"], _tag(inv, conf),
                                   (parent or {}).get("body", {}).get("patch"))


def _replicate_variant(inv, conf, verified, key, post, budget, binaries, model):
    """Before a verified change can become a PR candidate, a fresh Executor that never saw its workload replicates it
    in its own checkout, including the conditions where the change could cost more."""
    if not conf["explore"].get("replicate", EXPLORE_DEFAULTS["replicate"]):
        return None
    body = verified["body"]
    finding = _json(body["verification_report"], {}).get("finding") or {"title": body["summary"],
                                                                         "mechanism": body["summary"]}
    finding = {**finding, "source_report": body["verification_report"]}  # lets scoring map it to its mechanism
    parent = next((r for r in _recs(inv) if r["id"] == body.get("stacked_on")), None)
    report = None
    for attempt in range(1, REPLICATION_ATTEMPTS + 1):  # a slip or an infrastructure failure gets one retry
        name = "replication" + ("" if attempt == 1 else f"-a{attempt}")
        if f"{name}:verify-{int(verified['id'][1:]):02d}" not in load_state(inv)["ingested"]:
            skipped = _skip_duplicate(inv, "replication", "REPLICATION", verified, finding["title"],
                                      _replicated(inv, verified), verified["round"], replication="skipped")
            if skipped:
                return skipped
        report = _replicate_once(inv, conf, verified, finding, parent, attempt, key, post, budget, binaries, model)
        if report is None or replication_outcome(report) not in ("inconclusive", "not run"):
            break
    return report


def _replicate_once(inv, conf, verified, finding, parent, attempt, key, post, budget, binaries, model):
    body = verified["body"]

    def run(out, index):
        # outside the investigation folder, which holds the original package, drivers and records
        workspace = deps.clone(conf["repo"], Path(inv).parent / f"{Path(inv).name}-replication" / Path(conf["repo"]).name,
                               fresh=True)
        return verification.replicate(index, finding, body.get("conditions", ""), body["patch"], workspace,
                                      conf["repo"], conf["harness"], conf["language"], out, key, post, binaries, model,
                                      tag=f"{_tag(inv, conf)}-xr",
                                      parent_patch=(parent or {}).get("body", {}).get("patch"),
                                      rerun=_rerun(inv, conf, parent))
    suffix = "" if attempt == 1 else f"-a{attempt}"
    return _verify_record(inv, conf, f"replication{suffix}", verified, finding, run,
                          Path(inv) / "verification" / f"replication{suffix}", int(verified["id"][1:]),
                          verified["round"], key, budget, kind="replication")


def _verify_pending(inv, conf, key, post, budget, binaries, model):
    """Finish deferred verification on resume, even if research rounds already ended."""
    if not conf.get("explore") or key is None:
        return
    recs = _recs(inv)
    sessions = dict.fromkeys(r["assignment"] for r in recs
                             if r["type"] == "hypothesis" and "finding" in r["body"])
    for name in sessions:
        _verify_session(inv, conf, name, Path(inv) / "assignments" / name, key, post, budget, binaries, model)
    for variant in recs:
        if variant["type"] == "variant" and "-execute-" in (variant["assignment"] or ""):
            _verify_variant(inv, conf, variant, key, post, budget, binaries, model)
    for variant in _recs(inv):  # verified before an interruption, never replicated
        if variant["type"] == "variant" and variant["body"].get("verified"):
            _replicate_variant(inv, conf, variant, key, post, budget, binaries, model)


def _explore(inv, conf, binaries, key, post, budget, model):
    spec = {**EXPLORE_DEFAULTS, **conf["explore"]}
    entry = vanilla.entry_for(conf["repo"])
    # Install once into the main checkout; every Researcher and Executor clone shares it.
    deps.install(conf["repo"], _tag(inv, conf), conf["language"], Path(inv) / "deps.json")

    lenses = _lenses(spec)
    # Researchers reach the API only through a metering proxy, and only on a live run: each gets an equal share of
    # what the budget has left, at most research_usd, so together they cannot spend what verification needs.
    cap = min(spec["research_usd"], max(0.0, budget - load_state(inv)["spent_usd"]) / len(lenses))

    def session(i):
        name, folder = _folder(inv, 1, "explore", f"s{i}")
        lens = lenses[i - 1]
        events.emit("progress", stage="loop", item=name)
        proxy = meter.Meter(key, cap, Path(folder) / "meter.jsonl", upstream=getattr(post, "upstream", None),
                            hard_cap=bool(getattr(post, "upstream", None)),
                            provider_endpoint=getattr(post, "provider_endpoint", None)) if key is not None else None
        with proxy or contextlib.nullcontext():
            vanilla.run_session(conf, entry, folder,
                                vanilla.GENERIC_WORK / f"explore-{_tag(inv, conf)}-s{i}",
                                f"explore-{_tag(inv, conf)}-s{i}", inv, assets=lens["assets"],
                                measure_tool=spec["measure_tool"],
                                instruction="\n".join(filter(None, (_instruction(spec, lens), attention.instructions(
                                    Path(inv).resolve() / "attention.jsonl", f"s{i}") if spec.get("attention") else None,
                                    PINNED_ONLY if conf.get("production_contract") else None))),
                                binaries=binaries, model=model, label=name, research_only=True,
                                clone_from=conf["repo"], exclude_harness=conf["harness"], meter=proxy)
        (Path(folder) / "lens.json").write_text(json.dumps(lens) + "\n")
        return name, folder

    with ThreadPoolExecutor(max_workers=max(1, spec["parallel"])) as pool:
        done = list(pool.map(session, range(1, len(lenses) + 1)))
    for name, folder in done:
        ledger = Path(folder) / "meter.jsonl"
        _once(inv, name, lambda batch: _ingest_session(inv, name, folder, batch),
              api_amount=meter.spent(ledger), api_source=ledger)
    if key is not None:
        for name, folder in done:
            _verify_session(inv, conf, name, folder, key, post, budget, binaries, model)


def measure_variant(inv, variant_id, key, post, budget, at_round=0, question=None):
    """Perform or load a durable replay, then ingest its saved effects separately. An OperatorStop propagates with
    the measurement unstarted: its settled spend is charged once and the intent removed (unknown spend keeps it)."""
    from hopt.production import OperatorStop, ProductionStop
    inv = Path(inv)
    token = f'measure:{variant_id}:{at_round}:{question or "auto"}'
    state = load_state(inv)  # completes a pending ingest before checking admission
    if token in state['ingested']:
        return next(r for r in _recs(inv) if r.get('assignment') == token and r['type'] in ('observation', 'failure'))
    variant = next(r for r in _recs(inv) if r['id'] == variant_id)
    captures = Path(variant['body'].get('requests') or '')
    wire = variant['body'].get('wire_format') or 'anthropic-messages'
    identity = {'variant':variant_id, 'replay':pairs.replay_identity(captures, wire, post, True)}
    where = inv / 'measurements' / journal.digest(token.encode())
    where.mkdir(parents=True, exist_ok=True)
    intent, saved = where / 'started.json', where / 'result.json'
    if intent.exists() and journal.decode(intent.read_bytes()) != journal.decode(journal.encode(identity)):
        raise ProductionStop(f'measurement inputs changed: {where}')
    def no_forward_deferral():
        prior = _json(captures / 'pairs-report.json', {})
        if prior.get('replay_status') != 'deferred' or prior.get('replay_identity') != identity['replay']:
            return False
        proof = pairs.deferral_state(prior.get('request_accounting'))
        if proof['state'] != 'zero-forward':
            return False
        number = len(list(where.glob('deferred-*.json')))
        journal.atomic_write(where / f'deferred-{number:04d}.json', journal.encode(
            {'intent':identity, 'request_accounting':proof, 'cost_usd':0, 'outcome':prior}))
        intent.unlink(missing_ok=True)
        journal.sync_dir(where)
        return True
    if saved.exists():
        envelope = journal.decode(saved.read_bytes())
        if envelope.get('identity') != journal.decode(journal.encode(identity)):
            raise ProductionStop(f'saved measurement identity mismatch: {where}')
        result = envelope['measurement']
    else:
        recovered = None
        if intent.exists():
            recovered, outcome = pairs.saved_outcome(captures, wire, post, True)
            if outcome['state'] != 'match':
                if no_forward_deferral():
                    return None
                raise ProductionStop(f'interrupted measurement needs request-accounting reconciliation: {where}')
        elif state['spent_usd'] >= budget:
            return None
        else:
            journal.atomic_write(intent, journal.encode(identity))
        before = measure.ledger_state(post)
        try:
            report = recovered if recovered is not None else pairs.check(captures, key, post, wire)
            result = report.get('measurement')
            if result is None:
                if report.get('replay_status') != 'not-comparable':
                    raise ProductionStop('replay has no completed measurement')
                result = {'cost_usd':0, 'error':'no comparable captures to measure', 'no_forward':True}
            journal.money(result.get('cost_usd'))
        except Exception as error:
            if isinstance(error, meter.BudgetDeferred) and no_forward_deferral():
                return None
            proof = pairs.deferral_state(before)
            if isinstance(error, OperatorStop) and proof['state'] != 'unknown':
                stopped = where / f'deferred-{len(list(where.glob("deferred-*.json"))):04d}.json'
                journal.atomic_write(stopped, journal.encode({'intent':identity, 'request_accounting':proof,
                    'cost_usd':proof['settled_usd'], 'operator_stop':f'{type(error).__name__}: {error}'}))
                _once(inv, f'{token}:{stopped.name}', lambda batch: None, agent_amount=0,
                      api_amount=proof['settled_usd'], inputs=[stopped])
                intent.unlink(missing_ok=True)
                journal.sync_dir(where)
                raise
            # A local exception does not prove no paid request occurred.
            journal.atomic_write(where / 'error.json', journal.encode(
                {'error':f'{type(error).__name__}: {error}', 'cost_usd':None}))
            raise ProductionStop(f'measurement accounting unresolved: {where}') from error
        journal.atomic_write(saved, journal.encode({'identity':identity, 'measurement':result}))
    links = {'about':[variant_id], 'consumed':[question] if question else []}
    def build(batch):
        if result.get('no_forward'):
            return records.append(batch.graph, 'failure', {'summary':result['error'], 'class':'infrastructure'},
                                  round=at_round, assignment=token, links=links)
        obs = records.append(batch.graph, 'observation', result, round=at_round, assignment=token, links=links)
        saving = result.get('saving_pct')
        if saving is not None and saving < -100 * measure.NEGLIGIBLE:
            records.append(batch.graph, 'failure', {'summary':f'variant costs {-saving}% more on this workload',
                'class':'counterexample'}, round=at_round, assignment=token,
                links={'about':[variant_id], 'consumed':[obs['id']]})
        return obs
    result_row = _once(inv, token, build, agent_amount=0, api_amount=result['cost_usd'], inputs=[intent, saved])
    return result_row or next(r for r in _recs(inv) if r.get('assignment') == token and r['type'] == 'observation')


def _question_line(q):
    return (f"{q['id']} [{q['body']['action']}] {q['body']['summary']}"
            + (f" (target {q['body']['target']})" if q["body"].get("target") else "")
            + f" | {q['body'].get('rationale', '')}")


def _upstream_checks(inv, conf, r, who, folder, options, slug, binaries, model):
    """The host's upstream check of every open question, as the Selector of this round will read it:
    {"slug", "cutoff", "checks": {question id: hopt.upstream.check result}}. Questions without a saved check first get
    keywords from a read-only session (the agent never searches); the host then queries GitHub. The snapshot is saved
    in the Selector's folder before the Selector runs, so a resumed round decides on the same results. When no check
    at all could run, nobody can select until a person restores the access: OperatorStop (the stage stops unclosed)."""
    saved = Path(folder) / "upstream.json"
    if saved.exists():
        return json.loads(saved.read_text())
    store = Path(inv) / "upstream"
    unchecked = [q for q in options if not (store / f"{q['id']}.json").exists()]
    queries = {}
    if unchecked:
        name, keys = _folder(inv, r, "upstream", who)
        prompt = KEYWORDS.format(who=who, harness=conf["harness"], repo=conf["repo"], slug=slug,
                                 queries=upstream_check.MAX_QUERIES,
                                 options="\n".join(_question_line(q) for q in unchecked)) + PINNED_ONLY + "\n"
        answer = _read_only(inv, conf, name, keys, prompt, KEYWORDS_SCHEMA, binaries, model)
        _once(inv, name, lambda batch: _note(batch, keys, name, "upstream", who, r,
                                             {"consumed": [], "decision_changed": ""}))
        queries = {row["id"]: row["queries"] for row in answer["candidates"]}
    checks, failed = {}, None
    try:
        before = upstream_check.cutoff(conf["repo"])
    except upstream_check.LookupFailed as error:
        before, failed = None, str(error)
    for q in options:
        if before is None:
            checks[q["id"]] = {"question": q["id"], "slug": slug, "cutoff": None, "status": "failed", "error": failed,
                               "infrastructure": True, "queries": [], "hits": []}
            continue
        checks[q["id"]] = upstream_check.check(store, q["id"], slug, before, queries.get(q["id"], []),
                                               retry=failed is None)
        if checks[q["id"]].get("infrastructure"):
            failed = checks[q["id"]]["error"]
    if options and all(c["status"] != "ok" for c in checks.values()) and failed is not None:
        from hopt.production import OperatorStop
        raise OperatorStop(f"operator action needed: the upstream check of {slug} cannot run ({failed}); restore gh "
                           "and GitHub access (gh auth status), then start the stage again. No candidate is dispatched "
                           "unchecked.")
    snapshot = {"slug": slug, "cutoff": before, "checks": checks}
    Path(folder).mkdir(parents=True, exist_ok=True)
    pending = saved.with_suffix(".json.tmp")
    pending.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n")
    pending.replace(saved)
    return snapshot


def _excluded_before(recs):
    return [r for r in recs if r["type"] == "observation" and r["body"].get("reason_kind") == "upstream"
            and r["body"].get("status") == "excluded"]


def _earlier_exclusions(recs):
    """For the Selector: what earlier rounds closed, with the items, so a question raised again under a new id can
    be closed by the same item (the gate accepts those items too)."""
    rows = _excluded_before(recs)
    if not rows:
        return ""
    return "\nClosed in earlier rounds as tracked upstream: " + "; ".join(
        f"{', '.join(r['links'].get('about', []))} ("
        + ", ".join(f"#{i['number']} {i.get('title', '')}".strip() for i in r["body"]["upstream"]) + ")" for r in rows)


_ITEM = re.compile(r"(?:#|/(?:pull|issues)/)(\d+)")


def _cited(items, known):
    """The upstream items a Selector's references name ("#7", "PR #7", "acme/agent#7", a URL), among those the host
    itself found: a number the host never returned is no evidence."""
    out = []
    for text in dict.fromkeys(str(i) for i in items or []):
        for number in _ITEM.findall(text) or re.findall(r"^\D*(\d+)", text):
            hit = known.get(int(number))
            if hit is not None and hit not in out:
                out.append(hit)
    return out


def _upstream_gate(choice, snapshot, n, earlier=()):
    """Apply the host rule to the Selector's answer, for every question of the round's snapshot:
    - excluded: the Selector says an upstream item covers it and names one the host found, for this or another
      candidate or in an earlier exclusion (earlier), and records no exception;
    - exception: the same, with a recorded reason: it may run;
    - held: its check could not run, or the Selector left its hits unjudged, or said "covered" naming nothing the
      host found;
    - pass otherwise.
    Returns (candidate ids to dispatch: the kept choices, then the next of the ranking in place of each dropped one;
    {id: row} to record: every excluded or excepted question, and a held one only when it would have run;
    ids that must not run this round, not even as another question's prerequisite)."""
    checks = snapshot["checks"]
    known = {hit["number"]: hit for check in checks.values() for hit in check["hits"]}
    for hit in earlier:
        known.setdefault(hit["number"], hit)
    judged = {item["id"]: item.get("upstream") or {} for item in choice.get("ranking") or []}
    rows = {}

    def verdict(qid):
        check = checks.get(qid)
        if check is None:  # not an open question of this round (a resumed round's executed choice): nothing to gate
            return "pass"
        if qid in rows:
            return rows[qid]["status"]
        if check["status"] != "ok":
            rows[qid] = {"status": "held", "why": f"upstream check could not run: {check.get('error', 'unknown')}",
                         "upstream": []}
            return "held"
        judgment = judged.get(qid, {})
        covered, named = judgment.get("covered"), _cited(judgment.get("items"), known)
        if covered == "yes" and named:
            exception = (judgment.get("exception") or "").strip()
            rows[qid] = {"status": "exception" if exception else "excluded", "why": judgment.get("why", ""),
                         "exception": exception, "upstream": named}
        elif covered == "yes":
            rows[qid] = {"status": "held", "upstream": [],
                         "why": "the Selector called it covered without naming an upstream item the host found"}
        elif check["hits"] and covered != "no":
            rows[qid] = {"status": "held", "why": "the Selector did not judge the upstream items found", "upstream": []}
        else:
            rows[qid] = {"status": "pass"}
        return rows[qid]["status"]

    for qid in checks:
        verdict(qid)  # every question of the round: a covered one is closed wherever it ranks
    choices = list(dict.fromkeys(choice["choices"]))
    kept = [cid for cid in choices if verdict(cid) in ("pass", "exception")]
    # Counted on the snapshot, not on what is open now: a resumed round has already closed the excluded ones.
    dropped = len([cid for cid in choices if cid in checks]) - len([cid for cid in kept if cid in checks])
    considered = set(choices)
    for qid in judged:  # the next of the ranking runs in place of each dropped choice
        if dropped <= 0 or len(kept) >= n:
            break
        if qid in checks and qid not in considered:
            considered.add(qid)
            if verdict(qid) in ("pass", "exception"):
                kept.append(qid)
                dropped -= 1
    blocked = {qid for qid, row in rows.items() if row["status"] in ("excluded", "held")}
    # A held question nobody wanted this round is not an event; one that would have run is.
    record = {qid: row for qid, row in rows.items()
              if row["status"] in ("excluded", "exception") or row["status"] == "held" and qid in considered}
    return kept, record, blocked


def _record_upstream(inv, name, r, options, rows):
    """One observation per gated candidate (reason_kind "upstream"; status excluded, held or exception), and the
    excluded questions leave the open set for good."""
    summaries = {q["id"]: q["body"]["summary"] for q in options}

    def build(batch):
        known = {r["id"] for r in records.load(batch.graph)}
        for qid, row in rows.items():
            if qid not in known:
                continue
            items = [{k: hit.get(k) for k in ("number", "kind", "state", "created_at", "title", "url")}
                     for hit in row["upstream"]]
            cited = ", ".join(f"#{i['number']}" for i in items)
            label = {"excluded": f"UPSTREAM covered ({cited}), not dispatched",
                     "exception": f"UPSTREAM covered ({cited}), dispatched by exception",
                     "held": "UPSTREAM check not possible (infrastructure), held"}[row["status"]]
            records.append(batch.graph, "observation", {
                "summary": f"{label}: {summaries.get(qid, qid)}", "status": row["status"], "reason_kind": "upstream",
                "upstream": items, "why": row["why"], **({"exception": row["exception"]} if row.get("exception") else {}),
                **({"class": "infrastructure"} if row["status"] == "held" else {})},
                round=r, assignment=name, links={"about": [qid]})
            if row["status"] == "excluded" and qid not in batch.state.setdefault("upstream_excluded", []):
                batch.state["upstream_excluded"].append(qid)
    if rows:
        _once(inv, f"{name}:upstream", build, agent_amount=0)


def _finish(inv, why):
    state = load_state(inv)
    state.update(done=True, why=why)
    save_state(inv, state)


def _round(inv, conf, r, binaries, key, post, budget, model):
    path = Path(inv) / "records.jsonl"
    executor, other = ("A", "B") if r % 2 else ("B", "A")
    if r == 1 and conf.get("continuation_packet"):
        pass  # host ingested the immutable vanilla packet; refinement enters the real Selector directly
    elif r == 1 and conf.get("explore"):
        _explore(inv, conf, binaries, key, post, budget, model)
    elif r == 1:
        base = records.digest(_recs(inv), 60)  # both see the same records: neither sees the other's first pass
        for who in ("A", "B"):
            name, folder = _folder(inv, r, "investigate", who)
            result = _read_only(inv, conf, name, folder, _prompt(conf, who, INVESTIGATE, base), INVESTIGATE_SCHEMA,
                                binaries, model)
            _once(inv, name, lambda batch: _ingest_investigation(inv, name, folder, who, r, result, batch))
    name, folder = _folder(inv, r, "select", other)
    resumed = (folder / "result.json").exists()  # a saved selection: this round was interrupted and is resuming
    options = _open_questions(inv, measurable=key is not None)
    if not options and not resumed:
        return _finish(inv, "no open questions")
    listing = "\n".join(_question_line(q) for q in options)
    slug = _upstream(conf)
    n = _executors(conf)
    # The Selector has no shell and no network: the host runs the upstream check and hands it the results.
    snapshot = _upstream_checks(inv, conf, r, other, folder, options, slug, binaries, model) if slug else None
    note = UPSTREAM.format(slug=slug, cutoff=snapshot["cutoff"], results=upstream_check.listing(snapshot["checks"]),
                           earlier=_earlier_exclusions(_recs(inv))) if slug else NO_UPSTREAM
    select = SELECT.format(options=listing, upstream=note, n=n)
    choice = _read_only(inv, conf, name, folder, _prompt(conf, other, select, records.digest(_recs(inv), 60)),
                        SELECT_SCHEMA, binaries, model)
    _once(inv, name, lambda batch: _note(batch, folder, name, "select", other, r, choice, ",".join(choice["choices"])))
    wanted, blocked, unchecked = list(dict.fromkeys(choice["choices"])), set(), set()
    if snapshot:
        earlier = [item for row in _excluded_before(_recs(inv)) if row["assignment"] != name
                   for item in row["body"]["upstream"]]
        wanted, gated, blocked = _upstream_gate(choice, snapshot, n, earlier)
        _record_upstream(inv, name, r, options, gated)
        # A question whose check could not run is still to be decided: nobody may end the loop over it.
        unchecked = {qid for qid, check in snapshot["checks"].items() if check["status"] != "ok"}
    executed, open_ids = load_state(inv)["executed"], {q["id"]: q for q in options if q["id"] not in blocked}
    candidates = []
    for cid in wanted:
        if cid in open_ids:
            candidates.append(open_ids[cid])
        elif resumed and cid in executed:
            # The round was interrupted after this question was carried out: continue with it.
            candidates.append(next(q for q in _recs(inv) if q["id"] == cid))
    chosen = _dispatch(folder, _recs(inv), candidates, open_ids, choice.get("ranking") or [], n)
    if (choice["done"] or not chosen and not blocked) and not unchecked:
        return _finish(inv, choice["why"] or f"selector chose {choice['choices']!r}, no open question")
    for question in [q for q in chosen if q['body']['action'] == 'measure']:
        token = f'r{r:02d}-measure-host' + (f'-{question["id"]}' if n > 1 else '')
        if token not in load_state(inv)['ingested']:
            # Paid and nested verification finish before the pure bookkeeping batch.
            if conf.get('explore'):
                target = next(x for x in _recs(inv) if x['id'] == question['body']['target'])
                measured = _verify_variant(inv, conf, target, key, post, budget, binaries, model)
            else:
                measured = measure_variant(inv, question['body']['target'], key, post, budget, r, question['id'])
            def record_measure(batch):
                if measured is None:
                    batch.state.update(done=True, why='measurement budget reached')
                elif question['id'] not in batch.state['executed']:
                    batch.state['executed'].append(question['id'])
            _once(inv, token, record_measure, agent_amount=0)
        if load_state(inv)['done']:
            return None
    runs = [q for q in chosen if q["body"]["action"] != "measure"]
    for question, result, variant in (_execute_many(inv, conf, r, executor, runs, binaries, model) if runs else []):
        if result and variant and conf.get("explore"):
            _verify_variant(inv, conf, variant, key, post, budget, binaries, model)
        elif result and variant and result["captures"]["bug_requests"]:
            name, folder = _folder(inv, r, "review", other)
            prompt = REVIEW.format(vid=variant["id"], folder=Path(inv) / "assignments" / f"r{r:02d}-execute-{executor}",
                                   result=json.dumps(result, ensure_ascii=False, indent=1))
            review = _read_only(inv, conf, name, folder, _prompt(conf, other, prompt, records.digest(_recs(inv), 60)),
                                REVIEW_SCHEMA, binaries, model)
            _once(inv, name, lambda batch: (records.append(
                batch.graph, "hypothesis", {"summary": f"Review of {variant['id']}: {review['verdict']}. {review['why']}",
                                     "verdict": review["verdict"], "issues": review["issues"]},
                round=r, assignment=name,
                links={"about": [variant["id"]], "consumed": _valid(review["consumed"], records.load(batch.graph))}),
                _note(batch, folder, name, "review", other, r, review, variant["id"])))
            if key is not None and review["verdict"] == "supported":
                # A reviewed variant with comparable captures is measured right away, not in a later round.
                token = f"r{r:02d}-measure-auto"
                if token not in load_state(inv)['ingested']:
                    measure_variant(inv, variant['id'], key, post, budget, r)
                    _once(inv, token, lambda batch: None, agent_amount=0)
    if load_state(inv)["done"]:
        return None
    name, folder = _folder(inv, r, "synthesize", executor)
    synthesis = _read_only(inv, conf, name, folder, _prompt(conf, executor, SYNTHESIZE, records.digest(_recs(inv), 60)),
                           SYNTHESIZE_SCHEMA, binaries, model)

    def ingest_synthesis(batch):
        path, recs = batch.graph, records.load(batch.graph)
        consumed = _valid(synthesis["consumed"], recs)
        for c in synthesis["connections"]:
            records.append(path, "hypothesis", {"summary": c["insight"], "prediction": c.get("prediction", ""),
                                                "test": c.get("test", "")}, round=r, assignment=name,
                           links={"supports": _valid(c["records"], recs),
                                  "consumed": _valid(c.get("consumed", []), recs)})
        _add_actions(path, synthesis["actions"], r, name, recs)
        for old in _valid(synthesis["reopen"], recs):
            records.append(path, "question", {"summary": f"Reopen {old} in light of new evidence", "action": "inspect",
                                              "rationale": synthesis["why"], "target": old, "rule_conditions": []},
                           round=r, assignment=name, links={"about": [old], "consumed": consumed})
        _note(batch, folder, name, "synthesize", executor, r, synthesis)
        if synthesis["done"] and not unchecked:
            batch.state.update(done=True, why=synthesis["why"])

    _once(inv, name, ingest_synthesis)
    return None


def run(inv, rounds, binaries=None, key=None, post=measure.post_json, budget=measure.BUDGET_USD, model=None):
    """One controller owns external jobs; journal locks separately protect short storage transactions."""
    inv = Path(inv)
    inv.mkdir(parents=True, exist_ok=True)
    registry.register(inv)  # the runs dashboard lists every registered loop
    with (inv / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _run(inv, rounds, binaries=binaries, key=key, post=post, budget=budget, model=model)


def _run(inv, rounds, binaries=None, key=None, post=measure.post_json, budget=measure.BUDGET_USD, model=None):
    """Run rounds up to `rounds`; a finished or interrupted run resumes from its saved assignments."""
    inv = Path(inv)
    _snapshot(inv)  # Recover initialization before reading its configuration.
    conf = _json(inv / "investigation.json", None)
    if conf is None:
        raise journal.Conflict("investigation initialization is incomplete")
    model = model or conf.get("agent")
    _verify_pending(inv, conf, key, post, budget, binaries, model)
    ran = False
    for r in range(1, rounds + 1):
        state = load_state(inv)
        if state["done"]:
            break
        if r <= state["round"]:
            continue
        if ran:  # a verification a transient failure left prepared gets its next attempt a round later
            _verify_pending(inv, conf, key, post, budget, binaries, model)
        _round(inv, conf, r, binaries, key, post, budget, model)
        ran = True
        state = load_state(inv)
        state["round"] = r
        save_state(inv, state)
    # A verification a transient failure left prepared in the last round gets one more attempt (no new rounds or
    # executor work), only while the API budget lasts.
    if ran and budget - load_state(inv).get("spent_usd", 0.0) > 0:
        _verify_pending(inv, conf, key, post, budget, binaries, model)
    state = load_state(inv)
    if isinstance(model, dict) and model.get("cli") == "codex":
        state["agent_cost_usd"] = round(tree_cost(inv), 6)
        save_state(inv, state)
    return state


def status(inv):
    inv = Path(inv)
    view = _snapshot(inv, include_notes=True)
    conf, state, recs = _json(inv / 'investigation.json', {}), _state(view), records.load(records.Batch(view['records_bytes']))
    lines = [f"Investigation: {conf.get('harness')} — {conf.get('goal')}",
             f"Rounds done: {state['round']}; done: {state['done']} {state['why']}".rstrip(),
             f"API spent: ${state['spent_usd']}; agent sessions: ${state['agent_cost_usd']}", "", "Assignments:"]
    for raw in view['notes'].values():
        a = journal.decode(raw)
        lines.append(f"- {a['name']}: question {a['question'] or '-'}; consumed {', '.join(a['consumed']) or '-'}; "
                     f"decision changed: {a['decision_changed'] or '-'}")
    lines += ["", "Records:", records.digest(recs, limit=len(recs) or 1)]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.loop")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("init")
    start.add_argument("dir", type=Path)
    start.add_argument("--harness", required=True)
    start.add_argument("--repo", type=Path, required=True)
    start.add_argument("--language", required=True)
    start.add_argument("--goal", required=True)
    start.add_argument("--seed", action="append", default=[], help="RUN_DIR or RUN_DIR=HARNESS")
    start.add_argument("--explore-sessions", type=int, help="v1: round 1 runs this many executing sessions")
    go = sub.add_parser("run")
    go.add_argument("dir", type=Path)
    go.add_argument("--rounds", type=int, required=True)
    go.add_argument("--anthropic-key-file", type=Path, help="enables provider measurement")
    go.add_argument("--budget", type=float, help="API budget in USD; required with --anthropic-key-file")
    go.add_argument("--model")
    show = sub.add_parser("status")
    show.add_argument("dir", type=Path)
    args = parser.parse_args(argv)
    if args.command == "init":
        seeds = [(Path(s.split("=", 1)[0]), s.split("=", 1)[1] if "=" in s else args.harness) for s in args.seed]
        init(args.dir, args.harness, args.repo, args.language, args.goal, seeds,
             explore={"sessions": args.explore_sessions, "parallel": args.explore_sessions}
             if args.explore_sessions else None)
    elif args.command == "run":
        if args.anthropic_key_file and args.budget is None:
            parser.error("--budget is required with --anthropic-key-file: a live run never spends on a silent default")
        key = args.anthropic_key_file.read_text().strip() if args.anthropic_key_file else None
        conf = _json(args.dir / "investigation.json", {})
        if conf.get("hard_budget") and key:
            with meter.Meter(key, args.budget, args.dir / "api-ledger.jsonl", hard_cap=True) as proxy:
                run(args.dir, args.rounds, key=proxy.token, post=proxy.measured_post(), budget=args.budget, model=args.model)
            state = load_state(args.dir)
            state["spent_usd"] = meter.spent(args.dir / "api-ledger.jsonl")
            save_state(args.dir, state)
        else:
            run(args.dir, args.rounds, key=key, budget=measure.BUDGET_USD if args.budget is None else args.budget,
                model=args.model)
    print(status(args.dir))


if __name__ == "__main__":
    main()
