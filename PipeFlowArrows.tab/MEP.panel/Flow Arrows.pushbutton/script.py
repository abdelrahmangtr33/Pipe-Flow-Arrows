# -*- coding: utf-8 -*-
"""Run the bundled Dynamo graph in the active Revit floor plan."""
import json
import os
import traceback

import clr
from System import AppDomain, Environment, Guid, String
from System.Collections.Generic import Dictionary
from System.IO import Path

from pyrevit import DB, HOST_APP, forms, script

TITLE = "Flow Arrows"


def run_graph(uiapp, bundle, mode, view_id, document_key):
    from Autodesk.Revit.UI import Result
    if not any(assembly.GetName().Name == "DynamoRevitDS"
               for assembly in AppDomain.CurrentDomain.GetAssemblies()):
        from System.Diagnostics import Process
        revit_dir = os.path.dirname(Process.GetCurrentProcess().MainModule.FileName)
        assembly_path = os.path.join(revit_dir, "AddIns", "DynamoForRevit", "Revit", "DynamoRevitDS.dll")
        if not os.path.isfile(assembly_path):
            raise IOError("Dynamo for Revit was not found: " + assembly_path)
        clr.AddReferenceToFileAndPath(assembly_path)
    else:
        clr.AddReference("DynamoRevitDS")

    from Dynamo.Applications import DynamoRevit, DynamoRevitCommandData, JournalKeys
    runner = DynamoRevit()
    state = str(runner.ModelState)
    if state == "StartedUI":
        raise RuntimeError("Close the Dynamo editor before running Flow Arrows from the ribbon.")
    graph = os.path.join(bundle, "flow_arrows.dyn")
    if not os.path.isfile(graph):
        raise IOError("Dynamo graph was not found: " + graph)

    report = os.path.join(Path.GetTempPath(), "PipeFlowArrows-" + str(Guid.NewGuid()) + ".json")
    options = {
        JournalKeys.ShowUiKey: "false",
        JournalKeys.AutomationModeKey: "true",
        JournalKeys.DynPathKey: graph,
        JournalKeys.DynPathExecuteKey: "true",
        JournalKeys.ForceManualRunKey: "true",
        JournalKeys.ModelShutDownKey: "false",
        JournalKeys.DynPathCheckExisting: "false",
    }
    settings = Dictionary[String, String]()
    for key, value in options.items():
        settings.Add(key, value)
    command = DynamoRevitCommandData()
    command.Application = uiapp
    command.JournalData = settings

    variables = {"PIPE_FLOW_ARROWS_BUNDLE": bundle, "PIPE_FLOW_ARROWS_REPORT": report,
                 "PIPE_FLOW_ARROWS_MODE": mode, "PIPE_FLOW_ARROWS_VIEW": str(view_id),
                 "PIPE_FLOW_ARROWS_DOC": document_key}
    previous = {key: Environment.GetEnvironmentVariable(key) for key in variables}
    try:
        for key, value in variables.items():
            Environment.SetEnvironmentVariable(key, value)
        if runner.ExecuteCommand(command) != Result.Succeeded:
            raise RuntimeError("Dynamo could not start the Flow Arrows graph.")
        model = DynamoRevit.RevitDynamoModel
        if not os.path.isfile(report):
            current = model.CurrentWorkspace.FileName if model else None
            if not current or current.lower() != graph.lower():
                # Some bundled versions initialize a headless model on the
                # first call and only open the selected graph on the second.
                if runner.ExecuteCommand(command) != Result.Succeeded:
                    raise RuntimeError("Dynamo could not open the Flow Arrows graph.")
                model = DynamoRevit.RevitDynamoModel
            if not os.path.isfile(report):
                current = model.CurrentWorkspace.FileName if model else None
                if not current or current.lower() != graph.lower():
                    raise RuntimeError("Dynamo did not open the bundled graph.")
                model.ForceRun()
        if not os.path.isfile(report):
            raise RuntimeError("Dynamo did not return a placement report.")
        with open(report, "r") as stream:
            result = json.load(stream)
        return result, report
    finally:
        for key, value in previous.items():
            Environment.SetEnvironmentVariable(key, value)


def main():
    uiapp = HOST_APP.uiapp
    uidoc = uiapp.ActiveUIDocument if uiapp else None
    view = uidoc.ActiveView if uidoc else None
    if (view is None or not isinstance(view, DB.ViewPlan)
            or view.ViewType != DB.ViewType.FloorPlan):
        forms.alert("Open a piping floor plan before running Flow Arrows.", title=TITLE)
        return
    mode = Environment.GetEnvironmentVariable("PIPE_FLOW_ARROWS_MODE") or "apply"
    output = script.get_output()
    try:
        result, report = run_graph(uiapp, os.path.dirname(os.path.abspath(__file__)), mode,
                                   view.Id.IntegerValue,
                                   uidoc.Document.Title)
        if result["status"] == "error":
            output.print_md("```text\n{}\n```".format(result["error"]))
            output.print_md("Report: `{}`".format(report))
            forms.alert(result.get("message") or "Dynamo reported a placement error.", title=TITLE)
            return
        output.print_md("**Flow Arrows:** {}".format(result["view"]))
        output.print_md("Placed: **{}** · Existing: **{}** · No verified direction: **{}** · "
                        "Conflicts: **{}** · Eligible: **{}**".format(
                            len(result["arrows"]) if mode == "apply" else 0,
                            len(result["existing"]), len(result["undetermined"]),
                            len(result["conflicts"]), result["eligible"]))
        if mode != "apply":
            output.print_md("{}: **{}** planned.".format(result["status"], len(result["planned"])))
        if result["visibility_changed"]:
            output.print_md("Detail Items were made visible in this view.")
        for label, key in (("No verified direction", "undetermined"), ("Conflicts", "conflicts")):
            if result[key]:
                output.print_md("{}: {}".format(label, ", ".join(map(str, result[key]))))
        output.print_md("Report: `{}`".format(report))
    except Exception as error:
        output.print_md("```text\n{}\n```".format(traceback.format_exc()))
        forms.alert(str(error), title=TITLE)


if __name__ == "__main__":
    main()
