"""
napari live view at start-up.

Add to config.startup_scripts. The live view opens maximized on the scope's
own screen. Closing the window, or Ctrl-C in the terminal, gives the prompt
back; show(scope.cam) opens it again.

AI Generated (Claude, Anthropic), 2026-12-27.
"""
__description__ = "Opens the napari live view of scope.cam."

import os

from gui.napari_live import show

if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
	show(scope.cam)
else:   # e.g. the CLI started over SSH
	print("napari_startup: no display here, live view not opened.")
