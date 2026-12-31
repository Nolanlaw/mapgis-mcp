"""One LRU and generation fence for layer, label and legend results."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

from .. import snapshot as _snapshot  # Register the owner after Wave 1's fallback adapters.
from ..foundation import CACHE_MANAGER


_DRC_LAYER_CACHE = {}
_DRC_LABEL_CACHE = {}
_DRC_LEGEND_CACHE = {}
_DRC_LOCK = Lock()
_DRC_BUDGET = 64 * 1024**2
_order = OrderedDict()
_generation = ContextVar('audit_generation', default=None)


@contextmanager
def audit_generation():
    """An in-flight audit cannot repopulate any partition after a clear."""
    token = _generation.set(CACHE_MANAGER.generation())
    try:
        yield
    finally:
        _generation.reset(token)


def _size():
    return sum(cache[key][1] for (_, key), cache in _order.items())


def _stats():
    with _DRC_LOCK:
        return dict(entries=len(_order), bytes=_size(), layers=len(_DRC_LAYER_CACHE),
                    labels=len(_DRC_LABEL_CACHE), legends=len(_DRC_LEGEND_CACHE))


def _trim(target):
    while _order and (target > 0 or len(_order) > 96):
        (_, key), cache = _order.popitem(last=False)
        target -= cache.pop(key)[1]


def _evict(target):
    with _DRC_LOCK:
        _trim(target)


def _clear():
    with _DRC_LOCK:
        _order.clear()
        _DRC_LAYER_CACHE.clear()
        _DRC_LABEL_CACHE.clear()
        _DRC_LEGEND_CACHE.clear()


CACHE_MANAGER.register('drc', clear_fn=_clear, stats_fn=_stats, evict_fn=_evict, max_bytes=_DRC_BUDGET)


def clear_drc_cache():
    CACHE_MANAGER.clear('drc')


def _cached(cache, key):
    with _DRC_LOCK:
        if key not in cache:
            return None
        _order.move_to_end((id(cache), key))
        value = cache[key][0]
    CACHE_MANAGER.touch('drc')
    return value


def _remember(cache, key, value, size):
    size = max(128, int(size))
    if size > _DRC_BUDGET:
        return value
    generation = _generation.get()
    if generation is None:
        generation = CACHE_MANAGER.generation()
    with CACHE_MANAGER.publishing(generation) as current:
        if current:
            with _DRC_LOCK:
                cache[key] = value, size
                _order[id(cache), key] = cache
                _order.move_to_end((id(cache), key))
                _trim(_size() - _DRC_BUDGET)
            CACHE_MANAGER.touch('drc')
            CACHE_MANAGER.enforce_global_budget()
    return value
