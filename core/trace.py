# -*- coding: utf-8 -*-
"""Upstream path enumeration for a pipe network graph.

From a chosen pipe, walks backwards (upstream) through the network. Every
junction with more than one incoming pipe forks into separate branches, and
every branch that terminates at a headwater (no incoming pipes) becomes one
``Path`` - ordered headwater -> ... -> the chosen pipe.
"""

from collections import deque
from dataclasses import dataclass
from types import SimpleNamespace

MAX_PATHS = 200
MAX_DEPTH = 2000


@dataclass
class Path:
    label: str
    pipes: list  # PipeRecord, ordered upstream -> downstream
    group: int = 0  # paths in one group share their downstream end


def collect_upstream_network(graph, start_record):
    """Return every :class:`PipeRecord` upstream of (and including) ``start_record``.

    Plain BFS over ``graph.incoming`` (no path/branch enumeration, no MAX_PATHS
    cap) - this is the flat set flowtrace selects on the map: the whole
    upstream network in one go, regardless of how many tributaries it has.
    """
    # fid is only unique WITHIN a layer, so key on (layer id, fid) across layers.
    collected = {(start_record.layer.id(), start_record.fid): start_record}
    visited_nodes = {start_record.start_node}
    queue = deque([start_record.start_node])
    while queue:
        node_id = queue.popleft()
        for pipe in graph.incoming.get(node_id, []):
            key = (pipe.layer.id(), pipe.fid)
            if key not in collected:
                collected[key] = pipe
            if pipe.start_node not in visited_nodes:
                visited_nodes.add(pipe.start_node)
                queue.append(pipe.start_node)
    return list(collected.values())


def enumerate_upstream_paths(graph, start_record):
    """Return a list of :class:`Path` ending at ``start_record``."""
    branches = _walk_upstream(graph, start_record.start_node, frozenset({start_record.start_node}), 0)

    paths = []
    for branch in branches:
        # ``branch`` is already ordered headwater -> ... -> nearest-upstream of
        # the seed, so just append the seed to finish the upstream->downstream run.
        pipes = list(branch) + [start_record]
        paths.append(Path(label=f"Path {len(paths) + 1}", pipes=pipes))
        if len(paths) >= MAX_PATHS:
            break
    return paths


def order_selected_chain(records):
    """Order a user-selected set of pipes into one upstream->downstream chain.

    Returns the ordered list if ``records`` connect end-to-end (each pipe's
    downstream node feeding exactly the next pipe's upstream node, in the
    digitised direction) with no branching or gaps; returns ``None`` otherwise
    so the caller can warn the user.
    """
    if not records:
        return None
    by_start = {}
    by_end = {}
    for record in records:
        # A start/end node used by more than one selected pipe means a
        # junction/branch is selected, not a simple chain.
        if record.start_node in by_start or record.end_node in by_end:
            return None
        by_start[record.start_node] = record
        by_end[record.end_node] = record

    heads = [r for r in records if r.start_node not in by_end]
    if len(heads) != 1:
        return None

    chain = [heads[0]]
    while len(chain) < len(records):
        next_record = by_start.get(chain[-1].end_node)
        if next_record is None:
            return None
        chain.append(next_record)
    return chain


def split_selected_paths(records, max_paths=MAX_PATHS):
    """Split a selection that is not one chain into upstream -> downstream paths.

    Used by *Plot selected pipes only* when :func:`order_selected_chain` finds
    no single chain, so a selection that is one chain never comes here.
    Selected pipes that share a node form a group. Each group gives one path
    per upstream end, walked up from each of its downstream ends through
    selected pipes only, the same way the upstream trace walks the network.
    Groups are listed longest first, and so are the paths within a group.

    Returns ``(paths, groups, split_groups, capped)``:

    * ``paths`` - lists of PipeRecord, each ordered upstream -> downstream;
    * ``groups`` - the group number of each path, 0 for the first group;
    * ``split_groups`` - for each group that ends in more than one place
      downstream (a pipe digitised against the flow, or a flow split), the
      pipes at those downstream ends;
    * ``capped`` - True when more than ``max_paths`` paths were found and
      only the first ``max_paths`` are returned.
    """
    by_start, by_end = {}, {}
    for record in records:
        by_start.setdefault(record.start_node, []).append(record)
        by_end.setdefault(record.end_node, []).append(record)

    # Group the pipes that share a node (union-find on the record indices).
    parent = list(range(len(records)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_at_node = {}
    for i, record in enumerate(records):
        for node in (record.start_node, record.end_node):
            if node in first_at_node:
                parent[find(i)] = find(first_at_node[node])
            else:
                first_at_node[node] = i
    groups = {}
    for i, record in enumerate(records):
        groups.setdefault(find(i), []).append(record)

    selected = SimpleNamespace(incoming=by_end)  # the walk sees selected pipes only
    grouped_paths, split_groups = [], []
    for group in groups.values():
        outlets = [r for r in group if not by_start.get(r.end_node)]
        if not outlets:
            outlets = [group[0]]  # the selection loops round on itself
        if len({r.end_node for r in outlets}) > 1:
            split_groups.append(outlets)
        group_paths = []
        for outlet in outlets:
            branches = _walk_upstream(selected, outlet.start_node, frozenset({outlet.start_node}), 0)
            group_paths += [_once_each(list(branch) + [outlet]) for branch in branches]
        group_paths.sort(key=_path_length, reverse=True)
        grouped_paths.append(group_paths)

    grouped_paths.sort(key=lambda group_paths: _path_length(group_paths[0]), reverse=True)
    paths = [path for group_paths in grouped_paths for path in group_paths]
    groups = [number for number, group_paths in enumerate(grouped_paths) for _path in group_paths]
    return paths[:max_paths], groups[:max_paths], split_groups, len(paths) > max_paths


def _path_length(pipes):
    return sum(pipe.length or 0.0 for pipe in pipes)


def _once_each(pipes):
    """``pipes`` with any repeat dropped, keeping the copy nearest downstream.
    A selection that loops round on itself otherwise lists its first pipe at
    both ends of the path."""
    seen, kept = set(), []
    for pipe in reversed(pipes):
        if id(pipe) not in seen:
            seen.add(id(pipe))
            kept.append(pipe)
    kept.reverse()
    return kept


def _walk_upstream(graph, node_id, visited_nodes, depth):
    """Return a list of branches; each branch is a list of PipeRecord ordered
    upstream -> downstream (headwater first, nearest-to-``node_id`` last)."""
    if depth >= MAX_DEPTH:
        return [[]]

    incoming_pipes = graph.incoming.get(node_id, [])
    if not incoming_pipes:
        return [[]]

    branches = []
    for pipe in incoming_pipes:
        if pipe.start_node in visited_nodes:
            # Cycle guard: stop this branch here rather than looping forever.
            branches.append([pipe])
            continue
        sub_branches = _walk_upstream(
            graph, pipe.start_node, visited_nodes | {pipe.start_node}, depth + 1
        )
        for sub in sub_branches:
            branches.append(sub + [pipe])
        if len(branches) >= MAX_PATHS:
            break
    return branches or [[]]
