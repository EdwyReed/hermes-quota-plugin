"""Profile-local Grok refresh and freshness; no inference or credential mutation."""
from __future__ import annotations
import hashlib
import json
import math
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1


def _signature(rows=None):
    from .quota_providers.xai_oauth import _credentials
    # Private invalidation digest only. No credential material leaves this call.
    rows = _credentials() if rows is None else rows
    if not rows:
        return None
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def state(cache, max_age=60):
    meta = cache.get('grok_refresh')
    meta = meta if isinstance(meta, dict) else {}
    age = None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(meta['fetched_at'])).total_seconds()
    except (KeyError, TypeError, ValueError):
        pass
    try:
        signature = _signature()
    except Exception:
        signature = None
    changed = meta.get('signature') != signature
    providers = cache.get('providers') or {}
    return {'age_s': age, 'oauth_configured': signature is not None, 'needs_refresh': 'grok' not in providers or meta.get('schema') != SCHEMA or changed or age is None or not math.isfinite(age) or age < 0 or age >= max_age}


def stamp(cache):
    try:
        signature = _signature()
    except Exception:
        signature = None
    cache['grok_refresh'] = {'schema': SCHEMA, 'signature': signature,
                             'fetched_at': datetime.now(timezone.utc).isoformat()}
    for key, row in cache.get('providers', {}).items():
        if key == 'grok' or key.startswith('grok:'):
            row['fetched_at'] = cache['grok_refresh']['fetched_at']


@contextmanager
def _lock(path):
    # Interprocess lock: CLI polls and background/full sweeps are separate processes.
    with open(str(path) + '.grok-lock', 'a+b') as fh:
        if os.name == 'nt':
            import msvcrt
            fh.seek(0); fh.write(b'0'); fh.flush(); fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == 'nt':
                fh.seek(0); msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh, fcntl.LOCK_UN)


def _read(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(value, dict) and isinstance(value.get('providers'), dict):
            return value
    except (OSError, ValueError):
        pass
    return {'fetched_at': None, 'providers': {}}


def _atomic(path, cache):
    fd, tmp = tempfile.mkstemp(prefix='.quota-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(cache, fh, indent=2, sort_keys=True)
            fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _replace_grok(target, source):
    target['providers'] = {k:v for k,v in target['providers'].items() if not _is_grok(k)}
    target['providers'].update({k:v for k,v in source['providers'].items() if _is_grok(k)})
    if 'grok_refresh' in source:
        target['grok_refresh'] = source['grok_refresh']


def write_full(cache):
    """A late full sweep cannot overwrite a newer targeted Grok reading."""
    from .quota_cache import _cache_path, _prefer_newer_special
    path = Path(_cache_path())
    with _lock(path):
        current = _read(path)
        ran_grok = 'grok_refresh' in cache
        if (current.get('grok_refresh') or {}).get('fetched_at', '') > (cache.get('grok_refresh') or {}).get('fetched_at', ''):
            _replace_grok(cache, current)
            ran_grok = False
        cache['codex_special_reset'] = _prefer_newer_special(
            current.get('codex_special_reset'), cache['codex_special_reset'])
        _atomic(path, cache)
        _record_readings(cache['providers'] if ran_grok else {
            key: row for key, row in cache['providers'].items() if not _is_grok(key)
        }, cache['fetched_at'])
    return cache


def _is_grok(key):
    return key == 'grok' or key.startswith('grok:')


def _record_readings(providers, fetched_at):
    # Hold the same profile-local writer lock as cache merging. Forecast
    # history predates the opt-in monitor and remains usable without it.
    try:
        from .quota_history import record_readings
        record_readings(providers, fetched_at)
    except Exception:
        import logging
        logging.getLogger(__name__).debug('quota forecast history append failed', exc_info=True)



def refresh(*, max_age=None):
    """Only Grok billing GETs; merge only Grok rows, preserving global cache age."""
    from .quota_cache import _cache_path, _expand_accounts, _result_to_record
    from .quota_providers.xai_oauth import fetch_xai_oauth_quota
    from .quota_providers.base import build_unavailable
    path = Path(_cache_path())
    # Hold a separate profile-local refresh lock to coalesce concurrent clients.
    with _lock(Path(str(path) + '.refresh')):
        current = _read(path)
        if max_age is not None and not state(current, max_age)['needs_refresh']:
            return current
        signature = None
        try:
            signature = _signature()
            result = fetch_xai_oauth_quota()
            if result is None:
                return current  # absence of OAuth must not overwrite legacy Grok rows
        except Exception:
            result = build_unavailable('grok', 'auth-read-error')
        candidate = {'providers': _expand_accounts('grok', _result_to_record(result))}
        stamp(candidate)
        # If auth changed during GET, next poll must invalidate this snapshot.
        candidate['grok_refresh']['signature'] = signature
        with _lock(path):
            current = _read(path)
            if (current.get('grok_refresh') or {}).get('fetched_at', '') > candidate['grok_refresh']['fetched_at']:
                return current
            _replace_grok(current, candidate)
            _atomic(path, current)
            _record_readings(candidate['providers'], candidate['grok_refresh']['fetched_at'])
        return current
