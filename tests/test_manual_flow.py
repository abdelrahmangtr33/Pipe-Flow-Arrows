# -*- coding: utf-8 -*-
"""Local tests for the manual Flow Out / Flow In physical graph logic.

Run from the extension folder:
    python -m unittest discover -s tests -v
"""
import ast
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

EXTENSION = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(EXTENSION, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)
import manual_flow


class SyntheticSource(object):
    def __init__(self):
        self._kind = {}
        self._ports = {}
        self._refs = {}
        self._owner = {}

    def add_pipe(self, element_id, port0, port1):
        self._kind[element_id] = "pipe"
        self._ports[element_id] = [port0, port1]
        self._owner[port0] = element_id
        self._owner[port1] = element_id

    def add_inline(self, element_id, ports):
        self._kind[element_id] = "inline"
        self._ports[element_id] = list(ports)
        for port in ports:
            self._owner[port] = element_id

    def add_terminal(self, element_id, ports):
        self._kind[element_id] = "terminal"
        self._ports[element_id] = list(ports)
        for port in ports:
            self._owner[port] = element_id

    def connect(self, first, second):
        self._refs.setdefault(first, []).append(second)
        self._refs.setdefault(second, []).append(first)

    def kind(self, element_id):
        return self._kind.get(element_id, "terminal")

    def ports(self, element_id):
        return list(self._ports.get(element_id, []))

    def refs(self, connector):
        return list(self._refs.get(connector, []))

    def owner(self, connector):
        return self._owner.get(connector)


def analyze(source, root, flow="out"):
    network = manual_flow.discover_network(source, root)
    return manual_flow.analyze_network(network, root, flow)


def direction_map(result):
    return dict((key, (value["from"], value["to"]))
                for key, value in result["directions"].items())


class ManualFlowTests(unittest.TestCase):
    def test_branch_side_scope_and_exact_inverse(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("E", ["e0", "e1"])
        source.add_pipe("C", "c0", "c1")
        source.add_terminal("TC", ["tc"])
        source.add_inline("T", ["t0", "t1", "t2"])
        source.add_pipe("A", "a0", "a1")
        source.add_pipe("B", "b0", "b1")
        source.add_terminal("TA", ["ta"])
        source.add_terminal("TB", ["tb"])
        source.connect("r0", "e0")
        source.connect("e1", "c0")
        source.connect("c1", "tc")
        source.connect("r1", "t0")
        source.connect("t1", "a0")
        source.connect("a1", "ta")
        source.connect("t2", "b0")
        source.connect("b1", "tb")

        out = analyze(source, "R", "out")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["chosen_side"], 1)
        self.assertEqual(out["reason"], "branch_side")
        self.assertEqual(set(out["scope"]), set(["R", "A", "B"]))
        self.assertEqual(direction_map(out), {
            "R": ("r0", "r1"),
            "A": ("a0", "a1"),
            "B": ("b0", "b1"),
        })
        self.assertEqual(out["skipped"], {})

        inward = analyze(source, "R", "in")
        self.assertEqual(inward["status"], "ok")
        self.assertEqual(inward["chosen_side"], 1)
        self.assertEqual(set(inward["scope"]), set(["R", "A", "B"]))
        self.assertEqual(direction_map(inward), {
            "R": ("r1", "r0"),
            "A": ("a1", "a0"),
            "B": ("b1", "b0"),
        })
        for pipe_id in out["directions"]:
            self.assertEqual(out["directions"][pipe_id]["from"],
                             inward["directions"][pipe_id]["to"])
            self.assertEqual(out["directions"][pipe_id]["to"],
                             inward["directions"][pipe_id]["from"])

    def test_one_continuing_side_selected_and_other_dead(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("E", ["e0", "e1"])
        source.add_pipe("C", "c0", "c1")
        source.connect("r0", "e0")
        source.connect("e1", "c0")
        source.add_terminal("Pump", ["p0"])
        source.connect("r1", "p0")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["chosen_side"], 0)
        self.assertEqual(result["reason"], "continuing_side")
        self.assertEqual(set(result["scope"]), set(["R", "C"]))
        self.assertEqual(direction_map(result), {
            "R": ("r1", "r0"),
            "C": ("c0", "c1"),
        })
        inward = analyze(source, "R", "in")
        self.assertEqual(direction_map(inward), {
            "R": ("r0", "r1"),
            "C": ("c1", "c0"),
        })

        open_source = SyntheticSource()
        open_source.add_pipe("R2", "s0", "s1")
        open_source.add_pipe("D", "d0", "d1")
        open_source.connect("s1", "d0")
        opened = analyze(open_source, "R2", "out")
        self.assertEqual(opened["status"], "ok")
        self.assertEqual(opened["chosen_side"], 1)
        self.assertEqual(direction_map(opened), {
            "R2": ("s0", "s1"),
            "D": ("d0", "d1"),
        })

    def test_branch_side_wins_even_when_other_side_continues(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("T", ["t0", "t1", "t2"])
        source.add_terminal("EQ1", ["eq1"])
        source.add_terminal("EQ2", ["eq2"])
        source.connect("r0", "t0")
        source.connect("t1", "eq1")
        source.connect("t2", "eq2")
        source.add_inline("E", ["e0", "e1"])
        source.add_pipe("C", "c0", "c1")
        source.add_terminal("END", ["end"])
        source.connect("r1", "e0")
        source.connect("e1", "c0")
        source.connect("c1", "end")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["chosen_side"], 0)
        self.assertEqual(set(result["scope"]), set(["R"]))
        self.assertEqual(direction_map(result), {"R": ("r1", "r0")})

    def test_ambiguous_both_branch(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("T0", ["t00", "t01", "t02"])
        source.add_inline("T1", ["t10", "t11", "t12"])
        for index in (0, 1):
            source.add_pipe("A%d" % index, "a%d0" % index, "a%d1" % index)
            source.add_pipe("B%d" % index, "b%d0" % index, "b%d1" % index)
            source.connect("t%d1" % index, "a%d0" % index)
            source.connect("t%d2" % index, "b%d0" % index)
        source.connect("r0", "t00")
        source.connect("r1", "t10")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "both_branch")
        self.assertEqual(result["directions"], {})

    def test_ambiguous_both_continue(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("E0", ["e00", "e01"])
        source.add_inline("E1", ["e10", "e11"])
        source.add_pipe("A", "a0", "a1")
        source.add_pipe("B", "b0", "b1")
        source.connect("r0", "e00")
        source.connect("e01", "a0")
        source.connect("r1", "e10")
        source.connect("e11", "b0")
        result = analyze(source, "R", "in")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "both_continue")

    def test_no_continuing_side_is_skipped(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_terminal("EQ", ["eq0"])
        source.connect("r0", "eq0")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "no_continue")

    def test_root_on_loop_skipped_without_endless_traversal(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_pipe("A", "a0", "a1")
        source.add_pipe("B", "b0", "b1")
        source.connect("r0", "a0")
        source.connect("a1", "b0")
        source.connect("b1", "r1")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "loop_root")
        self.assertEqual(result["directions"], {})

    def test_sides_sharing_inline_loop_are_skipped(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("T", ["t0", "t1", "t2"])
        source.add_terminal("EQ", ["eq"])
        source.connect("r0", "t0")
        source.connect("r1", "t1")
        source.connect("t2", "eq")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "loop_root")

    def test_downstream_loop_skips_only_cycle_pipes_and_orients_outlet(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("T", ["t0", "t1", "t2"])
        source.add_pipe("A", "a0", "a1")
        source.add_pipe("B", "b0", "b1")
        source.add_inline("G", ["g0", "g1", "g2"])
        source.add_pipe("C", "c0", "c1")
        source.add_terminal("END", ["end"])
        source.connect("r1", "t0")
        source.connect("t1", "a0")
        source.connect("a1", "g0")
        source.connect("t2", "b0")
        source.connect("b1", "g1")
        source.connect("g2", "c0")
        source.connect("c1", "end")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["chosen_side"], 1)
        self.assertEqual(set(result["scope"]), set(["R", "A", "B", "C"]))
        self.assertEqual(set(result["skipped"].keys()), set(["A", "B"]))
        self.assertEqual(result["skipped"]["A"], "loop")
        self.assertEqual(direction_map(result), {
            "R": ("r0", "r1"),
            "C": ("c0", "c1"),
        })
        inward = analyze(source, "R", "in")
        self.assertEqual(set(inward["skipped"].keys()), set(["A", "B"]))
        self.assertEqual(direction_map(inward), {
            "R": ("r1", "r0"),
            "C": ("c1", "c0"),
        })

    def test_terminal_equipment_stops_and_does_not_cross_unrelated_pipes(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("E", ["e0", "e1"])
        source.add_pipe("A", "a0", "a1")
        source.add_terminal("Pump", ["p_in", "p_out"])
        source.add_pipe("D", "d0", "d1")
        source.connect("r0", "e0")
        source.connect("e1", "a0")
        source.connect("a1", "p_in")
        source.connect("p_out", "d0")
        source.add_terminal("EQ", ["eq"])
        source.connect("r1", "eq")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["chosen_side"], 0)
        self.assertEqual(set(result["scope"]), set(["R", "A"]))
        self.assertNotIn("D", result["scope"])
        self.assertEqual(direction_map(result), {
            "R": ("r1", "r0"),
            "A": ("a0", "a1"),
        })

    def test_passes_elbows_reducers_accessories_and_vertical_pipes(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("Elbow1", ["el0", "el1"])
        source.add_inline("Valve", ["v0", "v1"])
        source.add_pipe("Vertical", "up0", "up1")
        source.add_inline("Reducer", ["rd0", "rd1"])
        source.add_pipe("A", "a0", "a1")
        source.add_pipe("B", "b0", "b1")
        source.add_terminal("END", ["end"])
        source.connect("r0", "el0")
        source.connect("el1", "v0")
        source.connect("v1", "up0")
        source.connect("up1", "rd0")
        source.connect("rd1", "a0")
        source.connect("a1", "end")
        source.connect("r1", "b0")
        source.connect("b1", "end2")
        source.add_terminal("END2", ["end2"])
        # Side 0 is a long continuing run through inline elements and a vertical
        # pipe; side 1 also continues without branching => ambiguous by rule.
        both = analyze(source, "R", "out")
        self.assertEqual(both["status"], "skipped")
        self.assertEqual(both["reason"], "both_continue")

        # Make side 1 dead so the long chain is selected and fully traversed.
        source2 = SyntheticSource()
        for element_id, kind, ports in (
                ("R", "pipe", ("r0", "r1")),
                ("Elbow1", "inline", ("el0", "el1")),
                ("Valve", "inline", ("v0", "v1")),
                ("Vertical", "pipe", ("up0", "up1")),
                ("Reducer", "inline", ("rd0", "rd1")),
                ("A", "pipe", ("a0", "a1"))):
            if kind == "pipe":
                source2.add_pipe(element_id, *ports)
            else:
                source2.add_inline(element_id, ports)
        source2.add_terminal("END", ["end"])
        for first, second in (("r0", "el0"), ("el1", "v0"), ("v1", "up0"),
                              ("up1", "rd0"), ("rd1", "a0"), ("a1", "end")):
            source2.connect(first, second)
        result = analyze(source2, "R", "in")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["chosen_side"], 0)
        self.assertEqual(set(result["scope"]), set(["R", "Elbow1", "Valve",
                                                     "Vertical", "Reducer", "A"])
                         - set(["Elbow1", "Valve", "Reducer"]))
        self.assertEqual(direction_map(result), {
            "R": ("r0", "r1"),
            "Vertical": ("up1", "up0"),
            "A": ("a1", "a0"),
        })
        self.assertEqual(result["directions"]["Vertical"]["to"], "up0")

    def test_open_tee_port_is_disconnection_not_a_branch(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("T", ["t0", "t1", "t2"])
        source.add_pipe("A", "a0", "a1")
        source.add_terminal("END", ["end"])
        source.connect("r1", "t0")
        source.connect("t1", "a0")
        source.connect("a1", "end")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["chosen_side"], 1)
        self.assertEqual(result["reason"], "continuing_side")
        self.assertEqual(set(result["scope"]), set(["R", "A"]))
        self.assertEqual(direction_map(result), {
            "R": ("r0", "r1"),
            "A": ("a0", "a1"),
        })

    def test_ambiguous_multiple_physical_refs_skipped(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_pipe("A", "a0", "a1")
        source.add_pipe("B", "b0", "b1")
        source.connect("r0", "a0")
        source.connect("r0", "b0")
        result = analyze(source, "R", "out")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "ambiguous_connection")

    def test_invalid_root_shapes_skipped(self):
        source = SyntheticSource()
        source.add_inline("OnePort", ["only"])
        self.assertEqual(analyze(source, "missing", "out")["reason"], "invalid_root")
        self.assertEqual(analyze(source, "OnePort", "out")["reason"], "invalid_root")

        one_end = SyntheticSource()
        one_end._kind["R"] = "pipe"
        one_end._ports["R"] = ["r0"]
        one_end._owner["r0"] = "R"
        result = analyze(one_end, "R", "out")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "invalid_root")

    def test_scope_limit_and_unknown_mode(self):
        source = SyntheticSource()
        source.add_pipe("R", "r0", "r1")
        source.add_inline("T", ["t0", "t1", "t2"])
        source.add_pipe("A", "a0", "a1")
        source.add_pipe("B", "b0", "b1")
        source.add_terminal("END", ["end"])
        source.connect("r1", "t0")
        source.connect("t1", "a0")
        source.connect("a1", "end")
        source.connect("t2", "b0")
        source.connect("b1", "end")
        network = manual_flow.discover_network(source, "R")
        limited = manual_flow.analyze_network(network, "R", "out", max_states=1)
        self.assertEqual(limited["status"], "skipped")
        self.assertEqual(limited["reason"], "ambiguous_connection")
        with self.assertRaises(ValueError):
            manual_flow.analyze_network(network, "R", "sideways")


class ManualPickTests(unittest.TestCase):
    def setUp(self):
        class Pipe:
            pass

        class OperationCanceledException(Exception):
            pass

        path = os.path.join(LIB, "manual_revit.py")
        with open(path, "rb") as stream:
            module = ast.parse(stream.read(), filename=path)
        pick = next(node for node in module.body
                    if isinstance(node, ast.FunctionDef) and node.name == "pick_pipe")
        # Execute just the picker under CPython, without loading Revit assemblies.
        namespace = dict(Pipe=Pipe, OperationCanceledException=OperationCanceledException,
                         ObjectType=SimpleNamespace(Element=object()),
                         PipePickFilter=object)
        exec(compile(ast.Module(body=[pick], type_ignores=[]), path, "exec"), namespace)
        self.pick_pipe = namespace["pick_pipe"]
        self.pipe = Pipe()
        self.selected = Mock()
        self.document = SimpleNamespace(GetElement={1: self.pipe, 2: object()}.get)
        self.uidoc = SimpleNamespace(Selection=self.selected, Document=self.document)
        self.cancelled = OperationCanceledException

    def test_one_preselected_pipe_does_not_prompt(self):
        self.selected.GetElementIds.return_value = [1]
        self.assertIs(self.pick_pipe(self.uidoc), self.pipe)
        self.selected.PickObject.assert_not_called()

    def test_other_selections_use_the_filtered_prompt(self):
        for ids in ([], [2], [1, 2], [3]):
            with self.subTest(ids=ids):
                self.selected.reset_mock()
                self.selected.GetElementIds.return_value = ids
                self.selected.PickObject.return_value = SimpleNamespace(ElementId=1)
                self.assertIs(self.pick_pipe(self.uidoc), self.pipe)
                self.selected.PickObject.assert_called_once()

    def test_cancelled_prompt_returns_no_pipe(self):
        self.selected.GetElementIds.return_value = []
        self.selected.PickObject.side_effect = self.cancelled
        self.assertIsNone(self.pick_pipe(self.uidoc))


class ExtensionFileTests(unittest.TestCase):
    def test_all_python_files_compile(self):
        python_files = []
        for directory, dirnames, filenames in os.walk(EXTENSION):
            dirnames[:] = [name for name in dirnames if name not in (".git", "__pycache__")]
            for filename in filenames:
                if filename.endswith(".py"):
                    python_files.append(os.path.join(directory, filename))
        self.assertTrue(python_files)
        for path in python_files:
            with open(path, "rb") as stream:
                source = stream.read()
            compile(source, path, "exec")

    def test_extension_metadata_and_panel_layout(self):
        with open(os.path.join(EXTENSION, "extension.json"), "r") as stream:
            metadata = json.load(stream)
        self.assertEqual(metadata["version"], "1.1.7")
        panel = os.path.join(EXTENSION, "PipeFlowArrows.tab", "MEP.panel")
        buttons = []
        for name in sorted(os.listdir(panel)):
            if name.endswith(".pushbutton"):
                buttons.append(name[:-len(".pushbutton")])
        self.assertEqual(set(buttons), set(["Flow Arrows", "Flow Out", "Flow In"]))
        with open(os.path.join(panel, "bundle.yaml"), "r") as stream:
            layout_lines = [line.strip() for line in stream.read().splitlines()]
        ordered = [line[2:].strip() for line in layout_lines
                   if line.startswith("- ")]
        self.assertEqual(ordered, ["Flow Arrows", "Flow Out", "Flow In"])
        for folder, expected in (("Flow Arrows", "Auto Flow"),
                                 ("Flow Out", "Flow Out"),
                                 ("Flow In", "Flow In")):
            bundle_path = os.path.join(panel, folder + ".pushbutton", "bundle.yaml")
            with open(bundle_path, "r") as stream:
                first_line = stream.readline().strip()
            self.assertEqual(first_line, "title: " + expected)
            script_path = os.path.join(panel, folder + ".pushbutton", "script.py")
            self.assertTrue(os.path.isfile(script_path))

    def test_readme_documents_manual_buttons_and_version(self):
        with open(os.path.join(EXTENSION, "README.md"), "r", encoding="utf-8") as stream:
            readme = stream.read()
        for token in ("Flow Out", "Flow In", "Auto Flow", "V 1.1.7"):
            self.assertIn(token, readme)


if __name__ == "__main__":
    unittest.main()
