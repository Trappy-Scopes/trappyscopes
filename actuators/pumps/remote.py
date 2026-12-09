"""The pumps as they appear from the host: a PumpSet over the raw REPL.

The board owns the pumps. This is only a facade -- every call is one serial
round trip to scope.pumpset, and the method names match
pico_firmware.actuators.peristaltic.PumpSet exactly, so host code cannot tell a
real pump from a simulated one.

Also here: the health of that serial link, because it is the part that breaks.
pyboard.exec_raw() waits 10 s, reads until \\x04 and expects a clean ">" prompt.
Two things desynchronise it and neither heals on its own:

    a board-side call that blocks longer than 10 s -- the host gives up, the
    board answers late, and every later call reads the previous reply

    unsolicited output from the board -- a print() in a timer callback, or a
    traceback from a soft IRQ

link_check() detects it, relink() clears it without disturbing the pumps, and
hard_reset() is the bigger hammer for a board that has actually hung.
"""

import logging as log
import time

from hive.assembly import ScopeAssembly


class RemotePumpSet:
	"""PumpSet-shaped facade over the firmware's own pumpset.

	device=None talks to scope.pumpset (one pump board on the scope). Give it a
	SerialMPDevice to bind it to that one board instead -- the pool does, since
	every pump board has a `pumpset` and the names collide on scope.
	"""

	def __init__(self, numbers=(1, 2, 3), device=None):
		self._numbers = list(numbers)
		self._device = device

	def _dev(self):
		return self._device if self._device is not None else pump_device("pumpset")

	def _remote(self):
		if self._device is not None:
			return self._device.emit_proxy("pumpset")
		return ScopeAssembly.current.pumpset

	def __getitem__(self, n):
		## By number, through the board's own pumpset. The module-level names
		## carry a rig tag since pico_firmware 44e4266 (pump1_8ch), so
		## scope.pump1 no longer exists. AI Generated (Claude), 2026-12-02.
		return self._dev().emit_proxy("pumpset.get({})".format(int(n)))

	def get(self, n):
		return self[n] if n in self._numbers else None

	def numbers(self):
		return sorted(self._numbers)

	## -- the PumpSet surface (pico_firmware 9 Dec 2026: the buzzer, info()
	## and the per-pump verbs are on the pumpset itself) ----------------------
	def command(self, line, beep_ms=0):
		"""One wire line. beep_ms > 0 also blips the board's buzzer, in the same
		round trip."""
		return self._remote().command(str(line), int(beep_ms or 0))

	def commands(self, lines):
		return [self.command(ln) for ln in (lines or [])]

	def stop_all(self, beep_ms=0):
		return self._remote().stop_all(int(beep_ms or 0))

	def beep(self, ms=35):
		return self._remote().beep(int(ms))

	def info(self):
		return self._remote().info()

	def set_direction(self, n, direction):
		return self._remote().set_direction(int(n), -1 if int(direction) < 0 else 1)

	def set_limits(self, n, low, high):
		return self._remote().set_limits(int(n), float(low), float(high))

	def run_test(self, n, speed, direction=1):
		return self._remote().run_test(None if n is None else int(n), float(speed),
									   -1 if int(direction) < 0 else 1)

	def stop_test(self, n=None):
		return self._remote().stop_test(None if n is None else int(n))

	def set_kick(self, speed, ms=400):
		return self._remote().set_kick(speed, ms)

	def set_fast_speed(self, speed):
		return self._remote().set_fast_speed(speed)

	def set_slow_limits(self, low, high):
		return self._remote().set_slow_limits(low, high)

	def set_pulse_duty(self, on_s, off_s):
		return self._remote().set_pulse_duty(on_s, off_s)

	def set_continuous(self, flag):
		return self._remote().set_continuous(flag)

	def state(self):
		return self._remote().state()

	def deinit(self):
		return self._remote().stop_all()


## ---------------------------------------------------------------- the link
def pump_device(name="pumpset"):
	"""The SerialMPDevice behind the pumps, not the proxy.

	`name` is either a proxy on scope (the board's "pumpset") or the device's
	own name in trappyconfig.yaml -- the pool names each board that way, since
	every pump board has a pumpset and only the last one mounted keeps the name.
	"""
	scope = ScopeAssembly.current
	if scope is None:
		return None
	node = scope.tree.get(name)
	if node is not None and hasattr(node, "device") and isinstance(node, dict):
		return node.device                   ## a device name: its tree node
	obj = scope.devices.get(name)
	if obj is None:
		return None
	from hive.processorgroups.micropython import MicropythonDevice
	if isinstance(obj, MicropythonDevice):
		return obj
	return getattr(obj, "device", None)


def link_check(name="pumpset", verbose=True):
	"""Ask something whose answer is known, and check we get it back."""
	dev = pump_device(name)
	try:
		echo = dev("1+1") if dev else None
	except Exception as err:
		if verbose:
			print("[red]{} link broken:[/] {}".format(name, err))
		return False
	if echo != 2:
		if verbose:
			print("[red]{} link desynchronised[/] -- asked 1+1, got {!r}".format(
					name, echo))
		return False
	if verbose:
		print("[green]{} link ok.[/]".format(name))
	return True


def relink(name="pumpset", verbose=True):
	"""Clear a desynchronised raw REPL without disturbing the board.

	Drains the stale bytes, re-enters the raw REPL, re-checks. The pumps keep
	running throughout -- the board does not stop because the host lost track.
	"""
	dev = pump_device(name)
	if dev is None:
		print("[red]No {} device to relink.[/]".format(name))
		return False
	try:
		ser = dev.device.serial
		waiting = ser.inWaiting()
		if waiting:
			junk = ser.read(waiting)
			if verbose:
				print("[dim]drained {} stale bytes: {!r}[/dim]".format(
						waiting, junk[:60]))
		dev.device.exit_raw_repl()
		time.sleep(0.2)
		## soft_reset=False. enter_raw_repl() defaults to sending Ctrl-D, and on
		## this stack a soft reset re-runs main.py, which execfile()s the circuit
		## -- so the default turns "resynchronise the link" into "reboot the pump
		## board mid-experiment". The pumps must not stop because the host lost
		## its place in the byte stream. hard_reset() is the deliberate escalation
		## when the board has genuinely hung.
		dev.device.enter_raw_repl(soft_reset=False)
	except Exception as err:
		log.error("relink failed: %s", err)
		print("[red]Relink failed:[/] {} -- reconnect the device.".format(err))
		return False
	return link_check(name, verbose=verbose)


def hard_reset(name="pumpset", wait_s=3.0, verbose=True):
	"""Reboot the board, then reconnect to it.

	The honest way to start a session: the interpreter comes up clean, with no
	leftover timers or half-built objects from whatever the previous host was
	doing, and the circuit restores the pumps from pumpstate.txt on the way up.

	The pumps DO stop for the couple of seconds the board takes to boot. That is
	the cost, and for a 5 s / 55 s perfusion duty it is not a meaningful one.
	"""
	dev = pump_device(name)
	if dev is None:
		print("[red]No {} device to reset.[/]".format(name))
		return False
	try:
		## exec_raw_no_follow: the board vanishes mid-command by design, so
		## there is no reply to wait for.
		dev.device.exec_raw_no_follow("import machine\nmachine.reset()")
	except Exception as err:
		log.debug("reset command returned %s (expected)", err)

	if verbose:
		print("[yellow]Board reset.[/] Waiting {:.0f}s for it to come back...".format(
				wait_s))
	time.sleep(wait_s)

	try:
		dev.device.serial.close()
	except Exception:
		pass
	try:
		dev.connect(dev.port)
		dev.device.enter_raw_repl()
	except Exception as err:
		print("[red]Could not reconnect after reset:[/] {}".format(err))
		print("  [dim]The port name can change across a reset -- "
				"re-mount the device.[/dim]")
		return False

	ok = link_check(name, verbose=verbose)
	if ok and verbose:
		print("[green]Board back up.[/] Pumps resume from pumpstate.txt.")
	return ok
