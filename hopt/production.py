"""Explicit continuation admission limits; terminal CLI usage is not a hard token cap."""

from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import threading
import time

from hopt import measure, meter, opencode

LOCK = threading.RLock()


class ProductionStop(RuntimeError):
    pass


def __getattr__(name):
    """OperatorStop is measure.OperatorStop (looked up each time, so a reloaded measure keeps one class): nothing more
    can be measured until a person acts (key, credit, spend limit, or spend the meter cannot price). Not a
    ProductionStop: the stage stops unclosed and resumes later. Defined in measure, which raises it from paid calls."""
    if name == "OperatorStop":
        return measure.OperatorStop
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class UnknownUsage(ProductionStop, ValueError):
    """Block admission while preserving the existing invalid-accounting exception contract."""


def remaining(policy):
    conf = json.loads(Path(policy).read_text())
    return conf["deadline"] - time.time()


def deadline_note(policy):
    """The active deadline in forms an agent can act on: the epoch, the UTC time and the time left when the turn is
    built (an agent cannot see the policy; a usage-limit pause only moves the deadline later)."""
    deadline = json.loads(Path(policy).read_text())["deadline"]
    left = max(0, int(deadline - time.time())) // 60
    at = datetime.fromtimestamp(deadline, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"Active deadline epoch: {deadline:.0f} ({at}, {left // 60} h {left % 60} min from now)."


def spent_usd(conf):
    """Charged agent usage: every finished attempt's usage.json, plus the streamed usage of a running Claude session.
    Unknown usage is never zero: it stops production."""
    from hopt.agents import claude_usage, usage_lock
    spent = 0
    for name in conf.get('sessions', []):
        folder = Path(name)
        with usage_lock(folder):
            usage = folder / 'usage.json'
            process = json.loads((folder / 'process.json').read_text()) if (folder / 'process.json').exists() else None
            if usage.exists():
                value = json.loads(usage.read_text()).get('total_cost_usd')
            elif process is not None and 'elapsed_seconds' in process:
                raise UnknownUsage(f'completed attempt has no usage: {folder}')
            elif (folder / 'session.json').exists() and json.loads((folder / 'session.json').read_text()).get('cli') == 'claude':
                value = claude_usage(folder)['total_cost_usd']
            elif (folder / 'session.json').exists() and json.loads((folder / 'session.json').read_text()).get('cli') == 'opencode':
                value = opencode.usage(folder)['total_cost_usd']
            else:
                continue
            if value is None:
                raise UnknownUsage(f'unknown agent usage: {folder}')
            spent += value
    return spent


def over_ceiling(policy):
    """A reason to stop a running session now, or None. Polled while Claude sessions run."""
    conf = json.loads(Path(policy).read_text())
    try:
        spent = spent_usd(conf)
    except ProductionStop as error:
        return str(error)
    if spent >= conf['proxy_admission_usd']:
        return f'subscription-equivalent ceiling reached: {spent:g} >= {conf["proxy_admission_usd"]:g}'
    if conf['deadline'] - time.time() <= 0:
        return 'active production deadline reached'
    return None


def admit(policy, session):
    """Serialize admissions, charging all completed attempts and allowing already admitted workers to finish."""
    policy, session = Path(policy), Path(session).resolve()
    with LOCK, policy.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        conf = json.loads(policy.read_text())
        seconds = conf['deadline'] - time.time()
        if seconds <= 0:
            raise ProductionStop('active production deadline reached')
        spent = spent_usd(conf)
        if spent >= conf['proxy_admission_usd']:
            raise ProductionStop(f'token-proxy admission ceiling reached: {spent:g}')
        conf['sessions'] = list(dict.fromkeys([*conf.get('sessions', []), str(session)]))
        conf['known_proxy_usd_at_admission'] = spent
        pending = policy.with_suffix('.tmp')
        pending.write_text(json.dumps(conf, indent=2) + '\n')
        pending.replace(policy)
        return seconds


def _update(policy, change):
    """Change a policy under its lock, atomically; returns the saved policy."""
    policy = Path(policy)
    with LOCK, policy.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        conf = json.loads(policy.read_text())
        change(conf)
        pending = policy.with_suffix('.tmp')
        pending.write_text(json.dumps(conf, indent=2) + '\n')
        pending.replace(policy)
        return conf


def _extend(conf, start, end, reason):
    """Move the deadline by the part of [start, end] no earlier pause or stop already covered, and record it.
    Parallel sessions that wait out the same usage limit therefore move it once, not once each."""
    covered = conf.get('paused_until', 0)
    extension = max(0.0, end - max(start, covered))
    conf['deadline'] += extension
    conf['paused_until'] = max(covered, end)
    conf.setdefault('pauses', []).append({'at': start, 'until': end, 'reason': reason, 'extended_seconds': round(extension, 3)})
    return extension


def pause(policy, seconds, reason='usage limit'):
    """A wait that does not count against the deadline: a session waits out a subscription usage limit."""
    now = time.time()
    return _update(policy, lambda conf: _extend(conf, now, now + seconds, reason))


def mark_stopped(policy):
    """The run was stopped on purpose; resume() gives back the time it stood still."""
    now = time.time()
    return _update(policy, lambda conf: conf.setdefault('stopped_at', now))


def mark_resumed(policy):
    """A stopped run starts again: the time since the stop does not count against its deadline."""
    now = time.time()

    def change(conf):
        stopped = conf.pop('stopped_at', None)
        if stopped is not None:
            _extend(conf, stopped, now, 'stopped')
    return _update(policy, change)


def paused_seconds(conf):
    return sum(p.get('extended_seconds') or 0 for p in conf.get('pauses', []))


def guarded_post(post, policy):
    """Wrap a paid post so it cannot be forwarded once the active production allowance is unavailable.

    The wall clock is not the only gate: unknown subscription spend and an already-reached admission ceiling also
    block NEW paid validation. The refusal is raised before forwarding, so the shared replay accounting can prove it
    forwarded nothing. The ledger/upstream attributes stay on the wrapper so replay identity and accounting remain
    observable."""
    def refuse(reason, kind):
        ledger = getattr(post, 'ledger', None)
        if ledger:
            path = Path(ledger)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a') as log:
                log.write(json.dumps({'refused': True, 'reason': reason, 'refusal_kind': kind, 'source': 'production-admission',
                                      'time': time.time()}) + '\n')
        raise meter.BudgetDeferred(reason)

    def call(*args, **kwargs):
        if policy:
            conf = json.loads(Path(policy).read_text())
            if conf['deadline'] - time.time() <= 0:
                refuse('active production deadline reached before paid validation', 'deadline')
            try:
                spent = spent_usd(conf)
            except (ProductionStop, ValueError, OSError, KeyError, TypeError) as error:
                refuse(f'production spend is unknown; no paid validation is forwarded: {error}', 'accounting')
            if spent >= conf['proxy_admission_usd']:
                refuse(
                    f'production admission ceiling reached before paid validation: {spent:g} >= '
                    f'{conf["proxy_admission_usd"]:g}', 'budget')
        return post(*args, **kwargs)
    for name in ('upstream', 'provider_endpoint', 'ledger', 'hard_cap'):
        if hasattr(post, name):
            setattr(call, name, getattr(post, name))
    return call
