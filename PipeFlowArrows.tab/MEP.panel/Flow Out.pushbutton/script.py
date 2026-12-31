# -*- coding: utf-8 -*-
"""Pick one pipe and place outward flow arrows from it into its branch side."""
import os
import sys

BUNDLE = os.path.dirname(os.path.abspath(__file__))
PANEL = os.path.dirname(BUNDLE)
EXTENSION = os.path.dirname(os.path.dirname(PANEL))
LIB = os.path.join(EXTENSION, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import manual_button

if __name__ == "__main__":
    manual_button.main("out", os.path.join(PANEL, "Flow Arrows.pushbutton"))
