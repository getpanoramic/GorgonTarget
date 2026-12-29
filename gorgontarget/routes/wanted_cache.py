"""Bounded short-lived cache for raw wanted/missing/cutoff inputs.

Only raw upstream payloads are stored. Rendered response rows (which contain
request-scoped artwork tickets and mutable copies) are never cached.
"""

import asyncio
import threading
import time
from collections import OrderedDict

from ..settings import settings

# Keep raw snapshots short-lived so normal Medusa updates become visible even
# before wiring calls to invalidate_wanted(key) into mutation routes.
TTL = 15.0
MAX_TENANTS = 32
MAX_TENANT_WEIGHT = 100_000
MAX_TENANT_ENTRIES = 2048

_LOCK = threading.RLock()
_TENANTS = OrderedDict()
_FLIGHTS = {}


class _Tenant:
    __slots__ = ("entries", "weight")

    def __init__(self):
        self.entries = OrderedDict()
        self.weight = 0


class _Flight:
    __slots__ = ("loop", "task")

    def __init__(self, loop, task):
        self.loop = loop
        self.task = task


def ttl_seconds():
    try:
        configured = float(getattr(settings, "cache_ttl_seconds", TTL))
    except (TypeError, ValueError):
        configured = TTL
    if configured <= 0:
        return 0.0
    return min(configured, TTL)


def _drop_flights_locked(tenant_id):
    for key in [key for key in _FLIGHTS if key[1] == tenant_id]:
        _FLIGHTS.pop(key, None)


def _trim_tenants_locked():
    while len(_TENANTS) > MAX_TENANTS:
        tenant_id, tenant = _TENANTS.popitem(last=False)
        tenant.entries.clear()
        tenant.weight = 0
        _drop_flights_locked(tenant_id)


def _store_locked(tenant_id, tenant, key, value, expires, weight):
    previous = tenant.entries.pop(key, None)
    if previous is not None:
        tenant.weight = max(0, tenant.weight - previous[2])
    if weight > MAX_TENANT_WEIGHT:
        return
    tenant.entries[key] = (value, expires, weight)
    tenant.weight += weight
    while tenant.entries and (
        tenant.weight > MAX_TENANT_WEIGHT
        or len(tenant.entries) > MAX_TENANT_ENTRIES
    ):
        _, (_, _, removed) = tenant.entries.popitem(last=False)
        tenant.weight = max(0, tenant.weight - removed)
    _TENANTS.move_to_end(tenant_id)


def invalidate(tenant_id=None):
    """Synchronously discard cached inputs for one tenant (or all tenants)."""
    with _LOCK:
        if tenant_id is None:
            for tenant in _TENANTS.values():
                tenant.entries.clear()
                tenant.weight = 0
            _TENANTS.clear()
            _FLIGHTS.clear()
            return
        tenant = _TENANTS.pop(tenant_id, None)
        if tenant is not None:
            tenant.entries.clear()
            tenant.weight = 0
        _drop_flights_locked(tenant_id)


async def get_or_load(tenant_id, key, loader, weight_fn=None, ttl=None):
    """Return a cached raw value or run one shared loader for concurrent misses.

    Failed loads are never cached, and invalidation detaches the in-flight
    tenant/generation so an older load cannot repopulate the cache after it has
    been invalidated.
    """
    loop = asyncio.get_running_loop()
    now = time.monotonic()
    with _LOCK:
        tenant = _TENANTS.get(tenant_id)
        if tenant is not None:
            entry = tenant.entries.get(key)
            if entry is not None:
                value, expires, weight = entry
                if expires > now:
                    tenant.entries.move_to_end(key)
                    _TENANTS.move_to_end(tenant_id)
                    return value
                tenant.entries.pop(key, None)
                tenant.weight = max(0, tenant.weight - weight)
        fkey = (id(loop), tenant_id, key)
        flight = _FLIGHTS.get(fkey)
        if flight is None or flight.loop is not loop or flight.task.done():
            if tenant is None or _TENANTS.get(tenant_id) is not tenant:
                tenant = _Tenant()
                _TENANTS[tenant_id] = tenant
                _TENANTS.move_to_end(tenant_id)
                _trim_tenants_locked()
            ttl_value = ttl_seconds() if ttl is None else max(0.0, float(ttl))

            async def runner():
                value = await loader()
                if ttl_value > 0:
                    weight = weight_fn(value) if weight_fn else 1
                    if not isinstance(weight, int) or weight < 1:
                        weight = 1
                    expires = time.monotonic() + ttl_value
                    with _LOCK:
                        if _TENANTS.get(tenant_id) is tenant:
                            _store_locked(tenant_id, tenant, key, value, expires, weight)
                return value

            task = loop.create_task(runner())
            flight = _Flight(loop, task)
            _FLIGHTS[fkey] = flight

            def _done(done_task, fkey=fkey, flight=flight):
                with _LOCK:
                    if _FLIGHTS.get(fkey) is flight:
                        _FLIGHTS.pop(fkey, None)
                try:
                    if not done_task.cancelled():
                        done_task.exception()
                except BaseException:
                    pass

            task.add_done_callback(_done)
        task = flight.task
    return await asyncio.shield(task)
