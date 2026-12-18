"""
Mfield start-up: the field unit's touchscreen set-up.

- logs in MFIELD_USER (declared under Users: in the config)
- checks the display runs at its highest mode
- beacon pulses continuously
- white LED (Thorlabs W7E) set to MFIELD_LIGHT_V
- Esc, 1: white LED on/off
- Esc, 2: camera preview on/off (runs until stopped, auto exposure,
          sized to the display)

Run from config.startup_scripts on Mfield only.

AI Generated (Claude, Anthropic), 2026-12-18.
"""
__description__ = "Mfield start-up: display check, beacon pulse, white LED, Esc-1 light / Esc-2 preview."

import glob
import os
import re
import subprocess

MFIELD_USER = "YB"
MFIELD_PICO = "picof"
MFIELD_LIGHT_V = 0.5          # white channel setV(), volts (0 to 3.3)
MFIELD_BEACON_PERIOD_MS = 1000

_mfield_preview_proc = None


def _mfield_pico():
	return getattr(scope, MFIELD_PICO)


def _mfield_display():
	"""(width, height) of the display's best mode, warning if X runs lower."""
	modes = []
	for f in glob.glob("/sys/class/drm/card*-*/modes"):
		status = os.path.join(os.path.dirname(f), "status")
		if os.path.exists(status) and open(status).read().strip() != "connected":
			continue
		modes += [tuple(map(int, m.split("x"))) for m in open(f).read().split() if "x" in m]
	best = max(modes, key=lambda m: m[0] * m[1]) if modes else (800, 480)

	env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
	try:
		out = subprocess.run(["xrandr", "--current"], capture_output=True, text=True, env=env, timeout=5).stdout
		cur = re.search(r"current (\d+) x (\d+)", out)
		current = (int(cur.group(1)), int(cur.group(2))) if cur else None
	except Exception:
		current = None

	if current and current != best:
		print(f"[yellow]Mfield: display at {current[0]}x{current[1]}, its best mode is {best[0]}x{best[1]}.[/yellow]")
	else:
		print(f"Mfield: display {best[0]}x{best[1]} (best mode).")
	return best


MFIELD_DISPLAY = _mfield_display()


def mfield_beacon_pulse(period_ms=MFIELD_BEACON_PERIOD_MS):
	"""Short beacon flash every period_ms, kept running by a Pico timer."""
	tick = max(period_ms // 10, 10)
	code = ("from machine import Pin, Timer\\n"
			"beacon.off_fn.active(0)\\n"
			"beacon.on_fn.active(0)\\n"
			"_mf_pin = Pin(beacon.pin_no, Pin.OUT)\\n"
			"_mf_k = 0\\n"
			"def _mf_cb(t):\\n"
			"    global _mf_k\\n"
			"    _mf_k = (_mf_k + 1) % 10\\n"
			"    _mf_pin.value(_mf_k == 0)\\n"
			"try:\\n"
			"    _mf_timer.deinit()\\n"
			"except NameError:\\n"
			"    pass\\n"
			f"_mf_timer = Timer(period={tick}, mode=Timer.PERIODIC, callback=_mf_cb)")
	_mfield_pico()(f'exec("{code}")')


def mfield_light(volts=None):
	"""Toggle the white LED between off and MFIELD_LIGHT_V, or set volts."""
	pico = _mfield_pico()
	if volts is None:
		volts = 0 if pico("white.duty") else MFIELD_LIGHT_V
	pico(f"white.setV({volts})")
	print(f"white LED: {volts} V" if volts else "white LED: off")


def mfield_preview():
	"""Toggle a camera preview that runs until stopped: camera defaults
	(auto exposure and white balance), window sized to the display."""
	global _mfield_preview_proc
	if _mfield_preview_proc and _mfield_preview_proc.poll() is None:
		_mfield_preview_proc.terminate()
		_mfield_preview_proc.wait(timeout=5)
		_mfield_preview_proc = None
		print("preview: stopped")
		return
	w, h = MFIELD_DISPLAY
	program = scope.cam.config.get("program_name", "libcamera")
	cmd = [f"{program}-vid", "-t", "0", "-f",
		   "--viewfinder-width", str(w), "--viewfinder-height", str(h)]
	env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
	_mfield_preview_proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL,
											stderr=subprocess.DEVNULL)
	print(f"preview: running at {w}x{h} (Esc, 2 to stop)")


def _mfield_bind(keys, code, description):
	try:
		from core.utilities import keyboard_shortcuts
		keyboard_shortcuts.register(keys, code, description=description, source="mfield")
	except ImportError:  # main has no keyboard_shortcuts module
		import readline
		seq = keys.replace("esc", "\\e").replace(" ", "")
		readline.parse_and_bind(f'"{seq}": "{code}\\n"')


from core.bookkeeping.user import User
User.login(MFIELD_USER)
_mfield_bind("esc 1", "mfield_light()", "White LED on/off")
_mfield_bind("esc 2", "mfield_preview()", "Camera preview on/off")
try:
	mfield_beacon_pulse()
	mfield_light(MFIELD_LIGHT_V)
except Exception as e:  # no Pico (unplugged or busy): start anyway, without light or beacon
	print(f"[red]Mfield: Pico '{MFIELD_PICO}' not reachable, light and beacon not set: {e}[/red]")
print("Mfield: Esc, 1 = light on/off   Esc, 2 = preview on/off")
