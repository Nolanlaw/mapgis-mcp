"""Stable DAG order, session conflicts and parallel evaluation barriers."""
from __future__ import annotations

import os

from ..foundation import BridgeError
from .models import PlanNode


def _ordered(spec):
    nodes = {node.id: node for node in spec.nodes}
    if len(nodes) != len(spec.nodes):
        raise BridgeError('PLAN_DUPLICATE_NODE')
    pending, complete, dependencies = {}, {}, {}
    for node in spec.nodes:
        references = {item.from_node for item in node.inputs if item.from_node is not None}
        if references - nodes.keys():
            raise BridgeError(f'PLAN_UNKNOWN_NODE: {node.id} references a missing producer')
        pending[node.id] = references
    result = []
    while pending:
        ready = [key for key, deps in pending.items() if deps <= complete.keys()]
        if not ready:
            raise BridgeError('PLAN_CYCLE: input references contain a cycle')
        for key in ready:
            ancestry = set().union(*(dependencies[ref] | {ref} for ref in pending.pop(key)))
            node = nodes[key]
            session = node.effect.exclusive_session
            if session:
                for other in result:
                    other_session = other.effect.exclusive_session
                    if other_session and (session is True or other_session is True or other_session == session):
                        if other.id not in ancestry:
                            raise BridgeError(f'PLAN_EXCLUSIVE_SESSION: add a dependency between {other.id} and {node.id}')
            dependencies[key] = ancestry
            complete[key] = node
            result.append(node)
    return result


def _topological_levels(ordered: list[PlanNode]) -> list[list[PlanNode]]:
    levels, depth = [], {}
    for node in ordered:
        level = 1 + max((depth[item.from_node] for item in node.inputs if item.from_node), default=-1)
        depth[node.id] = level
        if level == len(levels):
            levels.append([])
        levels[level].append(node)
    return levels


def _worker_count(max_workers, executor, fault):
    if max_workers is None:
        if executor is not None or fault is not None:
            return 1
        return min(4, max(1, os.cpu_count() or 2))
    if type(max_workers) is not int or max_workers <= 0:
        raise BridgeError('INVALID_TOOL_ARGUMENTS')
    return max_workers
