"""
Cell size panel in the napari live view.

Add to config.startup_scripts BEFORE scripts/external/napari_startup.py, which
opens the window. See gui/cell_size.py for the method.

AI Generated (Claude, Anthropic), 2026-12-27.
"""
__description__ = "Adds the cell size panel (scale, outlines, distribution) to the live view."

from gui import cell_size, napari_live

if cell_size.add_panel not in napari_live.PANELS:
	napari_live.PANELS.append(cell_size.add_panel)
