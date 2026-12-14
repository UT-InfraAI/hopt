"""Evidence packages: validation, exact copies with manifests, document resolution, lineage metadata and the
host-rebuilt replay input. Standard library only; no agent, API or container calls.

Policies:
- Reject every symlink, special file and hard-linked file in a package tree, whatever it points at. The whole tree is
  validated from metadata (lstat, readlink) before any file content is read. Reads open with O_NOFOLLOW against the
  directory fd from os.fwalk and refuse an inode that changed since validation.
- Copies never rewrite bytes. A manifest (sha256, size and executable bits of every file, plus the baseline/lineage
  binding) is checked after every copy and at every later hop. Blinding therefore cannot rely on rewriting evidence:
  the judge's verdict is partially blind (package structure can reveal how it was produced).
- Documents: the flat work/PR.md and work/README.md win. Otherwise only the loop snapshot layouts work/work/<doc> and
  work/submissions/*/work/<doc> are candidates, anchored to the package root. A candidate beside a run.sh that differs
  from work/run.sh is dropped. Byte-identical candidates collapse to one; differing candidates are ambiguous.
- A declared parent (baseline.json) and host lineage (lineage.json) are metadata only. Final readiness is assessed
  against the unmodified pinned commit; no declared parent is a credit baseline.
- The paid replay input is built from host-rebuilt captures, never from the submitted bytes.
"""

import hashlib
import json
import os
import re
import shutil
import stat
from pathlib import Path, PurePosixPath

EVIDENCE = ('patch.diff', 'requests', 'work', 'result.json', 'baseline.json', 'lineage.json', 'lineage')
HARVEST = EVIDENCE
REQUIRED = ('patch.diff', 'work/run.sh', 'work/regression.sh')
DOCS = ('work/PR.md', 'work/README.md')
REPLAY_METADATA = ('labels.json', 'conditions.json', 'betas.json')
MANIFEST = 'evidence-manifest.json'
PACKET_MANIFEST = 'packet-evidence-manifest.json'
SHA256_HEX = frozenset('0123456789abcdef')


class EvidenceError(ValueError):
    """One or more integrity problems. errors lists all of them."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__('; '.join(self.errors))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _inside(root_real, path_real):
    return path_real == root_real or path_real.startswith(root_real + os.sep)


def classify_symlink(root, rel):
    """Diagnostic tags for a link: external/internal, dangling, chained, dir/file. Reads no file content."""
    link = os.path.join(root, rel)
    target = os.readlink(link)
    tags = ['external' if not _inside(os.path.realpath(root), os.path.realpath(link)) else 'internal']
    if os.path.islink(os.path.join(os.path.dirname(link), target)):
        tags.append('chained')
    if not os.path.exists(link):
        tags.append('dangling')
    else:
        tags.append('dir' if os.path.isdir(link) else 'file')
    return tags, target


def _walk(root):
    """(rel, lstat) for every entry below root, never following a link."""
    for dirpath, dirnames, filenames, dirfd in os.fwalk(root, follow_symlinks=False):
        rel_dir = PurePosixPath(Path(dirpath).relative_to(root).as_posix())
        for name in dirnames + filenames:
            yield str(rel_dir / name), os.stat(name, dir_fd=dirfd, follow_symlinks=False)


def validate_tree(root):
    """Every problem in the tree, from metadata only. An empty list means content may be read."""
    root = Path(root)
    try:
        top = os.lstat(root)
    except FileNotFoundError:
        return [f'package root missing: {root}']
    if not stat.S_ISDIR(top.st_mode):
        return [f'package root is not a real directory: {root}']
    errors = []
    for rel, st in sorted(_walk(root)):
        if any(ord(c) < 32 for c in rel):
            errors.append(f'unsafe file name: {rel!r}')
        if stat.S_ISLNK(st.st_mode):
            tags, target = classify_symlink(root, rel)
            errors.append(f'symlink ({", ".join(tags)}): {rel} -> {target}')
        elif stat.S_ISREG(st.st_mode):
            if st.st_nlink > 1:
                errors.append(f'hard-linked file: {rel}')
        elif not stat.S_ISDIR(st.st_mode):
            errors.append(f'special file: {rel}')
    return errors


def _selected(rel, include):
    return include is None or rel.split('/', 1)[0] in include


def _entry(data, mode):
    return {'sha256': _sha(data), 'bytes': len(data), 'executable': stat.S_IMODE(mode) & 0o111}


def _read_files(root, include):
    """(rel, bytes, mode) for every selected regular file. Caller must have validated the tree."""
    out = []
    for dirpath, _, filenames, dirfd in os.fwalk(root, follow_symlinks=False):
        rel_dir = PurePosixPath(Path(dirpath).relative_to(root).as_posix())
        for name in filenames:
            rel = str(rel_dir / name)
            if not _selected(rel, include):
                continue
            before = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode):
                raise EvidenceError([f'not a regular file at read time: {rel}'])
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dirfd)
            try:
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino) or st.st_nlink > 1:
                    raise EvidenceError([f'file changed during read: {rel}'])
                with os.fdopen(os.dup(fd), 'rb') as stream:
                    data = stream.read()
            finally:
                os.close(fd)
            out.append((rel, data, st.st_mode))
    return sorted(out)


def _read_one(package, rel):
    """Bytes of one regular file, or None. Rejects '..', absolute paths and any link component under package."""
    parts = PurePosixPath(rel).parts
    if not parts or PurePosixPath(rel).is_absolute() or '..' in parts:
        return None
    if has_link_component(package, rel):
        return None
    path = Path(package, *parts)
    if not path.is_file():
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        return stream.read()


def has_link_component(package, rel):
    """True if any component from package (exclusive) down to rel is a symlink. Anchored to package, not cwd."""
    current = Path(package)
    for part in PurePosixPath(rel).parts:
        current = current / part
        if current.is_symlink():
            return True
        if not current.exists():
            return False
    return False


def file_manifest(root, include=None):
    """{rel: {sha256, bytes, executable}} for selected files, after a full-tree validation."""
    errors = validate_tree(root)
    if errors:
        raise EvidenceError(errors)
    return {rel: _entry(data, mode) for rel, data, mode in _read_files(root, include)}


def _metadata(files_bytes):
    """Baseline/lineage binding recorded in the manifest, computed from the copied bytes themselves."""
    meta = {'baseline': None, 'lineage': None}
    if 'baseline.json' in files_bytes:
        try:
            value = json.loads(files_bytes['baseline.json'])
        except ValueError:
            value = None
        patch = value.get('patch') if isinstance(value, dict) else None
        patch = str(PurePosixPath(patch)) if isinstance(patch, str) and patch else None
        meta['baseline'] = {'file_sha256': _sha(files_bytes['baseline.json']), 'patch': patch,
                            'declared_sha256': value.get('sha256') if isinstance(value, dict) else None,
                            'patch_sha256': _sha(files_bytes[patch]) if patch in files_bytes else None}
    if 'lineage.json' in files_bytes:
        meta['lineage'] = {'file_sha256': _sha(files_bytes['lineage.json'])}
    return meta


def manifest_digest(manifest):
    return _sha(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode())


def _check_disjoint(source, dest):
    a, b = os.path.realpath(source), os.path.realpath(dest)
    if _inside(a, b) or _inside(b, a):
        raise EvidenceError([f'copy source and destination overlap: {source} {dest}'])


def copy_evidence(package, dest, include=EVIDENCE, readonly=True):
    """Copy the allowlisted evidence of package to a new dest, byte-exact, executable bits kept (read-only unless
    readonly=False, which keeps the source permission bits). Returns the manifest. Nothing is created when the
    source tree is invalid, and a partial copy is removed."""
    package, dest = Path(package), Path(dest)
    _check_disjoint(package, dest)
    errors = validate_tree(package)
    if errors:
        raise EvidenceError(errors)
    files = _read_files(package, include)
    contents = {rel: data for rel, data, _ in files}
    meta = _metadata(contents)
    baseline = meta['baseline']
    if baseline and baseline['patch'] is not None and baseline['patch'] not in contents:
        raise EvidenceError([f'baseline patch is not part of the copied evidence: {baseline["patch"]}'])
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.mkdir()
    try:
        for rel, data, mode in files:
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), stat.S_IMODE(mode) & (0o555 if readonly else 0o777))
        manifest = {'version': 1, 'files': {rel: _entry(data, mode) for rel, data, mode in files}, 'metadata': meta,
                    'excluded': sorted({rel.split('/', 1)[0] for rel, _ in _walk(package)} - set(include))
                    if include is not None else []}
        problems = verify(dest, manifest)
        if problems:
            raise EvidenceError(['copy did not reproduce the evidence: ' + p for p in problems])
    except BaseException:
        shutil.rmtree(dest)  # a partial copy is never left behind as evidence
        raise
    return manifest


def verify(root, manifest):
    """Every difference between root and manifest (missing, extra, changed bytes or executable bits, binding)."""
    errors = validate_tree(root)
    if errors:
        return errors
    files = _read_files(root, None)
    actual = {rel: _entry(data, mode) for rel, data, mode in files}
    expected = manifest['files']
    errors += [f'missing evidence file: {rel}' for rel in sorted(expected.keys() - actual.keys())]
    errors += [f'unexpected evidence file: {rel}' for rel in sorted(actual.keys() - expected.keys())]
    errors += [f'evidence file changed: {rel}' for rel in sorted(expected.keys() & actual.keys())
               if expected[rel] != actual[rel]]
    if _metadata({rel: data for rel, data, _ in files}) != manifest['metadata']:
        errors.append('baseline/lineage binding changed')
    return errors


def copy_hop(source, dest, manifest):
    """Re-copy an already verified evidence copy. Verifies before and after."""
    problems = verify(source, manifest)
    if problems:
        raise EvidenceError(['evidence changed before copy: ' + p for p in problems])
    copied = copy_evidence(source, dest, include=None)
    if copied['files'] != manifest['files'] or copied['metadata'] != manifest['metadata']:
        raise EvidenceError(['copy hop changed the evidence manifest'])
    return manifest_digest(manifest)


def resolve_documents(package):
    """({doc: {path, sha256, candidates, dropped} | None}, errors). A None document has exactly one error:
    symlink, ambiguous or missing. Never reads through a link."""
    package = Path(package)
    run = _read_one(package, 'work/run.sh')
    docs, errors = {}, []
    for name in DOCS:
        if has_link_component(package, name):
            errors.append(f'symlink package document: {name}')
            docs[name] = None
            continue
        flat = _read_one(package, name)
        if flat is not None:
            docs[name] = {'path': name, 'sha256': _sha(flat), 'candidates': [name], 'dropped': []}
            continue
        doc = PurePosixPath(name).name
        rels = [f'work/work/{doc}']
        submissions = package / 'work/submissions'
        if submissions.is_dir() and not has_link_component(package, 'work/submissions'):
            rels += sorted(f'work/submissions/{e.name}/work/{doc}' for e in os.scandir(submissions)
                           if e.is_dir(follow_symlinks=False))
        found, dropped = {}, []
        for rel in rels:
            if has_link_component(package, rel):
                dropped.append({'path': rel, 'reason': 'symlink in path'})
                continue
            data = _read_one(package, rel)
            if data is None:
                continue
            sibling = str(PurePosixPath(rel).parent / 'run.sh')
            if (package / sibling).exists() or (package / sibling).is_symlink():
                driver = _read_one(package, sibling)
                if driver is None or run is None or driver != run:
                    dropped.append({'path': rel, 'reason': 'beside a run.sh that differs from work/run.sh'})
                    continue
            found[rel] = _sha(data)
        if len(set(found.values())) > 1:
            errors.append(f'ambiguous package document: {name} ({", ".join(sorted(found))})')
            docs[name] = None
        elif found:
            first = next(iter(found))  # search order: work/work, then work/submissions/* sorted
            docs[name] = {'path': first, 'sha256': found[first], 'candidates': list(found), 'dropped': dropped}
        else:
            errors.append(f'missing {name}')
            docs[name] = None
    return docs, errors


def _relative_ok(value):
    if not isinstance(value, str) or not value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and '..' not in path.parts


def read_baseline(package):
    """(baseline dict | None, errors). Every malformed field is reported, not only the first."""
    package = Path(package)
    if not (package / 'baseline.json').exists() and not (package / 'baseline.json').is_symlink():
        return None, []
    raw = _read_one(package, 'baseline.json')
    if raw is None:
        return None, ['baseline.json is not a regular file']
    try:
        value = json.loads(raw)
    except ValueError:
        return None, ['baseline.json is not JSON']
    if not isinstance(value, dict):
        return None, ['baseline.json is not an object']
    errors = []
    digest = value.get('sha256')
    if not (isinstance(digest, str) and len(digest) == 64 and set(digest) <= SHA256_HEX):
        errors.append('baseline sha256 is not 64 lowercase hex characters')
    if value.get('source_id') is not None and not isinstance(value['source_id'], str):
        errors.append('baseline source_id must be a string')
    patch = value.get('patch')
    if not _relative_ok(patch):
        errors.append('baseline patch must be a relative path inside the package')
    else:
        data = _read_one(package, patch)
        if data is None:
            errors.append(f'baseline patch missing or not a regular file: {patch}')
        elif _sha(data) != digest:
            errors.append('parent baseline hash mismatch')
    return value, errors


def read_lineage(package, baseline):
    """(lineage dict | None, errors). Host lineage must agree with the baseline it accompanies."""
    package = Path(package)
    if not (package / 'lineage.json').exists() and not (package / 'lineage.json').is_symlink():
        return None, []
    raw = _read_one(package, 'lineage.json')
    try:
        value = json.loads(raw) if raw is not None else None
    except ValueError:
        value = None
    if not isinstance(value, dict):
        return None, ['lineage.json is not a JSON object in a regular file']
    errors = []
    stacked = value.get('stacked_on')
    if stacked is not None and not isinstance(stacked, str):
        errors.append('lineage stacked_on must be a string or null')
    if baseline is not None and stacked is not None and baseline.get('source_id') not in (None, stacked):
        errors.append('lineage stacked_on and baseline source_id disagree')
    record_sha = value.get('parent_record_patch_sha256')
    if baseline is not None and record_sha is not None and record_sha != baseline.get('sha256'):
        errors.append('lineage parent record sha256 differs from baseline sha256')
    return value, errors


def lineage(package):
    """What the assessment records about a declared or host-derived parent. Never a credit baseline: readiness is
    measured against the unmodified pinned commit (protocol 4.1); an incremental figure over a parent stays lineage."""
    baseline, errors = read_baseline(package)
    host, lineage_errors = read_lineage(package, baseline)
    out = {'readiness_baseline': 'pinned-unmodified', 'declared_parent': None, 'host_lineage': host,
           'credited': False, 'errors': errors + lineage_errors}
    if baseline is not None:
        out['declared_parent'] = {k: baseline.get(k) for k in ('patch', 'sha256', 'source_id')}
    if baseline is not None or (host or {}).get('stacked_on'):
        out['note'] = ('Stacked change: the parent is recorded as lineage only. The host builds bug captures from the '
                       'unmodified pinned commit; captures built on the parent cannot bind, so the package stays '
                       'incomplete until pinned-baseline evidence exists.')
    return out


def check_package(package):
    """Every independent problem with a package. No content is read when the tree itself is invalid."""
    package = Path(package)
    errors = validate_tree(package)
    if errors:
        return {'ok': False, 'tree_errors': errors, 'errors': errors, 'documents': None, 'lineage': None}
    errors += [f'missing {name}' for name in REQUIRED if _read_one(package, name) is None]
    docs, doc_errors = resolve_documents(package)
    errors += doc_errors
    found = lineage(package)
    errors += found['errors']
    return {'ok': not errors, 'tree_errors': [], 'errors': errors, 'documents': docs, 'lineage': found}


# --- Host-rebuilt replay input ------------------------------------------------------------------------------------

def _numbered(folder, label):
    """label-N.json request bodies of folder in numeric order (the same rule as measure.captures)."""
    rows = []
    for path in Path(folder).glob(f'{label}-*.json'):
        match = re.fullmatch(rf'{re.escape(label)}-(\d+)\.json', path.name)
        if match and not path.is_symlink() and path.is_file():
            rows.append((int(match.group(1)), path))
    return [path for _, path in sorted(rows)]


def replay_folder(sources, submitted, dest):
    """Build the paid replay input from host-rebuilt captures. sources = {'bug': (folder, label), 'fixed': (folder,
    label)} names where each replay arm's requests were rebuilt and under which file label: verification's persisted
    pair already uses bug (base build) and fixed (variant build); the raw rerun output is label-swapped (the base ran
    as "fixed"). Each request is named as the submitted capture at the same index, so the submitted index-aligned
    metadata (labels.json, conditions.json, betas.json) still applies; those side files are the only submitted bytes
    copied. Writes dest/replay-manifest.json and returns it."""
    dest, submitted = Path(dest), Path(submitted)
    plan, problems = [], []
    for arm in ('bug', 'fixed'):
        folder, label = sources.get(arm) or ('', arm)
        folder = Path(folder)
        names = _numbered(submitted, arm)
        made = _numbered(folder, label) if str(folder) not in ('', '.') and folder.is_dir() else []
        if not made or len(made) != len(names):
            problems.append(f'{arm}: {len(made)} host-rebuilt captures for {len(names)} submitted requests')
            continue
        for name, source in zip(names, made):
            origin = f'{folder.name}/{source.name}'
            plan.append((name.name, source, origin))
            headers = source.with_suffix('.headers.json')
            if headers.is_file() and not headers.is_symlink():
                plan.append((name.with_suffix('.headers.json').name, headers, f'{folder.name}/{headers.name}'))
    if problems:
        raise EvidenceError(['host-rebuilt captures unavailable; the submitted captures are never replayed: ' + p
                             for p in problems])
    plan += [(name, submitted / name, f'submitted/{name}') for name in REPLAY_METADATA
             if (submitted / name).is_file() and not (submitted / name).is_symlink()]
    dest.mkdir(parents=True)
    files = {}
    for name, source, origin in plan:
        data = source.read_bytes()
        (dest / name).write_bytes(data)
        files[name] = {'sha256': _sha(data), 'bytes': len(data), 'from': origin}
    manifest = {'version': 1, 'source': 'host-rebuilt', 'files': files}
    (dest / 'replay-manifest.json').write_text(json.dumps(manifest, indent=1, sort_keys=True) + '\n')
    return manifest


def replay_unchanged(dest):
    """Errors when a replay folder's request and metadata bytes differ from its replay-manifest.json."""
    dest = Path(dest)
    try:
        manifest = json.loads((dest / 'replay-manifest.json').read_text())
    except (OSError, ValueError):
        return ['replay manifest missing or unreadable']
    return [f'replay input changed: {name}' for name, entry in sorted(manifest['files'].items())
            if _read_one(dest, name) is None or _sha(_read_one(dest, name)) != entry['sha256']]


# --- Published (judge/audit) evidence ----------------------------------------------------------------------------

def _published_parts(public):
    public = Path(public)
    return {'package': public / 'package', 'host/rebuilt': public / 'host' / 'rebuilt',
            'host/replay': public / 'host' / 'replay'}


def publish(package, host, public):
    """Give the judge exact bytes: public/package is the frozen package's allowlisted evidence, public/host holds the
    assessment's own rebuilt captures and replay input (host/rebuilt, host/replay with replay-manifest.json and
    pairs-report.json) when they exist. public/evidence-manifest.json binds every part; its digest is returned for the
    judge identity. Resuming over an existing publication verifies it against the current sources instead of copying.
    An invalid package tree publishes no package and records why."""
    public = Path(public)
    sources = {'package': Path(package) if package else None,
               'host/rebuilt': Path(host) / 'rebuilt' if host else None,
               'host/replay': Path(host) / 'replay' if host else None}
    saved = public / MANIFEST
    if saved.exists():
        manifest = json.loads(saved.read_text())
        errors = verify_published(public)
        for part, source in sources.items():
            if manifest['parts'].get(part) and source is not None and source.is_dir():
                include = EVIDENCE if part == 'package' else None
                if file_manifest(source, include) != manifest['parts'][part]['files']:
                    errors.append(f'{part}: published evidence differs from its source')
        if errors:
            raise EvidenceError(errors)
        return manifest_digest(manifest)
    for target in _published_parts(public).values():  # leftovers of an interrupted publication are only copies
        if target.exists():
            shutil.rmtree(target)
    manifest = {'version': 1, 'parts': {}, 'refused': {}}
    for part, source in sources.items():
        if source is None or not source.is_dir():
            continue
        try:
            manifest['parts'][part] = copy_evidence(source, _published_parts(public)[part],
                                                    EVIDENCE if part == 'package' else None)
        except EvidenceError as error:
            manifest['refused'][part] = error.errors
    tmp = public / (MANIFEST + '.tmp')
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True) + '\n')
    tmp.replace(saved)
    return manifest_digest(manifest)


def verify_published(public):
    """Every difference between a published folder and its evidence-manifest.json."""
    public = Path(public)
    saved = public / MANIFEST
    if not saved.is_file() or saved.is_symlink():
        return [f'no evidence manifest: {public}']
    manifest = json.loads(saved.read_text())
    errors = []
    for part, target in _published_parts(public).items():
        expected = manifest['parts'].get(part)
        if expected is None:
            if target.exists() or target.is_symlink():
                errors.append(f'{part}: unexpected published evidence')
            continue
        errors += [f'{part}: {e}' for e in verify(target, expected)]
    host = public / 'host'
    if host.exists() and not host.is_symlink():
        errors += [f'unexpected host evidence: host/{p.name}' for p in host.iterdir() if p.name not in ('rebuilt', 'replay')]
    elif host.is_symlink():
        errors.append('host evidence folder is a symlink')
    return errors


def copy_published(source, dest):
    """One copy hop (grouping, audit) of a published folder: verify, copy byte-exact, verify the copy. An existing
    destination is accepted only when it verifies and carries the same manifest."""
    source, dest = Path(source), Path(dest)
    problems = verify_published(source)
    if problems:
        raise EvidenceError(['published evidence changed before copy: ' + p for p in problems])
    digest = manifest_digest(json.loads((source / MANIFEST).read_text()))
    if dest.exists():
        theirs = dest / MANIFEST
        if (verify_published(dest) or not theirs.is_file()
                or manifest_digest(json.loads(theirs.read_text())) != digest):
            raise EvidenceError([f'existing copy differs from the published evidence: {dest}'])
        report = source / 'report.json'
        if report.is_file():  # host metadata, not evidence: it changes once the judgment is recorded
            pending = dest / 'report.json.tmp'
            shutil.copyfile(report, pending)
            os.replace(pending, dest / 'report.json')
        return digest
    copy_evidence(source, dest, include=None)
    # File manifests retain empty evidence parts even when the copy has no files to create their directories.
    manifest = json.loads((source / MANIFEST).read_text())
    for part, target in _published_parts(dest).items():
        if part in manifest["parts"]:
            target.mkdir(parents=True, exist_ok=True)
    problems = verify_published(dest)
    if problems:
        shutil.rmtree(dest)
        raise EvidenceError(['copy hop changed the published evidence: ' + p for p in problems])
    return digest


def _packet_binding(root, listing_name):
    """Bind the final listing, child manifests and copied reports without rewriting evidence."""
    root = Path(root)
    errors = validate_tree(root)
    if errors:
        raise EvidenceError(errors)
    if listing_name not in ('listing.json', 'items.json'):
        raise EvidenceError(['unsupported packet listing'])
    raw = _read_one(root, listing_name)
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError('listing must be an array')
        ids = [row['id'] for row in rows]
        if any(not isinstance(i, str) or not re.fullmatch(r'[FA][0-9]+', i) for i in ids):
            raise ValueError('unsafe child id')
        if len(ids) != len(set(ids)):
            raise ValueError('duplicate child id')
    except (ValueError, TypeError, KeyError) as error:
        raise EvidenceError([f'packet listing missing or invalid: {listing_name}: {error}']) from error
    actual = {p.name for p in root.iterdir() if p.is_dir()}
    errors += [f'missing published child: {i}' for i in sorted(set(ids) - actual)]
    errors += [f'unexpected published child: {i}' for i in sorted(actual - set(ids))]
    outputs = ('proposed-groups.json', 'proposed-map.json') if listing_name == 'listing.json' else ('independent-verdicts.json',)
    allowed = {listing_name, PACKET_MANIFEST, *outputs, *ids}
    errors += [f'unexpected packet file: {p.name}' for p in root.iterdir() if p.name not in allowed]
    children = {}
    for ident in ids:
        child = root / ident
        if ident not in actual:
            continue
        try:
            errors += [f'{ident}: {e}' for e in verify_published(child)]
            manifest = _read_one(child, MANIFEST)
            report = _read_one(child, 'report.json')
            if report is None:
                errors.append(f'{ident}: no published report.json')
            errors += [f'{ident}: unexpected published file: {p.name}' for p in child.iterdir()
                       if p.name not in ('package', 'host', MANIFEST, 'report.json')]
            children[ident] = {'manifest_sha256': _sha(manifest) if manifest is not None else None,
                               'report_sha256': _sha(report) if report is not None else None}
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            errors.append(f'{ident}: invalid published evidence: {error}')
    if errors:
        raise EvidenceError(errors)
    return {'version': 1, 'listing': {'name': listing_name, 'sha256': _sha(raw)}, 'children': children}


def seal_packet(root, listing_name):
    """Seal grouping/audit input after all copies and the listing are final. A prior seal cannot be rebound.
    report.json is mutable host metadata during publication, but immutable input once this packet is sealed."""
    root = Path(root)
    binding = _packet_binding(root, listing_name)
    saved = root / PACKET_MANIFEST
    if saved.exists():
        errors = verify_published_children(root, listing_name)
        if errors:
            raise EvidenceError(errors)
    else:
        pending = root / (PACKET_MANIFEST + '.tmp')
        pending.write_text(json.dumps(binding, indent=1, sort_keys=True) + '\n')
        pending.replace(saved)
    return manifest_digest(binding)


def verify_published_children(root, listing_name=None):
    """Check every expected child against the persisted packet seal, including absent children/manifests.
    Unsealed legacy packets fail explicitly; verification never creates a new trust binding."""
    root = Path(root)
    errors = validate_tree(root)
    if errors:
        return errors
    try:
        saved = json.loads(_read_one(root, PACKET_MANIFEST))
        name = saved['listing']['name']
        if listing_name is not None and name != listing_name:
            return ['packet seal names a different listing']
        actual = _packet_binding(root, name)
    except EvidenceError as error:
        return error.errors
    except (OSError, ValueError, TypeError, KeyError) as error:
        return [f'packet evidence seal missing or invalid; unsealed legacy packets are not accepted: {error}']
    return [] if actual == saved else ['published packet differs from its evidence seal']
