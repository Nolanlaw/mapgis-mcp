"""Use the existing owners' locks and retirement semantics without loading optional modules."""
import sys

from ..foundation import CACHE_MANAGER


def _register(module, name, lock_name, tables, clear, cost, limit):
    def owner():
        return sys.modules.get(f'{__package__.rsplit(".", 1)[0]}.{module}')

    def clear_cache():
        fn = getattr(owner(), clear, None)
        if fn:
            fn()

    def visit(target=None):
        mod = owner()
        lock = getattr(mod, lock_name, None)
        size = count = 0
        if lock:
            with lock:
                for table in tables:
                    cache = getattr(mod, table, {})
                    if target is None:
                        count += len(cache)
                        size += sum(map(cost, cache.values()))
                    while cache and target is not None and size < target:
                        _, entry = cache.popitem(last=False)
                        size += cost(entry)
                        if module == 'exchange':
                            entry.retire()
        return dict(entries=count, bytes=int(size))

    CACHE_MANAGER.register(name, clear_fn=clear_cache, stats_fn=visit, evict_fn=visit, max_bytes=limit)


def register_native_caches():
    _register('drc', 'drc', '_DRC_LOCK', ('_DRC_LAYER_CACHE', '_DRC_LABEL_CACHE', '_DRC_LEGEND_CACHE'),
              'clear_drc_cache', lambda item: item[1], 128 * 1024**2)
    _register('exchange', 'attribute_query', '_QUERY_LOCK', ('_QUERY_CACHE',),
              'clear_attribute_query_cache', lambda item: item.size, 64 * 1024**2)
    # GEOS exposes the number of indexed geometries, not tree allocation sizes.
    _register('spatial_index', 'spatial_index', '_tree_lock', ('_trees',),
              'clear_spatial_index_cache', lambda tree: len(tree.geometries) * 64, None)
