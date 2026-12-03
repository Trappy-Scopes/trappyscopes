"""
Mount the TSL2561 light meter's Pico (MicroPython) on the scope. AI Generated (Claude, Anthropic), 2026-12-03.

    mount(board_name=None) -> the `lightmeter` proxy

board_name is the Pico's board.name. When None it comes from the open experiment's
exp.params["board_name"], and defaults to "lux1". Used by every script in this folder.
"""

import logging as log

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly
from hive.processorgroups.micropython import SerialMPDevice

DEFAULT_BOARD = "lux1"
SERIAL_TIMEOUT_S = 5


def board_name_of(exp=None):
	"""exp.params["board_name"] of the given (or open) experiment, else "lux1"."""
	exp = exp or Experiment.current
	params = getattr(exp, "params", None) or {}
	return params.get("board_name", DEFAULT_BOARD)


def mount(board_name=None):
	"""Connect the Pico whose board.name is board_name and return its `lightmeter` proxy.

	- Reuses scope.lightmeter if it already belongs to that board.
	- Never probes a port the scope already holds (a probe of the wrong board ends its raw REPL).
	- Arms serial timeouts: main's serial calls have none, so a hung Pico would block forever.
	- Checks the board reports a TSL2561 (get_config(), recorded into proxy.config).
	- Adds `lightmeter` and the board to the scope, never over an existing name.
	"""
	board_name = board_name or board_name_of()
	scope = ScopeAssembly.current
	have = scope.devices.get("lightmeter") if scope else None
	if have is not None and (getattr(have, "config", {}) or {}).get("board") == board_name:
		return have
	if scope:
		for d in scope.devices.values():
			if isinstance(d, SerialMPDevice) and d.connected and d.port not in SerialMPDevice.exclusion_list:
				SerialMPDevice.exclusion_list.append(d.port)
	dev = SerialMPDevice(name=board_name, search_name=board_name, connect="autoconnect",
						 exec_main=True, handshake=False)
	if not dev.connected:
		raise RuntimeError(f"{board_name} not found on USB. Plugged in, and board.py says name = {board_name!r}?")
	ser = getattr(dev.device, "serial", None)
	if ser is not None:
		ser.timeout = ser.write_timeout = SERIAL_TIMEOUT_S
	proxy = dev.emit_proxy("lightmeter")
	proxy.config = dev.device_config("lightmeter")
	if not str(proxy.config.get("chip", "")).startswith("TSL2561"):
		raise RuntimeError(f"{board_name}: not a TSL2561 light meter: {proxy.config}")
	if scope:
		if "lightmeter" not in scope.devices:
			scope.add_device("lightmeter", proxy, description=f"{board_name}: TSL2561 light meter.")
		elif scope.devices["lightmeter"] is not proxy:
			log.warning(f"scope.lightmeter is another board; {board_name} returned but not mounted under that name")
		if board_name not in scope.devices:
			scope.add_device(board_name, dev, description="Pico: TSL2561 light meter.")
	return proxy
