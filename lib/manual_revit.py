# -*- coding: utf-8 -*-
"""Revit glue for the manual Flow Out / Flow In buttons.

The automatic Flow Arrows core stays untouched. This module loads it by path,
reuses its eligibility constants/helpers, placement transaction, host metadata,
duplicate/conflict protection and arrow validation, and adds a physical-graph
manual direction path that never reads system names, rooms, elevations,
fixtures or the click position for direction.
"""
import imp
import os

import clr
clr.AddReference("RevitAPI")

from Autodesk.Revit.DB import (
    BuiltInCategory, ElementId, FamilyInstance, FilteredElementCollector,
    Line, LocationCurve,
)
from Autodesk.Revit.DB.Plumbing import Pipe
from Autodesk.Revit.Exceptions import OperationCanceledException
from Autodesk.Revit.UI.Selection import ISelectionFilter, ObjectType
from System import Environment

import manual_flow


class PipePickFilter(ISelectionFilter):
    """Allow selecting piping pipes only; Esc cancels the pick."""

    def AllowElement(self, element):
        return isinstance(element, Pipe)

    def AllowReference(self, reference, position):
        return True


class RevitNetworkSource(object):
    """Expose Revit connectors through the small graph adapter interface."""

    def __init__(self, doc, core):
        self.doc = doc
        self.core = core
        self.connectors = {}
        self.owners = {}
        self.kinds = {}
        self.ports_cache = {}

    def _register(self, connector):
        key = self.core.connector_key(connector)
        self.connectors[key] = connector
        self.owners[key] = connector.Owner.Id.IntegerValue
        return key

    def owner(self, key):
        return self.owners[key]

    def _element(self, element_id):
        return self.doc.GetElement(ElementId(element_id))

    def kind(self, element_id):
        if element_id in self.kinds:
            return self.kinds[element_id]
        element = self._element(element_id)
        if isinstance(element, Pipe):
            kind = "pipe"
        elif (isinstance(element, FamilyInstance)
              and self.core.category(element) in (
                  int(BuiltInCategory.OST_PipeFitting),
                  int(BuiltInCategory.OST_PipeAccessory))
              and len(self.core.ends(element)) >= 2):
            kind = "inline"
        else:
            kind = "terminal"
        self.kinds[element_id] = kind
        return kind

    def ports(self, element_id):
        if element_id not in self.ports_cache:
            element = self._element(element_id)
            keys = []
            if element is not None:
                for connector in self.core.ends(element):
                    keys.append(self._register(connector))
            self.ports_cache[element_id] = keys
        return list(self.ports_cache[element_id])

    def refs(self, key):
        connector = self.connectors[key]
        return [self._register(other)
                for other in self.core.physical_refs(connector)]


def load_core(auto_bundle):
    path = os.path.join(auto_bundle, "flow_arrows.py")
    if not os.path.isfile(path):
        raise IOError("Flow Arrows core was not found: " + path)
    return imp.load_source("pool_flow_arrows_core", path)


def eligible_info(doc, view, pipe, core):
    """Mirror the automatic placement eligibility using the same core helpers."""
    location = pipe.Location
    if not isinstance(location, LocationCurve) or not isinstance(location.Curve, Line):
        return None
    curve = location.Curve
    if curve.Length < core.MIN_LENGTH:
        return None
    normal = view.ViewDirection
    delta = core.plan_projection(
        curve.GetEndPoint(1).Subtract(curve.GetEndPoint(0)), normal)
    if delta.GetLength() < core.MIN_LENGTH:
        return None
    point = curve.Evaluate(0.5, True)
    point = view.Origin.Add(
        core.plan_projection(point.Subtract(view.Origin), normal))
    if not core.crop_contains(view, point) or pipe.IsHidden(view):
        return None
    ports = core.ends(pipe)
    if len(ports) != 2:
        return None
    ports.sort(key=lambda port: port.Origin.DistanceTo(curve.GetEndPoint(0)))
    if any(ports[index].Origin.DistanceTo(curve.GetEndPoint(index)) > core.PAIRING_TOL
           for index in (0, 1)):
        return None
    refs = [core.physical_refs(port) for port in ports]
    if (not all(len(ref) == 1
                and core.category(ref[0].Owner) == int(BuiltInCategory.OST_PipeFitting)
                for ref in refs)
            or refs[0][0].Owner.Id == refs[1][0].Owner.Id):
        return None
    return {"ports": ports, "point": point, "delta": delta}


def _planned_entry(pipe, point, vector, source):
    return {"pipe": pipe.Id.IntegerValue, "source": source,
            "xy": [point.X, point.Y], "direction": [vector.X, vector.Y]}


def pick_pipe(uidoc):
    selected_ids = list(uidoc.Selection.GetElementIds())
    if len(selected_ids) == 1:
        selected = uidoc.Document.GetElement(selected_ids[0])
        if isinstance(selected, Pipe):
            return selected

    try:
        reference = uidoc.Selection.PickObject(
            ObjectType.Element, PipePickFilter(), "Select one pipe")
    except OperationCanceledException:
        return None
    if reference is None:
        return None
    return uidoc.Document.GetElement(reference.ElementId)


def run(uidoc, view, flow, auto_bundle):
    """Infer, plan and place arrows for one picked root pipe."""
    mode = Environment.GetEnvironmentVariable("PIPE_FLOW_ARROWS_MODE") or "apply"
    if mode not in ("preview", "rehearsal", "apply"):
        raise ValueError("Unknown flow arrow mode: " + mode)
    core = load_core(auto_bundle)
    result = {
        "status": "error", "mode": mode, "flow": flow,
        "view": view.Name, "view_id": view.Id.IntegerValue,
        "root": None, "scope": 0, "eligible": 0,
        "existing": [], "conflicts": [], "planned": [], "arrows": [],
        "skipped": {}, "undetermined": [], "visibility_changed": False,
        "visibility_will_change": False, "message": "",
    }
    pipe = pick_pipe(uidoc)
    if pipe is None:
        result["status"] = "cancelled"
        result["message"] = "Cancelled."
        return result
    if not isinstance(pipe, Pipe):
        result["status"] = "skipped"
        result["message"] = "Skipped: pick a single pipe."
        return result
    root_id = pipe.Id.IntegerValue
    result["root"] = root_id
    doc = uidoc.Document

    source = RevitNetworkSource(doc, core)
    try:
        network = manual_flow.discover_network(source, root_id)
    except manual_flow.GraphAmbiguity as error:
        result["status"] = "skipped"
        result["message"] = "Skipped: " + str(error) + "."
        return result
    analysis = manual_flow.analyze_network(network, root_id, flow)
    result["scope"] = len(analysis["scope"])
    result["sides"] = analysis["sides"]
    result["skipped"] = dict(analysis["skipped"])
    result["message"] = analysis["message"]
    if analysis["status"] != "ok":
        result["status"] = "skipped"
        return result

    view_pipe_ids = set(candidate.Id.IntegerValue for candidate in
                        FilteredElementCollector(doc, view.Id).OfClass(Pipe))
    directions = analysis["directions"]
    jobs = []
    for pipe_id in sorted(directions.keys()):
        if pipe_id not in view_pipe_ids:
            continue
        candidate = doc.GetElement(ElementId(pipe_id))
        if not isinstance(candidate, Pipe):
            continue
        info = eligible_info(doc, view, candidate, core)
        if info is None:
            continue
        ports = info["ports"]
        port_keys = [core.connector_key(port) for port in ports]
        to_key = directions[pipe_id]["to"]
        if to_key == port_keys[1]:
            vector = info["delta"].Normalize()
        elif to_key == port_keys[0]:
            vector = info["delta"].Normalize().Negate()
        else:
            continue
        source_text = "manual {} graph; root {}; side {}".format(
            flow, root_id, analysis["chosen_side"])
        jobs.append((candidate, info["point"], vector, source_text))

    result["eligible"] = len(jobs)
    planned = core.plan_new(doc, view, jobs, result)
    result["planned"] = [_planned_entry(pipe_item, point, vector, source_text)
                         for pipe_item, point, vector, source_text in planned]
    show_category = core.detail_visibility(
        doc, view, bool(planned or result["existing"] or result["conflicts"]))
    result["visibility_will_change"] = show_category is not None
    if (planned or show_category is not None) and mode != "preview":
        core.write_arrows(doc, view, auto_bundle, planned, show_category, mode, result)
    result["status"] = {"preview": "preview", "rehearsal": "rehearsed",
                        "apply": "applied"}[mode]
    return result
