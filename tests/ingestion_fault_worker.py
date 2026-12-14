"""Local subprocess crash harness. No models, providers, Docker or outside writes."""
from pathlib import Path
import os
import sys
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hopt import ingestion_journal as j

root, key, phase, action = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
store = j.Journal(root)
original_write, original_atomic, original_sync, original_replace = j.write_all, j.atomic_write, os.fsync, os.replace


def is_records(fd):
    return os.fstat(fd).st_ino == (root/'records.jsonl').stat().st_ino


def writing(fd, data):
    if phase.startswith('tail:') and is_records(fd):
        original_write(fd, data[:int(phase.split(':')[1])])
        os._exit(91)
    return original_write(fd, data)


def atomic(path, data):
    kind = 'note' if path.name == 'assignment.json' else 'state' if path == root/'state.json' else 'committed' if path.name == 'committed.json' else 'prepared' if path.name == 'prepared.json' else 'staged-records' if path.name == 'records.append.jsonl' else None
    if phase == 'before:'+str(kind): os._exit(91)
    result = original_atomic(path, data)
    if phase == 'after:'+str(kind): os._exit(91)
    return result


def syncing(fd):
    original_sync(fd)
    if phase == 'after:records-fsync' and is_records(fd): os._exit(91)


def replacing(src, dst):
    if phase == 'before:state-rename' and Path(dst) == root/'state.json': os._exit(91)
    original_replace(src, dst)
    if phase == 'after:state-rename' and Path(dst) == root/'state.json': os._exit(91)


with patch.object(j,'write_all',writing), patch.object(j,'atomic_write',atomic), patch.object(os,'fsync',syncing), patch.object(os,'replace',replacing):
    if action == 'prepare':
        spec = j.decode((root/'effect-spec.json').read_bytes())
        store.prepare(key, (root/'planned-tail.jsonl').read_bytes(), spec['post'],
                      charges=spec['charges'], expected=spec['expected'], notes={n: v.encode() for n,v in spec['notes'].items()},
                      inputs=[(root, 'result.json', spec['input_hash'])])
    elif action == 'recover':
        store.recover()
    else:
        store.commit(key)
if action == 'commit_once':
    raise SystemExit(0)
raise SystemExit('fault point was not reached')
