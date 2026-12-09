"""AI Generated -- the pump control deck: the RGB keypad's layout on a touchscreen.

Written by Claude (Anthropic), 2026-12-02, for the 8+1 pump set
(pico_firmware circuits/8ch_drv8833_pumpctrl.py), which has more pumps than the
16-pad keypad can address. The screen copies the keypad's structure:

	          P1     P2    ...   P5+6   P7+8   P9 air
	POWER     fast mode on/off               green on, dim red off
	PULSE     slow mode on/off               colour climbs with speed; blinks
	                                         while pulsing, steady if continuous;
	                                         shows mL/min (calibrated) or unit
	                                         speed, the %, and #pulses done
	clr       zero the pulse count shown     display only -- the board's count
	                                         is never cleared; the clear is logged
	SPEED +   +5 % of the slow band          press steps once, hold repeats
	SPEED -   -5 %                           (0.45 s, then every 0.09 s)
	now       live unit speed
	[BLEACH] [AERATION]          [STOP ALL] [Exit]

Fits 80x24 at full size. Pads shrink from 3 lines to 1 on a smaller terminal,
so it never refuses to draw ("Window too small") down to about 50x10.

One column per pump. (columns() can still merge pumps that share a bridge,
but since the 9 Dec 2026 rewiring nothing does: the pool passes no routes.)

Two parts:

	PumpDeck      the controller. Cached state, a poller and a command worker.
	              No UI; testable on its own.
	PumpDeckView  the screen, built on core.idioms.deck (prompt_toolkit), the
	              same framework as the Poseidon deck. Mouse and touch work in a
	              terminal emulator; on the Pi that means the desktop session.

THREADS -- the rule from actuators/pumps/supervisor.py holds here too: nothing on
the UI thread touches the serial link. A tap only updates a local intent and
queues a wire line; the worker sends it through LinkSupervisor, and the poller
reads state at 2 Hz. A held SPEED pad queues one line per repeat, but queued
SPEED lines for the same pump are merged, so a slow link sends the latest value,
not the whole backlog. STOP ALL empties the queue first.

Wire lines are the keypad's own ("PUMP 6 POWER ON"), so the board, the
keypress record and everything downstream see exactly what the keypad sent.
"""

import io
import logging
import logging as log
import re
import sys
import threading
import time

## Same numbers as the keypad firmware (pimoroni_rgb_sparkly_rainbows_cntlr.py).
SPEED_STEP = 5
SPEED_MIN = 5
SPEED_MAX = 100
INTENT_S = 2.0          ## an unconfirmed tap overrides the board's state this long
STATE_S = 0.5           ## pump state poll -- feeds a display, 2 Hz is plenty
STALE_S = 3.0           ## state older than this is shown as stale


def columns(numbers, routes=None):
	"""[(target, heads)], one per H-bridge, ordered by their lowest pump number.

	columns([1, 2, 5, 6, 9], {5: 6})  ->  [(1, [1]), (2, [2]), (6, [5, 6]), (9, [9])]
	"""
	routes = dict(routes or {})
	heads = {}
	for n in sorted(numbers):
		heads.setdefault(routes.get(n, n), set()).add(n)
	for target in heads:
		heads[target].add(target)
	return sorted(((t, sorted(h)) for t, h in heads.items()), key=lambda th: th[1][0])


def head_label(target, heads, role=None):
	if role == "aeration":
		return "AIR"
	return "P" + "+".join(str(h) for h in heads)


## ===================================================================== controller
class PumpDeck:
	"""What the deck shows and what its pads do. No UI in here.

	    ctl = PumpDeck(link, pumpset, numbers=range(1, 10), routes={5: 6, 7: 8},
	                   roles={9: "aeration"}, board=dashboard,
	                   on_command=record, on_marker=mark)
	    ctl.start()            poller + worker threads
	    ctl.toggle_power(6)    queues "PUMP 6 POWER ON"; returns immediately
	    ctl.stop()
	"""

	def __init__(self, link, pumpset, numbers, routes=None, roles=None, board=None,
				 on_command=None, on_marker=None, markers=("BLEACH", "AERATION"),
				 state_s=STATE_S, tags=None, flow=None):
		self.link = link
		self.pumpset = pumpset
		self.cols = columns(numbers, routes)
		self.routes = dict(routes or {})
		self.roles = dict(roles or {})
		self.tags = dict(tags or {})        ## target -> second label line (board)
		self.board = board                  ## Dashboard: volume / run-time integrator
		self.on_command = on_command        ## fn(line) after a line went out
		self.on_marker = on_marker          ## fn(name, on) -> bool
		self.on_log = None                  ## fn(text, level); the view sets this
		self.flow = flow                    ## fn(target, percent) -> mL/min or None
		self._pulse_zero = {}               ## target -> board cycles at the last clr
		self.markers = dict((m, False) for m in markers)
		self.state_s = state_s

		self._heads = dict(self.cols)
		self._states = {}
		self._t_state = 0.0
		self._intent = {}                   ## target -> {key: (value, monotonic)}
		self._queue = []                    ## [(kind, item)]
		self._cv = threading.Condition()
		self._halt = threading.Event()
		self._threads = []
		self.sent = 0
		self.failed = 0

	## ------------------------------------------------------------- lifecycle
	def start(self):
		if self.running():
			return self
		self._halt.clear()
		self._threads = [threading.Thread(target=self._poll, name="pumpdeck-poll", daemon=True),
						 threading.Thread(target=self._work, name="pumpdeck-send", daemon=True)]
		for t in self._threads:
			t.start()
		return self

	def stop(self, timeout=6.0):
		"""Stop both threads. Lines still queued are sent first (bounded)."""
		deadline = time.monotonic() + timeout
		while self.pending() and time.monotonic() < deadline:
			time.sleep(0.05)
		self._halt.set()
		with self._cv:
			self._cv.notify_all()
		for t in self._threads:
			t.join(max(0.1, deadline - time.monotonic()))
		self._threads = []
		return not self.pending()

	def running(self):
		return any(t.is_alive() for t in self._threads)

	## ------------------------------------------------------------- reading
	def targets(self):
		return [t for t, _ in self.cols]

	def heads(self, target):
		return list(self._heads.get(target, [target]))

	def label(self, target):
		return head_label(target, self.heads(target), self.roles.get(target))

	def tag(self, target):
		return self.tags.get(target, "")

	def is_aeration(self, target):
		return self.roles.get(target) == "aeration"

	def state(self, target):
		return self._states.get(target) or {}

	def age(self):
		return time.monotonic() - self._t_state if self._t_state else float("inf")

	def stale(self):
		return self.age() > STALE_S

	def pending(self):
		with self._cv:
			return len(self._queue)

	def _wanted(self, target, key, live):
		got = self._intent.get(target, {}).get(key)
		if got is not None and time.monotonic() - got[1] < INTENT_S:
			return got[0]
		return live

	def is_fast(self, target):
		return bool(self._wanted(target, "fast", self.state(target).get("fast", False)))

	def is_pulse(self, target):
		return bool(self._wanted(target, "pulse", self.state(target).get("pulse", False)))

	def is_running(self, target):
		return self.is_fast(target) or self.is_pulse(target)

	def percent(self, target):
		return int(self._wanted(target, "percent", self.state(target).get("percent", 0)))

	def unit_speed(self, target):
		"""The slow-mode speed at the current percent, as an absolute unit speed."""
		lo, hi = (self.state(target).get("slow_limits") or (0.0, 0.0))[:2]
		return float(lo) + (float(hi) - float(lo)) * self.percent(target) / 100.0

	def now_text(self, target):
		st = self.state(target)
		if not st:
			return "--"
		text = "{:.3f}".format(float(st.get("speed") or 0.0))
		if st.get("mode") == "pulse":
			text += " " + str(st.get("phase", ""))
		return text

	def ml_min(self, target):
		"""mL/min at the current percent, from the calibration; None if uncalibrated."""
		if self.flow is None:
			return None
		try:
			return self.flow(target, self.percent(target))
		except Exception:
			return None

	def cycles(self, target):
		"""Completed pulses the board counts (since its boot)."""
		try:
			return int(self.state(target).get("cycles") or 0)
		except (TypeError, ValueError):
			return 0

	def pulses(self, target):
		"""Pulses since the last clr -- a visual aid only (9 Dec 2026)."""
		now = self.cycles(target)
		zero = self._pulse_zero.get(target, 0)
		if now < zero:                      ## the board rebooted: count from 0
			self._pulse_zero[target] = zero = 0
		return now - zero

	def clear_pulses(self, target):
		"""Zero the displayed count. The board's count is untouched; the clear is
		recorded like a keypress ("PUMP n COUNT <board cycles>")."""
		now = self.cycles(target)
		self._pulse_zero[target] = now
		line = "PUMP {} COUNT {}".format(target, now)
		self._note("P{} pulse count cleared at {}".format(target, now))
		if self.on_command is not None:
			try:
				self.on_command(line)
			except Exception as err:
				log.debug("pumpdeck on_command failed: %s", err)
		return now

	def volume_text(self, target):
		"""Delivered ml per head, or seconds run when there is no calibration."""
		if self.is_aeration(target):
			return "air"
		st = self.state(target)
		times = "{}x".format(len(self.heads(target))) if len(self.heads(target)) > 1 else ""
		if "volume_ml" in st:                                   ## simulated pumps
			return "{}{:.2f} ml".format(times, float(st["volume_ml"]))
		if self.board is not None and target in self.board.calibrated():
			return "{}{:.2f} ml".format(times, self.board.volumes().get(target, 0.0))
		if self.board is not None:
			return "{:.0f} s".format(self.board.runtimes().get(target, 0.0))
		return "-"

	## ------------------------------------------------------------- pad actions
	## All of these return at once. They never touch the link.
	def toggle_power(self, target):
		on = not self.is_fast(target)
		self._intend(target, "fast", on)
		self._send("PUMP {} POWER {}".format(target, "ON" if on else "OFF"))
		return on

	def toggle_pulse(self, target):
		on = not self.is_pulse(target)
		self._intend(target, "pulse", on)
		self._send("PUMP {} PULSE {}".format(target, "ON" if on else "OFF"))
		return on

	def nudge(self, target, step):
		"""Step the slow-band percent. At a limit nothing is sent -- the keypad
		sends LIMIT there, which the board ignores anyway."""
		now = self.percent(target)
		new = max(SPEED_MIN, min(SPEED_MAX, now + step))
		if new != now:
			self._intend(target, "percent", new)
			self._send("PUMP {} SPEED {}".format(target, new))
		return new

	def speed_up(self, target):
		return self.nudge(target, SPEED_STEP)

	def speed_down(self, target):
		return self.nudge(target, -SPEED_STEP)

	def stop_all(self):
		"""Drop everything queued and stop every pump. Stop wins."""
		with self._cv:
			self._queue = [("STOP", None)]
			self._intent.clear()
			self._cv.notify()

	def toggle_marker(self, name):
		on = not self.markers.get(name, False)
		self.markers[name] = on
		with self._cv:
			self._queue.append(("MARK", (name, on)))
			self._cv.notify()
		return on

	## ------------------------------------------------------------- internals
	def _note(self, text, level="info"):
		if self.on_log is not None:
			try:
				self.on_log(text, level)
				return
			except Exception:
				pass
		(log.warning if level == "error" else log.info)("pumpdeck: %s", text)

	def _intend(self, target, key, value):
		self._intent.setdefault(target, {})[key] = (value, time.monotonic())

	def _send(self, line):
		with self._cv:
			parts = line.split()
			if parts[2] == "SPEED":
				for i, (kind, item) in enumerate(self._queue):
					if kind == "LINE" and item.split()[1:3] == parts[1:3]:
						self._queue[i] = ("LINE", line)        ## merge: latest wins
						break
				else:
					self._queue.append(("LINE", line))
			else:
				self._queue.append(("LINE", line))
			self._cv.notify()

	def _work(self):
		while True:
			with self._cv:
				while not self._queue and not self._halt.is_set():
					self._cv.wait(0.5)
				if not self._queue:
					return
				kind, item = self._queue.pop(0)
			try:
				if kind == "LINE":
					self._do_line(item)
				elif kind == "STOP":
					self._do_stop()
				elif kind == "MARK":
					self._do_mark(*item)
			except Exception as err:              ## the worker must not die
				self._note("{}: {}".format(item or kind, err), "error")

	def _do_line(self, line):
		target = int(line.split()[1])
		ok, st = self.link.call("command", self.pumpset.command, line)
		if not ok:
			self.failed += 1
			self._note("{} NOT sent -- {}".format(line, self.link.summary()), "error")
			return
		self.sent += 1
		if isinstance(st, dict):
			states = dict(self._states)
			for h in self.heads(target):
				states[h] = st
			self._states = states
			self._settle(target, st)
		heads = self.heads(target)
		self._note(line + ("   (heads {})".format(", ".join(map(str, heads)))
						   if len(heads) > 1 else ""))
		if self.on_command is not None:
			try:
				self.on_command(line)
			except Exception as err:
				log.debug("pumpdeck on_command failed: %s", err)

	def _settle(self, target, st):
		"""Forget an intent once the board reports it."""
		mine = self._intent.get(target, {})
		for key in list(mine):
			if st.get(key) == mine[key][0]:
				del mine[key]

	def _do_stop(self):
		if self.link.stop_all():
			self._note("STOP ALL")
			if self.on_command is not None:
				try:
					self.on_command("STOP ALL")
				except Exception as err:
					log.debug("pumpdeck on_command failed: %s", err)
		else:
			self._note("STOP ALL did not reach the board -- {}".format(
					self.link.summary()), "error")
		self.refresh()

	def _do_mark(self, name, on):
		ok = True
		if self.on_marker is not None:
			ok = self.on_marker(name, on)
		self._note("{} {}".format(name, "start" if on else "end") +
				   ("" if ok else " (not logged)"), "info" if ok else "error")

	def refresh(self):
		"""One state read through the link. Only the poller and STOP call this."""
		st = self.link.state()
		if st and self.link.fresh(max(1.0, self.state_s * 3)):
			self._states = dict(st)
			self._t_state = time.monotonic()
			if self.board is not None:
				try:
					self.board.accrue(st)
				except Exception as err:
					log.debug("pumpdeck accrue failed: %s", err)
		return st

	def _poll(self):
		while not self._halt.is_set():
			try:
				self.refresh()
			except Exception as err:
				self._note("state read: {}".format(err), "error")
			self._halt.wait(self.state_s)


## ===================================================================== the screen
## Colours are the keypad firmware's own (pimoroni_rgb_sparkly_rainbows_cntlr.py).
GREEN = (0, 255, 40)
RED_DIM = (71, 0, 0)
UP_COL = (255, 0, 150)
DOWN_COL = (255, 110, 0)
PULSE_LO = (0, 20, 255)
PULSE_HI = (255, 240, 120)
DARK = (28, 28, 28)
FLASH = "bg:#e6e6e6 #000000 bold"
BLINK_MS = 320


def _scale(c, f):
	f = min(1.0, max(0.0, f))
	return (int(c[0] * f), int(c[1] * f), int(c[2] * f))


def _mix(a, b, t):
	return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _paint(c, bold=True):
	"""Background colour with readable ink on top of it."""
	lum = 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]
	ink = "#000000" if lum > 120 else "#e8e8e8"
	return "bg:#{:02x}{:02x}{:02x} {}{}".format(c[0], c[1], c[2], ink, " bold" if bold else "")


def pulse_colour(pct, lit=True):
	f = (min(SPEED_MAX, max(SPEED_MIN, pct)) - SPEED_MIN) / float(SPEED_MAX - SPEED_MIN)
	c = _scale(_mix(PULSE_LO, PULSE_HI, f), 0.30 + 0.70 * f)
	return c if lit else _scale(c, 0.25)      ## the keypad dims to 6 %; text needs more


def _blink_on():
	return int(time.monotonic() * 1000 // BLINK_MS) % 2 == 0


## ===================================================================== quiet terminal
## While the deck owns the terminal, anything else printed to it -- print(), a
## log handler writing to the console, a library's warning -- would scroll the
## screen away. So for as long as the deck is open every such line goes to the
## deck's log strip instead, and the terminal is handed back untouched on exit.

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_quiet = threading.local()          ## set while the deck itself is logging


class _Sink(io.TextIOBase):
	"""Stands in for stdout / stderr: complete lines go to push(line, level)."""

	def __init__(self, push, level):
		self._push, self._level, self._buf = push, level, ""

	def writable(self):
		return True

	def isatty(self):
		return False

	def write(self, s):
		s = str(s)
		self._buf += s
		while "\n" in self._buf:
			line, self._buf = self._buf.split("\n", 1)
			line = _ANSI.sub("", line).strip()
			if line and not getattr(_quiet, "on", False):
				self._push(line, self._level)
		return len(s)

	def flush(self):
		pass


def _console_handlers():
	"""Logging handlers that write to the terminal (not to a file)."""
	terminal = [x for x in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__)
				if x is not None]
	loggers = [logging.getLogger()] + [l for l in logging.Logger.manager.loggerDict.values()
									   if isinstance(l, logging.Logger)]
	out = []
	for lg in loggers:
		for h in lg.handlers:
			if (isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
					and any(getattr(h, "stream", None) is t for t in terminal)):
				out.append(h)
	return out


class QuietTerminal:
	"""with QuietTerminal(push): ... -- terminal output becomes push(line, level)."""

	def __init__(self, push):
		self._push = push

	def __enter__(self):
		from prompt_toolkit.application.current import get_app_session
		get_app_session().output            ## bind the screen to the real terminal first
		self._saved = (sys.stdout, sys.stderr)
		out, err = _Sink(self._push, "info"), _Sink(self._push, "error")
		self._handlers = []
		for h in _console_handlers():
			old = h.stream
			h.setStream(err if old in (sys.stderr, sys.__stderr__) else out)
			self._handlers.append((h, old))
		sys.stdout, sys.stderr = out, err
		return self

	def __exit__(self, *exc):
		sys.stdout, sys.stderr = self._saved
		for h, old in self._handlers:
			try:
				h.setStream(old)
			except Exception:
				pass
		return False


def _deck_classes():
	"""Import prompt_toolkit only when a screen is opened, so the controller and
	its tests run where prompt_toolkit is absent."""
	from prompt_toolkit.application.current import get_app
	from prompt_toolkit.layout.containers import HSplit, VSplit, Window, WindowAlign
	from prompt_toolkit.layout.controls import FormattedTextControl
	from prompt_toolkit.layout.dimension import Dimension
	from core.idioms.deck import Deck, Pad
	return get_app, HSplit, VSplit, Window, WindowAlign, FormattedTextControl, Dimension, Deck, Pad


def open_deck(ctl, title="pumps", banner=""):
	"""Run the screen until q / Esc / Ctrl-C / Exit. The pumps keep running."""
	view = make_view(ctl, title=title, banner=banner)
	ctl.start()
	try:
		return view.run()
	finally:
		ctl.stop()


def _centred(lines, window, fallback_h=3):
	"""Lines centred vertically in `window`'s current height (from its last
	render). On one line only the first line shows."""
	info = getattr(window, "render_info", None) if window is not None else None
	h = info.window_height if info is not None else fallback_h
	w = info.window_width if info is not None else 99
	lines = list(lines)[:max(1, h)]
	if h <= 1:
		lines = lines[:1]
	## a narrow column shows .081 rather than cutting 0.081 to 0.08
	lines = [ln[1:] if len(ln) > w and ln.startswith("0.") else ln for ln in lines]
	return [("", "\n" * max(0, (h - len(lines)) // 2) + "\n".join(lines))]


def make_view(ctl, title="pumps", banner=""):
	"""The screen. Fits 80x24 at full size; every pad shrinks from 3 lines to 1,
	so it still draws on a terminal as small as about 50x10."""
	(get_app, HSplit, VSplit, Window, WindowAlign, FormattedTextControl,
	 Dimension, Deck, Pad) = _deck_classes()
	TALL = lambda: Dimension(min=1, preferred=3)
	CELL = lambda: Dimension(min=4, preferred=11, weight=1)
	LABEL_W = 6

	class LivePad(Pad):
		"""A Pad whose text and colour follow the pumps. Fires on press, like a
		keypad button; a pad with a hold action repeats until release."""

		def __init__(self, deck, name, text, colour, tap, hold=None, width=None):
			self._text_fn, self._colour_fn = text, colour
			super().__init__(deck, name, tap=tap, hold=hold)
			self.window.height = TALL()
			self.window.width = width if width is not None else CELL()

		def _text(self):
			lines = str(self.deck.safe(self._text_fn, default="?")).split("\n")
			return _centred(lines, self.window)

		def _style(self):
			if self.pressed:
				return FLASH
			style = self.deck.safe(self._colour_fn, default=_paint(DARK))
			if get_app().layout.current_window is self.window:
				style += " underline"            ## keyboard focus
			return style

		def press(self):                         ## Enter / Space
			if self.tap_fn:
				self.deck.call(None, self.tap_fn)

		def _down(self):
			super()._down()                      ## starts the hold repeat, if any
			self.press()

		def _up(self):
			self.deck.pointer = "up"
			self.pressed = False
			if self.deck.held is self:
				self.deck.held = None

	def label(text, tall=True):
		holder = []
		win = Window(FormattedTextControl(lambda: _centred([text], holder[0], 3 if tall else 1)),
					 width=LABEL_W, height=TALL() if tall else 1, style="#9a9a9a")
		holder.append(win)
		return win

	class PumpDeckView(Deck):
		def __init__(self):
			super().__init__(title=title, hold_delay=0.45, tick=0.09, hold_limit=2.5,
							 refresh=0.1, log_lines=1)
			self.ctl = ctl
			self.banner = banner
			ctl.on_log = self.log

		## -- the log strip ------------------------------------------------------
		def echo(self, text, level="info"):
			"""Show a line in the log strip. No logging, so it cannot loop."""
			self.history.append({"t": round(time.time() - self._t0, 2),
								 "level": level, "text": str(text)})
			del self.history[:-200]

		def log(self, text, level="info"):
			self.echo(text, level)
			_quiet.on = True                     ## our own record is already shown
			try:
				(log.warning if level == "error" else log.debug)(
						"deck %s: %s", self.title, text)
			finally:
				_quiet.on = False

		def run(self):
			"""The deck, with everything else that prints sent to the log strip."""
			with QuietTerminal(self.echo):
				return super().run()

		def _pad(self, name, text, colour, tap, hold=None, width=None):
			return self._keep(LivePad(self, name, text, colour, tap, hold, width))

		def _power(self, t):
			c = self.ctl
			return self._pad("POWER P{}".format(t),
							 lambda: "ON" if c.is_fast(t) else "off",
							 lambda: _paint(GREEN if c.is_fast(t) else RED_DIM),
							 lambda: c.toggle_power(t))

		def _pulse(self, t):
			c = self.ctl

			def text():
				rate = c.ml_min(t)
				first = ("{:.2f}mL".format(rate) if rate is not None
						 else "{:.3f}".format(c.unit_speed(t)))
				if c.state(t).get("continuous"):
					return "{}\ncont".format(first)
				return "{}\n{}% #{}".format(first, c.percent(t), c.pulses(t))

			def colour():
				lit = c.is_pulse(t) and (c.state(t).get("continuous") or _blink_on())
				return _paint(pulse_colour(c.percent(t), lit=lit))

			return self._pad("PULSE P{}".format(t), text, colour, lambda: c.toggle_pulse(t))

		def _clear(self, t):
			c = self.ctl
			if c.is_aeration(t):
				return self._pad("clr P{}".format(t), lambda: "", lambda: _paint(DARK, bold=False),
								 lambda: None)
			pad = self._pad("clr P{}".format(t), lambda: "clr #",
							lambda: _paint((60, 60, 90), bold=False),
							lambda: c.clear_pulses(t))
			pad.window.height = 1
			return pad

		def _speed(self, t, up):
			c = self.ctl
			limit = SPEED_MAX if up else SPEED_MIN
			col = UP_COL if up else DOWN_COL
			act = (lambda: c.speed_up(t)) if up else (lambda: c.speed_down(t))

			def colour():
				if c.percent(t) == limit:
					return _paint(DARK, bold=False)
				return _paint(_scale(col, 0.85 if c.is_running(t) else 0.25))

			return self._pad("SPEED{} P{}".format("+" if up else "-", t),
							 lambda: "▲" if up else "▼", colour, act, hold=act)

		def _marker(self, name):
			c = self.ctl
			lit = {"BLEACH": (255, 0, 0), "AERATION": (0, 60, 255)}.get(name, (200, 200, 200))
			return self._pad(name,
							 lambda: name + (" ●" if c.markers.get(name) else ""),
							 lambda: _paint(lit if c.markers.get(name) else _scale(lit, 0.18)),
							 lambda: c.toggle_marker(name), width=Dimension(min=6, preferred=12))

		def _build(self):
			targets = self.ctl.targets()
			rows, grid = [], []
			tagged = any(self.ctl.tag(t) for t in targets)

			def head(t):
				holder = []
				win = Window(FormattedTextControl(lambda: _centred(
						[self.ctl.label(t), self.ctl.tag(t)] if tagged else [self.ctl.label(t)],
						holder[0], 2 if tagged else 1)), width=CELL(),
						height=Dimension(min=1, preferred=2) if tagged else 1,
						align=WindowAlign.CENTER, style="#d8d8d8 bold")
				holder.append(win)
				return win

			rows.append(VSplit([Window(width=LABEL_W, height=1)] + [head(t) for t in targets],
							   padding=1))
			for name, make in (("POWER", self._power), ("PULSE", self._pulse),
							   ("", self._clear),
							   ("SPD +", lambda t: self._speed(t, True)),
							   ("SPD -", lambda t: self._speed(t, False))):
				pads = [make(t) for t in targets]
				rows.append(VSplit([label(name, tall=bool(name))] + [p.window for p in pads],
								   padding=1))
				grid.append([p.window for p in pads])
			rows.append(VSplit([label("now", tall=False)] + [
				Window(FormattedTextControl(lambda t=t: self.safe(lambda: self.ctl.now_text(t),
																	default="?")),
					   width=CELL(), height=1, align=WindowAlign.CENTER, style="#c8c8c8")
				for t in targets], padding=1))

			bottom = [self._marker(m) for m in self.ctl.markers]
			stop = self._pad("STOP ALL", lambda: "STOP ALL", lambda: _paint((200, 20, 20)),
							 self.ctl.stop_all, width=Dimension(min=8, preferred=12))
			leave = self._pad("Exit", lambda: "Exit", lambda: _paint((70, 70, 70), bold=False),
							  self._exit, width=Dimension(min=4, preferred=8))
			rows.append(VSplit([Window(width=LABEL_W)] + [p.window for p in bottom] +
							   [Window()] + [stop.window, leave.window], padding=1))
			grid.append([p.window for p in bottom] + [stop.window, leave.window])

			header = Window(FormattedTextControl(self._header_text), height=1,
							style="class:header")
			log_line = Window(FormattedTextControl(self._log_text), height=1)
			return HSplit([header] + rows + [log_line]), grid

		def _header_text(self):
			c = self.ctl
			parts = [self.title]
			if self.banner:
				parts.append(self.banner)
			parts.append(self.safe(c.link.summary, default="link ?"))
			if c.stale():
				parts.append("STALE {:.0f}s".format(c.age()))
			if c.pending():
				parts.append("{} queued".format(c.pending()))
			return " " + " · ".join(parts) + "  · q exits " + time.strftime("%H:%M:%S")

	return PumpDeckView()


## ===================================================================== selection
TEST_SPEEDS = (0.1, 0.2, 0.5, 1.0)


def select_pumps(rows, skip=None, air=(), preview=None, title="pumps", reverse=None,
				 test=None, test_speeds=TEST_SPEEDS):
	"""The optional screen before the deck: which pumps and air ports are in.

	AI Generated (Claude, Anthropic), 2026-12-02.

	    rows    [{"label": "8ch", "cols": [(1, "1"), ..., (6, "5+6")], "air": True}]
	    skip    {label: {local targets left out}}   -- the starting choice
	    air     {labels whose air port has a head}  -- empty = mains
	    preview fn(skip, air) -> one line: what the deck will be numbered
	    reverse {label: {local targets reversed}}  -- given, each board gets a
	            second "dir" row of fwd / REV pads, and the result a "reverse"
	            entry, {label: [targets]}, for PumpPool.set_direction()
	            (2026-12-03)
	test    fn(action, speed) with action "fwd" | "rev" | "stop". Given, a TEST
	        row drives EVERY mounted pump -- excluded ones and air ports too --
	        for a wiring check: a speed pad cycling test_speeds, FWD, REV and
	        STOP. Called from the screen's thread, so it must only queue the
	        work. Leaving the screen always calls test("stop", ...). (2026-12-09)

	Returns {"skip": {...}, "air": [...]} on START DECK, None on Exit / q.
	One row per board, in mount order; a pad is a channel (a shared pair is one).
	"""
	(get_app, HSplit, VSplit, Window, WindowAlign, FormattedTextControl,
	 Dimension, Deck, Pad) = _deck_classes()
	skip = dict((k, set(v)) for k, v in (skip or {}).items())
	air = set(air or ())
	rev = None if reverse is None else dict((k, set(v)) for k, v in reverse.items())
	width = max([len(r["cols"]) for r in rows] or [1])
	CELL = lambda: Dimension(min=4, preferred=8, weight=1)
	TALL = lambda: Dimension(min=1, preferred=2)
	done = {}
	tst = {"i": 1 if len(test_speeds) > 1 else 0, "on": None}

	class Toggle(Pad):
		def __init__(self, deck, name, text, colour, tap, width=None):
			self._text_fn, self._colour_fn = text, colour
			super().__init__(deck, name, tap=tap)
			self.window.height = TALL()
			self.window.width = width if width is not None else CELL()

		def _text(self):
			return _centred(str(self.deck.safe(self._text_fn, default="?")).split("\n"),
							self.window, 2)

		def _style(self):
			if self.pressed:
				return FLASH
			style = self.deck.safe(self._colour_fn, default=_paint(DARK))
			if get_app().layout.current_window is self.window:
				style += " underline"
			return style

		def press(self):
			if self.tap_fn:
				self.deck.call(None, self.tap_fn)

		def _down(self):
			super()._down()
			self.press()

		def _up(self):
			self.deck.pointer = "up"
			self.pressed = False

	class Selector(Deck):
		def __init__(self):
			super().__init__(title=title, refresh=0.2, log_lines=1)

		def _pad(self, *a, **kw):
			return self._keep(Toggle(self, *a, **kw))

		def _flip(self, label, t):
			s = skip.setdefault(label, set())
			s.symmetric_difference_update({t})
			self.log("{} {} {}".format(label, t, "excluded" if t in s else "included"))

		def _flip_air(self, label):
			air.symmetric_difference_update({label})
			self.log("air {} {}".format(label, "on" if label in air else "off"))

		def _flip_dir(self, label, t):
			s = rev.setdefault(label, set())
			s.symmetric_difference_update({t})
			self.log("{} {} {}".format(label, t, "reverse" if t in s else "forward"))

		def _test(self, action):
			speed = test_speeds[tst["i"]]
			tst["on"] = None if action == "stop" else action
			self.log("test {} {}".format(action, "" if action == "stop" else speed))
			self.deck_safe_test(action, speed)

		def deck_safe_test(self, action, speed):
			try:
				test(action, speed)
			except Exception as err:
				self.log("test {} failed: {}".format(action, err))

		def _test_speed(self):
			tst["i"] = (tst["i"] + 1) % len(test_speeds)
			if tst["on"]:
				self._test(tst["on"])           ## running: apply the new speed now

		def _exit(self):
			if test is not None and tst["on"]:
				self.deck_safe_test("stop", 0.0)
				tst["on"] = None
			super()._exit()

		def _all(self, on):
			for r in rows:
				skip[r["label"]] = set() if on else set(t for t, _ in r["cols"])

		def _mains(self):
			air.clear()
			self.log("air: mains")

		def _start(self):
			done["result"] = {"skip": dict((k, sorted(v)) for k, v in skip.items() if v),
							  "air": sorted(air)}
			if rev is not None:
				done["result"]["reverse"] = dict((r["label"], sorted(rev.get(r["label"], ())))
												 for r in rows)
			self._exit()

		def _build(self):
			out, grid = [], []
			for r in rows:
				lab = r["label"]
				pads = []
				for t, text in r["cols"]:
					pads.append(self._pad(
						"{} {}".format(lab, text),
						lambda t=t, text=text, lab=lab: "{}\n{}".format(
							text, "off" if t in skip.get(lab, ()) else "ON"),
						lambda t=t, lab=lab: _paint(RED_DIM if t in skip.get(lab, ()) else GREEN),
						lambda t=t, lab=lab: self._flip(lab, t)))
				cells = [p.window for p in pads] + [Window(width=CELL())
													 for _ in range(width - len(pads))]
				if r.get("air"):
					a = self._pad("{} air".format(lab),
								  lambda lab=lab: "air\n" + ("ON" if lab in air else "off"),
								  lambda lab=lab: _paint((0, 60, 255) if lab in air
														 else _scale((0, 60, 255), 0.18)),
								  lambda lab=lab: self._flip_air(lab))
					pads.append(a)
					cells.append(a.window)
				else:
					cells.append(Window(width=CELL()))
				name = Window(FormattedTextControl(lab), width=6, height=1,
							  style="#d8d8d8 bold")
				out.append(VSplit([name] + cells, padding=1))
				grid.append([p.window for p in pads])
				if rev is None:
					continue
				## the board's direction row: one fwd / REV pad under each channel
				dirs = [self._pad(
					"{} dir {}".format(lab, text),
					lambda t=t, text=text, lab=lab: "{}\n{}".format(
						text, "REV" if t in rev.get(lab, ()) else "fwd"),
					lambda t=t, lab=lab: _paint(DOWN_COL if t in rev.get(lab, ())
												else _scale(DOWN_COL, 0.15)),
					lambda t=t, lab=lab: self._flip_dir(lab, t)) for t, text in r["cols"]]
				dcells = ([p.window for p in dirs] +
						  [Window(width=CELL()) for _ in range(width - len(dirs) + 1)])
				dname = Window(FormattedTextControl(" dir"), width=6, height=1,
							   style="#8a8a8a")
				out.append(VSplit([dname] + dcells, padding=1))
				grid.append([p.window for p in dirs])
			if test is not None:
				spd = self._pad("TEST SPEED", lambda: "test\n{:g}".format(test_speeds[tst["i"]]),
								lambda: _paint((90, 90, 90)), self._test_speed,
								width=Dimension(min=6, preferred=10))
				fwd = self._pad("TEST FWD", lambda: "▶ FWD\nall",
								lambda: _paint(GREEN if tst["on"] == "fwd" else _scale(GREEN, 0.25)),
								lambda: self._test("fwd"), width=Dimension(min=6, preferred=10))
				rvs = self._pad("TEST REV", lambda: "◀ REV\nall",
								lambda: _paint(DOWN_COL if tst["on"] == "rev"
											   else _scale(DOWN_COL, 0.25)),
								lambda: self._test("rev"), width=Dimension(min=6, preferred=10))
				stp = self._pad("TEST STOP", lambda: "■ STOP\ntest",
								lambda: _paint((200, 20, 20) if tst["on"] else (90, 20, 20)),
								lambda: self._test("stop"), width=Dimension(min=6, preferred=10))
				tname = Window(FormattedTextControl(" test"), width=6, height=1,
							   style="#8a8a8a")
				out.append(VSplit([tname] + [p.window for p in (spd, fwd, rvs, stp)] +
								  [Window(FormattedTextControl(
									  " every mounted pump", style="#8a8a8a"), height=1)],
								  padding=1))
				grid.append([p.window for p in (spd, fwd, rvs, stp)])
			out.append(Window(FormattedTextControl(lambda: " deck will show: " + (
				self.safe(lambda: preview(skip, air), default="?") if preview else "")),
				height=1, style="#c8c8c8"))
			bottom = [self._pad("ALL ON", lambda: "ALL ON", lambda: _paint((40, 120, 40)),
								lambda: self._all(True), width=Dimension(min=6, preferred=10)),
					  self._pad("ALL OFF", lambda: "ALL OFF", lambda: _paint((110, 30, 30)),
								lambda: self._all(False), width=Dimension(min=7, preferred=10)),
					  self._pad("AIR MAINS", lambda: "AIR: MAINS",
								lambda: _paint((0, 60, 255) if not air else _scale((0, 60, 255), 0.18)),
								self._mains, width=Dimension(min=10, preferred=12)),
					  self._pad("START", lambda: "START DECK ▶", lambda: _paint(GREEN),
								self._start, width=Dimension(min=12, preferred=14)),
					  self._pad("Exit", lambda: "Exit", lambda: _paint((70, 70, 70), bold=False),
								self._exit, width=Dimension(min=4, preferred=8))]
			out.append(VSplit([b.window for b in bottom], padding=1))
			grid.append([b.window for b in bottom])
			header = Window(FormattedTextControl(
				lambda: " {} · SELECT · {} board{} · tap to include / exclude{}".format(
					title, len(rows), "s" if len(rows) != 1 else "",
					"" if rev is None else " · dir: fwd / REV")),
				height=1, style="class:header")
			log_line = Window(FormattedTextControl(self._log_text), height=1)
			return HSplit([header] + out + [log_line]), grid

	view = Selector()
	with QuietTerminal(lambda text, level="info": None):
		view.run()
	return done.get("result")
