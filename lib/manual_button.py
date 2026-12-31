# -*- coding: utf-8 -*-
"""Shared pyRevit launcher for the manual Flow Out and Flow In buttons."""
import traceback

from pyrevit import DB, HOST_APP, forms, script

import manual_revit


def main(flow, auto_bundle):
    title = "Flow Out" if flow == "out" else "Flow In"
    uiapp = HOST_APP.uiapp
    uidoc = uiapp.ActiveUIDocument if uiapp else None
    view = uidoc.ActiveView if uidoc else None
    if (view is None or not isinstance(view, DB.ViewPlan)
            or view.ViewType != DB.ViewType.FloorPlan):
        forms.alert("Open a piping floor plan before running {}.".format(title),
                    title=title)
        return
    output = script.get_output()
    try:
        result = manual_revit.run(uidoc, view, flow, auto_bundle)
        if result["status"] == "cancelled":
            output.print_md("**{}:** cancelled.".format(title))
            return
        if result["status"] == "skipped":
            output.print_md("**{}:** {}".format(title, result["message"]))
            forms.alert(result["message"], title=title)
            return
        output.print_md("**{}:** {}".format(title, result["view"]))
        placed = len(result["arrows"]) if result["mode"] == "apply" else 0
        output.print_md(
            "Root: **{}** · Scope pipes: **{}** · Eligible: **{}** · "
            "Placed: **{}** · Existing: **{}** · Conflicts: **{}** · "
            "Loop skipped: **{}**".format(
                result["root"], result["scope"], result["eligible"], placed,
                len(result["existing"]), len(result["conflicts"]),
                len(result["skipped"])))
        if result["mode"] != "apply":
            output.print_md("{}: **{}** planned.".format(
                result["status"], len(result["planned"])))
        if result["visibility_changed"]:
            output.print_md("Detail Items were made visible in this view.")
        if result["conflicts"]:
            output.print_md("Conflicts: {}".format(
                ", ".join(map(str, result["conflicts"]))))
        if result["skipped"]:
            output.print_md("Skipped loop pipes: {}".format(
                ", ".join(sorted(str(key) for key in result["skipped"].keys()))))
        if not result["eligible"]:
            output.print_md("No eligible pipes in the selected scope for this view.")
    except Exception as error:
        output.print_md("```text\n{}\n```".format(traceback.format_exc()))
        forms.alert(str(error), title=title)
