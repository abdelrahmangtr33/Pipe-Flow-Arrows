# -*- coding: utf-8 -*-
"""Dynamo/Revit 2022 implementation. The graph calls run on Revit's UI thread."""
from collections import deque
import json
import math
import os
import re

import clr
clr.AddReference("RevitAPI")

from Autodesk.Revit.DB import (
    BuiltInCategory, ConnectorType, Domain, Element, ElementId, ElementTransformUtils,
    ConnectorProfileType, FamilyInstance, FamilyPlacementType, FamilySymbol, FilteredElementCollector,
    FlowDirectionType, Line, LocationCurve, LocationPoint, Transaction,
    TransactionStatus, ViewPlan, ViewType, XYZ,
)
from Autodesk.Revit.DB.ExtensibleStorage import (
    AccessLevel, Entity, Schema, SchemaBuilder,
)
from Autodesk.Revit.DB.Plumbing import Pipe
from System import Environment, Guid, String

FAMILY = "AMA-SP-AN-Directional Arrow"
TARGET_VIEW = "OVERALL PIPING LAYOUT (SP-03-18-19)"
SCHEMA_ID = Guid("4bc3d919-26a2-45ce-8972-68df15672771")
MM_PER_FOOT = 304.8
MIN_LENGTH = 500.0 / MM_PER_FOOT
# Suction grate centers can sit slightly off the riser axis in the model.
GRATE_ALIGN_MM = 100.0
POSITION_TOL = 2.0 / MM_PER_FOOT
ALIGNMENT = math.cos(math.radians(1.0))
PAIRING_TOL = 0.01 / MM_PER_FOOT
SCHEMATIC_SYSTEMS = {
    "ABT_Feeding Inlet 1": 1, "ABT_Feeding Inlet 2": 1,
    "ABT_Floor Inlet 1": 1, "ABT_Floor Inlet 2": 1,
    "ABT_Vacuum Adapter 1": -1, "ABT_Vacuum Adapter 2": -1,
    "ABT_Main Drain 1": -1, "ABT_Main Drain 2": -1,
    "ABT_Main Drain 3": -1, "ABT_Main Drain 4": -1, "ABT_Main Drain 5": -1,
}
POOL_SYSTEMS = {
    "floor inlet": 1, "feeding inlet": 1, "water feeder": 1,
    "vacuum adapter": -1, "vacuum line": -1,
    "main drain": -1, "channel drain": -1,
}
POOL_TERMINALS = {
    "feeding inlet": ("feedingwaterinlet", "waterfeeder"),
    "water feeder": ("feedingwaterinlet", "waterfeeder"),
    "floor inlet": ("floorinlet", "inletfittings", "lnletfittings"),
    "vacuum adapter": ("vacuumfittings", "vacuumadapter", "vaccumeadapter"),
    "vacuum line": ("vacuumfittings", "vacuumadapter", "vaccumeadapter"),
    "main drain": ("maindrain", "suctionfittings"),
    "channel drain": ("channeldrain",),
}
DRAIN_ROLES = ("main drain", "channel drain")
POOL_FIXTURE_MAX_GAP_MM = 100.0
POOL_FIXTURE_MAX_OFFSET_MM = 100.0


def category(element):
    return element.Category.Id.IntegerValue if element.Category else None


def system_key(pipe):
    system = pipe.MEPSystem
    return system.Id.IntegerValue if system else None


def ends(element):
    if isinstance(element, Pipe):
        manager = element.ConnectorManager
    elif isinstance(element, FamilyInstance) and element.MEPModel:
        manager = element.MEPModel.ConnectorManager
    else:
        return []
    if not manager:
        return []
    return [connector for connector in manager.Connectors
            if connector.Domain == Domain.DomainPiping
            and connector.ConnectorType == ConnectorType.End]


def connector_key(connector):
    return (connector.Owner.Id.IntegerValue, connector.Id)


def physical_refs(connector):
    if not connector.IsConnected:
        return []
    return [other for other in connector.AllRefs
            if other.Owner.Id != connector.Owner.Id
            and other.Domain == Domain.DomainPiping
            and other.ConnectorType == ConnectorType.End
            and connector.IsConnectedTo(other)]


def assigned_sign(connector):
    if isinstance(connector.Owner, FamilyInstance):
        value = connector.AssignedFlowDirection
        if value == FlowDirectionType.In:
            return -1
        if value == FlowDirectionType.Out:
            return 1
    if abs(connector.Flow) > 1e-9:
        if connector.Direction == FlowDirectionType.In:
            return -1
        if connector.Direction == FlowDirectionType.Out:
            return 1
    return 0


def is_puddle_flange(element):
    if (not isinstance(element, FamilyInstance)
            or "puddleflange" not in re.sub(r"[^a-z]", "", element.Symbol.FamilyName.lower())):
        return False
    ports = ends(element)
    return (len(ports) == 2
            and ports[0].CoordinateSystem.BasisZ.DotProduct(ports[1].CoordinateSystem.BasisZ)
            < -math.cos(math.radians(3.0)))


def aligned_open_ports(port, other, max_gap):
    offset = other.Origin - port.Origin
    axis = port.CoordinateSystem.BasisZ
    return (offset.GetLength() <= max_gap
            and abs(port.Radius - other.Radius) <= PAIRING_TOL
            and axis.DotProduct(other.CoordinateSystem.BasisZ) < -math.cos(math.radians(3.0))
            and offset.DotProduct(axis) >= -PAIRING_TOL
            and offset.CrossProduct(axis).GetLength() <= 0.5 / MM_PER_FOOT)


def aligned_pool_ports(port, other, max_gap, max_offset):
    offset = other.Origin - port.Origin
    axis = port.CoordinateSystem.BasisZ
    axial = offset.DotProduct(axis)
    return (axial >= -PAIRING_TOL
            and axial <= max_gap
            and axis.DotProduct(other.CoordinateSystem.BasisZ) < -math.cos(math.radians(3.0))
            and offset.CrossProduct(axis).GetLength() <= max_offset)


def matching_open_ports(doc, pipe_system, gap_mm, shared_role):
    """Pair uniquely aligned open ports without changing the physical model."""
    open_ports, nearby, owner_systems = {}, {}, {}
    for pipe in FilteredElementCollector(doc).OfClass(Pipe):
        system = system_key(pipe)
        if (shared_role and pool_role(pipe) != shared_role) or (not shared_role and system != pipe_system):
            continue
        neighbors = [pipe]
        for port in ends(pipe):
            for ref in physical_refs(port):
                if category(ref.Owner) in (int(BuiltInCategory.OST_PipeFitting),
                                           int(BuiltInCategory.OST_PipeAccessory)):
                    neighbors.append(ref.Owner)
        for element in neighbors:
            owner_id = element.Id.IntegerValue
            nearby[owner_id] = element
            owner_systems.setdefault(owner_id, set()).add(system)
    for element in nearby.values():
        for port in ends(element):
            if not port.IsConnected and port.Shape == ConnectorProfileType.Round:
                open_ports[connector_key(port)] = port
    matches = {}
    max_gap = gap_mm / MM_PER_FOOT
    for key, port in open_ports.items():
        matches[key] = [other_key for other_key, other in open_ports.items()
                        if key[0] != other_key[0]
                         and (owner_systems[key[0]].intersection(owner_systems[other_key[0]])
                              or port.Origin.DistanceTo(other.Origin) <= PAIRING_TOL)
                         and aligned_open_ports(port, other, max_gap)]
    return {key: open_ports[others[0]] for key, others in matches.items()
            if len(others) == 1 and matches[others[0]] == [key]}


def in_shared_pipe(pipe, shared_role):
    if not shared_role:
        return False
    if callable(shared_role):
        return shared_role(pipe)
    return pool_role(pipe) == shared_role


def trace_side(start, excluded, pipe_system, doc_cache, virtual_ports, shared_role=None):
    """A connector graph cut at the candidate pipe and at system boundaries."""
    pending = deque([start])
    seen, open_ends, terminals, inferred = set(), {}, {}, set()
    while pending:
        connector = pending.popleft()
        key = connector_key(connector)
        if key[0] == excluded or key in seen:
            continue
        seen.add(key)
        if len(seen) > 10000:
            return None
        owner = connector.Owner
        if isinstance(owner, Pipe):
            if system_key(owner) != pipe_system and not in_shared_pipe(owner, shared_role):
                terminals[key] = connector
                continue
        elif category(owner) not in (int(BuiltInCategory.OST_PipeFitting),
                                     int(BuiltInCategory.OST_PipeAccessory)) and not is_puddle_flange(owner):
            terminals[key] = connector
            continue
        if key[0] not in doc_cache:
            doc_cache[key[0]] = ends(owner)
        for port in doc_cache[key[0]]:
            if connector_key(port) == key:
                continue
            others = physical_refs(port)
            if not others and not port.IsConnected:
                other = virtual_ports.get(connector_key(port))
                if other is None:
                    open_ends[connector_key(port)] = port
                else:
                    others = [other]
                    inferred.add(tuple(sorted((port.Owner.Id.IntegerValue, other.Owner.Id.IntegerValue))))
            pending.extend(others)
    return seen, open_ends, terminals, inferred


def schematic_direction(name, sides):
    """Pool schematic 1168557: WFI/FI toward pool; drains/VA toward plant."""
    anchors = []
    for index, side in enumerate(sides):
        for connector in side[1].values():
            anchors.append((connector.Origin.Z, index, connector_key(connector)))
        for connector in side[2].values():
            anchors.append((connector.Origin.Z, index, connector_key(connector)))
    if len(anchors) < 2:
        return None, None
    anchors.sort()
    elevation, plant_side, anchor = anchors[0]
    if anchor not in sides[plant_side][1]:
        return None, None
    # Require a unique, separated open plant endpoint rather than inferring
    # flow from a pipe slope or from the order of the pipe's location curve.
    if anchors[1][0] - elevation < 1000.0 / MM_PER_FOOT:
        return None, None
    toward_end = (1 - plant_side) if SCHEMATIC_SYSTEMS[name] == 1 else plant_side
    return toward_end, "pool schematic; plant endpoint {}".format(anchor[0])


def pool_role(pipe):
    system = pipe.MEPSystem
    if not system:
        return None
    name = re.sub(r"^abt ", "", re.sub(r"[^a-z]+", " ", system.Name.lower()).strip())
    if name in POOL_SYSTEMS:
        return name
    system_type = pipe.Document.GetElement(system.GetTypeId())
    name = re.sub(r"[^a-z]+", " ", Element.Name.GetValue(system_type).lower()).strip() if system_type else ""
    return name if name in POOL_SYSTEMS else None


def is_pool_terminal(port, role=None):
    owner = port.Owner
    if not isinstance(owner, FamilyInstance) or category(owner) not in (
            int(BuiltInCategory.OST_PlumbingFixtures), int(BuiltInCategory.OST_PipeAccessory)):
        return False
    name = re.sub(r"[^a-z]", "", (owner.Symbol.FamilyName + owner.Name).lower())
    token_groups = [POOL_TERMINALS[role]] if role else POOL_TERMINALS.values()
    return any(token in name for tokens in token_groups for token in tokens)


def pipe_splices(pipe, splice_cache, gap_mm, shared_role=None):
    system = system_key(pipe)
    key = (shared_role or system, gap_mm)
    if key not in splice_cache:
        splice_cache[key] = matching_open_ports(pipe.Document, system, gap_mm, shared_role)
    return splice_cache[key]


def nearby_pool_terminals(doc):
    """Match only mutually unique open ports. Do not join model elements."""
    fixtures = FilteredElementCollector(doc).OfCategory(
        BuiltInCategory.OST_PlumbingFixtures).OfClass(FamilyInstance)
    pipework = list(FilteredElementCollector(doc).OfClass(Pipe))
    for category_id in (BuiltInCategory.OST_PipeFitting, BuiltInCategory.OST_PipeAccessory):
        pipework.extend(FilteredElementCollector(doc).OfCategory(category_id).OfClass(FamilyInstance))
    ports = [port for element in pipework for port in ends(element)
             if not port.IsConnected and port.Shape == ConnectorProfileType.Round]
    matches = {}
    max_gap = 5.0 / MM_PER_FOOT
    for fixture in fixtures:
        for terminal in ends(fixture):
            if (terminal.IsConnected or terminal.Shape != ConnectorProfileType.Round
                    or not is_pool_terminal(terminal)):
                continue
            candidates = [connector_key(port) for port in ports
                          if aligned_open_ports(port, terminal, max_gap)
                          and aligned_open_ports(terminal, port, max_gap)]
            for key in candidates:
                matches.setdefault(key, []).append((terminal, len(candidates)))
    return {key: pairs[0][0] for key, pairs in matches.items()
            if len(pairs) == 1 and pairs[0][1] == 1}


def nearby_pool_terminals_large(doc, role):
    """Match a unique role fixture port across a larger axial/lateral gap."""
    fixtures = FilteredElementCollector(doc).OfCategory(
        BuiltInCategory.OST_PlumbingFixtures).OfClass(FamilyInstance)
    pipework = list(FilteredElementCollector(doc).OfClass(Pipe))
    for category_id in (BuiltInCategory.OST_PipeFitting, BuiltInCategory.OST_PipeAccessory):
        pipework.extend(FilteredElementCollector(doc).OfCategory(category_id).OfClass(FamilyInstance))
    ports = [port for element in pipework for port in ends(element)
             if not port.IsConnected and port.Shape == ConnectorProfileType.Round]
    max_gap = POOL_FIXTURE_MAX_GAP_MM / MM_PER_FOOT
    max_offset = POOL_FIXTURE_MAX_OFFSET_MM / MM_PER_FOOT
    matches = {}
    for fixture in fixtures:
        for terminal in ends(fixture):
            if (terminal.IsConnected or terminal.Shape != ConnectorProfileType.Round
                    or not is_pool_terminal(terminal, role)):
                continue
            candidates = [connector_key(port) for port in ports
                          if aligned_pool_ports(port, terminal, max_gap, max_offset)]
            for key in candidates:
                matches.setdefault(key, []).append((terminal, len(candidates)))
    return {key: pairs[0][0] for key, pairs in matches.items()
            if len(pairs) == 1 and pairs[0][1] == 1}


def is_vent_open_end(port):
    owner = port.Owner
    if not isinstance(owner, FamilyInstance) or category(owner) not in (
            int(BuiltInCategory.OST_PipeFitting), int(BuiltInCategory.OST_PipeAccessory)):
        return False
    name = re.sub(r"[^a-z]", "", owner.Symbol.FamilyName.lower())
    return "vent" in name


def direction_from_pure_pool_side(role, sides, matches):
    """A side ending only at role fixtures sets the pool side; the other side is service."""
    fixture_sides, matched_ids, terminal_ids = [], set(), set()
    for index, side in enumerate(sides):
        water_ports = [(key, port) for key, port in side[1].items()
                       if not is_vent_open_end(port)]
        if any(not is_pool_terminal(port, role) for port in side[2].values()):
            continue
        if any(key not in matches for key, _ in water_ports):
            continue
        matched = [key for key, _ in water_ports if key in matches]
        if not matched and not side[2]:
            continue
        fixture_sides.append(index)
        matched_ids.update(matches[key].Owner.Id.IntegerValue for key in matched)
        terminal_ids.update(port.Owner.Id.IntegerValue for port in side[2].values())
    if len(fixture_sides) != 1:
        return None, None
    side = fixture_sides[0]
    toward = side if POOL_SYSTEMS[role] == 1 else 1 - side
    return toward, "pool system {}; fixture side {}; matched open ports {}; terminals {}".format(
        role, side, sorted(matched_ids), sorted(terminal_ids))


def direction_from_nearby_terminals(role, sides, matches):
    service_ports, fixture_sides, inferred = [], set(), set()
    for index, side in enumerate(sides):
        for port in side[2].values():
            if not is_pool_terminal(port, role):
                return None, None
            fixture_sides.add(index)
        for key in side[1]:
            fixture = matches.get(key)
            if fixture is None:
                service_ports.append(index)
                continue
            if not is_pool_terminal(fixture, role):
                return None, None
            fixture_sides.add(index)
            inferred.add(fixture.Owner.Id.IntegerValue)
    # On a branch, the service side can also reach fixtures on sibling branches.
    if not inferred or len(service_ports) != 1 or 1 - service_ports[0] not in fixture_sides:
        return None, None
    plant_side = service_ports[0]
    toward = 1 - plant_side if POOL_SYSTEMS[role] == 1 else plant_side
    return toward, "pool system {}; matched open fixture ports {}".format(role, sorted(inferred))


def plan_distance(first, second):
    return math.hypot(first.X - second.X, first.Y - second.Y)


def learn_pool_boundaries(pipes, roles, doc_cache, splice_cache):
    """Learn the plant side from circuits with physically attached pool fixtures."""
    seen_pipes, references = set(), []
    for pipe in pipes:
        pipe_id = pipe.Id.IntegerValue
        role = roles.get(pipe_id)
        if not role or pipe_id in seen_pipes:
            continue
        ports = ends(pipe)
        if len(ports) != 2:
            continue
        virtual_ports = pipe_splices(pipe, splice_cache, 5.0, role if role == "channel drain" else None)
        sides = [trace_side(port, -1, system_key(pipe), doc_cache, virtual_ports, role)
                 for port in ports]
        if not all(sides):
            continue
        seen_pipes.update(key[0] for side in sides for key in side[0])
        open_ports, terminals = {}, {}
        for side in sides:
            open_ports.update(side[1])
            terminals.update(side[2])
        fixtures = [port for port in terminals.values() if is_pool_terminal(port, role)]
        if len(terminals) == 1 and not fixtures:
            fixtures = [port for port in terminals.values() if is_pool_terminal(port)]
        if len(open_ports) != 1 or not fixtures or len(fixtures) != len(terminals):
            continue
        plant = next(iter(open_ports.values()))
        references.append((system_key(pipe), plant, fixtures))
    return references


def equipment_kind(element):
    if not isinstance(element, FamilyInstance) or category(element) != int(BuiltInCategory.OST_MechanicalEquipment):
        return None
    name = re.sub(r"[^a-z]", "", element.Symbol.FamilyName.lower())
    if "sandfilter" in name:
        return "filter"
    if "filtrationpump" in name:
        return "pump"
    return None


def model_boundary_zones(doc, view, references):
    references = [(system, plant, fixtures) for system, plant, fixtures in references
                  if min(plan_distance(plant.Origin, port.Origin) for port in fixtures) >= 10.0]
    plants = [plant.Origin for _, plant, _ in references]
    pools = [port.Origin for _, _, fixtures in references for port in fixtures]
    if len({system for system, _, _ in references}) >= 2:
        return plants, pools
    fixtures = FilteredElementCollector(doc, view.Id).OfCategory(
        BuiltInCategory.OST_PlumbingFixtures).OfClass(FamilyInstance)
    pools.extend(port.Origin for fixture in fixtures for port in ends(fixture)
                 if is_pool_terminal(port))
    if not pools:
        return [], []
    equipment = FilteredElementCollector(doc, view.Id).OfCategory(
        BuiltInCategory.OST_MechanicalEquipment).OfClass(FamilyInstance)
    filters, pumps = [], []
    for element in equipment:
        kind = equipment_kind(element)
        if kind == "filter":
            filters.extend(port.Origin for port in ends(element))
        elif kind == "pump":
            pumps.extend(port.Origin for port in ends(element))
    max_room_span = 8000.0 / MM_PER_FOOT
    common_room = [point for point in filters
                   if any(plan_distance(point, pump) <= max_room_span for pump in pumps)
                   and min(plan_distance(point, pool) for pool in pools) > max_room_span]
    if not common_room:
        return [], []
    return plants + common_room, pools


def drain_grates(doc, view):
    # Some suction grates are geometry-only families, without MEP ports.
    fixtures = FilteredElementCollector(doc, view.Id).OfCategory(
        BuiltInCategory.OST_PlumbingFixtures).OfClass(FamilyInstance)
    return [(f.Id.IntegerValue, f.Location.Point) for f in fixtures
            if isinstance(f.Location, LocationPoint)
            and "suctionfittings" in re.sub(r"[^a-z]", "", f.Symbol.FamilyName.lower())
            and not ends(f)]


def is_channel_source(port):
    """True when an open port sits on a channel-drain pipe network."""
    owner = port.Owner
    if isinstance(owner, Pipe):
        return pool_role(owner) == "channel drain"
    pending, seen = deque([owner]), set()
    while pending:
        element = pending.popleft()
        key = element.Id.IntegerValue
        if key in seen:
            continue
        seen.add(key)
        if isinstance(element, Pipe):
            if pool_role(element) == "channel drain":
                return True
            continue
        if category(element) not in (int(BuiltInCategory.OST_PipeFitting),
                                      int(BuiltInCategory.OST_PipeAccessory)):
            continue
        for other in ends(element):
            for ref in physical_refs(other):
                if ref.Owner.Id.IntegerValue != key:
                    pending.append(ref.Owner)
    return False


def drain_network_direction(sides, grates):
    """Grate risers and channel branches feed one service outlet."""
    if any(side[2] for side in sides):
        return None, None
    open_ports = [(index, port) for index, side in enumerate(sides) for port in side[1].values()]
    outlets, sources, matched = [], [], set()
    for index, port in open_ports:
        axis = port.CoordinateSystem.BasisZ
        if abs(axis.Z) < 0.01:
            outlets.append((index, port))
        elif axis.Z >= ALIGNMENT:
            if isinstance(port.Owner, Pipe):
                hits = [key for key, point in grates
                        if plan_distance(point, port.Origin) * MM_PER_FOOT <= GRATE_ALIGN_MM
                        and 0 <= (point.Z - port.Origin.Z) * MM_PER_FOOT <= 200.0]
                if len(hits) == 1 and hits[0] not in matched:
                    matched.add(hits[0])
                    sources.append((index, port, "grate"))
                    continue
            if is_channel_source(port):
                sources.append((index, port, "channel"))
                continue
            return None, None
        else:
            return None, None
    if len(outlets) != 1 or len(sources) < 2:
        return None, None
    outlet_side, outlet = outlets[0]
    if not any(index != outlet_side for index, _, _ in sources):
        return None, None
    described = sorted("{}:{}".format(kind, port.Owner.Id.IntegerValue)
                       for _, port, kind in sources)
    return outlet_side, "drain network; sources {}; outlet {}".format(
        described, outlet.Owner.Id.IntegerValue)


def model_pool_direction(role, sides, zones, drains):
    # The system name supplies the design direction; the graph supplies the
    # side. Distances locate disconnected boundaries, never flow along a pipe.
    if role in DRAIN_ROLES and not any(side[2] for side in sides):
        direction, source = drain_network_direction(sides, drains)
        if direction is not None:
            return direction, source
    anchors = [(index, port) for index, side in enumerate(sides) for port in side[1].values()]
    fixture_sides = {index for index, side in enumerate(sides)
                     for port in side[2].values() if is_pool_terminal(port, role)}
    if role == "floor inlet":
        # On a pool return circuit the sand-filter connection supplies the
        # pool, even if optional UV/heating branches share the same system.
        filters = [(index, port) for index, side in enumerate(sides)
                   for port in side[2].values() if equipment_kind(port.Owner) == "filter"
                   and assigned_sign(port) != -1]
        if filters and len({index for index, _ in filters}) == 1:
            side, port = filters[0]
            if (1 - side) in fixture_sides:
                return 1 - side, "pool system floor inlet; sand filter {}".format(port.Owner.Id.IntegerValue)
    terminals = [(index, port) for index, side in enumerate(sides) for port in side[2].values()]
    single_pool_terminal = (len(anchors) == 1 and len(terminals) == 1
                            and terminals[0][0] != anchors[0][0]
                            and is_pool_terminal(terminals[0][1]))
    if len(anchors) == 1 and (single_pool_terminal or
                              (fixture_sides == {1 - anchors[0][0]} and
                               all(is_pool_terminal(port, role) for _, port in terminals))):
        plant_side, plant = anchors[0]
    else:
        plants, pools = zones
        if not plants or not pools:
            return None, None
        # An actual connection to a different system provides a boundary at
        # the interface, without treating that other circuit as the same pipe.
        anchors.extend((index, port) for index, side in enumerate(sides)
                       for port in side[2].values() if isinstance(port.Owner, Pipe))
        ranked = []
        for index, port in anchors:
            plant_distance = min(plan_distance(port.Origin, point) for point in plants)
            pool_distance = min(plan_distance(port.Origin, point) for point in pools)
            ranked.append((index, port, plant_distance, pool_distance))
        margin = 3000.0 / MM_PER_FOOT
        plant_candidates = [row for row in ranked if row[2] <= 8000.0 / MM_PER_FOOT
                            and row[2] + margin < row[3]]
        if not plant_candidates or len({row[0] for row in plant_candidates}) != 1:
            return None, None
        plant_side, plant = min(plant_candidates, key=lambda row: row[2])[:2]
        plant_keys = {connector_key(row[1]) for row in plant_candidates}
        if any(connector_key(port) not in plant_keys and pool_distance + margin >= plant_distance
               for _, port, plant_distance, pool_distance in ranked):
            return None, None
        if (1 - plant_side) not in fixture_sides and not any(
                index != plant_side and pool_distance + margin < plant_distance
                for index, _, plant_distance, pool_distance in ranked):
            return None, None
    toward = 1 - plant_side if POOL_SYSTEMS[role] == 1 else plant_side
    return toward, "pool system {}; model boundary {}:{}".format(
        role, plant.Owner.Id.IntegerValue, plant.Id)


def heat_pump_system(pipe):
    system = pipe.MEPSystem
    if not system:
        return False
    if "heat pump" in system.Name.lower():
        return True
    system_type = pipe.Document.GetElement(system.GetTypeId())
    name = Element.Name.GetValue(system_type).lower() if system_type else ""
    return "heat pump" in name


def heat_pump_equipment(element):
    if (not isinstance(element, FamilyInstance)
            or category(element) != int(BuiltInCategory.OST_MechanicalEquipment)):
        return False
    name = re.sub(r"[^a-z]", "", (element.Symbol.FamilyName + element.Name).lower())
    return "heatpump" in name


def flow_end(pipe, ports, fittings, doc_cache, splice_cache, project_schematic, role, zones, drains):
    system = pipe.MEPSystem
    name = system.Name if system else ""
    schematic = project_schematic and name in SCHEMATIC_SYSTEMS
    heat_pump = heat_pump_system(pipe)
    pipe_system = system_key(pipe)
    if role in DRAIN_ROLES and not schematic:
        shared_role = lambda candidate: pool_role(candidate) in DRAIN_ROLES
    elif heat_pump:
        shared_role = heat_pump_system
    else:
        shared_role = role if role and not schematic else None
    virtual_ports = (pipe_splices(pipe, splice_cache, 0.01) if heat_pump
                     else pipe_splices(pipe, splice_cache, 5.0, role if role == "channel drain" else None)
                     if role and not schematic
                     else {})
    sides = [trace_side(connector, pipe.Id.IntegerValue, pipe_system, doc_cache, virtual_ports, shared_role)
             for connector in fittings]
    if not all(sides) or sides[0][0].intersection(sides[1][0]):
        return None, None
    if schematic:
        return schematic_direction(name, sides)
    if role:
        direction, source = model_pool_direction(role, sides, zones, drains)
        if direction is not None:
            return direction, source
        if "pool_terminals" not in splice_cache:
            splice_cache["pool_terminals"] = nearby_pool_terminals(pipe.Document)
        direction, source = direction_from_nearby_terminals(
            role, sides, splice_cache["pool_terminals"])
        if direction is not None:
            return direction, source
        large_key = ("pool_terminals_large", role)
        if large_key not in splice_cache:
            splice_cache[large_key] = nearby_pool_terminals_large(pipe.Document, role)
        return direction_from_pure_pool_side(role, sides, splice_cache[large_key])

    votes = set()
    sources = set()
    for index, side in enumerate(sides):
        for port in side[2].values():
            if isinstance(port.Owner, Pipe):
                continue
            if heat_pump and not heat_pump_equipment(port.Owner):
                continue
            direction = assigned_sign(port)
            if direction:
                votes.add(1 - index if direction == 1 else index)
                sources.add(port.Owner.Id.IntegerValue)
        if heat_pump:
            continue
        pipe_sign = assigned_sign(ports[index])
        fitting_sign = assigned_sign(fittings[index])
        if pipe_sign:
            votes.add(index if pipe_sign == 1 else 1 - index)
            sources.add(pipe.Id.IntegerValue)
        if fitting_sign:
            votes.add(1 - index if fitting_sign == 1 else index)
            sources.add(fittings[index].Owner.Id.IntegerValue)
    if len(votes) != 1:
        return None, None
    source = "Revit connectors {}".format(",".join(map(str, sorted(sources))))
    inferred = sides[0][3].union(sides[1][3])
    if inferred:
        source += "; coincident open ports " + ", ".join("{}:{}".format(*pair) for pair in sorted(inferred))
    return votes.pop(), source


def doc_project_has_schematic(doc):
    from Autodesk.Revit.DB import View
    schematic = doc.GetElement(ElementId(1168557))
    return (isinstance(schematic, View)
            and "SCHEMATIC FLOW DIAGRAM" in schematic.Name
            and "SP-03-18,SP-03-19" in schematic.Name)


def plan_projection(vector, normal):
    return vector.Subtract(normal.Multiply(vector.DotProduct(normal)))


def crop_contains(view, point):
    if not view.CropBoxActive:
        return True
    box = view.CropBox
    local = box.Transform.Inverse.OfPoint(point)
    if not (box.Min.X <= local.X <= box.Max.X and box.Min.Y <= local.Y <= box.Max.Y):
        return False
    # The target plan has a single rectangular crop. Handle shaped/split plans
    # as well; ray crossing is done in the crop coordinate system.
    manager = view.GetCropRegionShapeManager()
    if not manager.ShapeSet and not manager.Split:
        return True
    for loop in manager.GetCropShape():
        corners = [box.Transform.Inverse.OfPoint(line.GetEndPoint(0)) for line in loop]
        inside = False
        for first, second in zip(corners, corners[1:] + corners[:1]):
            if (first.Y > local.Y) != (second.Y > local.Y):
                cross_x = first.X + (local.Y - first.Y) * (second.X - first.X) / (second.Y - first.Y)
                if local.X < cross_x:
                    inside = not inside
        if inside:
            return True
    return False


def inspect_pipes(doc, view, result):
    cache, splice_cache, jobs = {}, {}, []
    project_schematic = view.Name == TARGET_VIEW and doc_project_has_schematic(doc)
    normal = view.ViewDirection
    pipes = list(FilteredElementCollector(doc, view.Id).OfClass(Pipe))
    roles = {pipe.Id.IntegerValue: pool_role(pipe) for pipe in pipes}
    references = [] if project_schematic else learn_pool_boundaries(pipes, roles, cache, splice_cache)
    zones = ([], []) if project_schematic else model_boundary_zones(doc, view, references)
    drains = (drain_grates(doc, view)
              if not project_schematic and any(role in DRAIN_ROLES for role in roles.values()) else [])
    for pipe in pipes:
        result["visible_pipes"] += 1
        location = pipe.Location
        if not isinstance(location, LocationCurve) or not isinstance(location.Curve, Line):
            continue
        line = location.Curve
        if line.Length < MIN_LENGTH:
            continue
        delta = plan_projection(line.GetEndPoint(1).Subtract(line.GetEndPoint(0)), normal)
        if delta.GetLength() < MIN_LENGTH:
            continue
        point = line.Evaluate(0.5, True)
        point = view.Origin.Add(plan_projection(point.Subtract(view.Origin), normal))
        if not crop_contains(view, point) or pipe.IsHidden(view):
            continue
        ports = ends(pipe)
        if len(ports) != 2:
            continue
        ports.sort(key=lambda port: port.Origin.DistanceTo(line.GetEndPoint(0)))
        if any(ports[index].Origin.DistanceTo(line.GetEndPoint(index)) > PAIRING_TOL
               for index in (0, 1)):
            continue
        refs = [physical_refs(port) for port in ports]
        if not all(len(r) == 1 and category(r[0].Owner) == int(BuiltInCategory.OST_PipeFitting)
                   for r in refs) or refs[0][0].Owner.Id == refs[1][0].Owner.Id:
            continue
        result["eligible"] += 1
        pipe_id = pipe.Id.IntegerValue
        end, source = flow_end(pipe, ports, [r[0] for r in refs], cache, splice_cache,
                               project_schematic, roles[pipe_id], zones, drains)
        if end is None:
            result["undetermined"].append(pipe_id)
            continue
        vector = delta.Normalize() if end == 1 else delta.Normalize().Negate()
        jobs.append((pipe, point, vector, source))
    return sorted(jobs, key=lambda job: job[0].Id.IntegerValue)


def find_symbol(doc):
    symbols = [symbol for symbol in FilteredElementCollector(doc).OfClass(FamilySymbol)
               if symbol.FamilyName == FAMILY]
    if not symbols:
        return None
    if len(symbols) != 1 or symbols[0].Family.FamilyPlacementType != FamilyPlacementType.ViewBased:
        raise ValueError("Expected exactly one view-based type in " + FAMILY)
    return symbols[0]


def storage_schema():
    schema = Schema.Lookup(SCHEMA_ID)
    if schema:
        return schema
    builder = SchemaBuilder(SCHEMA_ID)
    builder.SetSchemaName("PipeFlowArrowHost")
    builder.SetReadAccessLevel(AccessLevel.Public)
    builder.SetWriteAccessLevel(AccessLevel.Public)
    builder.AddSimpleField("PipeUniqueId", clr.GetClrType(String))
    return builder.Finish()


def arrow_direction(instance, view):
    # The inspected RFA points along its local negative Y; origin is its tip.
    return plan_projection(instance.GetTransform().BasisY.Negate(), view.ViewDirection).Normalize()


def validate(instance, point, vector, view):
    location = instance.Location
    return (isinstance(location, LocationPoint)
            and plan_projection(location.Point.Subtract(point), view.ViewDirection).GetLength() <= POSITION_TOL
            and arrow_direction(instance, view).DotProduct(vector) >= ALIGNMENT)


def plan_new(doc, view, jobs, result):
    schema = Schema.Lookup(SCHEMA_ID)
    owner_map, arrows = {}, []
    for element in FilteredElementCollector(doc).OwnedByView(view.Id).OfClass(FamilyInstance):
        if element.Symbol.FamilyName != FAMILY or not isinstance(element.Location, LocationPoint):
            continue
        arrows.append(element)
        if schema:
            entity = element.GetEntity(schema)
            if entity.IsValid():
                host = entity.Get[String](schema.GetField("PipeUniqueId"))
                owner_map.setdefault(host, []).append(element)
    planned = []
    for pipe, point, vector, source in jobs:
        existing = owner_map.get(pipe.UniqueId, [])
        if not existing:
            existing = [arrow for arrow in arrows
                        if plan_projection(arrow.Location.Point.Subtract(point),
                                           view.ViewDirection).GetLength() <= POSITION_TOL]
        if existing:
            if len(existing) == 1 and validate(existing[0], point, vector, view):
                result["existing"].append(pipe.Id.IntegerValue)
            else:
                result["conflicts"].append(pipe.Id.IntegerValue)
            continue
        planned.append((pipe, point, vector, source))
    return planned


def detail_visibility(doc, view, has_arrows):
    detail_id = ElementId(BuiltInCategory.OST_DetailComponents)
    if not has_arrows or not view.GetCategoryHidden(detail_id):
        return None
    if (view.ViewTemplateId != ElementId.InvalidElementId
            or view.GetPrimaryViewId() != ElementId.InvalidElementId
            or view.GetDependentViewIds().Count != 0
            or not view.CanCategoryBeHidden(detail_id)):
        raise ValueError("Detail Items are hidden. Enable them in Visibility/Graphics for this view or its view template, then rerun Flow Arrows.")
    details = (FilteredElementCollector(doc).OwnedByView(view.Id)
               .OfCategory(BuiltInCategory.OST_DetailComponents).WhereElementIsNotElementType())
    if any(not isinstance(element, FamilyInstance) or element.Symbol.FamilyName != FAMILY
           for element in details):
        raise ValueError("Detail Items includes other details. Make the category visible before running Flow Arrows.")
    return detail_id


def write_arrows(doc, view, bundle, planned, show_category, mode, result):
    tx = Transaction(doc, "Pipe Flow Arrows")
    if tx.Start() != TransactionStatus.Started:
        raise RuntimeError("Could not start the Revit transaction.")
    try:
        if show_category is not None:
            view.SetCategoryHidden(show_category, False)
        created = []
        if planned:
            symbol = find_symbol(doc)
            if symbol is None:
                path = os.path.join(bundle, FAMILY + ".rfa")
                if not os.path.isfile(path):
                    raise IOError("Arrow family file is missing: " + path)
                if not doc.LoadFamily(path):
                    raise RuntimeError("Revit could not load " + FAMILY)
                symbol = find_symbol(doc)
            if not symbol.IsActive:
                symbol.Activate()
            doc.Regenerate()
            schema = storage_schema()
            field = schema.GetField("PipeUniqueId")
        for pipe, point, vector, source in planned:
            instance = doc.Create.NewFamilyInstance(point, symbol, view)
            doc.Regenerate()
            baseline = arrow_direction(instance, view)
            normal = view.ViewDirection
            angle = math.atan2(normal.DotProduct(baseline.CrossProduct(vector)),
                               baseline.DotProduct(vector))
            if abs(angle) > 1e-8:
                axis = Line.CreateBound(point, point.Add(normal))
                ElementTransformUtils.RotateElement(doc, instance.Id, axis, angle)
            entity = Entity(schema)
            entity.Set[String](field, pipe.UniqueId)
            instance.SetEntity(entity)
            created.append((instance, pipe, point, vector, source))
        doc.Regenerate()
        for instance, pipe, point, vector, source in created:
            if instance.OwnerViewId != view.Id or not validate(instance, point, vector, view):
                raise RuntimeError("Arrow verification failed on pipe {}".format(pipe.Id.IntegerValue))
            result["arrows"].append({"pipe": pipe.Id.IntegerValue,
                                     "arrow": instance.Id.IntegerValue, "source": source})
        status = tx.RollBack() if mode == "rehearsal" else tx.Commit()
        expected = TransactionStatus.RolledBack if mode == "rehearsal" else TransactionStatus.Committed
        if status != expected:
            raise RuntimeError("Unexpected transaction status: " + str(status))
        result["visibility_changed"] = show_category is not None and mode == "apply"
    finally:
        if tx.GetStatus() == TransactionStatus.Started:
            tx.RollBack()
        tx.Dispose()


def resolve_target(doc):
    """Use the view and document passed by the launcher, not Dynamo's cached document."""
    view_value = Environment.GetEnvironmentVariable("PIPE_FLOW_ARROWS_VIEW")
    if not view_value:
        return doc, doc.ActiveView
    target = None
    key = Environment.GetEnvironmentVariable("PIPE_FLOW_ARROWS_DOC")
    wanted_id = int(view_value)
    # ProjectInformation.UniqueId is shared between models started from the
    # same template, so match the document title and the view itself instead.
    for candidate in doc.Application.Documents:
        if not key or candidate.Title != key:
            continue
        candidate_view = candidate.GetElement(ElementId(wanted_id))
        if (isinstance(candidate_view, ViewPlan)
                and candidate_view.ViewType == ViewType.FloorPlan):
            target = candidate
            break
    if target is None:
        raise ValueError("The active document changed. Activate the piping floor plan and try again.")
    return target, target.GetElement(ElementId(wanted_id))


def run(doc, bundle):
    mode = Environment.GetEnvironmentVariable("PIPE_FLOW_ARROWS_MODE") or "apply"
    report = Environment.GetEnvironmentVariable("PIPE_FLOW_ARROWS_REPORT")
    result = {"status": "error", "mode": mode, "view": None, "view_id": None,
              "visible_pipes": 0, "eligible": 0, "existing": [], "undetermined": [],
              "conflicts": [], "planned": [], "arrows": [], "visibility_changed": False,
              "visibility_will_change": False}
    try:
        if mode not in ("preview", "rehearsal", "apply"):
            raise ValueError("Unknown flow arrow mode: " + mode)
        doc, view = resolve_target(doc)
        if not isinstance(view, ViewPlan) or view.ViewType != ViewType.FloorPlan:
            raise ValueError("Activate the piping floor plan before running Flow Arrows.")
        result["view"], result["view_id"] = view.Name, view.Id.IntegerValue
        jobs = inspect_pipes(doc, view, result)
        planned = plan_new(doc, view, jobs, result)
        result["planned"] = [{"pipe": pipe.Id.IntegerValue, "source": source,
                              "xy": [point.X, point.Y], "direction": [vector.X, vector.Y]}
                             for pipe, point, vector, source in planned]
        show_category = detail_visibility(doc, view, bool(planned or result["existing"] or result["conflicts"]))
        result["visibility_will_change"] = show_category is not None
        if (planned or show_category is not None) and mode != "preview":
            write_arrows(doc, view, bundle, planned, show_category, mode, result)
        result["status"] = {"preview": "preview", "rehearsal": "rehearsed",
                            "apply": "applied"}[mode]
    except Exception as error:
        import traceback
        result["arrows"] = []
        result["message"] = str(error)
        result["error"] = traceback.format_exc()
    if report:
        with open(report, "w") as stream:
            json.dump(result, stream, indent=2)
    return result
