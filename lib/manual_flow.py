# -*- coding: utf-8 -*-
"""Pure physical-piping graph logic for the manual Flow Out / Flow In buttons.

No Revit imports live here so the traversal can be tested with synthetic graphs.
The Revit adapter in ``manual_revit.py`` only supplies element kinds, piping end
ports and physical connector references.
"""
from collections import deque

MAX_ELEMENTS = 20000
MAX_STATES = 50000


class GraphAmbiguity(Exception):
    """Raised when physical connections cannot be followed safely."""
    pass


_Ambiguous = GraphAmbiguity


class _DSU(object):
    def __init__(self):
        self.parent = {}

    def add(self, item):
        if item not in self.parent:
            self.parent[item] = item

    def find(self, item):
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != item:
            parent = self.parent[item]
            self.parent[item] = root
            item = parent
        return root

    def union(self, first, second):
        first_root = self.find(first)
        second_root = self.find(second)
        if first_root != second_root:
            self.parent[second_root] = first_root


def discover_network(source, root_id, max_elements=MAX_ELEMENTS):
    """Collect the physical piping component reachable from ``root_id``.

    ``source`` provides:
      - kind(element_id) -> "pipe", "inline" or "terminal"
      - ports(element_id) -> piping end connector keys
      - refs(connector_key) -> physically connected piping end connector keys
      - owner(connector_key) -> element id owning that connector
    """
    network = {
        "elements": {},
        "port_owner": {},
        "refs": {},
        "pipe_ports": {},
        "inline_ports": {},
    }
    queue = deque([root_id])
    seen = set()
    while queue:
        element_id = queue.popleft()
        if element_id in seen:
            continue
        seen.add(element_id)
        if len(seen) > max_elements:
            raise _Ambiguous("piping network is too large or ambiguous")
        kind = source.kind(element_id)
        network["elements"][element_id] = kind
        if kind == "terminal":
            continue
        ports = list(source.ports(element_id))
        if kind == "pipe":
            network["pipe_ports"][element_id] = ports
        else:
            network["inline_ports"][element_id] = ports
        for port in ports:
            network["port_owner"][port] = element_id
            refs = list(source.refs(port))
            network["refs"][port] = refs
            for other in refs:
                other_owner = source.owner(other)
                network["port_owner"][other] = other_owner
                if other_owner is not None and other_owner not in seen:
                    queue.append(other_owner)
    return network


def _walk_side(network, root_id, start_port, other_root_port, max_states):
    """Walk away from one root end without crossing or re-entering the root."""
    side = {
        "branches": False,
        "pipes": set(),
        "inlines": set(),
        "touches_root": False,
        "terminals": 0,
        "open_ends": 0,
    }
    elements = network["elements"]
    port_owner = network["port_owner"]
    refs = network["refs"]
    pipe_ports = network["pipe_ports"]
    inline_ports = network["inline_ports"]

    start_refs = list(refs.get(start_port, []))
    if len(start_refs) > 1:
        raise _Ambiguous("multiple physical connections at the selected pipe")
    pending = deque(start_refs)
    seen = set()
    steps = 0
    while pending:
        steps += 1
        if steps > max_states:
            raise _Ambiguous("piping network is too large or ambiguous")
        connector = pending.popleft()
        owner = port_owner.get(connector)
        if owner is None:
            side["open_ends"] += 1
            continue
        if owner == root_id:
            # Reaching the opposite root end means the root edge itself lies
            # on a loop. Returning to the same entry end is a downstream loop;
            # the junction graph will safely skip the cyclic pipes there.
            if connector == other_root_port:
                side["touches_root"] = True
            continue
        kind = elements.get(owner, "terminal")
        if kind == "pipe":
            state = (owner, connector)
            if state in seen:
                continue
            seen.add(state)
            ports = pipe_ports.get(owner, [])
            if len(ports) != 2 or connector not in ports:
                side["terminals"] += 1
                continue
            side["pipes"].add(owner)
            exit_port = ports[0] if ports[1] == connector else ports[1]
            out_refs = list(refs.get(exit_port, []))
            if len(out_refs) > 1:
                raise _Ambiguous("multiple physical connections on a pipe")
            if not out_refs:
                side["open_ends"] += 1
                continue
            pending.append(out_refs[0])
        elif kind == "inline":
            state = (owner, connector)
            if state in seen:
                continue
            seen.add(state)
            ports = inline_ports.get(owner, [])
            if connector not in ports:
                side["terminals"] += 1
                continue
            side["inlines"].add(owner)
            forward = 0
            for port in ports:
                if port == connector:
                    continue
                out_refs = list(refs.get(port, []))
                if len(out_refs) > 1:
                    raise _Ambiguous("multiple physical connections on an inline fitting")
                if out_refs:
                    forward += 1
                    pending.append(out_refs[0])
                else:
                    side["open_ends"] += 1
            if forward >= 2:
                side["branches"] = True
        else:
            side["terminals"] += 1
    return side


def _side_summary(side):
    return {
        "branches": bool(side["branches"]),
        "continues": bool(side["pipes"]),
        "pipes": len(side["pipes"]),
        "inlines": len(side["inlines"]),
        "terminals": side["terminals"],
        "open_ends": side["open_ends"],
    }


def _base_result(root_id, flow):
    return {
        "status": "skipped",
        "reason": None,
        "message": "",
        "flow": flow,
        "root": root_id,
        "chosen_side": None,
        "sides": [],
        "scope": [],
        "directions": {},
        "skipped": {},
    }


def _skip(result, reason, message):
    result["status"] = "skipped"
    result["reason"] = reason
    result["message"] = message
    return result


def _sorted_ids(values):
    return sorted(values, key=lambda value: str(value))


def _bridge_directions(network, root_id, root_to_port, root_from_port,
                       scope_pipes, scope_inlines):
    """Orient non-root pipes away from the root; skip pipes lying on a cycle."""
    pipe_ports = network["pipe_ports"]
    inline_ports = network["inline_ports"]
    refs = network["refs"]

    dsu = _DSU()
    for pipe_id in scope_pipes:
        for port in pipe_ports[pipe_id]:
            dsu.add(port)
    for inline_id in scope_inlines:
        ports = inline_ports[inline_id]
        for port in ports:
            dsu.add(port)
        for index in range(1, len(ports)):
            dsu.union(ports[0], ports[index])
    members = set(dsu.parent.keys())
    for connector in list(members):
        for other in refs.get(connector, []):
            if other in members:
                dsu.union(connector, other)

    root_component = dsu.find(root_to_port)
    root_edges = []
    cycles = set()
    for pipe_id in _sorted_ids(scope_pipes):
        if pipe_id == root_id:
            continue
        ports = pipe_ports[pipe_id]
        if len(ports) != 2:
            cycles.add(pipe_id)
            continue
        first_comp = dsu.find(ports[0])
        second_comp = dsu.find(ports[1])
        if first_comp == second_comp:
            cycles.add(pipe_id)
            continue
        root_edges.append((pipe_id, ports[0], ports[1], first_comp, second_comp))

    adjacency = {}
    for edge_index, (pipe_id, port0, port1, first_comp, second_comp) in enumerate(root_edges):
        adjacency.setdefault(first_comp, []).append((second_comp, edge_index))
        adjacency.setdefault(second_comp, []).append((first_comp, edge_index))

    reachable = set([root_component])
    pending = deque([root_component])
    while pending:
        vertex = pending.popleft()
        for neighbor, edge_index in adjacency.get(vertex, []):
            if neighbor not in reachable:
                reachable.add(neighbor)
                pending.append(neighbor)

    for edge_index, (pipe_id, port0, port1, first_comp, second_comp) in enumerate(root_edges):
        if first_comp not in reachable and second_comp not in reachable:
            cycles.add(pipe_id)

    tin = {root_component: 0}
    low = {root_component: 0}
    parent_edge = {root_component: None}
    parent_vertex = {root_component: None}
    edge_parent = {}
    edge_child = {}
    timer = 1
    stack = [(root_component, 0)]
    while stack:
        vertex, index = stack[-1]
        neighbors = adjacency.get(vertex, [])
        if index < len(neighbors):
            neighbor, edge_index = neighbors[index]
            stack[-1] = (vertex, index + 1)
            if edge_index == parent_edge[vertex]:
                continue
            if neighbor not in tin:
                parent_edge[neighbor] = edge_index
                parent_vertex[neighbor] = vertex
                edge_parent[edge_index] = vertex
                edge_child[edge_index] = neighbor
                tin[neighbor] = timer
                low[neighbor] = timer
                timer += 1
                stack.append((neighbor, 0))
            else:
                if tin[neighbor] < low[vertex]:
                    low[vertex] = tin[neighbor]
        else:
            stack.pop()
            used_edge = parent_edge[vertex]
            if used_edge is not None:
                parent = parent_vertex[vertex]
                if low[vertex] > tin[parent]:
                    pass  # bridge, orientation is recorded from the DFS tree
                else:
                    cycles.add(root_edges[used_edge][0])
                if low[vertex] < low[parent]:
                    low[parent] = low[vertex]

    # Tree edges whose low test failed are cycle edges; all non-tree edges are
    # cycle edges too. The remaining DFS tree edges are bridges.
    tree_edges = set(edge_parent.keys())
    for edge_index, (pipe_id, port0, port1, first_comp, second_comp) in enumerate(root_edges):
        if edge_index not in tree_edges:
            cycles.add(pipe_id)

    directions = {}
    for edge_index, (pipe_id, port0, port1, first_comp, second_comp) in enumerate(root_edges):
        if pipe_id in cycles:
            continue
        parent = edge_parent.get(edge_index)
        if parent is None:
            cycles.add(pipe_id)
            continue
        if first_comp == parent:
            directions[pipe_id] = {"from": port0, "to": port1}
        else:
            directions[pipe_id] = {"from": port1, "to": port0}
    directions[root_id] = {"from": root_from_port, "to": root_to_port}
    return directions, cycles


def analyze_network(network, root_id, flow="out", max_states=MAX_STATES):
    """Infer the branch side from physical geometry alone and orient scope pipes."""
    if flow not in ("out", "in"):
        raise ValueError("Unknown manual flow mode: " + str(flow))
    result = _base_result(root_id, flow)
    elements = network["elements"]
    if elements.get(root_id) != "pipe":
        return _skip(result, "invalid_root", "Pick a single pipe with two piping ends.")
    root_ports = network["pipe_ports"].get(root_id, [])
    if len(root_ports) != 2:
        return _skip(result, "invalid_root", "Pick a single pipe with two piping ends.")
    root_ports = list(root_ports)

    try:
        side0 = _walk_side(network, root_id, root_ports[0], root_ports[1], max_states)
        side1 = _walk_side(network, root_id, root_ports[1], root_ports[0], max_states)
    except _Ambiguous as error:
        return _skip(result, "ambiguous_connection",
                     "Skipped: " + str(error) + ".")

    result["sides"] = [_side_summary(side0), _side_summary(side1)]

    if side0["touches_root"] or side1["touches_root"]:
        return _skip(result, "loop_root",
                     "Skipped: the selected pipe is part of a loop.")
    if (side0["pipes"].intersection(side1["pipes"])
            or side0["inlines"].intersection(side1["inlines"])):
        return _skip(result, "loop_root",
                     "Skipped: the two sides of the selected pipe are connected by a loop.")

    branches0, branches1 = bool(side0["branches"]), bool(side1["branches"])
    continues0, continues1 = bool(side0["pipes"]), bool(side1["pipes"])
    if branches0 != branches1:
        chosen = 0 if branches0 else 1
        result["reason"] = "branch_side"
    elif branches0 and branches1:
        return _skip(result, "both_branch",
                     "Skipped: both sides of the selected pipe branch.")
    elif continues0 != continues1:
        chosen = 0 if continues0 else 1
        result["reason"] = "continuing_side"
    elif continues0 and continues1:
        return _skip(result, "both_continue",
                     "Skipped: both sides of the selected pipe continue without a branch.")
    else:
        return _skip(result, "no_continue",
                     "Skipped: neither side of the selected pipe continues through the piping graph.")

    sides = [side0, side1]
    chosen_side = sides[chosen]
    scope_pipes = set(chosen_side["pipes"])
    scope_pipes.add(root_id)
    scope_inlines = set(chosen_side["inlines"])
    root_to_port = root_ports[chosen]
    root_from_port = root_ports[1 - chosen]

    directions, cycles = _bridge_directions(
        network, root_id, root_to_port, root_from_port, scope_pipes, scope_inlines)
    if flow == "in":
        for pipe_id in list(directions.keys()):
            entry = directions[pipe_id]
            directions[pipe_id] = {"from": entry["to"], "to": entry["from"]}

    result["status"] = "ok"
    result["chosen_side"] = chosen
    result["scope"] = _sorted_ids(scope_pipes)
    result["directions"] = directions
    result["skipped"] = dict((pipe_id, "loop") for pipe_id in cycles)
    result["message"] = "Manual flow graph: root {} uses side {}.".format(
        root_id, chosen)
    return result
