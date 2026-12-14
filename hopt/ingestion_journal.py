"""Durable prepared ingestion effects. Recovery never invokes a builder.

No builder/callback, model, network or subprocess is accepted by this helper.
Single investigation ownership remains a caller prerequisite; this lock serializes
publication and recovery only. Commit metadata is retained as audit evidence.
"""
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import math
import os
import re
from pathlib import Path, PurePosixPath
import stat
import tempfile
import uuid

VERSION = 1
COST_FIELDS = ('agent_cost_usd', 'spent_usd')
RECORD_TYPES = {'observation', 'hypothesis', 'variant', 'failure', 'correction', 'question'}
LINK_TYPES = {'supports', 'consumed', 'parent', 'supersedes', 'about'}


class Conflict(RuntimeError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + '\n').encode()


def decode(data):
    def unique(items):
        out = {}
        for k, v in items:
            if k in out:
                raise Conflict('duplicate JSON key')
            out[k] = v
        return out
    try:
        return json.loads(data, object_pairs_hook=unique,
                          parse_constant=lambda v: (_ for _ in ()).throw(Conflict('non-finite JSON')))
    except (ValueError, UnicodeError) as error:
        raise Conflict('invalid JSON') from error


def money(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise Conflict('cost must be known, finite and nonnegative')
    return value


def relative(value):
    if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
        raise Conflict('invalid relative path')
    p = PurePosixPath(value)
    if p.is_absolute() or '..' in p.parts or str(p) != value or value == '.':
        raise Conflict('path must be canonical and relative')
    return p


def safe(root, name):
    parts = relative(name).parts
    p = root
    for i, part in enumerate(parts):
        p = p / part
        if p.is_symlink():
            raise Conflict(f'symlink path: {name}')
        if i < len(parts)-1 and p.exists() and not p.is_dir():
            raise Conflict(f'non-directory ancestor: {name}')
    return p


def read_file(path):
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise Conflict(f'not a regular file: {path}')
    return path.read_bytes()


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_all(fd, data):
    view = memoryview(data)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            raise OSError(errno.EIO, 'zero-length write')
        view = view[count:]


def ensure_parents(path):
    missing = []
    parent = path.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir()
        sync_dir(directory.parent)


def atomic_write(path, data):
    ensure_parents(path)
    fd, tmp = tempfile.mkstemp(prefix='.ingest-', dir=path.parent)
    try:
        write_all(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        if fd is not None:
            os.close(fd)
        # Interrupted subprocesses can leave an unprepared temp; no live evidence is deleted here.
        if os.path.exists(tmp):
            os.unlink(tmp)


def graph(data, known=None):
    if data and not data.endswith(b'\n'):
        raise Conflict('uncommitted/torn JSONL tail')
    known = set(known or ())
    records = []
    for line in data.splitlines():
        if not line:
            raise Conflict('blank evidence record')
        row = decode(line)
        rid = f'R{len(known)+1}'
        if not isinstance(row, dict) or row.get('id') != rid or row.get('type') not in RECORD_TYPES:
            raise Conflict('invalid record ID/type')
        if not isinstance(row.get('body'), dict):
            raise Conflict('record body must be an object')
        links = row.get('links', {})
        if not isinstance(links, dict) or set(links) - LINK_TYPES:
            raise Conflict('invalid graph links')
        for values in links.values():
            if not isinstance(values, list) or any(not isinstance(v, str) or v not in known for v in values):
                raise Conflict('dangling/forward graph link')
        if row['type'] == 'failure' and row['body'].get('class') not in {'counterexample','unreached-trigger','infrastructure'}:
            raise Conflict('invalid failure class')
        if row['type'] == 'correction' and not links.get('supersedes'):
            raise Conflict('correction requires supersedes link')
        created = row.get('created_at')
        if isinstance(created, bool) or not isinstance(created, (int, float)) or not math.isfinite(created):
            raise Conflict('invalid record timestamp')
        known.add(rid)
        records.append(row)
    return known, records


def note_name(name):
    parts = relative(name).parts
    if name == 'investigation.json':
        return name
    if len(parts) < 3 or parts[0] != 'assignments' or parts[-1] != 'assignment.json':
        raise Conflict('only explicit assignment.json note effects are allowed')
    return name


def state_value(raw):
    value = decode(raw) if raw is not None else {'ingested': [], 'executed': [], **dict.fromkeys(COST_FIELDS, 0)}
    if not isinstance(value, dict):
        raise Conflict('invalid state')
    for field in COST_FIELDS:
        money(value.get(field))
    for field in ('ingested', 'executed'):
        values = value.get(field)
        if not isinstance(values, list) or any(not isinstance(x, str) for x in values) or len(values) != len(set(values)):
            raise Conflict(f'invalid {field}')
    if not isinstance(value.get('verification_costs', {}), dict):
        raise Conflict('invalid verification costs')
    for field in ('verification_costs', 'assignment_costs', 'research_costs'):
        if not isinstance(value.get(field, {}), dict):
            raise Conflict('invalid cumulative costs')
        for amount in value.get(field, {}).values():
            money(amount)
    return value


class Journal:
    def __init__(self, root, input_roots=()):
        if Path(root).is_symlink():
            raise Conflict('symlink investigation root')
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise Conflict('investigation root must exist')
        self.input_roots = tuple(dict.fromkeys([self.root, *(Path(p).resolve(strict=True) for p in input_roots)]))
        self.home = safe(self.root, '.ingestion')
        self.home.mkdir(exist_ok=True)
        sync_dir(self.root)
        # This roster is written only by an explicit caller authorization, never
        # inferred from a prepared manifest during recovery.
        with self.locked():
            roster = safe(self.root, '.ingestion/input-roots.json')
            old = read_file(roster)
            roots = decode(old) if old is not None else []
            if not isinstance(roots, list) or any(not isinstance(x, str) or str(Path(x).resolve()) != x for x in roots):
                raise Conflict('invalid authorized input roots')
            roots = sorted(set(roots) | {str(x) for x in self.input_roots})
            if old != encode(roots):
                atomic_write(roster, encode(roots))
            self.input_roots = tuple(Path(x) for x in roots)

    @contextmanager
    def locked(self):
        lock = safe(self.root, '.ingestion/lock')
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Conflict('invalid lock file')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def location(self, key):
        if not isinstance(key, str) or not key or '\x00' in key:
            raise Conflict('invalid operation key')
        return safe(self.root, '.ingestion/' + digest(key.encode()))

    def input_bindings(self, names):
        bindings = []
        for binding in names:
            if not isinstance(binding, (list, tuple)) or len(binding) != 3:
                raise Conflict('each input needs root, path and planning hash')
            root_name, name, expected = binding
            if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
                raise Conflict('invalid input planning hash')
            root = Path(root_name)
            if root not in self.input_roots:
                raise Conflict('input root is not authorized by caller')
            path = safe(root, name)
            value = read_file(path)
            if value is None:
                raise Conflict('bound input is missing')
            if digest(value) != expected:
                raise Conflict('bound input changed since planning')
            bindings.append({'root': str(root), 'path': name, 'sha256': expected})
        return sorted(bindings, key=lambda x: (x['root'], x['path']))

    def verify_inputs(self, manifest):
        actual = self.input_bindings([(x['root'], x['path'], x['sha256']) for x in manifest['inputs']])
        if actual != manifest['inputs']:
            raise Conflict('bound input changed')

    def manifest(self, directory):
        raw = read_file(safe(directory, 'prepared.json'))
        if raw is None:
            raise Conflict('missing prepared manifest')
        m = decode(raw)
        if not isinstance(m, dict) or type(m.get('version')) is not int or m['version'] != VERSION:
            raise Conflict('unknown journal version')
        if directory != self.location(m['key']):
            raise Conflict('operation identity mismatch')
        if isinstance(m['base_length'], bool) or not isinstance(m['base_length'], int) or m['base_length'] < 0:
            raise Conflict('invalid graph boundary')
        if not re.fullmatch('[0-9a-f]{64}', m['base_sha256']):
            raise Conflict('invalid base hash')
        expected_blobs = {'records.append.jsonl', 'state.after.json'} | {f'note-{i}.json' for i in range(len(m['notes']))}
        if m['before_state_sha256'] is not None:
            expected_blobs.add('state.before.json')
        if set(m['blobs']) != expected_blobs:
            raise Conflict('unexpected staged files')
        for name, expected in m['blobs'].items():
            data = read_file(safe(directory, name))
            if data is None or digest(data) != expected:
                raise Conflict('staged effect hash mismatch')
        before_raw = read_file(safe(directory, 'state.before.json')) if m['before_state_sha256'] is not None else None
        if before_raw is not None and digest(before_raw) != m['before_state_sha256']:
            raise Conflict('invalid before-state hash')
        if before_raw is None and m['base_length']:
            raise Conflict('missing state cannot initialize costs for an existing graph')
        before = state_value(before_raw)
        after = state_value(read_file(safe(directory, 'state.after.json')))
        if after['ingested'] != before['ingested'] + [m['key']]:
            raise Conflict('invalid post-state ingestion marker')
        if not set(before['executed']).issubset(after['executed']):
            raise Conflict('invalid executed question removal')
        charges = m['fingerprint']['charges']
        if set(charges) != set(COST_FIELDS):
            raise Conflict('invalid cost effects')
        for field in COST_FIELDS:
            if after[field] != round(before[field] + money(charges[field]), 6):
                raise Conflict('invalid post-state cost')
        notes = {}
        for i, note in enumerate(m['notes']):
            name = note_name(note['path'])
            if name in notes or note['blob'] != f'note-{i}.json' or note['after'] != m['blobs'][note['blob']]:
                raise Conflict('invalid note metadata')
            notes[name] = note['after']
            if not isinstance(decode(read_file(safe(directory, note['blob']))), dict):
                raise Conflict('assignment note must be an object')
        wanted = {'append_sha256':m['blobs']['records.append.jsonl'], 'post_state_sha256':m['blobs']['state.after.json'],
                  'notes':notes, 'inputs':m['inputs'], 'charges':charges,
                  'expected':{'records_sha256':m['base_sha256'], 'state_sha256':m['before_state_sha256']}}
        if m['fingerprint'] != wanted:
            raise Conflict('effect fingerprint mismatch')
        return m, raw

    def pending(self):
        pending = []
        for directory in self.home.iterdir():
            if directory.name.startswith('.') or directory.name in ('lock', 'input-roots.json'):
                continue
            if directory.is_symlink() or not directory.is_dir():
                raise Conflict('invalid journal directory')
            prepared = safe(directory, 'prepared.json')
            committed = safe(directory, 'committed.json')
            if committed.exists() and not prepared.exists():
                raise Conflict('commit without prepare')
            if committed.exists():
                # Finish any interrupted marker-directory flush before allowing
                # a later operation to rely on this commit.
                sync_dir(directory)
            if prepared.exists() and not committed.exists():
                pending.append(directory)
        if len(pending) > 1:
            raise Conflict('multiple pending journals')
        return pending

    def snapshot(self, include_notes=False):
        """Recover first, then return one consistent planning snapshot under lock."""
        with self.locked():
            for directory in self.pending():
                self._publish(directory)
            records = read_file(safe(self.root, 'records.jsonl')) or b''
            state = read_file(safe(self.root, 'state.json'))
            graph(records)
            if state is None and records:
                raise Conflict('missing state cannot initialize costs for an existing graph')
            state_value(state)
            notes = {}
            if include_notes:
                for path in sorted((self.root / 'assignments').glob('*/assignment.json')):
                    name = path.relative_to(self.root).as_posix()
                    notes[name] = read_file(safe(self.root, name))
            return {'records_bytes':records, 'state_bytes':state, 'notes':notes,
                    'expected':{'records_sha256':digest(records),
                                'state_sha256':digest(state) if state is not None else None}}

    def prepare(self, key, append_bytes, post_state, *, charges, expected, notes=None, inputs=()):
        """Accept explicit effects only. Publication waits for commit/recover."""
        notes = notes or {}
        if not isinstance(charges, dict) or set(charges) != set(COST_FIELDS):
            raise Conflict('explicit known charges are required for both cost fields')
        if not isinstance(expected, dict) or set(expected) != {'records_sha256', 'state_sha256'}:
            raise Conflict('explicit planning snapshot hashes are required')
        for field, value in expected.items():
            if value is None and field == 'state_sha256':
                continue
            if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
                raise Conflict('invalid planning snapshot hash')
        for amount in charges.values():
            money(amount)
        if not isinstance(append_bytes, bytes):
            raise Conflict('record effects must be exact bytes')
        with self.locked():
            for pending in self.pending():
                self._publish(pending)
            directory = self.location(key)
            inputs = self.input_bindings(inputs)
            note_effects = []
            for name, data in sorted(notes.items()):
                note_name(name)
                if not isinstance(data, bytes) or not isinstance(decode(data), dict):
                    raise Conflict('note effects must be exact JSON-object bytes')
                path = safe(self.root, name)
                note_effects.append((name, data, read_file(path)))
            post_bytes = post_state if isinstance(post_state, bytes) else encode(post_state)
            post = state_value(post_bytes)
            fingerprint = {'append_sha256': digest(append_bytes), 'post_state_sha256': digest(post_bytes),
                           'notes': {n: digest(b) for n,b,_ in note_effects}, 'inputs': inputs, 'charges': charges, 'expected':expected}
            if (directory / 'prepared.json').exists():
                m, raw = self.manifest(directory)
                self.verify_inputs(m)
                if m['fingerprint'] != fingerprint:
                    raise Conflict('same operation key has different effects or inputs')
                self._publish(directory)
                return key
            if directory.exists():
                directory.rename(self.home / ('.unprepared-' + uuid.uuid4().hex))
                sync_dir(self.home)
            before_records = read_file(safe(self.root, 'records.jsonl')) or b''
            if digest(before_records) != expected['records_sha256']:
                raise Conflict('graph changed since effect planning')
            ids, old_records = graph(before_records)
            if any(row.get('ingestion_key', row.get('assignment')) == key for row in old_records):
                raise Conflict('legacy operation records have no transaction proof')
            _, emitted = graph(append_bytes, ids)
            before_raw = read_file(safe(self.root, 'state.json'))
            if (digest(before_raw) if before_raw is not None else None) != expected['state_sha256']:
                raise Conflict('state changed since effect planning')
            if before_raw is None and before_records:
                raise Conflict('missing state cannot initialize costs for an existing graph')
            before = state_value(before_raw)
            if key in before['ingested']:
                raise Conflict('legacy marker has no transaction proof')
            if post['ingested'] != before['ingested'] + [key]:
                raise Conflict('post-state must append exactly one ingestion marker')
            if not set(before['executed']).issubset(post['executed']):
                raise Conflict('executed questions cannot disappear')
            for field in COST_FIELDS:
                if post[field] != round(before[field] + charges[field], 6):
                    raise Conflict('post-state cost does not match the single declared charge')
            directory.mkdir()
            sync_dir(self.home)
            blobs = {'records.append.jsonl': append_bytes, 'state.after.json': post_bytes}
            if before_raw is not None:
                blobs['state.before.json'] = before_raw
            entries = []
            for i, (name, data, old) in enumerate(note_effects):
                blob = f'note-{i}.json'
                blobs[blob] = data
                entries.append({'path':name, 'before':digest(old) if old is not None else None, 'after':digest(data), 'blob':blob})
            for name, data in blobs.items():
                atomic_write(safe(directory, name), data)
            manifest = {'version':VERSION,'key':key,'inputs':inputs,'fingerprint':fingerprint,
                        'base_length':len(before_records),'base_sha256':digest(before_records),
                        'before_state_sha256':digest(before_raw) if before_raw is not None else None,
                        'record_ids':[x['id'] for x in emitted],'notes':entries,
                        'blobs':{name:digest(data) for name,data in blobs.items()}}
            atomic_write(safe(directory, 'prepared.json'), encode(manifest))
            return key

    def _publish(self, directory):
        m, raw = self.manifest(directory)
        self.verify_inputs(m)
        records_path = safe(self.root, 'records.jsonl')
        live = read_file(records_path) or b''
        tail = read_file(safe(directory, 'records.append.jsonl'))
        base = m['base_length']
        if len(live) < base or digest(live[:base]) != m['base_sha256']:
            raise Conflict('committed graph prefix changed')
        ids, _ = graph(live[:base])
        _, emitted = graph(tail, ids)
        if [r['id'] for r in emitted] != m['record_ids']:
            raise Conflict('prepared record IDs changed')
        marker = read_file(safe(directory, 'committed.json'))
        state_path = safe(self.root, 'state.json')
        state_raw = read_file(state_path)
        if marker is not None:
            if decode(marker) != {'prepared_sha256':digest(raw)}:
                raise Conflict('invalid committed marker')
            if live[base:base+len(tail)] != tail or m['key'] not in state_value(state_raw)['ingested']:
                raise Conflict('committed transaction evidence missing')
            return
        suffix = live[base:]
        if not tail.startswith(suffix):
            raise Conflict('unexpected graph suffix; no truncation allowed')
        after = read_file(safe(directory, 'state.after.json'))
        state_hash = digest(state_raw) if state_raw is not None else None
        if state_hash not in (m['before_state_sha256'], digest(after)):
            raise Conflict('state is neither the recorded pre-state nor post-state')
        # Validate every note before publishing any missing effect.
        for note in m['notes']:
            current = read_file(safe(self.root, note['path']))
            h = digest(current) if current is not None else None
            if h not in (note['before'], note['after']):
                raise Conflict('assignment note conflict')
        # Persist the observed prepared marker before any live publication.
        # Preparation may have died after its rename but before directory fsync.
        sync_dir(directory)
        sync_dir(self.home)
        # Even a complete existing tail may only be in the page cache after a
        # failed fsync. Re-establish durability before publishing the marker.
        if tail or records_path.exists():
            fd = os.open(records_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os,'O_NOFOLLOW',0), 0o600)
            try:
                if len(suffix) < len(tail):
                    write_all(fd, tail[len(suffix):])
                os.fsync(fd)
            finally:
                os.close(fd)
            sync_dir(self.root)
        for note in m['notes']:
            path = safe(self.root, note['path'])
            data = read_file(safe(directory, note['blob']))
            if read_file(path) != data:
                atomic_write(path, data)
        if read_file(state_path) != after:
            atomic_write(state_path, after)
        # A previous process may have died after rename but before directory
        # fsync. Equal bytes do not prove that the rename was made durable.
        parents = {self.root}
        for note in m['notes']:
            parent = safe(self.root, note['path']).parent
            while parent != self.root:
                parents.add(parent)
                parent = parent.parent
        for parent in sorted(parents, key=lambda p: len(p.parts), reverse=True):
            sync_dir(parent)
        atomic_write(safe(directory, 'committed.json'), encode({'prepared_sha256':digest(raw)}))

    def commit(self, key):
        with self.locked():
            pending = self.pending()
            if pending and pending[0] != self.location(key):
                self._publish(pending[0])
            self._publish(self.location(key))

    def recover(self):
        with self.locked():
            for directory in self.pending():
                self._publish(directory)
