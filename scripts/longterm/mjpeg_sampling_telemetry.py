# +----------------------------------------------------------------------------+
# | Author    : Yatharth Bhasin (yatharth1997+ts@gmail.com)                    |
# | Date      : December 2026                                                  |
# | Copyright (c) 2026 Yatharth Bhasin                                         |
# | License-Identifier: MIT                                                    |
# +----------------------------------------------------------------------------+
"""
AI Generated (Claude, Anthropic), 2026-12-02 -- an alternative to
mjpeg_sampling.py that runs without the scope's light, beacon or T&H sensor
(each is used if the scope has it), and records telemetry. Written for Mjet
(Jetson + Alvium) as a 12 h recording + transmission rehearsal; runs on any
scope whose camera has the rpi_hq_picam2 interface.

Every sampling period: record one chunk (vid_mjpeg_tpts), check it, then move
it to the file server in the background (rclone, exp.sync_file). Meanwhile, a
1 Hz telemetry thread writes telemetry.csv into the experiment folder.

    create_exp()      # new experiment; edit exp.attribs before starting
    start_acq()       # first chunk now, then one every sampling period
    status()          # chunks, drops, transfers, disk
    stop_acq()        # stop early (or wait: cleanup runs after the last chunk)
    exp.close()

Files in the experiment folder:
  <time>__chunk_<n>.mjpeg/.tpts/.frames.csv   moved to the file server after checking
  telemetry.csv     1 Hz: state, chunk, file size, camera frames/drops, CPU,
                    load, RAM, SSD free, temperatures, clocks, power, network,
                    transfer backlog
  transfers.csv     one row per file moved: bytes, seconds, MB/s, ok
Measurement streams: "acq" (one reading per chunk: frames, id gaps, drops,
fps), "transfer" (one per chunk: MB, seconds, ok).
"""

import csv
import datetime
import glob
import os
import queue
import threading
import time
from datetime import timedelta

from rich import print
from rich.panel import Panel
from rich.pretty import Pretty

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly

__description__ = \
"""Long term periodic MJPEG sampling with telemetry and background transmission;
light, beacon and T&H are optional.

create_exp() -> start_acq() -> (status()) -> exp.close()"""

global exp, scope
exp = None
scope = None


def create_exp(name="sampled_longterm_dummy"):
	global exp
	exp = Experiment.Construct([name])
	exp.new_measurementstream("acq", monitors=["acq"])
	exp.new_measurementstream("transfer", monitors=["transfer"])

	exp.attribs["sampling_period_hours"] = 0.5
	exp.attribs["sampling_hours"] = 12
	exp.attribs["chunk_size_sec"] = 60
	exp.attribs["camera_mode"] = "vid_mjpeg_tpts"
	exp.attribs["fps"] = 25.0
	exp.attribs["size"] = [3072, 3072]
	exp.attribs["quality"] = 95
	exp.attribs["exposure_us"] = 18000
	exp.attribs["analogue_gain"] = 1.0
	exp.attribs["light"] = None              # e.g. (0.5, 0, 0) on a scope with scope.lit
	exp.attribs["beacon_stabilization_delay_s"] = 1
	exp.attribs["sync_files"] = True         # move each chunk to the file server
	exp.attribs["telemetry_period_s"] = 1.0
	exp.attribs["tandh_sampling_period_minutes"] = 5   # every T&H/temperature sensor the scope has
	## AI Generated (2026-12-04): a Vimba X Viewer settings file (XML). When set, the
	## camera is configured from it (fps, size, exposure, gain above are then read
	## back from the camera, not written) and every value is checked after loading.
	exp.attribs["camera_settings_file"] = None
	exp.attribs["sensor_layout"] = {}        # e.g. {"tandh_1": "inside", "temp_mcp": "outside"}
	exp.attribs["fixed_start"] = True        # chunks start every period exactly, not period + chunk
	print(Panel(Pretty(exp.attribs), title="Experiment attributes (edit before start_acq())"))


# --------------------------------------------------------------- telemetry --

_state = {"chunk": -1, "file": "", "recording": False, "backlog": 0, "chunks": [],
		  "transfers": []}
_stop = threading.Event()
_threads = []
## AI Generated (2026-12-04): the runs started in this CLI session. Kept across a
## second exec() of this script (the CLI's namespace is reused), so start_acq() can
## stop an earlier run's threads. Each run's telemetry and transfer threads get their
## own stop event and queue as arguments: before this, a second start_acq() in the
## same session left the first run's transfer worker reading the new queue (it looked
## the global up on every loop) and moving the new run's chunks into the old run's
## folder on the file server (2026-12-04, eids 93db4d59c6 / 02f9ce89da).
_runs = globals().get("_runs", [])


def _read(path):
	try:
		with open(path) as f:
			return f.read().strip()
	except Exception:
		return ""


def _thermal_zones():
	zones = []
	for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
		name = _read(z + "/type").replace("-thermal", "").replace(" ", "_")
		if name:
			zones.append((name, z + "/temp"))
	return zones


def _power_inputs():
	"""Jetson INA3221 rails (in*_label + curr/in): {label: (mV path, mA path)}."""
	rails = {}
	for lab in glob.glob("/sys/bus/i2c/drivers/ina3221/*/hwmon/hwmon*/in*_label"):
		d, n = os.path.dirname(lab), os.path.basename(lab).split("_")[0][2:]
		v, c = f"{d}/in{n}_input", f"{d}/curr{n}_input"
		if os.path.exists(v) and os.path.exists(c):
			rails[_read(lab).replace(" ", "_")] = (v, c)
	return rails


def _cpu_times():
	parts = _read("/proc/stat").split("\n")[0].split()[1:]
	vals = [int(x) for x in parts]
	idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
	return sum(vals), idle


def _meminfo(key):
	for line in _read("/proc/meminfo").split("\n"):
		if line.startswith(key):
			return int(line.split()[1])
	return 0


def _net_tx():
	tot = 0
	for line in _read("/proc/net/dev").split("\n")[2:]:
		if ":" in line:
			name, rest = line.split(":", 1)
			if name.strip() != "lo":
				tot += int(rest.split()[8])
	return tot


def _telemetry(exp_, scope_, period, stop=None):
	stop = stop or _stop
	zones, rails = _thermal_zones(), _power_inputs()
	path = exp_.newfile("telemetry.csv", abspath=False)
	cols = (["wall", "state", "chunk", "file_bytes", "cam_frames", "cam_dropped", "cam_incomplete",
			 "cpu_pct", "load1", "mem_avail_mb", "ssd_free_gb", "cpu_mhz", "tx_MBps", "backlog"]
			+ [f"t_{n}" for n, _ in zones] + [f"p_{r}_mw" for r in rails])
	last_cpu, last_tx, last_t = _cpu_times(), _net_tx(), time.monotonic()
	with open(path, "w", newline="") as f:
		w = csv.writer(f)
		w.writerow(cols)
		while not stop.wait(period):
			try:
				cam = scope_.cam.cam
				tot, idle = _cpu_times()
				dt_tot, dt_idle = tot - last_cpu[0], idle - last_cpu[1]
				last_cpu = (tot, idle)
				tx, now = _net_tx(), time.monotonic()
				tx_rate = (tx - last_tx) / 1e6 / max(now - last_t, 1e-6)
				last_tx, last_t = tx, now
				name = _state["file"]
				try:
					fb = os.path.getsize(name) if name and _state["recording"] else ""
				except OSError:
					fb = ""
				st = os.statvfs(os.getcwd())
				row = [round(time.time(), 3), "rec" if _state["recording"] else "idle", _state["chunk"], fb,
					   getattr(cam, "frames", ""), getattr(cam, "dropped", ""), getattr(cam, "incomplete", ""),
					   round(100 * (1 - dt_idle / dt_tot), 1) if dt_tot else "",
					   os.getloadavg()[0], _meminfo("MemAvailable:") // 1024,
					   round(st.f_bavail * st.f_frsize / 1e9, 1),
					   int(_read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq") or 0) // 1000,
					   round(tx_rate, 2), _state["backlog"]]
				row += [round(int(_read(p) or 0) / 1000, 1) for _, p in zones]
				row += [round(int(_read(v) or 0) * int(_read(c) or 0) / 1000) for v, c in rails.values()]
				w.writerow(row)
				f.flush()
			except Exception as e:
				print(f"[red]telemetry: {type(e).__name__}: {e}")


# --------------------------------------------------------------- transfers --

_tq = queue.Queue()


def _transfer_worker(exp_, q=None):
	q = q or _tq
	path = exp_.newfile("transfers.csv", abspath=False)
	with open(path, "w", newline="") as f:
		w = csv.writer(f)
		w.writerow(["wall", "chunk", "file", "bytes", "seconds", "MBps", "ok"])
		while True:
			item = q.get()
			if item is None:
				return
			chunk, files = item
			t_chunk, mb_chunk, ok_chunk = time.monotonic(), 0.0, True
			for name in files:
				size = os.path.getsize(name) if os.path.exists(name) else 0
				t = time.monotonic()
				res = exp_.sync_file(name, remove_source=True)
				dt = time.monotonic() - t
				ok = res is not None and not os.path.exists(name)
				ok_chunk &= ok
				mb_chunk += size / 1e6
				w.writerow([round(time.time(), 3), chunk, name, size, round(dt, 2),
							round(size / 1e6 / dt, 1) if dt else "", ok])
				f.flush()
			dt_chunk = time.monotonic() - t_chunk
			_state["backlog"] = q.qsize()
			_state["transfers"].append({"chunk": chunk, "MB": round(mb_chunk, 1),
										"seconds": round(dt_chunk, 1), "ok": ok_chunk})
			exp_.mstreams["transfer"](transfer=f"chunk_{chunk}", MB=round(mb_chunk, 1),
									   seconds=round(dt_chunk, 1), ok=ok_chunk)
			if not ok_chunk:
				exp_.note(f"chunk {chunk}: transfer failed, files kept locally")


# ------------------------------------------------------------- acquisition --

def _check_chunk(name):
	"""Frames, id gaps and fps from the chunk's own .frames.csv / .tpts."""
	stem = os.path.splitext(name)[0]
	try:
		ids = [int(l.split(",")[0]) for l in open(stem + ".frames.csv").read().split("\n")[1:] if l]
		tpts = [float(x) for x in open(stem + ".tpts").read().split("\n")[1:] if x]
	except OSError:
		return {"frames": 0, "id_gaps": None, "fps": None, "MB": 0}
	return {"frames": len(ids), "id_gaps": sum(b - a - 1 for a, b in zip(ids, ids[1:])),
			"fps": round((len(tpts) - 1) / (tpts[-1] / 1000), 2) if len(tpts) > 1 and tpts[-1] else None,
			"MB": round(os.path.getsize(name) / 1e6, 1) if os.path.exists(name) else 0}


def _configure_camera():
	a = exp.attribs
	cam = scope.cam
	cam.options["quality"] = a["quality"]
	if a.get("camera_settings_file"):
		cam.options["settings_file"] = os.path.expanduser(a["camera_settings_file"])
	else:
		cam.options["settings_file"] = None
		cam.config["main"]["size"] = tuple(a["size"])
		cam.controls["FrameRate"] = a["fps"]
		cam.controls["ExposureTime"] = a["exposure_us"]
		cam.controls["AnalogueGain"] = a["analogue_gain"]
	cam.open()
	cam.configure()
	rb = cam.config.get("readback")
	if rb:
		if a.get("camera_settings_file"):
			## what the camera does, not what was asked: used for the expected frame count
			a["fps"] = rb["frame_rate"]
			a["size"] = [rb["width"], rb["height"]]
			a["exposure_us"] = rb["exposure_us"]
			a["analogue_gain"] = round(10 ** (rb["gain_db"] / 20), 4)
		exp.log_event("camera_settings", attribs={k: v for k, v in rb.items() if k != "settings"})
		show = {k: v for k, v in rb.items() if k != "settings"}
		print(Panel(Pretty(show), title="camera settings (read back)"))
		if rb.get("settings_file_mismatches"):
			exp.note(f"camera settings file: values that did not take: {rb['settings_file_mismatches']}")
			print(Panel(f"[red]Settings that did not take: {rb['settings_file_mismatches']}",
						title="camera settings file"))


def capture():
	"""One chunk: optional light/beacon, record, check, queue the transfer."""
	global scope
	exp_ = Experiment.current
	scope = ScopeAssembly.current
	a = exp_.attribs
	n = _state["chunk"] + 1
	_state["chunk"] = n
	stamp = datetime.datetime.now().strftime("%Y_%m_%d__%H_%M_%S")
	name = exp_.newfile(f"{stamp}__{time.time_ns()}__chunk_{n}.mjpeg", abspath=False)
	if hasattr(scope, "beacon"):
		scope.beacon.on()
		time.sleep(a["beacon_stabilization_delay_s"])
	if a.get("light") and hasattr(scope, "lit"):
		scope.lit.setVs(*a["light"])
	_state["file"], _state["recording"] = name, True
	cam = scope.cam.cam
	d0, i0 = getattr(cam, "dropped", 0), getattr(cam, "incomplete", 0)
	try:
		if not scope.cam.is_open():
			_configure_camera()
		ok = scope.cam.read(a["camera_mode"], name, tsec=a["chunk_size_sec"],
							show_preview=False, quality=a["quality"])
	finally:
		_state["recording"] = False
		if hasattr(scope, "beacon"):
			scope.beacon.off()
	chk = _check_chunk(name)
	chk.update(chunk=n, ok=ok, dropped=getattr(cam, "dropped", 0),
			   incomplete=getattr(cam, "incomplete", 0) - i0,
			   expected=int(a["fps"] * a["chunk_size_sec"]))
	_state["chunks"].append(chk)
	exp_.mstreams["acq"](acq=name, **{k: v for k, v in chk.items() if k != "ok"})
	if chk["id_gaps"] or chk["dropped"] or chk["incomplete"]:
		exp_.note(f"chunk {n}: {chk['id_gaps']} id gaps, {chk['dropped']} dropped, "
				  f"{chk['incomplete']} incomplete")
	print(Panel(Pretty(chk), title=f"chunk {n}"))
	if hasattr(scope, "pumpset"):
		try:
			exp_.log_event("pump_state", attribs={"chunk": n, "state": scope.pumpset.state()})
		except Exception as e:
			exp_.note(f"chunk {n}: pump state unreadable: {type(e).__name__}: {e}")
	if a["sync_files"]:
		stem = os.path.splitext(name)[0]
		_tq.put((n, [name, stem + ".tpts", stem + ".frames.csv"]))
		_state["backlog"] = _tq.qsize()


def _sensor_readers():
	"""{name: callable returning {sensor: {"temp", "humidity"}}} for what the scope has:
	its own T&H sensor, and a sensor array board's sensorset (all sensors at once)."""
	readers = {}
	if hasattr(scope, "tandh"):
		readers["tandh"] = lambda: {"tandh": scope.tandh.read()}
	if hasattr(scope, "sensorset"):
		readers["sensorset"] = lambda: scope.sensorset.read_all()
	return readers


def _num(x):
	return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def record_sensor():
	"""Every temperature/T&H sensor the scope has, one stream per sensor. A failed or
	missing reading writes no row and is counted in the sensor_read_failed event."""
	exp_ = Experiment.current
	for board, read in _sensor_readers().items():
		try:
			reply = read()
		except Exception as e:
			exp_.log_event("sensor_read_failed", attribs={"board": board, "error": f"{type(e).__name__}: {e}"})
			continue
		for name, v in (reply or {}).items():
			v = v if isinstance(v, dict) else {}
			temp, hum = _num(v.get("temp")), _num(v.get("humidity"))
			if temp is None:
				continue
			if name not in exp_.mstreams:
				exp_.new_measurementstream(name, measurements=["temp", "humidity"])
			exp_.mstreams[name](temp=temp, humidity=hum)


_capturing = threading.Lock()


def _capture_job():
	"""Scheduled entry: run capture() in its own thread, so the schedule counts each
	period from the chunk's start (the job returns at once). Skips a slot if the
	previous chunk is still recording."""
	if not _capturing.acquire(blocking=False):
		Experiment.current.note("chunk skipped: the previous one is still recording")
		return

	def run():
		try:
			capture()
		finally:
			_capturing.release()
	threading.Thread(target=run, daemon=True, name="capture").start()


def _stop_earlier_runs():
	"""Stop the telemetry and transfer threads of runs started earlier in this CLI
	session; queued transfers still finish, into their own run's folder."""
	for run in list(_runs):
		alive = [t for t in run["threads"] if t.is_alive()]
		if alive:
			print(f"[yellow]Stopping the threads of an earlier run ({run['eid']}): "
				  f"{[t.name for t in alive]}")
			run["stop"].set()
			run["q"].put(None)
			for t in alive:
				t.join(timeout=600)
		_runs.remove(run)


def start_acq():
	global exp, scope, _tq, _stop, _threads
	exp = Experiment.current
	scope = ScopeAssembly.current
	a = exp.attribs
	_stop_earlier_runs()
	## this run's own queue, stop event and counters
	_tq, _stop, _threads = queue.Queue(), threading.Event(), []
	_state.update(chunk=-1, file="", recording=False, backlog=0, chunks=[], transfers=[])
	_runs.append({"eid": getattr(exp, "eid", exp.name), "q": _tq, "stop": _stop, "threads": _threads})
	_configure_camera()
	t = threading.Thread(target=_telemetry, args=(exp, scope, a["telemetry_period_s"], _stop),
						 daemon=True, name="telemetry")
	t.start()
	_threads.append(t)
	if a["sync_files"]:
		t = threading.Thread(target=_transfer_worker, args=(exp, _tq), daemon=True, name="transfers")
		t.start()
		_threads.append(t)
	exp.schedule.clear()
	if _sensor_readers():
		record_sensor()
		exp.schedule.every(a["tandh_sampling_period_minutes"]).minutes.until(
			timedelta(hours=a["sampling_hours"])).do(record_sensor)
	if hasattr(scope, "pumpset"):
		try:
			exp.log_event("pump_state", attribs={"chunk": None, "state": scope.pumpset.state()})
		except Exception as e:
			exp.note(f"pump state unreadable at start: {type(e).__name__}: {e}")
	capture()
	exp.schedule.every(a["sampling_period_hours"]).hours.until(
		timedelta(hours=a["sampling_hours"])).do(_capture_job if a.get("fixed_start", True) else capture)
	exp.schedule.every(a["sampling_hours"] + a["sampling_period_hours"]).hours.until(
		timedelta(hours=a["sampling_hours"] + 2)).do(cleanup)
	exp.note(f"Sampling started: {a['chunk_size_sec']} s every {a['sampling_period_hours']} h "
			 f"for {a['sampling_hours']} h at {a['fps']} fps, {a['size']}")


def status():
	ch, tr = _state["chunks"], _state["transfers"]
	st = os.statvfs(os.getcwd())
	s = {"chunks": len(ch), "frames": sum(c["frames"] for c in ch),
		 "expected": sum(c["expected"] for c in ch),
		 "id_gaps": sum(c["id_gaps"] or 0 for c in ch), "dropped": sum(c["dropped"] for c in ch),
		 "incomplete": sum(c["incomplete"] for c in ch),
		 "transferred": f"{sum(1 for t in tr if t['ok'])}/{len(tr)} ok, "
						f"{sum(t['MB'] for t in tr):.0f} MB",
		 "backlog": _tq.qsize(), "ssd_free_gb": round(st.f_bavail * st.f_frsize / 1e9, 1),
		 "last_chunk": ch[-1] if ch else None}
	print(Panel(Pretty(s), title="status"))
	return s


def stop_acq():
	"""Stop scheduling; finish queued transfers; stop telemetry."""
	exp_ = Experiment.current
	exp_.schedule.clear()
	_tq.put(None)
	for t in _threads:
		if t.name == "transfers":
			t.join()
	_stop.set()
	exp_.note("Sampling stopped.")
	status()


def cleanup():
	"""Runs after the last chunk (scheduled): stop, save, sync the folder. Does
	NOT close (see mjpeg_sampling.cleanup); type exp.close() afterwards."""
	exp_ = Experiment.current
	exp_.schedule.clear()
	exp_.schedule.end_thread = True
	stop_acq()
	exp_.logs.update(ScopeAssembly.current.get_config())
	exp_.__save__()
	if exp_.attribs["sync_files"]:
		exp_.sync_dir()
	print(Panel("[yellow]Done: data moved, schedule stopped. The experiment is still OPEN; "
				"type [bold]exp.close()[/bold].", title="cleanup"))


if __name__ == "__main__":
	print(__description__)
