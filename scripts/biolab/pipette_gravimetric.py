## AI generated (Claude), 2026-12 -- from the script-exp-legacy template.
## Gravimetric calibration of a pipette set (ISO 8655-6), run by its plan:
## pipette_gravimetric_calibration.md, a local protocol next to this script
## (not in the protocols repo yet). Each run keeps a copy of it.
## Transitional: dev uses CalibrationExperiment, machine notes and field
## units; on main these fall back to Experiment, logged notes and bare fields.

import functools
import hashlib
import math
import os
import re
import statistics
import subprocess
import threading
import logging as log
from datetime import datetime, timedelta

import yaml
from rich import print
from rich.markdown import Markdown
from rich.panel import Panel
from rich.pretty import Pretty
from rich.rule import Rule
from rich.table import Table

from expframework.experiment import Experiment
## The framework's own protocol parser (the same helpers on main and dev), so
## the plan is read exactly as expframework.protocol.Protocol reads it.
from expframework.protocol import (_split_frontmatter, _split_sections,
								   _split_macro_steps, _split_substeps, _python_blocks)
from hive.assembly import ScopeAssembly

try:
	from expframework.calibration import CalibrationExperiment   # dev
except ImportError:                                                # main
	CalibrationExperiment = None

try:
	from expframework.script import Script                         # dev
except ImportError:
	class Script:
		describe = staticmethod(lambda text: None)
		setup = start = cleanup = unstructured = staticmethod(lambda f: f)


__description__ = """Gravimetric calibration of four pipettes (ISO 8655-6), walked from its plan.

run_plan()  opens the run and walks the plan; run it again to resume after a stop.
Steps: conditions("start") -> balance() -> calibrate("P2" ... "P1000") ->
conditions("end"); verdicts()  ->  close_exp() by hand.
Plan: pipette_gravimetric_calibration.md, next to this script.
"""
Script.describe(__description__)

PLAN_NAME = "pipette_gravimetric_calibration.md"   # local protocol, next to this script

def _script_dir():
	"""The folder this script was loaded from. ScriptEngine.run() puts the
	script's absolute path in its payload just before exec(), on main and dev;
	exec() into the shell's globals gives the script no __file__ of its own."""
	try:
		from expframework.scriptengine import ScriptEngine
		for path in reversed(ScriptEngine.payload):
			if os.path.basename(path) == "pipette_gravimetric.py":
				return os.path.dirname(path)
	except Exception:
		pass
	import expframework.experiment as _e                           # <repo>/expframework/
	return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(_e.__file__))),
						"scripts", "biolab")

PLAN_DIR = _script_dir()
RHO_WEIGHTS = 8000.0     # kg/m3, balance reference weights (ISO 8655-6)
TYPO_GUARD = 0.20        # a delivery this far from the expected mass must be typed twice


## ---- helpers (template) ------------------------------------------------------

def pico_call(fn, what, *args, timeout_s=10):
	"""Pico calls have no serial timeout: never let one block the shell."""
	result = {}
	def target():
		try:
			result["value"] = fn(*args)
		except Exception as e:
			result["error"] = e
	t = threading.Thread(target=target, daemon=True, name=f"pico:{what}")
	t.start()
	t.join(timeout_s)
	if t.is_alive() or "error" in result:
		log.error(f"Pico call failed or timed out: {what}")
		return None
	return result.get("value")


BEACON = {"start": "on", "standby": "blink", "end": "off"}

def beacon(state):
	"""start = on (weighing), standby = blink (run open), end = off (no run)."""
	b = getattr(ScopeAssembly.current, "beacon", None)
	if b is not None:
		pico_call(getattr(b, BEACON[state]), f"beacon {state}")


def describe_fields(ms, **meta):
	"""dev: units into the stream's descriptors. main: nothing."""
	if not hasattr(ms, "descriptors"):
		return
	for key, m in meta.items():
		getattr(ms, f"add_{ms.descriptors[key]['modality']}")(key, **m)


def machine_note(text):
	"""Notes written by this script are machine notes, never user notes."""
	exp = Experiment.current
	if hasattr(exp, "machine_note"):
		return exp.machine_note(text)
	from core.permaconfig.sharing import Share
	exp.log("machine_note", attribs={"note": text, "by": Share.scopeid})
	exp.__save__()
	return Panel(text, title=f"Machine note ({Share.scopeid})", style="yellow")


def record_session(exp):
	"""dev: shell history (and git if exp.params["git_tracking"]). main: nothing."""
	history = globals().get("enable_history_logging")
	if history:
		history()
	if exp.params.get("git_tracking") and hasattr(exp, "enable_git_tracking"):
		from expframework.expgit import ExpGit
		exp.enable_git_tracking(exclude=[*ExpGit.exclude, *exp.params.get("git_exclude", [])])


## ---- the plan: read, checked, enforced ---------------------------------------

class PlanStop(Exception):
	"""A step whose conditions are not met. The walk stops there; run_plan()
	resumes at the same step once it is fixed."""

_WALKING = False

def plan_step(fn):
	"""Inside run_plan() a refusal stops the walk. Called by hand, it prints
	the refusal and records it, without a traceback."""
	@functools.wraps(fn)
	def wrapper(*args, **kwargs):
		try:
			return fn(*args, **kwargs)
		except PlanStop as stop:
			if _WALKING:
				raise
			print(Panel(str(stop), title=f"{fn.__name__}: refused by the plan", style="red"))
			if Experiment.current is not None:
				print(machine_note(f"{fn.__name__} refused: {stop}"))
				beacon("standby")
	return wrapper


def find_plan(path=None):
	"""The local protocol next to this script, unless a path is given."""
	path = os.path.expanduser(path) if path else os.path.join(PLAN_DIR, PLAN_NAME)
	if not os.path.isfile(path):
		raise PlanStop(f"Plan not found: {path}. Pass run_plan(plan_path=...).")
	return os.path.abspath(path)


def _git_provenance(path):
	"""Commit of the plan file and whether it has uncommitted edits (best effort)."""
	folder, name = os.path.split(path)
	try:
		run = lambda *a: subprocess.run(["git", "-C", folder, *a], capture_output=True,
										text=True, timeout=5).stdout.strip()
		return {"commit": run("log", "-1", "--format=%H", "--", name) or None,
				"uncommitted": bool(run("status", "--porcelain", "--", name))}
	except Exception:
		return {"commit": None, "uncommitted": None}


def read_plan(path):
	"""The plan file -> its hash, standard (the yaml block) and steps."""
	with open(path, encoding="utf-8") as f:
		text = f.read()
	match = re.match(r"\s*---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
	meta = (yaml.safe_load(match.group(1)) if match else None) or {}
	_, body = _split_frontmatter(text)
	title, sections = _split_sections(body)
	fences = re.findall(r"```yaml\n(.*?)```", sections.get("Requirements", ""), re.DOTALL)
	if len(fences) != 1:
		raise PlanStop("The plan's Requirements must hold exactly one ```yaml standard block.")
	std = yaml.safe_load(fences[0])
	for key in ("standard", "replicates", "prewet", "fractions", "room", "pressure_hpa",
				"pct_cap", "z_check", "pipettes"):
		if key not in std:
			raise PlanStop(f"The plan's standard has no '{key}'.")
	for pid, row in std["pipettes"].items():
		if len(row) != 5 or not all(isinstance(x, (int, float)) for x in row):
			raise PlanStop(f"Pipette {pid}: need [nominal, lowest, MPE systematic, MPE SD, balance d].")
	steps = []
	for mtitle, mbody in _split_macro_steps(sections.get("Steps", "")):
		steps.append((mtitle, _split_substeps(mbody) or [(mbody, _python_blocks(mbody))]))
	return {"path": path, "sha256": hashlib.sha256(text.encode()).hexdigest(), "meta": meta,
			"title": title, "standard": std, "steps": steps}


def _plan():
	"""The plan this run started with, re-read at every step: if the file has
	changed since, nothing more runs in this run."""
	exp = _exp()
	plan = read_plan(exp.params["plan_path"])
	if plan["sha256"] != exp.params["plan_sha256"]:
		raise PlanStop(f"The plan changed after this run began ({exp.params['plan_sha256'][:12]} -> "
					   f"{plan['sha256'][:12]}). Close this run and start a new one.")
	return plan


def _exp():
	exp = Experiment.current
	if exp is None:
		raise PlanStop("No run is open: run_plan() opens one.")
	if "plan_sha256" not in exp.params:
		raise PlanStop(f"The open run is not a pipette calibration: {exp.name}. Close it first.")
	return exp


def _need(*keys):
	missing = [k for k in keys if not _exp().params.get(k)]
	if missing:
		raise PlanStop(f"Do these plan steps first: {', '.join(missing)}.")


## ---- physics: Z (ISO 8655-6) -------------------------------------------------

def water_density(t):
	"""Air-free pure water, kg/m3 (Tanaka et al. 2001)."""
	a1, a2, a3, a4, a5 = -3.983035, 301.797, 522528.9, 69.34881, 999.974950
	return a5 * (1 - (t + a1) ** 2 * (t + a2) / (a3 * (t + a4)))

def air_density(t, p_hpa, rh_pct):
	"""kg/m3 (OIML R 111-1, E.3 approximation)."""
	return (0.34848 * p_hpa - 0.009 * rh_pct * math.exp(0.061 * t)) / (273.15 + t)

def z_factor(t_water, p_hpa, rh_pct, t_air=None):
	"""uL/mg: Z = 1/(rhoW - rhoA) * (1 - rhoA/rhoB)."""
	rw = water_density(t_water)
	ra = air_density(t_water if t_air is None else t_air, p_hpa, rh_pct)
	return 1000.0 / (rw - ra) * (1 - ra / RHO_WEIGHTS)

def check_z(std):
	"""The equation must reproduce the plan's Z table at 1013 hPa."""
	bad = {t: (round(z_factor(t, 1013.25, 50), 4), z) for t, z in std["z_check"].items()
		   if abs(z_factor(t, 1013.25, 50) - z) > 0.00011}
	if bad:
		raise PlanStop(f"Z does not reproduce the plan's table (computed, table): {bad}")


## ---- typed input ----------------------------------------------------------------

def _ask(prompt, cast=str, default=None, lo=None, hi=None):
	"""q stops the step (resume with run_plan())."""
	while True:
		hint = f" [{default}]" if default is not None else ""
		raw = input(f"{prompt}{hint}: ").strip()
		if raw.lower() == "q":
			raise PlanStop(f"Stopped by the operator at: {prompt}")
		if raw == "" and default is not None:
			return default
		try:
			value = cast(raw)
		except ValueError:
			print(f"[red]Not a valid {cast.__name__}: {raw!r}[/red]")
			continue
		if cast is str and not value:
			continue
		if (lo is not None and value < lo) or (hi is not None and value > hi):
			print(f"[red]Expected {lo} to {hi}.[/red]")
			continue
		return value


def _ask_clock(prompt):
	"""HH:MM today (yesterday if that is in the future)."""
	while True:
		raw = _ask(prompt)
		try:
			hm = datetime.strptime(raw, "%H:%M").time()
		except ValueError:
			print("[red]Use HH:MM.[/red]")
			continue
		when = datetime.combine(datetime.now().date(), hm)
		return when - timedelta(days=1) if when > datetime.now() else when


## ---- the run -------------------------------------------------------------------

def populate_exp(plan, **overrides):
	"""exp.params holds the plan's identity and standard (read-only for this
	run), and what the operator enters as the steps go."""
	exp = Experiment.current
	for key, value in (exp.logs.get("attribs") or {}).items():
		exp.params.setdefault(key, value)
	defaults = {
		"plan_name": PLAN_NAME,
		"plan_path": plan["path"],
		"plan_sha256": plan["sha256"],
		"plan_git": _git_provenance(plan["path"]),
		"standard": plan["standard"],        # the numbers this run is held to
		"conditions_start": None, "balance": None, "conditions_end": None,
		"calibrated": {},                    # pipette -> serial, tips, verdict, ...
		"plan_progress": [],                 # sub-steps done, e.g. "2.3"
		"series": 0,                         # one per weighed test volume (and per restart)
		"git_tracking": False, "git_exclude": [],
	}
	for key, value in defaults.items():
		exp.params.setdefault(key, value)
	exp.params.update(overrides)
	exp.logs["attribs"] = exp.attribs

	if "pipette_conditions" not in exp.mstreams:
		ms = exp.new_measurementstream("pipette_conditions",
			measurements=["water_c", "air_c", "pressure_hpa", "rh_pct"],
			monitors=["phase", "pressure_source", "equilibration_h"], detections=["within_limits"])
		describe_fields(ms, water_c={"unit": "C"}, air_c={"unit": "C"},
						pressure_hpa={"unit": "hPa"}, rh_pct={"unit": "%"}, equilibration_h={"unit": "h"})
	if "pipette_weighings" not in exp.mstreams:
		ms = exp.new_measurementstream("pipette_weighings",
			measurements=["reading", "mass_mg", "volume_ul"],
			monitors=["pipette", "test_volume_ul", "replicate", "series", "unit", "z"])
		describe_fields(ms, mass_mg={"unit": "mg"}, volume_ul={"unit": "uL"},
						test_volume_ul={"unit": "uL"}, z={"unit": "uL/mg"})
	if "pipette_results" not in exp.mstreams:
		ms = exp.new_measurementstream("pipette_results",
			measurements=["mean_ul", "systematic_ul", "systematic_pct", "sd_ul", "cv_pct"],
			monitors=["pipette", "serial", "tips", "test_volume_ul", "n", "z", "water_c",
					  "mpe_systematic_ul", "mpe_sd_ul", "grade", "series"],
			detections=["passed"])
		describe_fields(ms, mean_ul={"unit": "uL"}, systematic_ul={"unit": "uL"},
						systematic_pct={"unit": "%"}, sd_ul={"unit": "uL"}, cv_pct={"unit": "%"},
						test_volume_ul={"unit": "uL"}, mpe_systematic_ul={"unit": "uL"},
						mpe_sd_ul={"unit": "uL"}, water_c={"unit": "C"}, z={"unit": "uL/mg"})
	exp.__save__()


@Script.setup
def create_exp(*tags, plan_path=None, **overrides):
	"""Open a calibration run bound to one version of the plan."""
	global exp
	if Experiment.current is not None:
		print(Panel(f"A run is open: {Experiment.current.name}\nClose it first: close_exp()", style="red"))
		return Experiment.current
	plan = read_plan(find_plan(plan_path))
	check_z(plan["standard"])
	if CalibrationExperiment is not None:                 # dev: under Experiment.calibration_dir
		from core.permaconfig.sharing import Share
		from core.bookkeeping.user import User
		name = "".join([f"{Share.scopeid}__", f"{User.name()}__", f"{Share.get_date_str()}__",
						f"{Share.get_time_str()}__", *[f"{t}_" for t in ("pipette_gravimetric", *tags)]])
		exp = CalibrationExperiment(name, append_eid=True)
	else:
		exp = Experiment.Construct(["pipette_gravimetric", *tags])
	populate_exp(plan, **overrides)
	try:
		exp.copy_payload([plan["path"]], kind="protocols")   # the plan travels with the run
	except Exception as e:
		log.warning(f"Plan not copied into the run folder: {e}")
	print(machine_note(f"Plan {PLAN_NAME} ({plan['standard']['standard']}), sha256 "
					   f"{plan['sha256'][:12]}, commit {exp.params['plan_git']['commit']}"))
	record_session(exp)
	beacon("standby")
	return exp


def run_plan(plan_path=None):
	"""Walk the plan's steps in order. A step that is refused stops the walk;
	run_plan() again resumes at that step."""
	global _WALKING
	try:
		if Experiment.current is None:
			create_exp(plan_path=plan_path)
		elif "plan_sha256" not in Experiment.current.params and \
				"plan_sha256" in (Experiment.current.logs.get("attribs") or {}):
			## Reopened after a crash (findexp()): expstate.pickle was never
			## written, but the record holds the parameters. Same plan file.
			populate_exp(read_plan(Experiment.current.logs["attribs"]["plan_path"]))
			record_session(Experiment.current)
			print(machine_note("Run reopened; resuming the plan."))
		exp = _exp()
		plan = _plan()
	except PlanStop as stop:
		print(Panel(str(stop), title="run_plan: refused", style="red"))
		return
	progress = exp.params["plan_progress"]
	print(Rule(plan["title"]))
	key, title = None, None
	_WALKING = True
	try:
		for m, (title, substeps) in enumerate(plan["steps"], start=1):
			for s, (raw, code) in enumerate(substeps, start=1):
				key = f"{m}.{s}"
				if key in progress:
					print(f"[dim]done  {key}  {title} ({s}/{len(substeps)})[/dim]")
					continue
				print(Panel(Markdown(raw), title=f"Step {key}: {title}", style="bold white on blue"))
				for source in code:
					exec(source.strip(), globals())
				_plan()                                    # plan unchanged while the step ran
				exp.user_prompt("done", label=f"{PLAN_NAME}: {title} ({s}/{len(substeps)})")
				note = input("Note for this step? [Enter to skip] ").strip()
				if note:
					shown = exp.note(f"[step {key}] {note}")    # typed by a person: a user note
					if shown is not None:
						print(shown)
				progress.append(key)
				exp.log("plan_step_done", attribs={"plan": PLAN_NAME, "step": key, "title": title})
				exp.__save__()
	except (PlanStop, KeyboardInterrupt) as stop:
		reason = str(stop) or "interrupted"
		print(Panel(f"{reason}\n\nFix it, then run_plan(): it resumes at step {key}.",
					title=f"Stopped at step {key}: {title}", style="red"))
		print(machine_note(f"Plan stopped at step {key} ({title}): {reason}"))
		beacon("standby")
		return
	finally:
		_WALKING = False
	print(Panel("Plan finished. Close the run by hand: close_exp()", style="bold black on green"))


## ---- the plan's steps -------------------------------------------------------------

@plan_step
def conditions(phase="start"):
	"""Room and water, checked against the plan's limits. At the start a
	failure stops the plan; at the end it marks the run as not a valid
	calibration."""
	exp, std = _exp(), _plan()["standard"]
	room = std["room"]
	lo, hi = room["temperature_c"]
	if phase not in ("start", "end"):
		raise PlanStop(f"phase is 'start' or 'end', not {phase!r}.")
	key = f"conditions_{phase}"
	if phase == "end":
		_need("conditions_start", "balance")
		if not exp.params["calibrated"]:
			raise PlanStop("No pipette calibrated yet.")
	elif exp.params.get(key):
		print(f"Conditions at the start already recorded: {exp.params[key]}")
		return
	water = _ask("Water temperature (C)", float, lo=0, hi=40)
	air = _ask("Air temperature (C)", float, lo=0, hi=40)
	pressure = _ask("Pressure (hPa), Enter = plan default", float, default="", lo=800, hi=1100)
	source = "plan default" if pressure == "" else "barometer"
	pressure = std["pressure_hpa"] if pressure == "" else pressure
	rh = _ask("Relative humidity (%)", float, lo=0, hi=100)
	problems = [f"{n} at {t} C, outside {lo}-{hi} C" for n, t in (("water", water), ("air", air))
				if not lo <= t <= hi]
	if rh < room["rh_min_pct"]:
		problems.append(f"RH {rh} % is below {room['rh_min_pct']} %")
	eq_h = None
	if phase == "start":
		began = _ask_clock("Equilibration began at (HH:MM)")
		eq_h = round((datetime.now() - began).total_seconds() / 3600, 2)
		if eq_h < room["equilibration_h"]:
			ready = began + timedelta(hours=room["equilibration_h"])
			problems.append(f"equilibrated {eq_h} h of {room['equilibration_h']} h: ready at {ready:%H:%M}")
	record = {"water_c": water, "air_c": air, "pressure_hpa": pressure, "rh_pct": rh,
			  "pressure_source": source,
			  "equilibration_h": eq_h, "within_limits": not problems}
	exp.mstreams["pipette_conditions"](phase=phase, **record)
	if problems and phase == "start":
		raise PlanStop("; ".join(problems))
	exp.params[key] = {**record, "at": datetime.now().isoformat(timespec="seconds")}
	if problems:
		exp.params["valid_calibration"] = False
		print(machine_note("Conditions out of the plan's limits at the end: " + "; ".join(problems)))
	exp.__save__()


@plan_step
def balance():
	"""Model, readability and display unit. Readability decides, per pipette,
	calibration or consistency check (the plan's d, by nominal volume)."""
	exp, std = _exp(), _plan()["standard"]
	_need("conditions_start")
	if exp.params.get("balance"):
		print(f"Balance already recorded: {exp.params['balance']}")
		return
	model = _ask("Balance model")
	d = _ask("Readability d (mg), e.g. 0.01", float, lo=0.0001, hi=10)
	unit = _ask("Display unit, g or mg", str, default="g")
	if unit not in ("g", "mg"):
		raise PlanStop(f"Unit must be g or mg, not {unit!r}.")
	exp.params["balance"] = {"model": model, "d_mg": d, "unit": unit}
	grades = {pid: "calibration" if d <= row[4] + 1e-12 else "consistency check"
			  for pid, row in std["pipettes"].items()}
	exp.params["balance"]["grades"] = grades
	exp.__save__()
	print(machine_note(f"Balance {model}, d = {d} mg: " + ", ".join(f"{p} {g}" for p, g in grades.items())))


def _test_volumes(nominal, lowest, fractions):
	out = []
	for f in fractions:
		v = round(max(nominal * f, lowest), 6)
		if v not in out:
			out.append(v)
	return out


def _weigh(pid, volume, z, std):
	"""Ten deliveries at one volume, typed as cumulative readings. Each
	reading goes to the record as it is typed."""
	exp = _exp()
	unit = exp.params["balance"]["unit"]
	scale = 1000.0 if unit == "g" else 1.0
	expected = volume / z
	exp.params["series"] += 1
	series = exp.params["series"]
	print(Panel(f"{pid} at {volume} uL: expect about {expected:.4f} mg ({expected / scale:.5f} {unit}) "
				f"per delivery.\nSet {volume} uL. Pre-wet {std['prewet']} times to waste. A little water "
				f"in the vessel, shield closed, tare.\nType each reading in {unit}. "
				f"t = re-tared, r = restart this volume, q = stop.", title=f"Series {series}"))
	_ask("Enter when pre-wetted and tared", default="ok")
	masses, last = [], 0.0
	while len(masses) < std["replicates"]:
		raw = input(f"  reading {len(masses) + 1}/{std['replicates']} ({unit}): ").strip().lower()
		if raw == "q":
			raise PlanStop(f"Stopped by the operator during {pid} at {volume} uL.")
		if raw == "t":
			last = 0.0
			print("  re-tared: the next reading counts from zero")
			continue
		if raw == "r":
			exp.params["series"] += 1
			series, masses, last = exp.params["series"], [], 0.0
			print(f"  restart: series {series}. Pre-wet again, tare, Enter.")
			input()
			continue
		try:
			reading = float(raw)
		except ValueError:
			print(f"  [red]not a number: {raw!r}[/red]")
			continue
		mass = (reading - last) * scale
		if mass <= 0:
			print(f"  [red]{reading} is not above the last reading ({last}); t if you re-tared[/red]")
			continue
		off = mass / expected - 1
		if abs(off) > TYPO_GUARD and input(f"  {mass:.4f} mg is {off:+.0%} off the expected; "
										   f"type the reading again to keep it: ").strip() != raw:
			continue
		masses.append(mass)
		last = reading
		exp.mstreams["pipette_weighings"](reading=reading, mass_mg=round(mass, 5),
			volume_ul=round(mass * z, 5), pipette=pid, test_volume_ul=volume,
			replicate=len(masses), series=series, unit=unit, z=round(z, 6))
	return masses, series


def _evaluate(volume, masses, z, mpe_e, mpe_s, pct_cap):
	vols = [m * z for m in masses]
	mean, sd = statistics.fmean(vols), statistics.stdev(vols)
	cap = pct_cap / 100 * volume
	lim_e, lim_s = min(mpe_e, cap), min(mpe_s, cap)
	e = mean - volume
	return {"mean_ul": round(mean, 5), "systematic_ul": round(e, 5),
			"systematic_pct": round(100 * e / volume, 3), "sd_ul": round(sd, 5),
			"cv_pct": round(100 * sd / mean, 3), "mpe_systematic_ul": round(lim_e, 5),
			"mpe_sd_ul": round(lim_s, 5), "n": len(vols),
			"passed": bool(abs(e) <= lim_e and sd <= lim_s),
			"systematic_ok": bool(abs(e) <= lim_e), "sd_ok": bool(sd <= lim_s)}


def _hints(rows):
	"""The plan's 'Reading a failure', applied to one pipette."""
	failed = [r for r in rows if not r["passed"]]
	if not failed:
		return []
	hints = []
	lowest = min(rows, key=lambda r: r["test_volume_ul"])
	if failed == [lowest]:
		hints.append("only the lowest volume fails: seal or O-ring")
	## A constant % offset fails first at nominal (the MPE is a constant uL),
	## so look at the pattern of e %, not at which volumes failed.
	pct = [r["systematic_pct"] for r in rows]
	if (any(not r["systematic_ok"] for r in rows) and (all(p > 0 for p in pct) or all(p < 0 for p in pct))
			and max(map(abs, pct)) <= 2 * min(map(abs, pct))):
		hints.append("the same % offset at every volume: adjustment")
	if any(not r["sd_ok"] for r in rows):
		hints.append("high s: tip fit, piston or technique")
	return hints or ["see the plan's 'Reading a failure'"]


@plan_step
def calibrate(pid, redo=False):
	"""One pipette: identity, water temperature, then every test volume."""
	exp, std = _exp(), _plan()["standard"]
	if pid not in std["pipettes"]:
		raise PlanStop(f"{pid} is not in the plan: {list(std['pipettes'])}")
	_need("conditions_start", "balance")
	if pid in exp.params["calibrated"] and not redo:
		print(f"{pid} already done: {exp.params['calibrated'][pid]['verdict']}. "
			  f"calibrate({pid!r}, redo=True) repeats it.")
		return
	nominal, lowest, mpe_e, mpe_s, d_req = std["pipettes"][pid]
	grade = exp.params["balance"]["grades"][pid]
	lo, hi = std["room"]["temperature_c"]
	start = exp.params["conditions_start"]
	serial = _ask(f"{pid} serial number")
	tips = _ask(f"{pid} tip brand and type")
	water = _ask("Water temperature now (C)", float, lo=0, hi=40)
	if not lo <= water <= hi:
		raise PlanStop(f"Water at {water} C, outside {lo}-{hi} C.")
	z = z_factor(water, start["pressure_hpa"], start["rh_pct"], t_air=start["air_c"])
	print(f"Z = {z:.5f} uL/mg at {water} C, {start['pressure_hpa']} hPa. Grade: {grade}.")
	beacon("start")
	rows = []
	for volume in _test_volumes(nominal, lowest, std["fractions"]):
		masses, series = _weigh(pid, volume, z, std)
		res = _evaluate(volume, masses, z, mpe_e, mpe_s, std["pct_cap"])
		res.update(test_volume_ul=volume, series=series)
		rows.append(res)
		exp.mstreams["pipette_results"](pipette=pid, serial=serial, tips=tips, z=round(z, 6),
			water_c=water, grade=grade, **{k: v for k, v in res.items() if not k.endswith("_ok")})
		mark = "[green]pass[/green]" if res["passed"] else "[red]FAIL[/red]"
		print(f"  {volume} uL: mean {res['mean_ul']:.4f}, e {res['systematic_ul']:+.4f} uL "
			  f"(limit {res['mpe_systematic_ul']}), s {res['sd_ul']:.4f} uL (limit {res['mpe_sd_ul']}) {mark}")
	verdict = ("PASS" if all(r["passed"] for r in rows) else "FAIL") + \
			  ("" if grade == "calibration" else " (consistency check only: balance too coarse)")
	hints = _hints(rows)
	exp.params["calibrated"][pid] = {"serial": serial, "tips": tips, "water_c": water, "z": round(z, 6),
		"grade": grade, "verdict": verdict, "hints": hints, "rows": rows,
		"at": datetime.now().isoformat(timespec="seconds")}
	exp.__save__()
	print(machine_note(f"{pid} ({serial}, {tips}): {verdict}" + (f"; {'; '.join(hints)}" if hints else "")))
	beacon("standby")


@plan_step
def verdicts():
	"""Every pipette, every volume, against the plan's limits."""
	exp, std = _exp(), _plan()["standard"]
	t = Table(title=f"Pipette calibration, {std['standard']}")
	for col in ("Pipette", "Volume uL", "Mean uL", "e uL (%)", "s uL (CV %)", "Limits e / s", "Result"):
		t.add_column(col, no_wrap=True)
	for pid, info in exp.params["calibrated"].items():
		for r in info["rows"]:
			t.add_row(pid, f"{r['test_volume_ul']:g}", f"{r['mean_ul']:.4f}",
					  f"{r['systematic_ul']:+.4f} ({r['systematic_pct']:+.2f})",
					  f"{r['sd_ul']:.4f} ({r['cv_pct']:.2f})",
					  f"{r['mpe_systematic_ul']:g} / {r['mpe_sd_ul']:g}",
					  "[green]pass[/green]" if r["passed"] else "[red]FAIL[/red]")
		t.add_section()
	print(t)
	for pid, info in exp.params["calibrated"].items():
		colour = "green" if info["verdict"].startswith("PASS") else "red"
		print(f"[bold {colour}]{pid}  {info['verdict']}[/bold {colour}]  serial {info['serial']}, "
			  f"tips {info['tips']}" + "".join(f"\n    {h}" for h in info["hints"]))
	if exp.params.get("valid_calibration") is False:
		print(Panel("Conditions left the plan's limits by the end: not valid as a calibration.", style="red"))
	missing = [p for p in std["pipettes"] if p not in exp.params["calibrated"]]
	if missing:
		raise PlanStop(f"Not calibrated yet: {', '.join(missing)}.")
	_need("conditions_end")
	exp.params["verdicts"] = {p: i["verdict"] for p, i in exp.params["calibrated"].items()}
	exp.__save__()
	print(machine_note("Verdicts: " + "; ".join(f"{p} {v}" for p, v in exp.params["verdicts"].items())))


def close_exp():
	"""By hand, after the plan finishes (or to abandon the run)."""
	exp = Experiment.current
	if exp is None:
		print("No run is open.")
		return
	stop_history = globals().get("disable_history_logging")
	if stop_history:
		stop_history()
	exp.close()
	beacon("end")


if __name__ == "__main__":
	if Experiment.current is None:
		beacon("end")
	print(Panel(__description__, title="pipette_gravimetric"))
