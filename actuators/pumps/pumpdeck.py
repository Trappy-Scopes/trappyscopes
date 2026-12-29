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
				return "{}\n{}%".format(first, c.percent(t))   ## the count is on clr

			def colour():
				lit = c.is_pulse(t) and (c.state(t).get("continuous") or _blink_on())
				return _paint(pulse_colour(c.percent(t), lit=lit))

			return self._pad("PULSE P{}".format(t), text, colour, lambda: c.toggle_pulse(t))

		def _clear(self, t):
			c = self.ctl
			if c.is_aeration(t):
				pad = self._pad("clr P{}".format(t), lambda: "", lambda: _paint(DARK, bold=False),
								lambda: None)
				pad.window.height = Dimension(min=1, preferred=2, max=2)
				return pad
			pad = self._pad("clr P{}".format(t), lambda: "#{}\nclr".format(c.pulses(t)),
							lambda: _paint((60, 60, 90), bold=False),
							lambda: c.clear_pulses(t))
			## 2 lines: finger-sized (10 Dec 2026); shrinks to 1 on a short screen
			pad.window.height = Dimension(min=1, preferred=2, max=2)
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
				 test=None, test_speeds=TEST_SPEEDS, test_one=None, beep=None,
				 buzz=None, go_text="START DECK ▶"):
	"""The optional screen before the deck: which pumps and air ports are in,
	their direction, and a wiring test.

	AI Generated (Claude, Anthropic), 2026-12-02; laid out again 2026-12-10:
	boards side by side, one column per pump, one line per control, no big
	all-pump buttons.

	          ──────── ♪ 8ch ────────────────── ♪ 2ch ──
	 pump      1    2    3 ...  8  air       1    2  air
	 use      ON   ON   ON ... ON   ON      ON   ON  off     tap: in / out
	 dir      fwd  fwd  REV ...fwd           fwd  fwd        tap: saved direction
	 test      ·   fwd   ·  ...  ·    ·       ·    ·    ·    tap: · > fwd > rev > ·
	 speed [0.1] [0.2] [0.5] [1.0]   [■ STOP TESTS]   [START DECK ▶] [Exit]

	    rows    [{"label": "8ch", "cols": [(1, "1"), ...], "air": True}]
	    skip    {label: {targets left out}}      -- the starting choice
	    air     {labels whose air port has a head} -- none = mains air
	    preview fn(skip, air) -> one line: what the deck will be numbered
	    reverse {label: {targets reversed}}: given, the "dir" line, and the
	            result gets "reverse" {label: [targets]}
	    test    fn(action, speed), action "fwd" | "rev" | "stop": every mounted
	            pump. The screen only calls it with "stop" (STOP TESTS, and on
	            leaving); test("fwd") stays for the prompt.
	    test_one fn(label, target, action, speed): given, the "test" line, one
	            pad per pump (target "air" for the air port).
	    beep    fn(label): given, the board's name pad sounds its buzzer.
	    buzz    pool.BuzzerBlink, instead of beep: the name pad starts and stops
	            that board's buzzer blinking; it stops on leaving.
	    go_text the text on the pad that accepts the choice.
	All callbacks run on the screen's thread, so they must only queue work.

	Returns {"skip": {...}, "air": [...]} on START DECK, None on Exit / q.
	"""
	(get_app, HSplit, VSplit, Window, WindowAlign, FormattedTextControl,
	 Dimension, Deck, Pad) = _deck_classes()
	skip = dict((k, set(v)) for k, v in (skip or {}).items())
	air = set(air or ())
	rev = None if reverse is None else dict((k, set(v)) for k, v in reverse.items())
	CELL = lambda: Dimension(min=3, preferred=6, weight=1)
	LABEL_W = 6
	done = {}
	speed = {"i": 1 if len(test_speeds) > 1 else 0}
	one = {}                                   ## (label, target) -> "fwd" | "rev"
	CYCLE = {None: "fwd", "fwd": "rev", "rev": None}
	H = 3                                      ## pad height: finger-sized, fits 24 rows

	class Cell(Pad):
		def __init__(self, deck, name, text, colour, tap, height=H, width=None):
			self._text_fn, self._colour_fn = text, colour
			super().__init__(deck, name, tap=tap)
			self.window.height = height
			self.window.width = width if width is not None else CELL()

		def _text(self):
			return _centred(str(self.deck.safe(self._text_fn, default="?")).split("\n"),
							self.window, self.window.height or 1)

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

	def text_cell(text, width=None, style="#d8d8d8"):
		return Window(FormattedTextControl(text), width=width if width is not None else CELL(),
					  height=1, align=WindowAlign.CENTER, style=style)

	class Selector(Deck):
		def __init__(self):
			super().__init__(title=title, refresh=0.2, log_lines=1)

		def _pad(self, *a, **kw):
			return self._keep(Cell(self, *a, **kw))

		## -- choices ---------------------------------------------------------
		def _flip(self, lab, t):
			s = skip.setdefault(lab, set())
			s.symmetric_difference_update({t})
			self.log("{} {} {}".format(lab, t, "out" if t in s else "in"))

		def _flip_air(self, lab):
			air.symmetric_difference_update({lab})
			self.log("air {} {}".format(lab, "on" if lab in air else "off")
					 + ("" if air else " -- mains air"))

		def _flip_dir(self, lab, t):
			s = rev.setdefault(lab, set())
			s.symmetric_difference_update({t})
			self.log("{} {} {}".format(lab, t, "REV" if t in s else "fwd"))

		## -- tests -----------------------------------------------------------
		def _run_one(self, lab, t, action):
			try:
				test_one(lab, t, action or "stop", test_speeds[speed["i"]])
			except Exception as err:
				self.log("test {} {} failed: {}".format(lab, t, err))

		def _cycle_one(self, lab, t):
			nxt = CYCLE[one.get((lab, t))]
			if nxt is None:
				one.pop((lab, t), None)
			else:
				one[(lab, t)] = nxt
			self.log("test {} {} {}".format(lab, t, "{} {:g}".format(
				nxt, test_speeds[speed["i"]]) if nxt else "stop"))
			self._run_one(lab, t, nxt)

		def _speed(self, i):
			speed["i"] = i
			self.log("test speed {:g}".format(test_speeds[i]))
			for (lab, t), action in list(one.items()):   ## running: new speed now
				self._run_one(lab, t, action)

		def _stop_tests(self, quiet=False):
			if test is not None:
				try:
					test("stop", 0.0)
				except Exception as err:
					self.log("stop failed: {}".format(err))
			elif test_one is not None:
				for lab, t in list(one):
					self._run_one(lab, t, None)
			if one and not quiet:
				self.log("tests stopped")
			one.clear()

		def _beep(self, lab):
			self.log("beep {}".format(lab))
			try:
				beep(lab)
			except Exception as err:
				self.log("beep {} failed: {}".format(lab, err))

		def _buzz(self, lab):
			self.log("buzzer {} {}".format(lab, "blinking" if buzz.toggle(lab) else "off"))

		def _exit(self):
			if one:
				self._stop_tests(quiet=True)
			super()._exit()

		def _start(self):
			done["result"] = {"skip": dict((k, sorted(v)) for k, v in skip.items() if v),
							  "air": sorted(air)}
			if rev is not None:
				done["result"]["reverse"] = dict((r["label"], sorted(rev.get(r["label"], ())))
												 for r in rows)
			self._exit()

		## -- the screen ------------------------------------------------------
		def _block(self, r, lines):
			"""One board: its name pad over a column per pump (+ air)."""
			lab = r["label"]
			cols = list(r["cols"])
			has_air = bool(r.get("air"))
			n = len(cols) + (1 if has_air else 0)
			name = None
			if buzz is not None:
				def buzz_text(lab=lab):
					st = buzz.status(lab)
					return "♪ " + lab + {"off": "", "on": " ♪ tap = off"}.get(st, ": " + st)

				def buzz_colour(lab=lab):
					st = buzz.status(lab)
					if st in ("off", "on"):
						return _paint((255, 200, 40) if st == "on" and _blink_on()
									  else (120, 90, 10))
					return _paint((200, 20, 20))
				name = self._pad("{} buzzer".format(lab), buzz_text, buzz_colour,
								 lambda lab=lab: self._buzz(lab), height=1)
			elif beep is not None:
				name = self._pad("{} beep".format(lab), lambda lab=lab: "♪ " + lab,
								 lambda: _paint((120, 90, 10), bold=True),
								 lambda lab=lab: self._beep(lab), height=1)
			parts = [name.window if name else text_cell("── {} ──".format(lab))]
			lines["name"].append(name)
			parts.append(VSplit([text_cell(text) for _, text in cols] +
								([text_cell("air", style="#7fa0ff")] if has_air else []),
								padding=1))
			use = [self._pad("{} {}".format(lab, text),
							 lambda t=t, lab=lab: "out" if t in skip.get(lab, ()) else "ON",
							 lambda t=t, lab=lab: _paint(RED_DIM if t in skip.get(lab, ())
														 else GREEN),
							 lambda t=t, lab=lab: self._flip(lab, t)) for t, text in cols]
			if has_air:
				use.append(self._pad("{} air".format(lab),
									 lambda lab=lab: "ON" if lab in air else "off",
									 lambda lab=lab: _paint((0, 60, 255) if lab in air
															else _scale((0, 60, 255), 0.18)),
									 lambda lab=lab: self._flip_air(lab)))
			lines["use"] += use
			parts.append(VSplit([p.window for p in use], padding=1))
			if rev is not None:
				dirs = [self._pad("{} dir {}".format(lab, text),
								  lambda t=t, lab=lab: "REV" if t in rev.get(lab, ()) else "fwd",
								  lambda t=t, lab=lab: _paint(DOWN_COL if t in rev.get(lab, ())
															  else _scale(DOWN_COL, 0.15)),
								  lambda t=t, lab=lab: self._flip_dir(lab, t))
						for t, text in cols]
				lines["dir"] += dirs
				parts.append(VSplit([p.window for p in dirs] +
									([Window(width=CELL(), height=H)] if has_air else []),
									padding=1))
			if test_one is not None:
				targets = [t for t, _ in cols] + (["air"] if has_air else [])
				tests = [self._pad("{} test {}".format(lab, t),
								   lambda t=t, lab=lab: one.get((lab, t)) or "·",
								   lambda t=t, lab=lab: _paint(
									   GREEN if one.get((lab, t)) == "fwd" else
									   DOWN_COL if one.get((lab, t)) == "rev" else (50, 50, 50),
									   bold=bool(one.get((lab, t)))),
								   lambda t=t, lab=lab: self._cycle_one(lab, t))
						 for t in targets]
				lines["test"] += tests
				parts.append(VSplit([p.window for p in tests], padding=1))
			return HSplit(parts, padding=0), n

		def _build(self):
			lines = {"name": [], "use": [], "dir": [], "test": []}
			blocks, weights = [], []
			for r in rows:
				block, n = self._block(r, lines)
				blocks.append(block)
				weights.append(n)
			labels = [text_cell("", width=LABEL_W), text_cell("pump", LABEL_W, "#8a8a8a"),
					  Window(FormattedTextControl("\n use"), width=LABEL_W, height=H,
							 style="#8a8a8a")]
			if rev is not None:
				labels.append(Window(FormattedTextControl("\n dir"), width=LABEL_W, height=H,
									 style="#8a8a8a"))
			if test_one is not None:
				labels.append(Window(FormattedTextControl("\n test"), width=LABEL_W, height=H,
									 style="#8a8a8a"))
			board_row = VSplit([HSplit(labels)] + blocks, padding=3)

			bottom = []
			if test_one is not None:
				for i, s in enumerate(test_speeds):
					bottom.append(self._pad(
						"speed {:g}".format(s), lambda s=s: "{:g}".format(s),
						lambda i=i: _paint((200, 200, 200) if speed["i"] == i else (60, 60, 60),
										   bold=speed["i"] == i),
						lambda i=i: self._speed(i), height=H,
						width=Dimension(min=3, preferred=6)))
			if test is not None or test_one is not None:
				bottom.append(self._pad("STOP TESTS", lambda: "■ STOP\ntests",
										lambda: _paint((200, 20, 20) if one else (90, 20, 20)),
										self._stop_tests, height=H,
										width=Dimension(min=6, preferred=10)))
			go = [self._pad("START", lambda: go_text, lambda: _paint(GREEN),
							self._start, height=H, width=Dimension(min=12, preferred=16)),
				  self._pad("Exit", lambda: "Exit", lambda: _paint((70, 70, 70), bold=False),
							self._exit, height=H, width=Dimension(min=4, preferred=8))]
			speed_label = Window(FormattedTextControl("\n speed" if test_one else ""),
								 width=LABEL_W, height=H, style="#8a8a8a")
			bottom_row = VSplit([speed_label] + [p.window for p in bottom] + [Window()] +
								[p.window for p in go], padding=1)

			grid = []
			for key in ("name", "use", "dir", "test"):
				row = [p.window for p in lines[key] if p is not None]
				if row:
					grid.append(row)
			grid.append([p.window for p in bottom + go])

			header = Window(FormattedTextControl(lambda: " {} · SELECT · deck will show: {}".format(
				title, self.safe(lambda: preview(skip, air), default="?") if preview else "?")
				+ ("" if air else " · mains air")),
				height=1, style="class:header")
			log_line = Window(FormattedTextControl(self._log_text), height=1)
			return HSplit([header, Window(height=1), board_row, Window(height=1),
						   bottom_row, Window(), log_line]), grid

	view = Selector()
	try:
		with QuietTerminal(lambda text, level="info": None):
			view.run()
	finally:
		if buzz is not None:
			buzz.stop()
	return done.get("result")
