"""
Live light-meter panel for lux1 (TSL2561): raw counts -> PFD, plotted in the terminal.
AI Generated (Claude, Anthropic), 2026-12-03, with Yatharth.

    connect()         mount the light meter (exp.params["board_name"], default lux1)
    create_exp()      optional: a standalone experiment that records the stream
    start()           connect lux1, sample, and open the panel (blocks until q)
    stream(seconds)   the same without the panel, for logging or tests
    stop()            stop sampling; closes the experiment only if create_exp() made it

Recording follows the open experiment: with none open the panel only displays; with one
open (this script's or another's) it writes to that experiment's `lightmeter` stream.

The conversion is in tsl2561_pfd.py (one formula for red, green, blue, any wavelength
and white). The TSL2561 reads at most ~10-15 Hz (13.7 ms integration plus the serial round
trip); a shorter period just runs as fast as the sensor allows and the panel shows the rate.
"""

import collections
import shutil
import threading
import time
import logging as log

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly
from scripts.calibration.light import tsl2561_pfd as P
from scripts.calibration.light.tsl2561_mount import mount

__description__ = \
"""
Live TSL2561 light meter (lux1): raw counts -> PFD for red, green, blue, white or any wavelength,
plotted in the terminal so a light source can be tuned on the live feed.

Usage:
	create_exp()      optional: a standalone experiment that records the stream.
	                  Settings go in exp.params (board_name="lux1", gain, integration_ms, light, ...).
	start()           mounts the light meter, samples, and opens the panel; blocks until q.
	stop()            stops sampling and saves; closes the experiment only if create_exp() made it.

Recording follows the open experiment:
	create_exp(); start(); stop()   record into a new experiment
	start(); stop()                 inside another open experiment: adds its `lightmeter` stream
	start()                         no experiment open: display only, nothing saved

Also:
	stream(seconds)   the same sampling without the panel
	connect()         mount the light meter only (start() and stream() do it for you)
	SETTINGS          defaults used when no experiment is open (e.g. SETTINGS["light"] = "red")

The TSL2561 reads at most ~10-15 Hz (13.7 ms integration); the panel shows the rate it reaches.
"""

SETTINGS = {
	"board_name": "lux1",   ## the Pico's board.name
	"period_s": 0.02,          ## asked for 50 Hz; the sensor caps it (see the docstring)
	"gain": 16,
	"integration_ms": 101,
	"light": "white",          ## red | green | blue | white | wavelength
	"wavelength_nm": 550,
	"white_spectrum": None,    ## CSV of wavelength_nm,relative_power; None = CIE LED-B3
	"discards": 2,             ## readings dropped after a gain/integration change
	"window_s": 60,
	"display": "pfd",          ## pfd | ch0 | ch1 | ch1/ch0
	"save_every_s": 30,
}
STREAM = "lightmeter"

_meter = None                  ## proxy of the Pico's `lightmeter`
_sampler = None
_own_exp = None                ## the experiment create_exp() made, if any


## ---------------------------------------------------------------- experiment
def create_exp():
	"""A standalone experiment for the light meter. Optional: without it nothing is saved."""
	global exp, _own_exp
	exp = Experiment.Construct(["light", "lightmeter", "live"])
	exp.params.update(SETTINGS)
	_own_exp = exp
	return exp


def _settings():
	cur = Experiment.current
	params = getattr(cur, "params", None) or {}
	return {k: params.get(k, v) for k, v in SETTINGS.items()}


## ---------------------------------------------------------------- connection
def connect(board_name=None):
	"""Mount the light meter (tsl2561_mount.mount); board_name defaults to exp.params["board_name"], then "lux1"."""
	global _meter
	_meter = mount(board_name or _settings()["board_name"])
	return _meter


## ---------------------------------------------------------------- sampler
class Sampler(threading.Thread):
	"""Reads the meter on a fixed slot grid; never raises; the UI only queues changes."""

	def __init__(self, meter, settings):
		super().__init__(name="lightmeter-sampler", daemon=True)
		self.meter, self.s = meter, dict(settings)
		self.stop_ev, self.lock = threading.Event(), threading.Lock()
		self.buf = collections.deque()
		self.last, self.state, self.errors, self.paused = None, "starting", 0, False
		self.pending, self.discard, self.rate = (self.s["gain"], self.s["integration_ms"]), 0, 0.0
		self.spectrum = P.load_spectrum(self.s["white_spectrum"])
		self.ppfd_per_lux = P.ppfd_per_lux(self.spectrum)
		self.k = 0.0
		self.exp, self.ms, self._saved = None, None, time.monotonic()
		self._recompute()

	## -- called from the UI: quick, no Pico traffic
	def set(self, key, value):
		with self.lock:
			self.s[key] = value
			if key in ("gain", "integration_ms"):
				self.pending = (self.s["gain"], self.s["integration_ms"])
			if key in ("light", "wavelength_nm", "gain", "integration_ms"):
				self._recompute()
		if self.exp is not None:
			self.exp.log("lightmeter_setting", attribs={key: value})

	def toggle_pause(self):
		self.paused = not self.paused
		if self.exp is not None:
			self.exp.log("lightmeter_paused" if self.paused else "lightmeter_resumed")

	def _recompute(self):
		rec = (getattr(self.meter, "config", {}) or {}).get("record")
		self.k = P.pfd_per_count(self.s["light"], self.s["gain"], self.s["integration_ms"],
								 self.s["wavelength_nm"], self.spectrum, rec)

	def record_to(self, exp):
		"""Write into exp's `lightmeter` stream (made if missing); None = display only."""
		self.exp = exp
		if exp is None:
			return
		ms = exp.mstreams.get(STREAM) or exp.new_measurementstream(
			STREAM, monitors=["gain", "integration_ms", "light", "wavelength_nm", "spectrum"],
			measurements=["ch0", "ch1", "saturated", "pfd", "lux", "pfd_lux"])
		ms.auto_update_explogs = ms.auto_update_df = ms.auto_update_tables = False
		self.ms = ms

	## -- the thread
	def run(self):
		nxt = time.monotonic()
		stamps = collections.deque(maxlen=20)
		while not self.stop_ev.is_set():
			if self.pending:
				self._configure()
				continue
			if self.paused:
				self.state = "paused"
				self.stop_ev.wait(0.1)
				continue
			now = time.monotonic()
			if nxt > now:
				self.stop_ev.wait(nxt - now)
			nxt = max(nxt + self.s["period_s"], time.monotonic())    ## late slots are skipped
			try:
				r = self.meter.read()
				ch0, ch1, sat = int(r["ch0"]), int(r["ch1"]), bool(r["saturated"])
			except Exception as e:
				self.errors += 1
				self.state = f"error: {e}"[:60]
				log.warning(f"lightmeter read failed: {e}")
				self.stop_ev.wait(0.5)
				continue
			if self.pending:                ## gain/integration changed while this conversion ran:
				continue                    ## its counts belong to the old settings, so drop it
			if self.discard:
				self.discard -= 1
				self.state = "warming up"
				continue
			self.state = "streaming"
			stamps.append(time.monotonic())
			if len(stamps) > 1:
				self.rate = (len(stamps) - 1) / (stamps[-1] - stamps[0])
			self._take(ch0, ch1, sat)
		self.state = "stopped"

	def _configure(self):
		with self.lock:
			gain, integ = self.pending
			self.pending = None
		self.state = "configuring"
		try:
			self.meter.configure(gain, integ)
			self.discard = self.s["discards"]
		except Exception as e:
			self.errors += 1
			self.state = f"configure failed: {e}"[:60]
			self.stop_ev.wait(0.5)

	def _take(self, ch0, ch1, sat):
		s = self.s
		lux = P.lux(ch0, ch1, s["gain"], s["integration_ms"])
		row = {"t": time.time(), "ch0": ch0, "ch1": ch1, "saturated": sat,
			   "pfd": ch0 * self.k, "lux": lux, "pfd_lux": lux * self.ppfd_per_lux}
		self.last = row
		self.buf.append(row)
		while self.buf and row["t"] - self.buf[0]["t"] > s["window_s"]:
			self.buf.popleft()
		if self.ms is not None:
			reading = self.ms(gain=s["gain"], integration_ms=s["integration_ms"], light=s["light"],
							  wavelength_nm=s["wavelength_nm"], spectrum=s["white_spectrum"] or "CIE LED-B3",
							  ch0=ch0, ch1=ch1, saturated=sat, pfd=row["pfd"], lux=lux, pfd_lux=row["pfd_lux"])
			self.exp.logs["results"].append(dict(reading))
			if time.monotonic() - self._saved > s["save_every_s"]:
				self.save()

	def save(self):
		self._saved = time.monotonic()
		if self.exp is not None:
			try:
				self.exp.__save__()
			except Exception as e:
				log.warning(f"lightmeter: save failed: {e}")

	def halt(self, timeout=3):
		self.stop_ev.set()
		self.join(timeout)


## ---------------------------------------------------------------- panel
## Laid out like the pump deck: a one-line header, the plot (takes whatever height is
## left), a row of setting pads (a tap steps to the next value), one readout line, a
## row of action pads, and a one-line log. Fits 80x24; still draws at about 60x12.
GAINS = [16, 1]
INTEGRATIONS = [101, 402, 13.7]
LIGHTS = ["white", "red", "green", "blue", "wavelength"]
DISPLAYS = ["pfd", "ch0", "ch1", "ch1/ch0"]
LED_RGB = {"red": (200, 40, 40), "green": (30, 160, 70), "blue": (40, 90, 220),
		   "white": (180, 180, 170), "wavelength": (150, 90, 200)}


def _colour_of(ratio):
	return "red" if ratio > 0.1 else ("green" if ratio > 0.025 else "blue")


def _series(s):
	key = s.s["display"]
	if key == "ch1/ch0":
		return [r["ch1"] / r["ch0"] if r["ch0"] else 0 for r in s.buf]
	return [r[key] for r in s.buf]


def _plot(s, width, height):
	import plotext as plt
	from prompt_toolkit.formatted_text import ANSI
	rows = list(s.buf)
	if len(rows) < 2 or height < 4:
		return ANSI(" waiting for readings..." if len(rows) < 2 else "")
	t0 = rows[-1]["t"]
	plt.clf()
	plt.plot([r["t"] - t0 for r in rows], _series(s), marker="braille")
	units = {"pfd": "PFD umol/m2/s", "ch0": "ch0 counts", "ch1": "ch1 counts", "ch1/ch0": "ch1/ch0"}
	plt.title(f"{units[s.s['display']]} · {s.s['light']}" + (f" {s.s['wavelength_nm']:g} nm" if s.s["light"] == "wavelength" else ""))
	plt.plotsize(max(20, width), height)
	plt.theme("clear")
	return ANSI(plt.build())


def _readout(s):
	r = s.last
	if not r:
		return " no reading yet"
	parts = [f"ch0 {r['ch0']}", f"ch1 {r['ch1']}", f"PFD {r['pfd']:.4g}"]
	if s.s["light"] == "white":
		ratio = r["pfd"] / r["pfd_lux"] if r["pfd_lux"] else float("nan")
		parts += [f"lux {r['lux']:.1f}", f"PFD(lux) {r['pfd_lux']:.4g}", f"x{ratio:.2f}"]
	if r["ch0"]:
		q = r["ch1"] / r["ch0"]
		parts.append(f"ch1/ch0 {q:.3f} {_colour_of(q)}-like")
	if r["saturated"]:
		parts.append("SATURATED")
	return " " + " · ".join(parts)


def _step(options, current):
	i = options.index(current) if current in options else -1
	return options[(i + 1) % len(options)]


def _panel(s):
	import time as _t
	from prompt_toolkit.application.current import get_app
	from prompt_toolkit.layout.containers import HSplit, VSplit, Window, WindowAlign
	from prompt_toolkit.layout.controls import FormattedTextControl
	from prompt_toolkit.layout.dimension import Dimension
	from core.idioms.deck import Deck, Pad
	from actuators.pumps.pumpdeck import QuietTerminal, _paint, _centred, _scale

	PAD_H = lambda: Dimension(min=1, preferred=2)
	CELL = lambda: Dimension(min=5, preferred=12, weight=1)

	class LivePad(Pad):
		"""A pad whose text and colour follow the meter (as in the pump deck)."""
		def __init__(self, deck, name, text, colour, tap, hold=None):
			self._text_fn, self._colour_fn = text, colour
			super().__init__(deck, name, tap=tap, hold=hold)
			self.window.height, self.window.width = PAD_H(), CELL()

		def _text(self):
			return _centred(str(self.deck.safe(self._text_fn, default="?")).split("\n"), self.window, 2)

		def _style(self):
			if self.pressed:
				return "bg:#e6e6e6 #000000 bold"
			style = self.deck.safe(self._colour_fn, default=_paint((40, 40, 40)))
			return style + (" underline" if get_app().layout.current_window is self.window else "")

	class MeterDeck(Deck):
		def __init__(self):
			super().__init__(title="lux1 light meter", refresh=0.2, log_lines=1, hold_delay=0.4, tick=0.08)

		def echo(self, text, level="info"):
			self.history.append({"t": round(_t.time() - self._t0, 2), "level": level, "text": str(text)})
			del self.history[:-200]

		def run(self):
			with QuietTerminal(self.echo):
				return super().run()

		def pad(self, name, text, colour, tap, hold=None):
			return self._keep(LivePad(self, name, text, colour, tap, hold))

		def _build(self):
			grey, dim = _paint((70, 70, 70), bold=False), _paint((45, 45, 45), bold=False)
			cyc = lambda key, opts: (lambda: s.set(key, _step(opts, s.s[key])))
			settings = [
				self.pad("GAIN", lambda: f"gain\n{s.s['gain']}x", lambda: grey, cyc("gain", GAINS)),
				self.pad("INT", lambda: f"int.\n{s.s['integration_ms']:g} ms", lambda: grey, cyc("integration_ms", INTEGRATIONS)),
				self.pad("LIGHT", lambda: f"light\n{s.s['light']}", lambda: _paint(_scale(LED_RGB[s.s['light']], 0.8)), cyc("light", LIGHTS)),
				self.pad("SHOW", lambda: f"show\n{s.s['display']}", lambda: grey, cyc("display", DISPLAYS)),
				self.pad("NM-", lambda: f"λ −5\n{s.s['wavelength_nm']:g} nm", lambda: grey if s.s["light"] == "wavelength" else dim,
						 lambda: s.set("wavelength_nm", max(300, s.s["wavelength_nm"] - 5)), hold=lambda: s.set("wavelength_nm", max(300, s.s["wavelength_nm"] - 5))),
				self.pad("NM+", lambda: f"λ +5\n{s.s['wavelength_nm']:g} nm", lambda: grey if s.s["light"] == "wavelength" else dim,
						 lambda: s.set("wavelength_nm", min(1100, s.s["wavelength_nm"] + 5)), hold=lambda: s.set("wavelength_nm", min(1100, s.s["wavelength_nm"] + 5))),
			]
			actions = [
				self.pad("PAUSE", lambda: "resume" if s.paused else "pause", lambda: _paint((150, 110, 0)) if s.paused else grey,
						 s.toggle_pause),
				self.pad("MARK", lambda: "mark", lambda: grey if s.exp is not None else dim,
						 lambda: s.exp.note(f"mark: PFD {s.last['pfd']:.4g}") if s.exp is not None and s.last else None),
				self.pad("CLEAR", lambda: "clear plot", lambda: grey, lambda: s.buf.clear()),
				self.pad("Exit", lambda: "exit", lambda: _paint((120, 20, 20)), self._exit),
			]
			holder = []
			plot = Window(FormattedTextControl(lambda: _plot(s, *((holder[0].render_info.window_width, holder[0].render_info.window_height)
														  if holder and holder[0].render_info else (78, 12)))),
						  height=Dimension(min=4, preferred=14, weight=1))
			holder.append(plot)
			header = Window(FormattedTextControl(self._header_text), height=1, style="class:header")
			reading = Window(FormattedTextControl(lambda: self.safe(lambda: _readout(s), default=" ?")), height=1, style="#d8d8d8")
			log_line = Window(FormattedTextControl(self._log_text), height=1)
			root = HSplit([header, plot, VSplit([p.window for p in settings], padding=1), reading,
						   VSplit([p.window for p in actions], padding=1), log_line])
			return root, [[p.window for p in settings], [p.window for p in actions]]

		def _header_text(self):
			rec = s.exp.name if s.exp is not None else "not recording"
			cfg = getattr(s.meter, "config", {}) or {}
			return (f" lux1 {cfg.get('chip', '')} · {s.state} · {s.rate:.1f} Hz · errors {s.errors} · {rec}"
					f" · q exits {_t.strftime('%H:%M:%S')}")

	return MeterDeck()


## ---------------------------------------------------------------- entry points
def _begin():
	global _sampler
	meter = _meter or connect()
	if _sampler is None or not _sampler.is_alive():
		_sampler = Sampler(meter, _settings())
		_sampler.record_to(Experiment.current)
		_sampler.start()
	return _sampler


def start():
	"""Connect, sample and open the panel. Blocks until the panel is closed (q)."""
	s = _begin()
	d = _panel(s)
	try:
		d.run()                                  ## prints go to the panel's log line
	finally:
		_finish()


def stream(seconds):
	"""Sample (and record, if an experiment is open) for `seconds`, without the panel."""
	s = _begin()
	try:
		time.sleep(seconds)
	finally:
		_finish()
	return s


def _finish():
	global _sampler
	s = _sampler
	if s is None:
		return
	s.halt()
	if s.exp is not None:
		try:
			s.exp.logs.update(ScopeAssembly.current.get_config())
		except Exception as e:
			log.warning(f"lightmeter: get_config failed: {e}")
		s.save()
	_sampler = None


def stop():
	"""Stop sampling; close the experiment only if create_exp() made it."""
	global _own_exp
	_finish()
	if _own_exp is not None and Experiment.current is _own_exp:
		_own_exp.close()
	_own_exp = None
