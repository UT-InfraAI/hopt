"""Machine-readable progress: one JSON object per line on a chosen stream, for the hopt CLI frontend."""

import json
import sys
import time

_stream = None


def enable(stream=None):
    global _stream
    _stream = stream or sys.stdout


def disable():
    global _stream
    _stream = None


def enabled():
    return _stream is not None


def emit(kind, **fields):
    if _stream is None:
        return
    _stream.write(json.dumps({"type": kind, "at": round(time.time(), 3), **fields}, ensure_ascii=False) + "\n")
    _stream.flush()
