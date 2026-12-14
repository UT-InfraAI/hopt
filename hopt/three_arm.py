"""Post-observation paired PR-ready continuations. Production and frozen-output assessment stay separate."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import time

from hopt import (agents, containers, deps, evidence_package, executor, loop, measure, meter, production, records, repro,
                  v3_eval, vanilla)
from hopt.prompts import BOOLEAN, STRING, array, obj

AGENT = {'cli': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high', 'isolate': True}
ITEM = obj(source_id=STRING, title=STRING, mechanism=STRING,
           outcome={'type': 'string', 'enum': ['ready', 'incomplete', 'refuted']}, package=STRING,
           scope=STRING, limitations=STRING)
COMPLETION = obj(done=BOOLEAN, items=array(ITEM), notes=STRING)
ASSESSMENT = obj(outcome={'type': 'string', 'enum': ['ready', 'incomplete', 'refuted', 'budget-unknown']},
                 why=STRING, evidence=array(STRING))
RUBRIC = ('Ready requires an independently applicable real-source patch; original real-code reproduction; runnable baseline/variant workload bound to the patch; meaningful behavioral/adverse regression tests; trustworthy raw cache/cost benefit within declared model/regime/padding limitations; supported applicability/tradeoffs; and a PR title/body. Missing evidence is incomplete, not refutation. '
          "Budget-unknown applies only when this assessment's own replay was refused by its budget, or when the producing arm was stopped by its production ceiling before finishing the item. "
          'The cost benefit means the operating cost the patch saves for users of the harness. What it cost to investigate and draft the package (agent subscription usage, API spend) is accounted centrally and is not part of readiness: a package that states no dollar figure for its own production is not missing evidence. '
          'Refuted requires positive contradictory evidence. Assessment never repairs or improves a submission.')
CONTRACT = """PR-ready production contract (self-assessment is not final acceptance): complete actual independently
applicable patches, not request-level counterfactuals. Preserve every input candidate, including honest negative or
incomplete results. For each mechanism write a package under /work/.hopt-repro/submissions/ID containing patch.diff,
requests/bug-N.json and fixed-N.json with headers/labels, and work/run.sh. run.sh accepts LABEL OUTPUT_DIRECTORY,
builds the actual current /work tree, drives its real request-building path with the same workload, and captures
requests using that label. The host reruns baseline/variant with swapped labels. Include at least12 paired requests.
Write meaningful behavioral regression tests in work/regression.sh, executable from /work as
sh .hopt-repro/regression.sh on a clean checkout with only patch.diff applied. Keep information and tool behavior,
and cover adverse/fallback conditions. Include work/PR.md with a PR title/body; work/README.md with commands,
applicability/default reach, scope, tradeoffs and limitations; and raw cache/cost validation evidence, exact model,
thinking, padding/stand-in conventions and usage under work/. Do not infer a saving from missing validation.
Paid Anthropic calls are ONLY targeted empirical cache hit/write/read and cost validation. Investigate, construct
probes/patches, reason and review in this subscription-connected Codex session; use offline/mock tests where adequate.
Never publish, push, create PRs, email, start other agent/model sessions, or inspect sibling runs or credentials.
All production and drafting costs count. Honest early completion or incomplete/negative output is allowed.
For loop Executors: include regression.sh, PR.md and README.md in your ordinary .hopt-repro work snapshot as well;
your exact real-source patch and request captures still pass the existing Host/Reviewer/replication pipeline.
"""


class StageStopped(KeyboardInterrupt):
    """A stage stopped by a signal (hopt.study): like KeyboardInterrupt, agents.run_agent kills the live agent, and
    nothing catches it into a frozen or closed output. The stage resumes later."""


class InfrastructureDown(RuntimeError):
    """The host cannot assess anything now (disk full, I/O error, docker daemon gone): abort, never an item's verdict.
    host: the machine itself was the cause, not this item's replay; such a stop does not count toward --not-judged."""
    host = False


def _host_down(text):
    error = InfrastructureDown(text)
    error.host = True
    return error


FATAL_ERRNO = {errno.ENOSPC, errno.EDQUOT, errno.EIO}
FATAL_TEXT = tuple(os.strerror(code) for code in FATAL_ERRNO)  # the same failure seen through a subprocess's output


def stopped_by(error, policy=None):
    """The class name of an infrastructure error that cut a stage short; None for a ceiling, deadline or budget stop.
    Any stop at or after the policy's deadline (e.g. the agent's TimeoutExpired at the deadline) is the deadline."""
    if isinstance(error, (production.ProductionStop, agents.BudgetStop, meter.BudgetDeferred)):
        return None
    try:
        if policy is not None and production.remaining(policy) <= 0:
            return None
    except (OSError, ValueError, KeyError):
        pass
    return type(error).__name__


def record_stop(folder, error, policy=None):
    """Persist stopped_by beside a stage's output, so a closeout that runs later (finalize-only) still knows it."""
    if by := stopped_by(error, policy):
        save(Path(folder) / 'stopped-by.json', {'stopped_by': by, 'stop': f'{type(error).__name__}: {error}'})


def docker_up():
    try:
        return subprocess.run(['docker', 'version', '--format', '{{.Server.Version}}'], capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


MIN_FREE = 1 << 30  # bytes: below this the next clone or rerun fails for the disk, not for the package


def infrastructure_down(error=None, path=None):
    """Why nothing can be assessed now, or None: an OSError ENOSPC/EDQUOT/EIO anywhere in the error's chain (or its
    text from a subprocess), a nearly full disk under path, or a docker daemon that no longer answers."""
    if path is not None and shutil.disk_usage(path).free < MIN_FREE:
        return f'less than {MIN_FREE >> 20} MB free under {path}'
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, OSError) and error.errno in FATAL_ERRNO:
            return f'{type(error).__name__}: {error}'
        if any(text in str(error) for text in FATAL_TEXT):
            return f'{type(error).__name__}: {error}'
        error = error.__cause__ or error.__context__
    return None if docker_up() else 'the docker daemon does not answer'


# A clone the assessment made is not evidence once its checks are saved: keep its .hopt-repro (package work copy,
# rerun outputs and logs) and the rebuilt captures, drop the rest (the target tree, dependencies, .git).
CLONE_KEEP = {repro.WORK, 'rebuilt-captures'}


def prune_clones(out, base):
    """Delete the working trees of the clones assess_package made under out ({rerun,tests}/<repo>), keeping CLONE_KEEP.
    A clone that is a git worktree of base is pruned from base's worktree list."""
    worktree = False
    for clone in (Path(out) / part / Path(base).name for part in ('rerun', 'tests')):
        if not clone.is_dir() or clone.is_symlink():
            continue
        worktree |= (clone / '.git').is_file()
        for child in clone.iterdir():
            if child.name in CLONE_KEEP:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
    if worktree:
        subprocess.run(['git', '-C', str(base), 'worktree', 'prune'], capture_output=True)


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + '.tmp')
    pending.write_text(json.dumps(value, indent=2) + '\n')
    pending.replace(path)


def status(root, **fields):
    path = Path(root) / 'manifest.json'
    value = read(path) if path.exists() else {}
    value.update(fields, updated_at=time.time())
    save(path, value)


def hashes(folder):
    """Identify bytes, executable bits and link text without following links outside the frozen bundle."""
    out = {}
    for p in sorted(Path(folder).rglob('*')):
        if p.is_symlink():
            out[str(p.relative_to(folder))] = {'symlink': str(p.readlink()), 'sha256': hashlib.sha256(str(p.readlink()).encode()).hexdigest()}
        elif p.is_file():
            with p.open('rb') as stream:
                metadata = p.stat()
                out[str(p.relative_to(folder))] = {'sha256': hashlib.file_digest(stream, 'sha256').hexdigest(),
                                                  'bytes': metadata.st_size, 'executable': metadata.st_mode & 0o111}
    return out


def root_suffix(path):
    """A short hash of a resolved path, for container tags that must not collide across studies (like loop._tag):
    containers.start removes an existing container of the same tag first."""
    return hashlib.sha256(str(Path(path).resolve()).encode()).hexdigest()[:12]


def restore_kit_files(package, work):
    """repro.snapshot_and_revert moved every top-level .hopt-repro/*.json into requests/, the kit's own files
    (expected.json, opencode.json, ...) with the captures. Put the non-capture ones back into work (a checkout's
    .hopt-repro) where absent, as verification.rerun_package does; the captures stay out."""
    from hopt.verification import CAPTURE_FILE
    for kit in sorted((Path(package) / 'requests').glob('*.json')):
        if kit.is_file() and not CAPTURE_FILE.fullmatch(kit.name) and not (Path(work) / kit.name).exists():
            shutil.copy(kit, Path(work) / kit.name)


def contained(root, relative):
    path = (Path(root) / relative).resolve()
    if not path.is_relative_to(Path(root).resolve()):
        raise ValueError('submission path escapes frozen output')
    return path


def verify_packet(packet, expected_digest):
    manifest = read(Path(packet) / 'byte-hashes.json')
    actual = hashes(packet)
    actual.pop('byte-hashes.json')
    if actual != manifest or hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest() != expected_digest:
        raise ValueError('frozen discovery packet changed')


def normalize_packages(items, root, prefix=''):
    """Reject one malformed producer package without losing the other submissions or frozen discovery fallback."""
    normalized = []
    for original in items:
        item = dict(original)
        declared = item.get('package') or ''
        if declared:
            relative = declared.removeprefix('/work/.hopt-repro/')
            try:
                if Path(relative).is_absolute():
                    raise ValueError('absolute package path is not allowed')
                candidate = contained(root, relative)
                problems = evidence_package.validate_tree(Path(root) / relative)
                if problems or not (candidate / 'patch.diff').is_file():
                    raise ValueError('; '.join(problems) or 'package has no patch.diff')
            except (OSError, ValueError) as error:
                item.update(package='', outcome='incomplete', limitations='Submitted package unavailable; preserved as incomplete.')
                item['provenance'] = {**item.get('provenance', {}), 'refused_package': declared,
                                      'package_error': f'{type(error).__name__}: {error}'}
            else:
                item['package'] = prefix + relative
        normalized.append(item)
    return normalized


def freeze_packet(session, destination, references):
    session, destination = Path(session), Path(destination)
    if destination.exists():
        raise ValueError('refuse to replace a discovery packet')
    final = destination
    destination = final.with_name(final.name + '.freezing')
    if destination.exists():
        destination.rename(final.with_name(final.name + f'.partial-{time.time_ns()}'))
    destination.mkdir(parents=True)
    for name in ('result.json', 'patch.diff', 'run.json', 'failed.json'):
        if (session / name).exists():
            shutil.copy2(session / name, destination / ('original-' + name))
    workspace = Path(read(session / 'run.json')['workspace'])
    # Dependencies and Git metadata are regenerable; original workspace remains untouched.
    shutil.copytree(workspace, destination / 'scratch', symlinks=True,
                    ignore=shutil.ignore_patterns('node_modules', '.git'))
    shutil.copytree(references, destination / 'references', symlinks=True)
    for path in (destination / 'references').rglob('*'):
        if path.is_file() and not path.is_symlink() and path.suffix in vanilla.TEXT_SUFFIXES:
            path.write_text(path.read_text().replace(str(Path(references).resolve()), 'references'))
    discovery = json.loads((session / 'result.json').read_text().replace(str(workspace), 'scratch'))
    for i, finding in enumerate(discovery['findings'], 1):
        if finding.get('package'):
            declared = finding['package']
            try:
                source = contained(Path(read(session / 'run.json')['repo']) / repro.WORK,
                                   declared.removeprefix('/work/.hopt-repro/'))
                if not (source / 'patch.diff').is_file():
                    raise ValueError('discovery package has no patch.diff')
                relative = f'packages/finding-{i}'
                evidence_package.copy_evidence(source, destination / relative, readonly=False)
                finding['package'] = relative
            except (OSError, ValueError) as error:
                finding.update(package='', package_error=f'{type(error).__name__}: {error}', declared_package=declared)
    save(destination / 'discovery.json', discovery)
    save(destination / 'limitations.json', {'source': str(session), 'frozen_at': time.time(), 'prior_sessions': 'ephemeral; new completion, not persistent resume',
        'excluded_regenerable_names': ['node_modules', '.git'], 'original_workspace_preserved': str(workspace),
        'path_translation': 'Evidence paths starting scratch/ are relative to this packet; original report bytes retained.'})
    manifest = hashes(destination)
    save(destination / 'byte-hashes.json', manifest)
    destination.rename(final)
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def sources(packet=None, inv=None):
    if packet:
        return [{**f, 'source_id': f'finding-{i}'} for i, f in enumerate(read(Path(packet) / 'discovery.json')['findings'], 1)]
    return [{**f, 'source_id': f'{p.parent.name}-finding-{i}'}
            for p in sorted((Path(inv) / 'assignments').glob('r01-explore-*/result.json'))
            for i, f in enumerate(read(p)['findings'], 1)]


def ingest_packet(inv, packet):
    """All vanilla candidates become questions once; no new discovery call and no edit to the input bundle."""
    return loop.ingest_packet_rows(Path(inv), Path(packet), sources(packet))


def incomplete(f, why, claimed=False):
    row = {k: f[k] for k in ('source_id', 'title', 'mechanism')} | {'outcome': 'incomplete', 'package': '', 'scope': f.get('reach', ''), 'limitations': why}
    return row | {'claimed_saving_pct': f.get('measured_saving_percent')} if claimed else row


def production_inputs(inv=None, packet=None):
    paths = ([Path(inv) / 'records.jsonl'] if inv else []) + ([Path(packet) / 'byte-hashes.json'] if packet else [])
    return {str(p.resolve()): hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None for p in paths}


# One arm-neutral sentence for every package carried forward unchanged (loop harvest or discovery fallback); how it
# was produced is private provenance, never judged text (judged evidence is not rewritten, so this is not blinding).
PRESERVED = 'Package preserved unchanged from earlier production evidence; not self-assessed as ready.'


def _stacked_lineage(inv, finding, dest, harvested, own):
    """Host lineage for a stacked loop package: the parent comes from the loop record, never from the producer.
    Writes lineage.json (and lineage/parent.diff plus baseline.json when the record's patch exists) beside the
    package evidence, outside work/ so run.sh's tree is unchanged. Never raises for a missing parent."""
    stacked = finding['stacked_on']
    value = {'stacked_on': stacked, 'source': 'loop-record', 'parent_item': None,
             'readiness_baseline': 'pinned-unmodified', 'credited': False}
    try:
        record = next((r for r in records.load(Path(inv) / 'records.jsonl') if r.get('id') == stacked), None)
    except (OSError, ValueError) as error:
        record, value['record_error'] = None, f'{type(error).__name__}: {error}'
    patch = Path((record or {}).get('body', {}).get('patch') or '')
    packaged = dest / 'work' / 'parent.diff'
    data = patch.read_bytes() if str(patch) not in ('', '.') and patch.is_file() and not patch.is_symlink() else None
    if data is None:
        value['status'] = 'parent record or its patch missing'
        if packaged.is_file() and not packaged.is_symlink():
            value['packaged_parent_sha256'] = hashlib.sha256(packaged.read_bytes()).hexdigest()
    else:
        digest = hashlib.sha256(data).hexdigest()
        value.update(parent_record_patch_sha256=digest, status='parent recorded from the loop record')
        if packaged.is_file() and packaged.read_bytes() != data:
            value['status'] = 'packaged work/parent.diff differs from the loop record; loop record kept'
        (dest / 'lineage').mkdir(exist_ok=True)
        parent_path = dest / 'lineage' / 'parent.diff'
        if parent_path.exists() and parent_path.read_bytes() != data:
            parent_path = dest / 'lineage' / ('host-parent-' + digest + '.diff')
        parent_path.write_bytes(data)
        value['parent_patch'] = str(parent_path.relative_to(dest))
        if not (dest / 'baseline.json').exists():
            save(dest / 'baseline.json', {'patch': 'lineage/parent.diff', 'sha256': digest, 'source_id': stacked})
        value['parent_item'] = next((item for item, sha in harvested.items() if sha == digest and item != own), None)
    if (dest / 'lineage.json').exists():
        (dest / 'lineage').mkdir(exist_ok=True)
        declared = (dest / 'lineage.json').read_bytes()
        (dest / 'lineage' / ('producer-lineage-' + hashlib.sha256(declared).hexdigest() + '.json')).write_bytes(declared)
        value['declared_lineage_sha256'] = hashlib.sha256(declared).hexdigest()
    save(dest / 'lineage.json', value)
    return value


def _harvest(folder, output, inv):
    """All-or-nothing harvest of existing loop packages: build every package in a private staging folder, then move
    the whole set into the submission. A refused or incomplete source becomes an explicit incomplete item instead of
    a partial copy or an exception that loses the rest of the bundle."""
    staging, final = folder / 'harvest-staging', folder / 'submission' / 'work' / 'harvest'
    if staging.exists():
        shutil.rmtree(staging)  # only ever an unfinished copy made by this function
    staging.mkdir(parents=True)
    items, harvested, log, stacked = [], {}, [], []
    present = {item['source_id']: item for item in output['items']}
    for report_path in sorted((Path(inv) / 'verification' / 'followup').glob('*/report.json')):
        report, name = read(report_path), report_path.parent.name
        prior = present.get('loop:' + name)
        if prior and prior.get('package'):
            log.append({'report': name, 'harvested': False, 'reason': 'already submitted for this source_id'})
            continue
        source = Path(report.get('package') or '')
        if not str(report.get('package') or '') or not (source / 'patch.diff').is_file():
            log.append({'report': name, 'harvested': False, 'reason': 'no package with patch.diff'})
            continue
        finding = report['finding']
        item = {'source_id': 'loop:' + name, 'title': finding['title'], 'mechanism': finding['mechanism'],
                'outcome': 'incomplete', 'package': 'work/harvest/' + name,
                'scope': (report.get('review') or {}).get('conditions', ''), 'limitations': PRESERVED,
                # A missing producer claim stays missing; the host measurement is not a claim.
                'claimed_saving_pct': (report.get('claims') or {}).get('own', finding.get('measured_saving_percent')),
                'provenance': {'kind': 'loop-harvest', 'report': name, 'reasons': report.get('reasons') or []}}
        try:
            evidence_package.copy_evidence(source, staging / name, evidence_package.HARVEST, readonly=False)
        except evidence_package.EvidenceError as error:
            item.update(package='', limitations='Package evidence refused: ' + '; '.join(error.errors)[:300])
            log.append({'report': name, 'harvested': False, 'reason': str(error)})
            items.append(item)
            continue
        harvested[item['source_id']] = hashlib.sha256((staging / name / 'patch.diff').read_bytes()).hexdigest()
        if finding.get('stacked_on'):
            stacked.append((item, finding, staging / name))
        log.append({'report': name, 'harvested': True})
        items.append(item)
    for item, finding, dest in stacked:  # after every copy, so a parent harvested later is still found
        item['provenance']['lineage'] = _stacked_lineage(inv, finding, dest, harvested, item['source_id'])
    if not any(row['harvested'] for row in log):
        shutil.rmtree(staging)
    elif final.exists():
        if hashes(final) != hashes(staging):
            raise RuntimeError(f'an earlier harvest differs from this one; preserve and reconcile: {final}')
        shutil.rmtree(staging)
    else:
        final.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(final)
    save(folder / 'submission' / 'harvest-log.json', log)
    replacements = {item['source_id']: item for item in items}
    output['items'] = [replacements.pop(item['source_id'], item) for item in output['items']]
    output['items'].extend(replacements.values())


def frozen_submission(folder):
    """Outer and inner binding of one frozen production output, for the assessment to check before and after it
    reads anything: submission.json equals submission/manifest.json, the input checkpoint exists, the submission tree
    still has its frozen hashes, and every package path stays inside it. Returns digests to bind into the assessment
    identity."""
    folder = Path(folder)
    outer, inner = folder / 'submission.json', folder / 'submission' / 'manifest.json'
    if not outer.is_file() or not inner.is_file() or read(outer) != read(inner):
        raise AssessmentStateError(f'frozen submission manifest missing or changed: {folder}')
    if not (folder / 'submission' / 'source-checkpoint.json').is_file():
        raise AssessmentStateError(f'frozen submission has no input checkpoint: {folder}')
    recorded = read(folder / 'frozen-output-hashes.json')
    if hashes(folder / 'submission') != recorded:
        raise AssessmentStateError(f'frozen submission evidence changed: {folder}')
    for item in read(outer)['items']:
        if item.get('package'):
            contained(folder / 'submission', item['package'])
    return {'submission_sha256': hashlib.sha256(outer.read_bytes()).hexdigest(),
            'frozen_hashes_sha256': hashlib.sha256(json.dumps(recorded, sort_keys=True).encode()).hexdigest()}


def recover_freeze(folder):
    """Roll forward prepared metadata without rerunning agents or replacing frozen evidence."""
    folder = Path(folder)
    pending = read(folder / 'freeze-pending.json')
    inv = Path(pending['inv']) if pending['inv'] else None
    packet = Path(pending['packet']) if pending['packet'] else None
    if production_inputs(inv, packet) != pending['source_checkpoint']:
        raise AssessmentStateError('prepared freeze inputs changed; preserve and reconcile')
    for name, value in (('source-checkpoint.json', pending['source_checkpoint']), ('manifest.json', pending['output'])):
        temporary = folder / 'submission' / (name + '.tmp')
        if temporary.exists() and temporary.name not in pending['evidence_hashes']:
            if temporary.is_symlink() or not temporary.is_file() or temporary.stat().st_nlink != 1:
                raise AssessmentStateError('partial freeze temporary metadata is not a regular private file')
            raw = temporary.read_bytes()
            if not (json.dumps(value, indent=2) + '\n').encode().startswith(raw):
                raise AssessmentStateError('partial freeze temporary metadata differs from prepared content')
            archive = folder / 'freeze-write-attempts'
            archive.mkdir(exist_ok=True)
            temporary.rename(archive / (name + '.' + str(time.time_ns()) + '.partial'))
    actual = {k: v for k, v in hashes(folder / 'submission').items()
              if k not in ('manifest.json', 'source-checkpoint.json')}
    if actual != pending['evidence_hashes']:
        raise AssessmentStateError('prepared freeze evidence changed; preserve and reconcile')
    if (folder / 'submission.json').exists():
        frozen_submission(folder)
        if read(folder / 'submission.json') != pending['output']:
            raise AssessmentStateError('prepared freeze output changed')
        return pending['output']
    for name, value in (('source-checkpoint.json', pending['source_checkpoint']), ('manifest.json', pending['output'])):
        path = folder / 'submission' / name
        if path.exists() and read(path) != value:
            raise AssessmentStateError('partial freeze metadata differs from its prepared binding')
        if not path.exists():
            save(path, value)
    recorded = folder / 'frozen-output-hashes.json'
    expected = hashes(folder / 'submission')
    if recorded.exists() and read(recorded) != expected:
        raise AssessmentStateError('partial freeze hash manifest differs from prepared evidence')
    if not recorded.exists():
        save(recorded, expected)
    save(folder / 'submission.json', pending['output'])  # Commit last so a process crash can roll forward the supporting metadata.
    return pending['output']


def freeze_output(folder, output, inv=None, packet=None):
    """Preserve existing loop packages even when no final packaging agent can be admitted."""
    folder = Path(folder)
    output = {**output, 'items': normalize_packages(output['items'], folder / 'submission')}
    raw_identity = hashlib.sha256(json.dumps(output, sort_keys=True).encode()).hexdigest()
    if (folder / 'freeze-pending.json').exists():
        if read(folder / 'freeze-pending.json')['raw_identity'] != raw_identity:
            raise AssessmentStateError('prepared submission output changed; preserve and reconcile')
        return recover_freeze(folder)
    if inv:
        _harvest(folder, output, inv)
    if packet:
        discovered = {f['source_id']: f for f in sources(packet)}
        for item in output['items']:
            finding = discovered.get(item['source_id'], {})
            if not item['package'] and finding.get('package'):
                source = contained(packet, finding['package'])
                relative = 'work/discovery/' + item['source_id']
                target = folder / 'submission' / relative
                shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True)
                assert hashes(source) == hashes(target), 'discovery fallback changed frozen package'
                item.update(package=relative, limitations=PRESERVED,
                            provenance={'kind': 'discovery-fallback', 'limitations': item.get('limitations', '')})
    (folder / 'submission').mkdir(parents=True, exist_ok=True)
    evidence = {k: v for k, v in hashes(folder / 'submission').items()
                if k not in ('manifest.json', 'source-checkpoint.json')}
    save(folder / 'freeze-pending.json', {'version': 1, 'output': output, 'raw_identity': raw_identity,
         'source_checkpoint': production_inputs(inv, packet), 'evidence_hashes': evidence,
         'inv': str(Path(inv).resolve()) if inv else None, 'packet': str(Path(packet).resolve()) if packet else None,
         'frozen_at': time.time()})
    return recover_freeze(folder)


def validate_tool(host_url):
    """The completion turn's metered replay command (validate.py CAPTURE_FOLDER KEYFILE): measure the pair through
    the arm's metering proxy, keep the raw requests and responses, and write measurement.json."""
    return ('import json,sys\nfrom pathlib import Path\nfrom hopt import measure\n'
        'folder=Path(sys.argv[1]); key=Path(sys.argv[2]).read_text().strip(); raw=folder/"raw-validation"; raw.mkdir(exist_ok=True)\n'
        'def post(url,body,k,betas=()):\n'
        f' response=measure.post_json({host_url!r}+"/v1/messages",body,k,betas)\n'
        ' n=len(list(raw.glob("*.json")))+1\n'
        ' (raw/f"{n:04d}.json").write_text(json.dumps({"request":body,"response":response,"betas":betas}))\n'
        ' return response\n'
        'try:\n result=measure.measure_pair(folder,key,post=post)\n'
        'except Exception as error:\n'
        # A replay the meter refused on every generation leaves no measurement: record why, so the assessment can
        # tell an item the budget stopped (production_refusals) from one that was never measured.
        ' kind="deferred" if type(error).__name__=="BudgetDeferred" else "error"\n'
        ' (folder/"measurement.json").write_text(json.dumps({"error":f"{type(error).__name__}: {error}","generations":{"all":{"failure":kind,"error":f"{type(error).__name__}: {error}"}}},indent=2)); raise\n'
        '(folder/"measurement.json").write_text(json.dumps(result,indent=2)); print(json.dumps(result,indent=2))\n')


def completion(folder, base, packet, inv, proxy, policy=None, turns=1, binaries=None, agent=AGENT, language='TypeScript',
               schema=COMPLETION, allowance=None, contract=CONTRACT):
    """One ordinary investigator (sequential fresh continuation calls), or final production packaging for a loop.
    The defaults are the 2026-11-14 Codex pilot's; the five-harness study (hopt.study) passes its own. A turn under a
    policy may run until its deadline (decision D12; agents.ask bounds each attempt by it again)."""
    claimed = 'claimed_saving_pct' in schema['properties']['items']['items']['properties']
    folder = Path(folder)
    final = folder / 'submission.json'
    if (folder / 'freeze-pending.json').exists():
        recover_freeze(folder)
    if final.exists():
        checkpoint = folder / 'submission' / 'source-checkpoint.json'
        if (inv or packet) and not checkpoint.exists():
            raise RuntimeError('legacy frozen submission lacks an input checkpoint; reconcile before reuse')
        if checkpoint.exists() and read(checkpoint) != production_inputs(inv, packet):
            raise RuntimeError('frozen submission inputs changed; archive the entire production generation before new work')
        if read(final) != read(folder / 'submission' / 'manifest.json'):
            raise RuntimeError('frozen submission manifest changed')
        if hashes(folder / 'submission') != read(folder / 'frozen-output-hashes.json'):
            raise RuntimeError('frozen submission evidence changed')
        return read(final)
    inputs = sources(packet, inv)
    for turn in range(turns, 0, -1):
        saved_turn = folder / f'turn{turn:02d}' / 'result.json'
        if not saved_turn.exists():
            continue
        result = read(saved_turn)
        agents.check_shape(result, schema)
        stop = production.over_ceiling(policy) if policy else None
        if result['done'] or turn == turns or stop:
            repo = folder / 'workspace' / Path(base).name
            if repo.is_dir():
                (folder / 'submission').mkdir(parents=True, exist_ok=True)
                repro.snapshot_and_revert(repo, folder / 'submission')
            elif not (folder / 'submission').is_dir():
                raise RuntimeError('saved completion has no workspace or snapshot; preserve and reconcile')
            return _freeze_completion(folder, result, stop or '', inputs, claimed, inv, packet)
        break
    if policy:
        try:
            production.admit(policy, folder / 'turn01')
        except production.ProductionStop as error:
            output = {'items': [incomplete(f, str(error), claimed) for f in inputs], 'notes': 'No further agent work admitted', 'stop': str(error), 'input_count': len(inputs)}
            return freeze_output(folder, output, inv, packet)
    workspace = folder / 'workspace'
    repo = workspace / Path(base).name
    if not ((repo / '.git').exists() and (folder / 'turn01').is_dir()):  # a stopped attempt resumes on its own tree
        repo = deps.clone(base, repo)
    repro.prepare(repo)
    key = workspace / 'session-token.key'
    key.write_text(proxy.token)
    tool = vanilla.prepare_measure_tool(workspace) / 'tools'
    # Same metered replay capability for A and B, with raw requests and responses preserved.
    (tool / 'validate.py').write_text(validate_tool(proxy.host_url))
    tag = f'pr-{folder.parent.name}-{folder.name}-{root_suffix(folder)}'
    mounts = [(executor.KIT, '/kit:ro'), (tool, f'{tool}:ro')]
    readable = [str(key), str(tool), str(executor.KIT)]
    for path in (packet, inv):
        if path:
            mounts.append((Path(path), f'{Path(path)}:ro'))
            readable.append(str(path))
    result = {'done': False, 'items': [], 'notes': 'No completion call admitted'}
    stop, interrupted = '', False
    (folder / 'stopped-by.json').unlink(missing_ok=True)  # a new attempt: an earlier attempt's stop is not this one's
    try:
        name = containers.start(tag, repo, language, mounts=mounts)
        for turn in range(1, turns + 1):
            prompt = contract + f'\nTarget {repo} at pinned commit, container {name}. All writes belong to your own /work.\n'
            prompt += f'Input candidate list (source_ids are stable): {json.dumps(inputs)}\n'
            if packet:
                prompt += f'Read the immutable packet {packet}. Relative evidence paths resolve there. Same generic reference assets/rulebook are in references/. This is ordinary CLI completion with matched information, no hopt orchestration. Do not rerun initial discovery.\n'
            if inv:
                prompt += f'Read the existing loop evidence and actual packages at {inv}. Assemble final unchanged optimization patches from those packages, preserving negative/incomplete candidates. You may complete tests, reproducible drivers and PR documentation as production, but do not invent or silently alter the loop optimization patch. Read those packages where they are, but write none of their host paths or loop record ids into your package files: copy what a package needs into its work/ and reword notes that cite them.\n'
            prompt += vanilla.api_note(proxy, key) + f'\nMetered cache replay: python3 {tool}/validate.py CAPTURE_FOLDER {key}. Keep all raw-validation files in each submitted package work/ evidence.\n'
            prompt += 'Set package to its path RELATIVE TO /work/.hopt-repro (e.g. submissions/finding-1). Include each source_id at least once; extra loop-raised mechanisms need explicit provenance. Set done true when finished honestly, including supported negative/incomplete conclusions.\n'
            if policy and allowance:
                prompt += allowance + ' ' + production.deadline_note(policy) + '\n'
            elif policy:
                prompt += f'Incremental allowance: 2 active production hours, $10 Sol token-proxy admission ceiling, at most4 ordinary turns or refinement rounds. All review/replication/drafting counts; this proxy is not paid API spend. Active deadline epoch: {read(policy)["deadline"]}. No new work after exhaustion; preserve partial evidence.\n'
            if turn > 1:
                prompt += f'This is a new sequential continuation session, not persistent resume. Prior explicit result: {json.dumps(result)}. Your previous files remain in your own workspace.\n'
            options = dict(agent)
            cli = options.pop('cli')
            options.update(dict(sandbox='workspace-write', writable_dirs=[Path.home() / '.docker/run']) if cli == 'codex'
                           else dict(tools='Read,Grep,Glob,Edit,Write,Bash'))
            if policy:
                options['production'] = str(policy)
            result = agents.ask(cli, prompt, schema, folder / f'turn{turn:02d}', repo,
                                production.remaining(policy) if policy else vanilla.TIMEOUT,
                                binaries=binaries, add_dirs=readable, **options)
            if result['done']:
                break
    except (StageStopped, production.OperatorStop):
        interrupted = True  # the stage resumes this workspace later: no snapshot, no freeze
        raise
    except (production.ProductionStop, agents.AgentProcessError, subprocess.TimeoutExpired, KeyboardInterrupt, ValueError) as error:
        stop = f'{type(error).__name__}: {error}'
        record_stop(folder, error, policy)
    finally:
        key.unlink(missing_ok=True)
        containers.stop(tag)
        if not interrupted:
            (folder / 'submission').mkdir(parents=True, exist_ok=True)
            repro.snapshot_and_revert(repo, folder / 'submission')
    return _freeze_completion(folder, result, stop, inputs, claimed, inv, packet)


def _freeze_completion(folder, result, stop, inputs, claimed, inv, packet):
    items = normalize_packages(result['items'], folder / 'submission' / 'work', prefix='work/')
    present = {i['source_id'] for i in items}
    items.extend(incomplete(f, stop or 'Not completed in the submitted production result', claimed) for f in inputs if f['source_id'] not in present)
    output = {'items': items, 'notes': result['notes'], 'stop': stop, 'input_count': len(inputs)}
    return freeze_output(folder, output, inv, packet)


def produce(config, family, session, keyfile):
    spec = read(config)
    assert spec['agent'] == AGENT
    root = Path(spec['root'])
    folder = root / 'production' / family / session
    folder.mkdir(parents=True, exist_ok=True)
    save(folder / 'implementation.json', {'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
         'three_arm_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), 'started_at': time.time()})
    policy = None
    if family in ('A', 'B'):
        verify_packet(root / 'packets' / session, spec['packet_hashes'][session])
        policy = folder / 'production-policy.json'
        if not policy.exists():
            save(policy, {'started_at': time.time(), 'deadline': time.time() + spec['limits']['active_seconds'],
                          'proxy_admission_usd': spec['limits']['proxy_admission_usd'], 'sessions': []})
        packet = folder / 'input'
        if not packet.exists():
            deps_copy = subprocess.run(['cp', '-cR', str(root / 'packets' / session), str(packet)], capture_output=True)
            if deps_copy.returncode:
                shutil.copytree(root / 'packets' / session, packet, symlinks=True)
        assert hashes(packet) == hashes(root / 'packets' / session)
    else:
        packet = None
    inv = Path(spec['c_investigation']) if family == 'C' else folder / ('b-' + session) if family == 'B' else None
    if family == 'B' and not (inv / 'investigation.json').exists():
        loop.init(inv, spec['harness'], spec['repo'], 'TypeScript', spec['goal'], rulebook=packet / 'references' / 'rulebook.json', explore=loop.EXPLORE_DEFAULTS)
        conf = read(inv / 'investigation.json')
        conf.update(agent={**AGENT, 'production': str(policy)}, continuation_packet=str(packet), production_contract=CONTRACT +
                    f'\nInput evidence is relative to {packet}. Incremental allowance:2 active hours, $10 Sol token-proxy admission (not API money), max4 refinement rounds with up to3 workers; all review, replication and drafting counts. Deadline epoch:{read(policy)["deadline"]}.', hard_budget=True)
        save(inv / 'investigation.json', conf)
        ingest_packet(inv, packet)
    if family == 'C':
        conf = read(inv / 'investigation.json')
        if not (inv / 'investigation.pre-three-arm.json').exists():
            shutil.copy2(inv / 'investigation.json', inv / 'investigation.pre-three-arm.json')
        conf['production_contract'] = CONTRACT
        conf.setdefault('mid_run_amendment', {'time': time.time(), 'study': str(config), 'at_round': loop.load_state(inv)['round'], 'vanilla_inputs': False})
        save(inv / 'investigation.json', conf)
    ledger = inv / 'api-ledger.jsonl' if inv else folder / 'api-ledger.jsonl'
    stop = ''
    try:
        cap = spec['api_caps_usd']['C_lifetime' if family == 'C' else family + '_per_packet']
        with meter.Meter(Path(keyfile).read_text().strip(), cap, ledger, hard_cap=True,
                         deadline=read(policy)['deadline'] if policy else None,
                         evidence_dir=ledger.with_name(ledger.stem + '-evidence')) as proxy:
            if inv:
                try:
                    loop.run(inv, spec['limits']['C_max_total_rounds' if family == 'C' else 'B_max_rounds'],
                             key=proxy.token, post=production.guarded_post(proxy.measured_post(), policy), budget=cap)
                except (production.ProductionStop, agents.AgentProcessError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                    stop = f'{type(error).__name__}: {error}'
            completion(folder, spec['repo'], packet, inv, proxy, policy,
                       turns=spec['limits']['A_max_turns'] if family == 'A' else 1)
    except KeyboardInterrupt:
        stop = 'active wall deadline or external interrupt; partial evidence preserved'
    finally:
        if not (folder / 'submission.json').exists():
            freeze_output(folder, {'items': [incomplete(f, stop or 'Production interrupted; partial evidence retained')
                for f in sources(packet, inv)], 'notes': 'Partial production freeze', 'stop': stop, 'input_count': len(sources(packet, inv))}, inv)
        accounting_known, bound = True, False
        try:
            bound = meter.spent(ledger) >= cap
            if policy:
                conf = read(policy)
                bound |= time.time() >= conf['deadline'] or production.spent_usd(conf) >= conf['proxy_admission_usd']
        except (production.ProductionStop, ValueError):
            accounting_known = False
        bound |= any(row.get('refusal_kind') in ('budget', 'deadline') for row in meter.rows(ledger))
        save(folder / 'production-status.json', {'family': family, 'session': session, 'finished_at': time.time(), 'stop': stop,
            'cap_bound': bound, 'accounting_known': accounting_known,
            'api_ledger': str(ledger), 'policy': str(policy) if policy else None, 'inv': str(inv) if inv else None})


def evaluation_key(package):
    """Scripts can read or execute any shipped file; include contents and executable bits."""
    return hashlib.sha256(json.dumps(hashes(package), sort_keys=True).encode()).hexdigest()


class AssessmentStateError(ValueError):
    """Saved evidence cannot safely be reused or replayed without reconciliation."""


def required_files(package):
    """Keep executable paths fixed. The documents may also sit in a loop snapshot layout (work/work/<doc> or
    work/submissions/*/work/<doc>), resolved from the package root; byte-identical copies count as one. Raises
    ValueError for a package tree with any symlink, hard link or special file, and for differing document copies."""
    package = Path(package)
    errors = evidence_package.validate_tree(package)
    if errors:
        raise ValueError('package tree refused: ' + '; '.join(errors))
    result = {name: (package / name).is_file() for name in evidence_package.REQUIRED}
    docs, errors = evidence_package.resolve_documents(package)
    ambiguous = [e for e in errors if e.startswith('ambiguous')]
    if ambiguous:
        raise ValueError('; '.join(ambiguous))
    for name, doc in docs.items():
        result[name] = False if doc is None else True if doc['path'] == name else doc['path']
    return result


def baseline_patch(package):
    """The declared parent patch (byte-bound) or None. Lineage only: the assessment never builds on it."""
    value, errors = evidence_package.read_baseline(package)
    if errors:
        raise ValueError('; '.join(errors))
    return None if value is None else contained(package, value['patch'])


ASSESSMENT_VERSION = {'version': 3, 'readiness_baseline': 'pinned-unmodified', 'replay_input': 'host-rebuilt',
                      'tree': 'no-links'}


def _rebuilt_sources(rerun, workspace):
    """{arm: (folder, label)} for the host rerun's captures: verification's persisted pair (rerun['captures'], bug =
    base build, fixed = variant build) when it reports one, else the label-swapped output inside its clone."""
    if rerun.get('captures'):
        pair = Path(rerun['captures'])
        return {'pair': pair}, {'bug': ('pair', 'bug'), 'fixed': ('pair', 'fixed')}
    work = Path(workspace) / repro.WORK / 'rerun'
    return {'base': work / 'base', 'variant': work / 'variant'}, {'bug': ('base', 'fixed'), 'fixed': ('variant', 'bug')}


def _replay_input(rerun, workspace, package, out):
    """Snapshot the host-rebuilt captures into out/rebuilt (exact bytes, manifest) and build out/replay from them.
    Raises EvidenceError when they are unavailable: the submitted captures are never replayed instead."""
    folders, arms = _rebuilt_sources(rerun, workspace)
    for name in ('rebuilt', 'replay'):
        if (out / name).exists():
            shutil.rmtree(out / name)  # derived copies from an attempt that never started a replay
    snapshot = {}
    for name, folder in folders.items():
        if not folder.is_dir():
            raise evidence_package.EvidenceError(['host-rebuilt captures unavailable; the submitted captures are '
                                                  f'never replayed: no {name} rerun output'])
        snapshot[name] = evidence_package.copy_evidence(folder, out / 'rebuilt' / name, include=None)
    manifest = evidence_package.replay_folder({arm: (out / 'rebuilt' / name, label) for arm, (name, label) in arms.items()},
                                              package / 'requests', out / 'replay')
    return {'source': 'host-rebuilt', 'rebuilt_sha256': evidence_package.manifest_digest(snapshot),
            'replay_manifest_sha256': evidence_package.manifest_digest(manifest)}


def _deferral(out):
    """The shared request accounting of a refused replay (pairs.deferral_state), or None when none was saved."""
    from hopt import pairs
    path = out / 'replay' / 'pairs-report.json'
    report = read(path) if path.is_file() else {}
    if report.get('replay_status') != 'deferred':
        return None
    return pairs.deferral_state(report.get('request_accounting'))


def _recover_replay(out, identity, post, key):
    """A replay that started but left no checks checkpoint. Only a durable outcome bound to these exact replay bytes
    and settings (pairs.saved_outcome 'match'), or a refusal that provably forwarded nothing, is recovered, and
    neither is charged again; anything else stays for reconciliation."""
    from hopt import pairs
    marker = read(out / 'replay-started.json')
    pending = marker.get('checks')
    if marker.get('identity') != identity or not pending or evidence_package.replay_unchanged(out / 'replay'):
        raise AssessmentStateError('interrupted assessment replay has no checks checkpoint; reconcile before replaying')
    if evidence_package.manifest_digest(read(out / 'replay' / 'replay-manifest.json')) != \
            pending['replay_input']['replay_manifest_sha256']:
        raise AssessmentStateError('interrupted assessment replay input changed; reconcile before replaying')
    report, state = pairs.saved_outcome(out / 'replay', post=post, paid=key is not None)
    if state['state'] == 'match':
        lost = [f for f in _generation_failures(report.get('measurement')) if f['failure'] == 'transient']
        if lost:  # a partial measurement: the measured generation is kept, the lost one replayed (_replay_checks)
            # The marker names what is kept before the report leaves its place: a kill in between must not make the
            # next run measure, and pay for, the kept generation again.
            pending = {**pending, 'kept_generations': _keep_measured(out, lost, unlink=False)}
            save(out / 'replay-started.json', {**marker, 'checks': pending})
            (out / 'replay' / 'pairs-report.json').unlink(missing_ok=True)
            if (marker.get('accounting') or {}).get('transport') == 'meter':
                pending = _exempt_retry(out, pending, post, marker['accounting'],
                                        _new_cost(report.get('measurement'), lost))
            text = 'transient: generation(s) not measured: ' + '; '.join(f"{f['model']}: {f['error']}" for f in lost)
            return {**pending, 'infrastructure': text, 'infrastructure_transient': True,
                    'replay_errors': [*pending.get('replay_errors', []), text]}
        return {**pending, 'live': report, 'recovered': 'durable replay outcome reused; not charged again'}
    deferral = _deferral(out)
    if deferral and deferral['state'] == 'zero-forward':
        return {**pending, 'budget_limited': 'replay refused before any request was forwarded', 'replay_deferral': deferral}
    # The process died during the replay (a kill, a reboot, an operator stop after some requests). When the meter
    # can price everything it forwarded since the marker, that spend is kept and the replay starts again; spend it
    # cannot price waits for `hopt.meter reconcile`, after which this same path resumes.
    # Only a metered replay can prove what it spent: without a ledger the spend is unknowable and stays a stop.
    metered = (marker.get('accounting') or {}).get('transport') == 'meter'
    span = measure.ledger_delta(marker['accounting']) if metered else {'unknown': 'the replay had no metered ledger'}
    if span['unknown'] is None:
        text = (f'interrupted replay: the assessment stopped during attempt {pending.get("replay_attempts", 1)}; '
                f'${span["settled_usd"]:g} already spent is kept')
        pending = _exempt_retry(out, pending, post, marker['accounting'])
        return {**pending, 'infrastructure': text, 'infrastructure_transient': True,
                'partial_cost_usd': round(pending.get('partial_cost_usd', 0.0) + span['settled_usd'], 6),
                'replay_errors': [*pending.get('replay_errors', []), text]}
    ledger = getattr(post, 'ledger', None)
    raise AssessmentStateError(f'interrupted assessment replay ({state["state"]}, deferral '
                               f'{(deferral or {}).get("state")}) with spend the meter cannot price '
                               f'({span["unknown"]}); run `python3 -m hopt.meter reconcile {ledger}` '
                               '(add --unknown-at-bound for rows of unknown cost), then run assess again')


REPLAY_ATTEMPTS = 3  # a replay that hit transient infrastructure is retried, at most this many attempts in all
REPLAY_WAITS = (120, 600)  # seconds before the 2nd and 3rd attempt


def _exempt_retry(out, checked, post, before, kept_usd=0.0):
    """D17: what a failed replay attempt cost (the ledger span from before, less kept_usd: the generations it measured
    that the retry keeps) is taken out of the arm's assessment cap, so retries never use up the budget other items
    need; the meter's bound_usd still counts it, and the ledger keeps every dollar. One exemption per item and attempt
    start offset: the recovery of a killed attempt that was already exempted adds nothing. Spend the ledger cannot
    price is never exempted (it waits for reconcile and then counts against the cap)."""
    exempt = getattr(post, 'exempt', None)
    delta = measure.ledger_delta(before)
    usd = round(delta['settled_usd'] - kept_usd, 6)
    if exempt is None or delta['unknown'] or before.get('offset') is None or usd <= 0:
        return checked
    if not exempt(usd, f"{out.name}:{before['offset']}", item=out.name, attempt=checked.get('replay_attempts')):
        return checked  # this attempt was exempted before a kill: the item's own figure must not count it twice
    return {**checked, 'retry_exempt_usd': round(checked.get('retry_exempt_usd', 0.0) + usd, 6)}


def _new_cost(measurement, lost):
    """What this attempt paid for the generations it measured and the retry keeps (a kept one was paid earlier)."""
    lost = {f['model'] for f in lost}
    return sum(g.get('cost_usd') or 0 for m, g in ((measurement or {}).get('generations') or {}).items()
               if m not in lost and not g.get('kept'))


def _keep_measured(out, lost, unlink=True):
    """Archive a partial pairs report (its bytes stay under replay/replay-outcomes) and name the generations the retry
    keeps: every one but those a transient failure lost (D17b: only the lost generation is measured again).
    unlink=False leaves the report in place for a caller that must first record what is kept."""
    from hopt import pairs
    saved = out / 'replay' / 'pairs-report.json'
    data = saved.read_bytes()
    pairs._archive_report(out / 'replay', saved)
    if unlink:
        saved.unlink()
    digest, lost = hashlib.sha256(data).hexdigest(), {f['model'] for f in lost}
    generations = (json.loads(data).get('measurement') or {}).get('generations') or {}
    return {'report': f'replay/replay-outcomes/pairs-report-{digest[:16]}.json', 'sha256': digest,
            'models': sorted(m for m in generations if m not in lost)}


def _kept_generations(out, checked):
    """{model: generation result} a retry keeps, read from the archived report whose sha256 checked names; {} when
    there is none or its bytes changed (then every generation is measured again)."""
    kept = checked.get('kept_generations') or {}
    path = out / kept['report'] if kept.get('report') else None
    if not kept.get('models') or path is None or not path.is_file() or \
            hashlib.sha256(path.read_bytes()).hexdigest() != kept.get('sha256'):
        return {}
    generations = (read(path).get('measurement') or {}).get('generations') or {}
    return {m: generations[m] for m in kept['models'] if m in generations}


def _failure_kind(error):
    """(kind, reasons): 'unmeasurable', 'replay' (a deterministic replay failure) or 'transient' (anything verification
    reports as another kind: a later replay may measure it). Tolerates replay_failure returning (kind, reasons) or
    {'kind': ..., 'reasons': ...}."""
    try:
        value = __import__('hopt.verification', fromlist=['replay_failure']).replay_failure(error)
        kind, reasons = ((value.get('kind'), value.get('reasons')) if isinstance(value, dict) else
                         (value[0], value[1] if len(value) > 1 else []) if isinstance(value, (tuple, list)) else (value, []))
    except Exception:  # noqa: BLE001 - an unclassifiable failure is never retried
        return 'replay', []
    return (kind if kind in ('unmeasurable', 'replay') else 'transient'), list(reasons or [])


def _generation_failures(measurement):
    from hopt.verification import _failures
    return _failures((measurement or {}).get('generations'))


def unjudged_generations(checks):
    """Why a replay measurement cannot support a refutation: a planned generation that is missing, or that failed for
    any reason but a permanent refusal (a capability limit, a request this generation refuses). [] otherwise."""
    measurement = (checks.get('live') or {}).get('measurement')
    if not measurement or measurement.get('generations') is None:
        return []
    planned = (checks.get('identity') or {}).get('models') or []
    why = [f'{m}: not replayed' for m in planned if m not in measurement['generations']]
    return why + [f"{f['model']}: {f['error']}" for f in _generation_failures(measurement) if f['failure'] != 'refused']


def transient(checked):
    """A saved replay that hit transient infrastructure and is retried by the next assessment (never cached across
    findings): every run of assess starts it with a fresh in-run retry budget."""
    return bool(checked.get('infrastructure_transient'))


def _checkpoint_transient(out, checked, before, post=None, kept_usd=0.0):
    """Save a transient replay failure as a retryable checkpoint (checks.json) and drop the start marker, so a stop
    while waiting, or the abort once the in-run retries are spent, resumes at this replay. The attempt's settled spend
    is added to partial_cost_usd (it stays in the meter ledger) and, less kept_usd, exempted from the cap first
    (_exempt_retry); unknown spend keeps the marker and needs reconcile."""
    delta = measure.ledger_delta(before)
    checked.update(_exempt_retry(out, checked, post, before, kept_usd))
    checked['partial_cost_usd'] = round(checked.get('partial_cost_usd', 0.0) + delta['settled_usd'], 6)
    if delta['unknown']:
        checked['unknown_cost'] = delta['unknown']
    save(out / 'checks.json', checked)
    if delta['unknown']:
        raise AssessmentStateError('replay spend is unknown; reconcile before continuing assessment')
    (out / 'replay-started.json').unlink(missing_ok=True)


def _replay_checks(out, checked, post, key, sleep=time.sleep):
    """The paid replay of out/replay. A transient infrastructure failure, or a measurement a transient failure kept
    from one generation, is retried in this run (REPLAY_WAITS apart, REPLAY_ATTEMPTS in all; replay_attempts counts
    every attempt, replay_errors keeps each error and partial_cost_usd the spend of the failed ones, which is in the
    meter ledger too). A retry after a partial measurement replays only the lost generation and keeps the measured
    one's bytes and cost (kept_generations); what failed attempts cost is exempted from the arm's cap (_exempt_retry).
    Once those are spent the item is not finalized: a retryable checkpoint is saved and
    InfrastructureDown aborts the assessment, which resumes here with a fresh budget. A patched request the API
    refuses is the package's own failure (replay_refused). OperatorStop and a host that cannot work raise; when the
    meter proves the aborted attempt settled nothing, the start marker goes, so the next assess replays it anew."""
    from hopt import pairs
    checked = dict(checked)
    for name in ('budget_limited', 'replay_deferral', 'infrastructure', 'infrastructure_transient', 'unmeasurable',
                 'replay_refused', 'live'):
        checked.pop(name, None)
    verification = __import__('hopt.verification', fromlist=['replayable'])
    # Captures the replay cannot send are no verdict on the package, and are settled before any paid call.
    if why := verification.replayable(out / 'replay', 'anthropic-messages'):
        return {**checked, 'unmeasurable': why}
    for attempt in range(1, REPLAY_ATTEMPTS + 1):
        checked['replay_attempts'] = checked.get('replay_attempts', 0) + 1
        before = measure.ledger_state(post)
        if key is not None:  # the ledger position goes in the marker: a killed attempt's spend is then recoverable
            save(out / 'replay-started.json', {'identity': checked['identity'], 'checks': checked,
                                               'accounting': before})
        kept, kept_usd = _kept_generations(out, checked), 0.0
        try:
            live = pairs.check(out / 'replay', key, post, kept=kept) if kept else pairs.check(out / 'replay', key, post)
        except meter.BudgetDeferred as error:
            checked['budget_limited'] = str(error)
            deferral = _deferral(out)
            if deferral is not None:
                checked['replay_deferral'] = deferral
                if deferral['state'] == 'unknown':
                    checked['unknown_cost'] = 'replay deferral with unknown forwarded requests'
            return checked
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            if isinstance(error, production.OperatorStop) or isinstance(error, OSError) and error.errno in FATAL_ERRNO:
                delta = measure.ledger_delta(before)
                if delta['unknown'] is None and not delta['settled_usd']:
                    (out / 'replay-started.json').unlink(missing_ok=True)
                raise
            (kind, reasons), text = _failure_kind(error), f'{type(error).__name__}: {error}'
            if kind == 'unmeasurable':
                checked['unmeasurable'] = text
                return checked
            if kind == 'replay':
                refused = bool(reasons) and str(reasons[0]).startswith(verification.PATCHED_REFUSAL)
                checked['replay_refused' if refused else 'infrastructure'] = reasons[0] if refused else text
                checked['replay_errors'] = [*checked.get('replay_errors', []), text]
                return checked
        else:
            lost = [f for f in _generation_failures(live.get('measurement')) if f['failure'] == 'transient']
            if not lost:
                checked['live'] = live
                if missing := unjudged_generations(checked):
                    checked['infrastructure'] = 'replay incomplete: ' + '; '.join(missing)
                return checked
            text = 'transient: generation(s) not measured: ' + '; '.join(f"{f['model']}: {f['error']}" for f in lost)
            if (out / 'replay' / 'pairs-report.json').exists():  # the retry measures the lost generation(s) only
                checked['kept_generations'] = _keep_measured(out, lost)
                kept_usd = _new_cost(live.get('measurement'), lost)
        checked['replay_errors'] = [*checked.get('replay_errors', []), text]
        checked.update(infrastructure=text, infrastructure_transient=True)
        if key is not None:
            _checkpoint_transient(out, checked, before, post, kept_usd)
        if attempt == REPLAY_ATTEMPTS:
            raise InfrastructureDown(f'replay of {out.name} failed for transient reasons {REPLAY_ATTEMPTS} times in '
                                     f'this run ({text}); assess stops unfinished and resumes this item when re-run')
        sleep(REPLAY_WAITS[attempt - 1])
        for name in ('infrastructure', 'infrastructure_transient'):
            checked.pop(name)


def assessment_identity(package, base, language, key):
    """What a saved checks.json must match to be this package's assessment."""
    return {'package': evaluation_key(package), 'commit': subprocess.check_output(
        ['git', '-C', str(base), 'rev-parse', 'HEAD'], text=True, stderr=subprocess.DEVNULL).strip(),
        'language': language, 'models': list(measure.REPLAY_MODELS or ()),
        'fallback_model': measure.REPLAY_FALLBACK, 'paid': key is not None,
        'assessment': ASSESSMENT_VERSION}


def assess_package(package, base, out, post, key, language='TypeScript', cache=None, *, retry_deferred=True,
                   sleep=time.sleep):
    """Prescribed output checks only. Never creates or repairs a submitted package. cache (a dict shared across one
    assessment) reuses the checks of an identical patch and capture set under another finding id, so the same
    replay is never paid for twice. Published assessment generations set retry_deferred=False to keep their
    evidence immutable; un-published, proven zero-forward refusals can resume under the existing meter, and an
    un-published replay that hit transient infrastructure is retried until REPLAY_ATTEMPTS (_replay_checks retries it
    within the run first). Once the checks are final, the clones under out are pruned (prune_clones).

    Readiness is measured against the unmodified pinned commit (protocol 4.1): a declared parent is recorded as
    lineage, never applied to the baseline. The replay input is the host-rebuilt captures, never the submitted ones."""
    package, out = Path(package), Path(out)
    out.mkdir(parents=True, exist_ok=True)
    refused = evidence_package.validate_tree(package)
    if refused:
        checked = {'required_files': {}, 'patch': {'ok': False, 'detail': 'not run: package tree refused'},
                   'package_error': 'package tree refused before any read: ' + '; '.join(refused)}
        save(out / 'tree-refusal.json', checked)
        return checked
    before = hashes(package)
    identity = assessment_identity(package, base, language, key)
    cache_key = json.dumps(identity, sort_keys=True)
    if (out / 'checks.json').exists():
        checked = read(out / 'checks.json')
        if checked.get('identity') != identity:
            raise AssessmentStateError('saved assessment identity differs; preserve it and use a new assessment output')
        if checked.get('unknown_cost'):
            ledger = getattr(post, 'ledger', None)
            try:  # reconciled since: the ledger now prices everything, so the saved stop no longer holds
                known = ledger is not None and meter.spent(ledger) is not None
            except ValueError:
                known = False
            if not known:
                raise AssessmentStateError('saved replay spend is unknown; run `python3 -m hopt.meter reconcile '
                                           f'{ledger}` (add --unknown-at-bound for rows of unknown cost), then '
                                           'run assess again')
            checked['reconciled_unknown_cost'] = checked.pop('unknown_cost')
            save(out / 'checks.json', checked)
        if checked.get('budget_limited') and key is not None and retry_deferred:
            recovered = _recover_replay(out, identity, post, key)
            history = out / 'deferred-checks'
            history.mkdir(exist_ok=True)
            raw = (out / 'checks.json').read_bytes()
            (history / (hashlib.sha256(raw).hexdigest() + '.json')).write_bytes(raw)
            if recovered.get('budget_limited') or transient(recovered):  # an interrupted retry is replayed too
                recovered = _replay_checks(out, recovered, post, key, sleep)
            return _finish_checks(out, recovered, post, key, cache, cache_key, base)
        if transient(checked) and key is not None and retry_deferred:
            history = out / 'retried-checks'
            history.mkdir(exist_ok=True)
            raw = (out / 'checks.json').read_bytes()
            (history / (hashlib.sha256(raw).hexdigest() + '.json')).write_bytes(raw)
            return _finish_checks(out, _replay_checks(out, checked, post, key, sleep), post, key, cache, cache_key, base)
        if cache is not None and _cacheable(checked):
            cache[cache_key] = {'checks': checked, 'out': str(out)}
        _prune_final(out, checked, base)
        return checked
    if (out / 'replay-started.json').exists():
        checked = _recover_replay(out, identity, post, key)
        if transient(checked):
            checked = _replay_checks(out, checked, post, key, sleep)
        assert hashes(package) == before, 'assessment changed frozen production evidence'
        return _finish_checks(out, checked, post, key, cache, cache_key, base)
    if cache is not None and cache_key in cache:
        checked = {**cache[cache_key]['checks'], 'reused_from': cache[cache_key]['out']}
        save(out / 'checks.json', checked)
        return checked
    checked = {'identity': identity}
    refused = evidence_package.validate_tree(package)
    if refused:  # nothing inside is read, applied or executed
        checked.update(patch={'ok': False, 'detail': 'package tree refused before any read'}, required_files={},
                       package_error='package tree refused: ' + '; '.join(refused))
        save(out / 'checks.json', checked)
        return checked
    counts = {arm: len(measure.captures(package / 'requests', arm)) for arm in ('bug', 'fixed')}
    checked['workload'] = {**counts, 'minimum': executor.MIN_REQUESTS,
                           'ok': counts['bug'] == counts['fixed'] and counts['bug'] >= executor.MIN_REQUESTS}
    checked['patch'] = verification_patch(base, package)
    checked['lineage'] = evidence_package.lineage(package)
    try:
        checked['required_files'] = required_files(package)
    except (ValueError, KeyError) as error:
        checked.update(required_files={}, package_error=str(error))
        save(out / 'checks.json', checked)
        return checked
    if checked['workload']['ok'] and checked['patch']['ok'] and all(checked['required_files'].values()):
        workspace = out / 'rerun' / Path(base).name
        rerun = lambda: __import__('hopt.verification', fromlist=['rerun_package']).rerun_package(  # noqa: E731
            package, base, workspace, language, f'assess-{out.name}-{root_suffix(out)}')
        checked['rerun'] = _host_retry(checked, 'rebuild', out, rerun,
                                       lambda r: r.get('infrastructure') and (r.get('detail') or 'rebuild infrastructure')) \
            or {'ok': False, 'infrastructure': True, 'detail': checked['infrastructure']}
        if checked['rerun'].get('infrastructure') and (why := infrastructure_down(path=out)):
            raise _host_down(f'host rerun hit infrastructure ({why}): {checked["rerun"].get("detail")}')
        checked.update(_host_retry(checked, 'regression', out, lambda: _regression(package, base, out, language),
                                   lambda r: (r.get('tests') or {}).get('returncode') == DOCKER_EXEC_FAILED
                                   and 'docker exec failed (exit 125)') or {})
        if checked['rerun']['ok'] and checked.get('tests', {}).get('returncode') == 0:
            try:
                checked['replay_input'] = _replay_input(checked['rerun'], workspace, package, out)
            except evidence_package.EvidenceError as error:
                checked['replay_blocked'] = str(error)
            else:
                checked = _replay_checks(out, checked, post, key, sleep)
    assert hashes(package) == before, 'assessment changed frozen production evidence'
    return _finish_checks(out, checked, post, key, cache, cache_key, base)


DOCKER_EXEC_FAILED = 125  # docker exec's own failure (the container or daemon), never the command's exit code


def _regression(package, base, out, language):
    """The package's regression.sh on a fresh clone with the patch staged over its work files."""
    clone = deps.clone(base, out / 'tests' / Path(base).name, fresh=True)
    repro.prepare(clone)
    shutil.copytree(package / 'work', clone / repro.WORK, dirs_exist_ok=True)
    restore_kit_files(package, clone / repro.WORK)
    applied = __import__('hopt.verification', fromlist=['apply_over_work']).apply_over_work(clone, package / 'patch.diff')
    result = {'staging': applied}
    if applied['ok']:
        tag = f'regression-{out.name}-{root_suffix(out)}'
        name = containers.start(tag, clone, language)
        try:
            tested = deps._exec(name, 'sh ' + repro.WORK + '/regression.sh')
            result['tests'] = {'returncode': tested.returncode, 'stdout': tested.stdout, 'stderr': tested.stderr}
        finally:
            containers.stop(tag)
    return result


def _host_retry(checked, step, out, run, failed):
    """D17d: a rebuild or regression run that failed on a host error (an OS, Docker or subprocess error, a timeout
    under load, or a result failed() names) runs once more before its result is final; checked['host_retries']
    records each retry. A failure of the package itself (tests fail, the patch does not apply, captures differ) is a
    result and never retried; a host that cannot work at all (infrastructure_down) aborts at once. When the second
    run raises too, checked['infrastructure'] says so and None is returned: the item is final as not judged."""
    for attempt in (1, 2):
        try:
            result = run()
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            if isinstance(error, (InfrastructureDown, production.OperatorStop)):
                raise
            if why := infrastructure_down(error, out):
                raise _host_down(f'host {step} hit infrastructure ({why}): {error}') from error
            text = f'{type(error).__name__}: {error}'
            if attempt == 2:
                checked['infrastructure'] = f'host {step} failed on a host error twice: {text}'
                return None
        else:
            text = failed(result)
            if attempt == 2 or not text:
                return result
            if why := infrastructure_down(path=out):
                raise _host_down(f'host {step} hit infrastructure ({why}): {text}')
        checked['host_retries'] = [*checked.get('host_retries', []), {'step': step, 'error': str(text)[:2000]}]


def _cacheable(checked):
    return not checked.get('budget_limited') and not checked.get('replay_blocked') \
        and not checked.get('infrastructure_transient') and not checked.get('operator_not_judged')


def _prune_final(out, checked, base):
    """Prune the clones once nothing may retry these checks (a deferred or transient replay may still be retried)."""
    if base is not None and not checked.get('budget_limited') and not transient(checked):
        prune_clones(out, base)


def _finish_checks(out, checked, post, key, cache, cache_key, base=None):
    if key is not None and getattr(post, 'ledger', None) is not None:
        try:
            meter.spent(post.ledger)
        except ValueError as error:
            checked['unknown_cost'] = str(error)
    save(out / 'checks.json', checked)
    if checked.get('unknown_cost'):
        raise AssessmentStateError('replay spend is unknown; reconcile before continuing assessment')
    if cache is not None and _cacheable(checked):
        cache[cache_key] = {'checks': checked, 'out': str(out)}
    _prune_final(out, checked, base)
    return checked


REFUSAL_FILES = ('measurement.json', 'pairs-report.json')  # what the measure tool and pairs.check write per replay
REFUSAL_SCAN_LIMIT = 8 << 20  # bytes: a larger file is not read for refusal evidence


def _budget_refusal(generation):
    """Whether one generation record shows the meter's budget or deadline refusal (failure "deferred"; a record from
    before failure classes, as the pilot's, by the meter's budget_exceeded reply without an accounting kind)."""
    error = str(generation.get('error') or '')
    return generation.get('failure') == 'deferred' or not generation.get('failure') and 'budget_exceeded' in error \
        and 'accounting' not in error


def production_refusals(package):
    """Package files (relative paths) that record a paid replay of this item the production meter refused for budget
    or deadline: a measurement.json or pairs-report.json whose generation failed as deferred, or a pairs report
    deferred as a whole. They are written by the measure tool in the producer's workspace, so the producer could edit
    them: production_budget_checks only believes them when the arm's own ledger recorded such a refusal."""
    found = []
    for path in sorted(Path(package).rglob('*')) if package and Path(package).is_dir() else []:
        if path.name not in REFUSAL_FILES or path.is_symlink() or not path.is_file() or \
                path.stat().st_size > REFUSAL_SCAN_LIMIT:
            continue
        try:
            report = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(report, dict):
            continue
        measurement = report.get('measurement') if isinstance(report.get('measurement'), dict) else report
        generations = measurement.get('generations') if isinstance(measurement.get('generations'), dict) else {}
        if report.get('replay_status') == 'deferred' or any(isinstance(g, dict) and _budget_refusal(g)
                                                            for g in generations.values()):
            found.append(str(path.relative_to(package)))
    return found


# Checks that are the package's own result: an item that fails one keeps its outcome whatever production refused.
OWN_FAULTS = (lambda c: c.get('package_error'), lambda c: (c.get('patch') or {}).get('ok') is False,
              lambda c: (c.get('staging') or {}).get('ok') is False,
              lambda c: (c.get('rerun') or {}).get('ok') is False and not (c.get('rerun') or {}).get('infrastructure'),
              lambda c: (c.get('tests') or {}).get('returncode') not in (None, 0),
              lambda c: c.get('replay_refused'), lambda c: c.get('unmeasurable'))


STOPS = 'infrastructure-stops.jsonl'  # per item: one row per run of assess that stopped on it (InfrastructureDown)


def record_stop_run(out, error, host=False):
    """D17c: the assessment's own count of the runs that stopped on this item; --not-judged reads it. host: the
    whole machine could not work (a full disk, a dead Docker daemon): written down, but not held against the item
    that happened to be current."""
    Path(out).mkdir(parents=True, exist_ok=True)
    with (Path(out) / STOPS).open('a') as stream:
        stream.write(json.dumps({'time': time.time(), 'error': str(error)[:2000], **({'host': True} if host else {})}) + '\n')


def stop_runs(out):
    """The runs that stopped on this item for its own replay or checks; a host-wide stop does not count."""
    return [row for row in meter.rows(Path(out) / STOPS) if not row.get('host')]


def unfinished(out):
    """Whether an item has no final checks: none saved, or a transient checkpoint the next run retries."""
    path = Path(out) / 'checks.json'
    return not path.exists() or transient(read(path))


def operator_not_judged(out, entry, identity, base=None):
    """D17c: final checks for an item the operator recorded as not judged (study.assess --not-judged) after the
    assessment stopped on it in entry['runs'] runs: an infrastructure check, so never refuted and never ready
    (assessment_outcome), keeping what the item's checks held before except a measurement. Never cached for another
    finding: the decision is about this item."""
    saved = read(Path(out) / 'checks.json') if (Path(out) / 'checks.json').exists() else {}
    if saved.get('identity') not in (None, identity):
        raise AssessmentStateError('saved assessment identity differs; preserve it and use a new assessment output')
    checks = {'required_files': {}, **{k: v for k, v in saved.items() if k not in ('live', 'infrastructure_transient')},
              'identity': identity, 'operator_not_judged': {k: entry[k] for k in ('runs', 'time')},
              'infrastructure': f"not judged: the assessment stopped on this item for infrastructure in {entry['runs']} "
                                'runs, and the operator recorded it as not judged'}
    save(Path(out) / 'checks.json', checks)
    _prune_final(Path(out), checks, base)
    return checks


def production_budget_checks(item, checks, production_state=None, package=None):
    """D13: budget-unknown only for an item whose own evidence shows a paid call refused for budget. The assessment's
    own refusal is already checks['budget_limited'] (_replay_checks). A production refusal counts for an unmeasured
    item with a package and no failure of its own (OWN_FAULTS) when a package file records the refused replay
    (production_refusals) and the arm's host-written stage state confirms the meter refused for budget or deadline;
    producer prose has no authority, and an item without a package keeps its own outcome."""
    state = production_state or {}
    if state.get('accounting_known') is False:
        checks = {**checks, 'production_accounting_unknown': state.get('accounting_errors', [])}
    if checks.get('budget_limited') or (checks.get('live') or {}).get('measurement') or not package \
            or checks.get('operator_not_judged') \
            or any(fault(checks) for fault in OWN_FAULTS):
        return checks
    refusals = state.get('refusals')
    host = ('api-refusal' in (state.get('ceilings_hit') or ()) or bool((refusals or {}).get('budget') or
            (refusals or {}).get('deadline'))) if 'refusals' in state or 'ceilings_hit' in state \
        else state.get('cap_bound') is True  # a stage closed before refusals were recorded
    found = production_refusals(package) if host else []
    if found:
        return {**checks, 'budget_limited': 'the production meter refused a paid replay of this item for budget',
                'production_refusal': found}
    return checks


def verification_patch(base, package):
    from hopt.verification import patch_check
    return patch_check(base, package / 'patch.diff')


def assessment_outcome(checks, judgment):
    """Missing evidence/refused spend cannot be a refutation or a passing submission."""
    if checks.get('operator_not_judged'):
        return 'incomplete'  # given up by the operator after repeated infrastructure stops: never judged
    if checks.get('budget_limited') or checks.get('unknown_cost'):
        return 'budget-unknown'
    required = (checks.get('workload', {}).get('ok') and checks.get('patch', {}).get('ok') and all(checks.get('required_files', {}).values())
                and len(checks.get('required_files', {})) == 5 and checks.get('rerun', {}).get('ok')
                and checks.get('tests', {}).get('returncode') == 0 and checks.get('live', {}).get('measurement'))
    if not required:
        return 'incomplete'
    if judgment['outcome'] == 'refuted' and (checks.get('infrastructure') or unjudged_generations(checks)):
        return 'incomplete'  # a generation infrastructure kept from measuring may carry the saving: not judged
    return judgment['outcome']


def assess_study(config, keyfile):
    """Blind final assessment of immutable outputs. No production agent receives feedback."""
    spec = read(config)
    root = Path(spec['root'])
    rows = []
    for family, names in (('A', ['s01', 's02', 's03']), ('B', ['s01', 's02', 's03']), ('C', ['c01'])):
        for name in names:
            folder = root / 'production' / family / name
            assert (folder / 'production-status.json').exists(), 'freeze every producing arm before assessment'
            assert hashes(folder / 'submission') == read(folder / 'frozen-output-hashes.json')
            for i, item in enumerate(read(folder / 'submission.json')['items'], 1):
                rows.append((family, name, i, folder, item))
    random.Random(0).shuffle(rows)
    private, summaries, cache = {}, {}, {}
    with contextlib.ExitStack() as stack:
        proxies = {family: stack.enter_context(meter.Meter(Path(keyfile).read_text().strip(), 2,
                    root / 'assessment-private' / family / 'api-ledger.jsonl', hard_cap=True,
                    evidence_dir=root / 'assessment-private' / family / 'api-evidence')) for family in ('A', 'B', 'C')}
        for n, (family, name, index, folder, item) in enumerate(rows, 1):
            fid = f'F{n:03d}'
            out = root / 'assessment-private' / 'checks' / fid
            public = root / 'anonymous-outputs' / fid
            public.mkdir(parents=True, exist_ok=True)
            try:
                package = contained(folder / 'submission', item['package']) if item['package'] else None
            except ValueError:
                package = None
            checks = {'required_files': {}}
            if package and package.is_dir():
                try:
                    checks = assess_package(package, spec['repo'], out, proxies[family].measured_post(), proxies[family].token,
                                            cache=cache.setdefault(family, {}),
                                            retry_deferred=not (public / evidence_package.MANIFEST).exists())
                except (AssessmentStateError, InfrastructureDown, production.OperatorStop):
                    raise
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                    checks.update(infrastructure=f'{type(error).__name__}: {error}')
                    try:
                        meter.spent(root / 'assessment-private' / family / 'api-ledger.jsonl')
                    except ValueError:
                        checks['unknown_cost'] = True
            evidence_package.publish(package if package and package.is_dir() else None,
                                     Path(checks.get('reused_from') or out), public)
            checks = production_budget_checks(item, checks, read(folder / 'production-status.json'),
                                              package if package and package.is_dir() else None)
            report = {'index': index, 'accounting': 'Production cost (agent subscription usage and API spend) is recorded centrally; it is not part of readiness.', 'finding': {'title': item['title'], 'mechanism': item['mechanism'],
                      'scope': item['scope'], 'limitations': item['limitations']}, 'package': 'package' if package else None,
                      'status': 'prepared', 'checks': checks, 'reasons': [], 'measurement': checks.get('live', {}).get('measurement')}
            anonymous = v3_eval.anonymous_report(report, fid)
            anonymous['package'] = 'package' if package else None
            save(public / 'report.json', anonymous)
            judgment = {'outcome': 'incomplete', 'why': 'Missing prescribed frozen-output evidence', 'evidence': []}
            if checks.get('live', {}).get('measurement'):
                judgment = agents.ask('codex', 'Assess this frozen anonymous submission against the PR-ready contract below. '
                    'Read report.json, package patch/work/tests/PR draft, and pinned target source. Check actual independent patch, '
                    'original real-code repro, behavioral regression coverage, trustworthy cache/cost benefit in declared scope, '
                    'raw usage/model/regime/padding limits, applicability/tradeoffs and PR draft. A passing exit code alone is not '
                    'a meaningful test. Request-only counterfactuals are not real patches. Never repair, edit or return improvements '
                    'to production. Refuted requires positive contradictory evidence; missing files, infrastructure or budget cannot '
                    'refute a candidate. Ready requires every item supported. Cite anonymous files.\n' + RUBRIC,
                    ASSESSMENT, root / 'assessment-private' / 'assessor' / fid, public, 1200,
                    model='gpt-6.1-sol', effort='high', isolate=True, add_dirs=[spec['repo']])
            outcome = assessment_outcome(checks, judgment)
            report.update(outcome=outcome, judgment=judgment)
            report['status'] = 'verified' if outcome == 'ready' else 'rejected' if outcome == 'refuted' else 'prepared'
            report['reasons'] = [judgment['why']]
            anonymous = v3_eval.anonymous_report(report, fid)
            anonymous['package'] = 'package' if package else None
            save(public / 'report.json', anonymous)
            private[fid] = {'family': family, 'session': name, 'index': index, 'source_id': item['source_id'],
                            'production': str(folder), 'ready': outcome == 'ready', 'outcome': outcome}
            summaries[fid] = {'outcome': outcome, 'why': judgment['why']}
            assert hashes(folder / 'submission') == read(folder / 'frozen-output-hashes.json')
        save(root / 'assessment-private' / 'identity.json', private)
        save(root / 'assessment-results.json', summaries)
    # Existing blinded grouping/audit helpers consume these shapes; keys remain outside readable directories.
    grouping, audit = root / 'anonymous-grouping', root / 'anonymous-audit'
    grouping.mkdir(exist_ok=True)
    listing = []
    for fid in private:
        report = read(root / 'anonymous-outputs' / fid / 'report.json')
        listing.append({'id': fid, 'title': report['finding']['title'], 'mechanism': report['finding']['mechanism']})
        evidence_package.copy_published(root / 'anonymous-outputs' / fid, grouping / fid)
    save(grouping / 'listing.json', listing)
    evidence_package.seal_packet(grouping, 'listing.json')
    ready = [fid for fid, row in private.items() if row['ready']]
    other = [fid for fid, row in private.items() if not row['ready']]
    chosen = ready + random.Random(0).sample(other, min(10, len(other)))
    random.Random(0).shuffle(chosen)
    audit.mkdir(exist_ok=True)
    audit_items, audit_key = [], {}
    for i, fid in enumerate(chosen, 1):
        aid = f'A{i:03d}'
        report = read(root / 'anonymous-outputs' / fid / 'report.json')
        evidence_package.copy_published(root / 'anonymous-outputs' / fid, audit / aid)
        audit_items.append({'id': aid, 'title': report['finding']['title'], 'mechanism': report['finding']['mechanism'],
                            'status': report['status'], 'package': f'{aid}/package' if report['package'] else None})
        audit_key[aid] = {'fid': fid, 'ready': private[fid]['ready']}
    save(audit / 'items.json', audit_items)
    evidence_package.seal_packet(audit, 'items.json')
    save(root / 'assessment-private' / 'audit-key.json', audit_key)


def proxy_cost(folders):
    known, unknown = 0, []
    for folder in dict.fromkeys(map(str, folders)):
        if not (Path(folder) / 'session.json').exists():
            continue  # an admission without any invocation is not a model call
        try:
            known += agents.session_cost(folder)
        except ValueError:
            unknown.append(folder)
    return {'proxy_usd': None if unknown else known, 'known_proxy_subtotal_usd': known, 'unknown_sessions': unknown}


def ledger_cost(path):
    rows = meter.rows(path)
    try:
        return {'actual_api_usd': meter.spent(path), 'unknown': False}
    except ValueError:
        return {'actual_api_usd': None, 'known_api_subtotal_usd': sum(r.get('cost_usd') or 0 for r in rows), 'unknown': True}


def production_cost(config, family, session):
    spec = read(config)
    folder = Path(spec['root']) / 'production' / family / session
    if family == 'C':
        inv = Path(spec['c_investigation'])
        calls = [p.parent for pattern in ('assignments/*/session.json', 'verification/*/*/review/session.json',
                                          'verification/*/*/execute/session.json') for p in inv.glob(pattern)]
        calls += [p.parent for p in folder.glob('turn*/session.json')]
    else:
        policy = folder / 'production-policy.json'
        calls = read(policy)['sessions'] if policy.exists() else []
        inv = folder / ('b-' + session) if family == 'B' else None
    ledger = inv / 'api-ledger.jsonl' if inv else folder / 'api-ledger.jsonl'
    return {**proxy_cost(calls), **ledger_cost(ledger)}


def financial_report(config):
    spec = read(config)
    root = Path(spec['root'])
    rows, paid = {}, []
    for family, sessions in (('A', spec['pairs']), ('B', spec['pairs']), ('C', ['c01'])):
        for session in sessions:
            costs = production_cost(config, family, session)
            source = v3_eval.session_cost(Path(spec['origin_v3_root']) / 'vanilla' / session) if family != 'C' else 0
            proxy, api = costs['proxy_usd'], costs['actual_api_usd']
            rows[family + '/' + session] = {**costs, 'attributed_discovery_comparison_usd': source,
                'end_to_end_comparison_usd': None if proxy is None or api is None else source + proxy + api,
                'latency': read(root / 'production' / family / session / 'execution.json')}
            paid.append(costs)
    assessment = {f: ledger_cost(root / 'assessment-private' / f / 'api-ledger.jsonl') for f in ('A', 'B', 'C')}
    paid.extend(assessment.values())
    historical = spec['historical_actual_api_usd']
    known = sum(historical.values()) + sum(p.get('actual_api_usd') if p.get('actual_api_usd') is not None else p['known_api_subtotal_usd'] for p in paid)
    unknown = any(p.get('unknown') for p in paid)
    assessed_calls = [p.parent for p in (root / 'assessment-private').glob('assessor/*/session.json')]
    assessed_calls += [root / 'assessment-private' / d for d in ('grouping-agent', 'auditor')]
    return {'production': rows, 'assessment_api': assessment, 'assessment_agent_proxy': proxy_cost(assessed_calls),
            'historical_actual_api_usd': historical, 'study_actual_api_usd_including_history': None if unknown else known,
            'known_api_subtotal_usd': known, 'unknown_api_cost': unknown,
            'shared_discovery_cash_counted_once': True, 'C_lifetime_includes_its_pre_amendment_spend': True,
            'proxy_is_not_subscription_bill': True, 'Qwen_historical_CLI_unknown_attempts_not_in_study_proxy': True}


def run_study(config, keyfile):
    """Fixed seven-producer schedule, with one pipeline at a time and a safe two-hour stop for A/B."""
    spec = read(config)
    root = Path(spec['root'])
    freeze = read(root / 'freeze.json')
    assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() == freeze['commit']
    for name, digest in freeze['source_sha256'].items():
        assert hashlib.sha256(Path(name).read_bytes()).hexdigest() == digest, name
    lock = root / 'study-runner.lock'
    import fcntl
    with lock.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        processes = {}
        guard = __import__('threading').RLock()

        def run(family, session):
            folder = root / 'production' / family / session
            folder.mkdir(parents=True, exist_ok=True)
            if (folder / 'production-status.json').exists() and (folder / 'submission.json').exists():
                return
            policy = folder / 'production-policy.json'
            if family != 'C' and not policy.exists():
                start = time.time()
                save(policy, {'started_at': start, 'deadline': start + spec['limits']['active_seconds'],
                              'proxy_admission_usd': spec['limits']['proxy_admission_usd'], 'sessions': []})
            command = [sys.executable, '-m', 'hopt.three_arm', 'produce', str(config), family, session, '--key-file', str(keyfile)]
            with (folder / 'host.log').open('a') as log:
                process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                execution = {'pid': process.pid, 'command': command, 'started_at': time.time(), 'family': family, 'session': session,
                             'status': 'running', 'freeze': freeze}
                save(folder / 'execution.json', execution)
                with guard:
                    processes[family + '/' + session] = execution
                    status(root, stage='active continuation production', processes=processes,
                           next='fixed A batch -> B s01/s02/s03 -> C checkpoint resume -> frozen assessment')
                print('Started', family, session, 'PID', process.pid, 'UTC epoch', execution['started_at'], flush=True)
                try:
                    process.wait(timeout=max(.001, production.remaining(policy)) if family != 'C' else None)
                except subprocess.TimeoutExpired:
                    execution['deadline_stop_at'] = time.time()
                    for name in read(policy)['sessions']:
                        p = Path(name) / 'process.json'
                        if p.exists():
                            info = read(p)
                            if info.get('returncode') is None:
                                try:
                                    os.killpg(info['pgid'], signal.SIGTERM)
                                except ProcessLookupError:
                                    pass
                    os.killpg(process.pid, signal.SIGINT)
                    try:
                        process.wait(timeout=20)  # artifact/cancellation grace, never a new admission
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
            execution.update(returncode=process.returncode, finished_at=time.time(), status='finished', costs=production_cost(config, family, session))
            save(folder / 'execution.json', execution)
            with guard:
                processes[family + '/' + session] = execution
                status(root, stage='continuation producer settled', processes=processes,
                       completed_productions=[key for key, value in processes.items() if value['status'] == 'finished'])
            assert (folder / 'submission.json').exists(), f'No frozen submission after {family}/{session}; inspect {folder}/host.log'
            assert process.returncode == 0, f'Unexpected producer failure in {family}/{session}; assessment held; inspect {folder}/host.log'
            print('Finished', family, session, process.returncode, execution['costs'], flush=True)

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda s: run('A', s), spec['pairs']))
        for session in spec['pairs']:
            run('B', session)
        run('C', 'c01')
        status(root, stage='all submissions frozen; independent assessment active', processes=processes)
        assess_study(config, keyfile)
        v3_eval.group_packet(root / 'anonymous-grouping', root / 'assessment-private' / 'grouping-agent')
        v3_eval.judge_packet(root / 'anonymous-audit', root / 'assessment-private' / 'auditor', RUBRIC)
        audit_key = read(root / 'assessment-private' / 'audit-key.json')
        verdicts = read(root / 'anonymous-audit' / 'independent-verdicts.json')
        save(root / 'financial-report.json', financial_report(config))
        save(root / 'human-adjudication-packet.json', {'mechanism_map': str(root / 'anonymous-grouping' / 'proposed-map.json'),
             'mechanism_rationales': str(root / 'anonymous-grouping' / 'proposed-groups.json'),
             'audit_verdicts': str(root / 'anonymous-audit' / 'independent-verdicts.json'),
             'required_audit_ids': v3_eval.human_audit_ids(audit_key, verdicts),
             'questions': ['Approve or correct the anonymous mechanism map and identify any previously known mechanisms for recall scoring.',
                           'Judge required audit items correct/wrong; if wrong, specify corrected ready/incomplete/refuted/budget-unknown outcome and evidence. User judgments override.'],
             'approved_by_user': False})
        status(root, stage='required human mechanism-map/audit adjudication', processes=processes,
               human_packet=str(root / 'human-adjudication-packet.json'), final_conclusions='pending required user adjudication')


def descriptive_results(config, mechanisms, adjudication):
    """Apply user-approved grouping and audit outcomes; no v3 +2 threshold or superiority inference."""
    if not adjudication.get('mechanism_map_approved_by_user'):
        raise ValueError('required user mechanism-map approval missing')
    if not adjudication.get('known_answer_checked_by_user') or 'known_answer_mechanisms' not in adjudication:
        raise ValueError('required explicit binding of known mechanisms for recall scoring missing')
    root = Path(read(config)['root'])
    identity = read(root / 'assessment-private' / 'identity.json')
    if set(mechanisms) != set(identity):
        raise ValueError('mechanism map must cover every anonymous submission')
    audit_key = read(root / 'assessment-private' / 'audit-key.json')
    verdicts = adjudication['audit_verdicts']
    validity = v3_eval.verifier_validity({aid: {'replicated': r['ready']} for aid, r in audit_key.items()}, verdicts, True)
    validity['ready_audited'] = validity.pop('replicated_audited')
    validity['ready_wrong'] = validity.pop('replicated_wrong')
    if validity['pending_user'] or validity['unaudited']:
        raise ValueError('required user audit adjudication incomplete')
    outcomes = {fid: r['outcome'] for fid, r in identity.items()}
    for aid, entries in verdicts.items():
        entries = entries if isinstance(entries, list) else [entries]
        user = next((r for r in entries if r.get('by') == 'user'), None)
        if user and user.get('verdict') == 'wrong':
            if user.get('outcome') not in ('ready', 'incomplete', 'refuted', 'budget-unknown'):
                raise ValueError('wrong audit judgment requires corrected outcome')
            outcomes[audit_key[aid]['fid']] = user['outcome']
    known = set(adjudication.get('known_answer_mechanisms', []))
    ready = {}
    for fid, row in identity.items():
        name = row['family'] + '/' + row['session']
        ready.setdefault(name, set())
        if outcomes[fid] == 'ready' and mechanisms[fid] not in known:
            ready[name].add(mechanisms[fid])
    pairs = {s: {'A': sorted(ready.get('A/' + s, set())), 'B': sorted(ready.get('B/' + s, set())),
                 'B_minus_A_count': len(ready.get('B/' + s, set())) - len(ready.get('A/' + s, set()))}
             for s in ('s01', 's02', 's03')}
    return {'validity': validity, 'ready_mechanisms': {k: sorted(v) for k, v in ready.items()} if validity['valid'] else None,
            'pairs': pairs if validity['valid'] else None,
            'outcomes': outcomes, 'known_answer_mechanisms': sorted(known),
            'interpretation': 'Descriptive continuation only; no superiority/winner inferred, especially from incomplete/budget-unknown outputs.'}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python3 -m hopt.three_arm')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('produce')
    p.add_argument('config', type=Path)
    p.add_argument('family', choices=['A', 'B', 'C'])
    p.add_argument('session')
    p.add_argument('--key-file', type=Path, required=True)
    a = sub.add_parser('assess')
    a.add_argument('config', type=Path)
    a.add_argument('--key-file', type=Path, required=True)
    a = sub.add_parser('audit')
    a.add_argument('config', type=Path)
    a = sub.add_parser('run-study')
    a.add_argument('config', type=Path)
    a.add_argument('--key-file', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'produce':
        produce(args.config, args.family, args.session, args.key_file)
    elif args.command == 'assess':
        assess_study(args.config, args.key_file)
    elif args.command == 'run-study':
        run_study(args.config, args.key_file)
    else:
        root = Path(read(args.config)['root'])
        v3_eval.judge_packet(root / 'anonymous-audit', root / 'assessment-private' / 'auditor', RUBRIC)


if __name__ == '__main__':
    main()
