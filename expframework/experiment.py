import os
from pprint import pprint
import logging as log
import yaml
from yaml.loader import SafeLoader, Loader
import sys
import nanoid
import datetime
from colorama import Fore
import time
from collections import OrderedDict
import schedule
from threading import Thread
import pickle
import atexit

from rich import print
from rich.progress import Progress
from rich.text import Text
from rich.prompt import Prompt
from rich.rule import Rule
from rich.align import Align
from rich.panel import Panel
from rich.pretty import Pretty


from core.utilities.resolvetypes import resolve_type

from core.permaconfig.config import TrappyConfig

from core.bookkeeping.user import User
from core.permaconfig.sharing import Share
from core.bookkeeping.session import Session
from core.uid import uid
from core.bookkeeping.yamlprotocol import YamlProtocol
from core.bookkeeping.systeminfo import sys_perma_state
from core.exceptions import TS_InvalidNameException
from core.tsevents import TSEvent
from core.idioms.clock import Clock
from core.permaconfig.yaml_logger import create_yaml_logger, close_yaml_logger
from core.idioms.recordeditor import RecordSet

## AI Generated -- ExpReport moved out to the trappy-explorer repo
## (explorer/report.py) on 2026-09-15, parked for later development. Its
## module-level pypandoc/reportlab/html2rml imports were unconditional, so
## the whole experiment framework was unimportable without those installed;
## and its __init__ set `self.events = ""`, shadowing Experiment.events().
from .expsync import ExpSync
from .expgit import ExpGit  # AI Generated
from .exppolicy import ExpPolicy  # AI Generated -- declare_policy()/policies(), see exppolicy.py
from .notebook import ExpNotebook
from .clockgroup import ClockGroup

class ExpEvent(TSEvent):
	def __init__(self, kind="expevent", attribs={}, experiment=None):
		super().__init__()

		## AI Generated -- `experiment` lets a caller that already has the
		## owning Experiment instance in hand (Experiment.log(), see below)
		## pass it explicitly instead of relying on Experiment.current --
		## which isn't set yet during Experiment.__init__ itself (assigned
		## only after ExpSync.__init__ runs, see the "Don't move this!"
		## guard there), even though self.eid/scriptid/expclock are
		## already valid by then. Defaults to Experiment.current so every
		## other caller (e.g. Measurement's bare super().__init__()) is
		## unaffected.
		experiment = experiment or Experiment.current
		self.update({
					"type"       : kind, ## Can be overrided here.
			 		"eid"        : experiment.eid,
					"scriptid"   : experiment.scriptid,
			  		"exptime"    : experiment.expclock.time_elapsed()
		   			})
		self.update(attribs)
		
ExperimentEvent = ExpEvent


class _LoggingJob(schedule.Job):
	"""AI Generated -- a schedule.Job that logs itself the moment it's
	actually registered (do() is the one real commitment point in the
	`schedule` library -- every()/at()/etc. just build up an unscheduled
	Job first), replacing the old post_register() idiom that required a
	scientist to remember a separate call after every .do(...) -- in
	practice, across every script this codebase's scripts/ directory has,
	exactly one ever did. See docs/notes/experiment_architecture_and_actions.md §D."""
	def do(self, job_func, *args, **kwargs):
		job = super().do(job_func, *args, **kwargs)
		if Experiment.current is not None:
			Experiment.current.log("periodic_task_registered", attribs={
				"name": getattr(job_func, "__name__", str(job_func)),
				"interval": self.interval, "unit": self.unit,
			})
		return job


class ExpScheduler(schedule.Scheduler):
	def __init__(self):
		super().__init__()
		self.thread = None
		self.end_thread = False
		self.loop()

	def every(self, interval=1):
		"""AI Generated -- returns a _LoggingJob instead of a bare
		schedule.Job, so every exp.schedule.every(...).do(...) call logs
		its own registration automatically. post_register() is retired --
		its whole reason for existing is now handled at the source."""
		return _LoggingJob(interval, self)

	def loop(self):
		def callback():
			while not self.end_thread:
				self.run_pending()
				time.sleep(0.01)
			print("Experiment.schedule.loop has been terminated.")
		self.thread = Thread(name="exp.schedule.loop", target=callback)
		self.thread.start()

class Experiment(ExpSync, ExpNotebook, ClockGroup, ExpGit, ExpPolicy):
	"""

	A Trappy-Scope Experiment.
	.
	|- header < name, eid, path, syncpath, ...>
	|- params (experiment parameters, what is being perturbed?)
	|- clocks (timing)
	|- events (chronological record of what happened)
	|- measurements (MeasurementStreams)
	|- scheduler (scheduler -> actions)
	*


	ExperimentEvents are emiited into the experiment.yaml file.
	An experiment is qualified programaatically as a directory with a .experiment file.
	A Measurement is a "special" event that contains scientific data.


				.
			 	|---> Events (user actions, actuator movements, file_emissions, acquisitions, measurement_stream)
	Experiment--|
	Event		|---> Measurements
				·
	
	## Experiment is structured as follows.
	<experiment_name>.yaml file
		.
		|- name
		|- eid (uid)
		|- created
		|- system-info (syspermastate)
		|- <sessions.yaml>
		:	|- sid (uid) 
		:	|- <User login info>
		:	|- <git commit details>
		:	|- <python package information>
		:	|- <eid>
		:	|- <last-eventid>
		|- Measurements / results
		:	|- series1
		:	|- series2
		|- <Event 1>
		|- <Event 2>
		|- <Event 3>
		|- <Event n>


	## File structure
	<Experiment_name>
		|- .git                     (optional - git repository of the experiment)
		|- .experiment 			    (identifier)
		|- sync.yaml                (ledger of what has been copied/moved to the server)
		|- .analysis                (Information about use in specific analyses)
		|- <experiment_name>.yaml   (experiment logs)
		|- <logs>
		|- data1, data2, data3, ... (data - in the repository)
		|- postprocess              (postprocessed data)
		|- analysis                 (analysis results)
	## Clean until exp.events() return  coherant and chronological sequence of
	## experiment steps.


	"""


	#####SINGLETON#####
	current = None
	#####SINGLETON#####

	## AI Generated -- called whenever Experiment.current changes: an experiment
	## opened (the new one) or closed (None). The CLI registers one that keeps
	## its top-level `exp` equal to Experiment.current (expenv/recipes/freestyle.py),
	## so `Experiment(...)`, findexp() or a script's create_exp() never leave the
	## console holding None or an experiment that is already closed.
	_current_listeners = []

	@staticmethod
	def on_current_change(fn):
		"""Call fn(experiment) whenever Experiment.current changes (None after a close)."""
		Experiment._current_listeners.append(fn)
		return fn

	@staticmethod
	def _set_current(experiment):
		Experiment.current = experiment
		for fn in list(Experiment._current_listeners):
			try:
				fn(experiment)
			except Exception as err:
				log.warning(f"Experiment.current listener failed: {err}")


	def new(name, append_eid=False, data_dir=None):
		"""
		Create a new experiment with the given name.

		data_dir: AI Generated -- override for where this experiment's
		directory tree gets created. Defaults to Experiment.exp_dir, same
		as always; CalibrationExperiment passes its own calibration_dir
		here explicitly (see expframework/calibration.py) rather than
		through polymorphism -- new()/list_all() are plain functions
		called via the class (Experiment.new(...), not self.new(...)),
		not real instance/classmethods, so a subclass overriding them
		would never actually get dispatched to from here; an explicit
		parameter sidesteps that rather than restructuring it.
		"""

		uuid = uid()

		if append_eid:
			name = name + "_" + uuid

		# AI Generated -- was TrappyConfig.current["config"]["expdir"], an
		# undocumented key with no schema default; now reads the real,
		# documented Experiment.exp_dir (2026-09-09).
		if data_dir is None:
			data_dir = TrappyConfig.current.leaf("Experiment", "exp_dir")
		dir_ = os.path.join(os.path.expanduser(data_dir), name)
		## The experiments directory itself may not exist yet on a fresh scope.
		os.makedirs(os.path.expanduser(data_dir), exist_ok=True)
		os.mkdir(dir_)
		os.mkdir(os.path.join(dir_, "postprocess"))
		os.mkdir(os.path.join(dir_, "analysis"))
		os.mkdir(os.path.join(dir_, "converted"))
		os.mkdir(os.path.join(dir_, "scripts"))


		# Copy payload to the dir_
		with open(os.path.join(dir_, ".experiment"), "w") as f:
			f.write(uuid)


		# Create experiment.yaml and sessions.yaml file
		with open(os.path.join(dir_, "experiment.yaml"), "w") as f:
			now = datetime.datetime.now()
			#print(yaml.dump({"Experiment created": [name, uuid]}))
			init_md = {"name": name, 
					   "eid": uuid,
					   "created": now,
					   "syspermastate": sys_perma_state()}
			f.write(yaml.dump(init_md))
			print(init_md)

		with open(os.path.join(dir_, "sessions.yaml"), "w") as f:
			f.write(yaml.dump([]))
		Session.current = Session(name=uuid)

		return name

	def list_all():
		"""
		Returns a list of the fullpath of all qualified experiments.
		"""
		data_dir = os.path.expanduser(TrappyConfig.current.leaf("Experiment", "exp_dir"))  # AI Generated -- see Experiment.new()
		## A fresh scope has no experiments directory yet: nothing to list.
		if not os.path.isdir(data_dir):
			return []
		all_dirs = os.listdir(data_dir)
		all_dirs = [os.path.join(data_dir, dir_) for dir_ in all_dirs if \
			os.path.isfile(os.path.join(data_dir, dir_, ".experiment"))]
		return all_dirs

	def list_all_names():
		"""
		Returns a list of just the names of all qualified experiments.
		"""
		exps = Experiment.list_all()
		return [e.rsplit("/", 1)[1] for e in exps]

	def list_all_eids():
		"""
		Return a dict with eid: experiment name.
		"""
		exps = Experiment.list_all()
		expmap = {open(os.path.join(exp, ".experiment"), "r").read()
					: exp.rsplit("/", 1)[1] for exp in exps}
		return expmap

	def list_all_pathmap():
		"""
		Returns a dictionary of all the experiment names with fullpaths.
		"""
		exps = Experiment.list_all()
		expnames = Experiment.list_all_names()
		return dict(zip(expnames, exps))



	def autosave(func, *args, **kwargs):
		"""
		Decorator that can be used to save the experiment file after certain changes
		are made.
		"""
		def wrapper( *args, **kwargs):
			ret = func( *args, **kwargs)
			Experiment.current.__save__()
			return ret
		return wrapper

	def is_event(func, *args, **kwargs):
		"""
		Decorate a meember function as a function that generates an event.
		"""
		def wrapper( *args, **kwargs):
			Experiment.current.eventid += 1
			ret = func( *args, **kwargs)
			return ret
		return wrapper


	def Construct(attribs, *args, scopeid=True, username=True, 
				  date=True, time=True, eid=True, **kwargs):
		scopeid_ = f"{Share.scopeid}__" * scopeid
		username_ = f"{User.name()}__"  * date
		date_ = f"{Share.get_date_str()}__" * date
		time_ = f"{Share.get_time_str()}__" * time
		namestr = ""
		for key in [scopeid_, username_, date_, time_, *[f"{attr}_" for attr in attribs]]:
			namestr +=key
		log.debug(f"Constructed experiment name: {namestr}__<eid>")
		return Experiment(namestr, *args, append_eid=eid, **kwargs)
		


	def _data_dir(self):
		"""AI Generated -- where this experiment's own directory lives.
		A real instance method (unlike new()/list_all(), which are plain
		functions called via the class), so a subclass genuinely
		overrides this via normal polymorphism -- CalibrationExperiment
		(expframework/calibration.py) does exactly that, resolving
		Experiment.calibration_dir first."""
		return TrappyConfig.current.leaf("Experiment", "exp_dir")

	def __init__(self, name, append_eid=False, **kwargs):
		"""
		Create an experiment.

		name: Experiment name.
		append_eid : append the experiment eid at the end of the name.
		Other common kwargs: md -> experiment metadata passed to Experiment.Construct.
		"""

		### Close current - if open
		if isinstance(Experiment.current, Experiment):
			Experiment.current.close()

		all_exps = Experiment.list_all()
		
		## First stage validation -> detect obvious culprits
		if not self.__head_validator__(name):
			raise TS_InvalidNameException(f"Experiment name invalid!")
		
		## Clean experiment name
		self.name = self.__sanatize__(name)
		
		## Second stage validaion -> detect any unwanted artifacts.
		if not self.__head_validator__(name):
			raise TS_InvalidNameException(f"Sanatized experiment name invalid!")
		

		# Check if the experiment exists -> a sanatised and valid name is guaranted
		# to pass through and will always be recovered.
		data_dir = os.path.expanduser(self._data_dir())  # AI Generated -- see _data_dir()/Experiment.new()
		if not os.path.join(data_dir, self.name) in all_exps:
			self.name = Experiment.new(self.name, append_eid=append_eid, data_dir=self._data_dir())
			log.info(f"Creating new experiment: {self.name}")

		self.exp_dir = os.path.join(data_dir, self.name)
		self.log_file = os.path.join(self.exp_dir, "experiment.yaml")
		


		### Draw ruler -> declare the experiment open!
		from rich.rule import Rule
		print(Rule(title="Experiment open", align="center", style="green"))
		log.info(f"Loading Experiment: {self.name}")


		## Load logs
		self.logs = YamlProtocol.load(self.log_file)
		if not self.logs:
			log.error("Experiment logs missing!")
			self.logs = OrderedDict()

		### ------ Create the state of the experiment  --------
		self.attribs = {}   ## Persistent experiment parameters.
		self.mstreams = {}  ## Measuremnt streams that are conserved over sessions.

		## Different experiment clocks
		self.expclock = Clock()
		self.all_clocks = {}  ## Set of all timers.

		self.schedule = ExpScheduler() ## TODO: Scheduler would not automatically restart.
		### ---------------------------------------------------


		## Load experiment state
		pickle_file = os.path.join(self.exp_dir, "expstate.pickle")
		if os.path.exists(pickle_file):
			try:
				with open(pickle_file, "rb") as file:
					state = pickle.load(file)
					self.__setstate__(state)
					log.info("Experiment state found and loaded!")
			except Exception as e:
				print(f"[red] Exception raised: {e}")
				log.error("Failed to load experiment state.")
		else:
			log.warning("Experiment state not found. Not a problem if this is a new experiment.")



		# Changing Working Directory to Experiment Directory		
		Share.updateps1(exp=self.name)
		self.lastwd = os.getcwd()
		os.chdir(self.exp_dir)
		print(f"Working directory changed to: {os.getcwd()}")
		self.drawfiletree()  # AI Generated -- was print(f"[cyan]{self.filetree()}[default]")



		## Open logger after cchanging directory
		self.logger = create_yaml_logger("logs.yaml")
		self._edit_logger = None  # AI Generated -- created lazily, see _log_edit(); most experiments never edit an event


		## User Information
		self._log_user()  # AI Generated -- was `self.logs["user"] = User.info`, see _log_user()
		if "results" not in self.logs:
			self.logs["results"] = []
		if "events" not in self.logs:
			self.logs["events"] = []

		## eid and scriptid
		if "eid" in self.logs:
			self.eid = self.logs["eid"]
		else:
			self.eid = None
			log.critical("Experiment id is missing!")
		self.scriptid = None

		## Session
		self._log_session()  # AI Generated -- see _log_session()

		self.unsaved = False # Flag that indicates unsaved changes
		self.active = True   # Flag that indicates whether the Experiment is currently active.
		self.eventid = 0


		
		
		## ExpSync
		self.destination_dir = None
		if "destination_dir" in self.logs:
			self.destination_dir = self.logs["destination_dir"]
		super().__init__(self.name, 
						 destination_dir=self.destination_dir)
		
		### Set the current pointer
		## Don't move this!
		Experiment._set_current(self)

		## AI Generated -- ExpReport.__init__(self, self.eid) removed here with
		## the mixin itself (see the import block at the top of this file).

		## ExpGit -- a no-op unless Experiment.git_tracking.active is set
		ExpGit.__init__(self, self.exp_dir)  # AI Generated

		## Start logging events
		self.log("session", attribs={"sessionid": Session.current.__getstate__()["name"]})
		

		## Patch
		self.params = self.attribs

		self.copy_payload()

	def _log_user(self):
		"""AI Generated -- append a frozen copy of the current User.info to
		this experiment's logs["users"] history. A frozen copy, not a live
		reference: the old `self.logs["user"] = User.info` aliased the same
		mutable dict User.login() mutates in place, so it silently tracked
		"whoever is logged in globally right now" instead of who was
		actually logged in at the time this was recorded. Called at open
		(__init__) and again by User.login()/logout() whenever this
		experiment is the one currently open, so a user change mid-run is
		also captured, not just the user active when it was opened."""
		self.logs.setdefault("users", []).append(dict(User.info))

	def _log_session(self):
		"""AI Generated -- append the current Session's full environment
		snapshot to this experiment's sessions.yaml. Same calling pattern
		as _log_user() above -- open, plus any mid-run session change.

		Does its own load-compare-append-dump in one pass (not two separate
		load/dump calls): if the new entry's pypkglist_hash matches the
		just-loaded previous entry's, the new entry's pypkglist is set to
		that SAME (just-parsed) list object, not a copy -- so yaml.dump()
		below sees one object referenced twice and anchors/aliases it
		instead of writing ~200 entries out again. That only works because
		the load, the reuse, and the dump all happen together here; a
		second, separate load of the file would hand back a different
		object even for identical content and silently defeat this."""
		entry = {"eid": self.eid, **Session.current.__getstate__()}

		existing = YamlProtocol.load("sessions.yaml")
		if not isinstance(existing, list):
			existing = []
		if existing and existing[-1].get("pypkglist_hash") == entry["pypkglist_hash"]:
			entry["pypkglist"] = existing[-1]["pypkglist"]

		existing.append(entry)
		YamlProtocol.dump("sessions.yaml", existing)
		self.sessions = existing

	def __repr__(self):
		return f"< Experiment: {self.name} :::: duration: {self.expclock.time_elapsed():.3f} s >"

	

	def __getstate__(self):
		## Attributes and streams are non-fungable and should be pickled.
		return {"mstreams": self.mstreams, "attribs": self.attribs, 
				"expclock": self.expclock, 
				"all_clocks": self.all_clocks}
	
	def __setstate__(self, state):
		## Attributes and streams are non-fungable and should be pickled.
		self.mstreams = state["mstreams"]
		self.attribs = state["attribs"]
		self.expclock = state["expclock"]
		self.all_clocks = state["all_clocks"]
	
	def __save__(self):
		if self.active:
			with open(self.log_file, "w") as f:
				f.write(yaml.dump(self.logs))
		print(Align.right(Text("⬤   exp logs saved", style="green dim", justify="right")))


	def copy_payload(self, payload=None, kind="scripts"):
		"""
		Copy a given payload inside the experiment folder. Copying is skipped if the payload already exists. If the version changes,

		TODO: check versioned paths for directory comparisons.

		For directories, each file stat is compared.
		payload: list of files or directories.
		kind: defaults to "scripts". A descriptor of the payload. The value is used to create a folder where the payload is appended.
		"""
		import shutil
		import filecmp
		if payload == None:
			from .scriptengine import ScriptEngine
			payload = ScriptEngine.payload
		#payload = list(payload)
		os.makedirs(kind, exist_ok=True)
		
		for file in payload:
			script_shortname = os.path.basename(os.path.normpath(file))
			#print(script_shortname)
			potential_path = os.path.join(self.exp_dir, kind, script_shortname)
			type_ = "file"
			copy_fn = shutil.copy2
			if os.path.isdir(file):
				type_ = "dir"
				copy_fn = shutil.copytree
			
			if os.path.exists(potential_path):
				compare = None
				if type_ == "file":
					compare = filecmp.cmp(file, potential_path, shallow=False)
				else: ## Assume its a directory
					compare = filecmp.dircmp(file, potential_path) ## shallow was not defined before python 3.13
				
				if compare:
					## Payload already exists
					self.log_event("payload_skip", attribs={"path":file, "payload":os.path.join(kind, script_shortname), "payload_kind":kind})
				else:
					## Payload already exists but version has changed
					ext = os.path.splitext(script_shortname)[1]
					all_files = os.listdir(os.path.join(self.exp_dir, kind))
					versions = [file for file in all_files if script_shortname.replace(ext, "") in file]
					next_version = len(versions)
					new_version_name = str(script_shortname).replace(ext, "") + f"_v{next_version}" + ext
					self.log_event("payload_version_change", attribs={"path":file, "payload":os.path.join(kind, new_version_name), "version":next_version, "payload_kind":kind})
					
					copy_fn(file, os.path.join(kind, new_version_name))
			else:
				self.log_event("payload_added", attribs={"path":file, "payload":os.path.join(kind, script_shortname), "payload_kind":kind})
				copy_fn(file, os.path.join(kind, script_shortname))

	def __exit__(self):
		self.close()

	def endthreads(self):
		self.schedule.end_thread = True

	@atexit.register
	def close():
		if Experiment.current:
			Experiment.current.close()
	def close(self):
		self.schedule.end_thread = True



		###
		self.logs["attribs"] = self.attribs
		with open("expstate.pickle", "wb") as file:
			pickle.dump(self.__getstate__(), file)

		#if self.unsaved:
		end_time = time.perf_counter()
		print(f"Experiment duration: {self.expclock.time_elapsed():.3f} seconds.")
		#self.logs["exp_duration_s"] = self.expclock.time_elapsed()
		with open(self.log_file, "w") as f:
			f.write(yaml.dump(self.logs))
		print(f"Experiment logs updated: {self.log_file}")
		
		print("Closing logger.")
		close_yaml_logger("logs.yaml", self.logger)
		if self._edit_logger is not None:  # AI Generated
			close_yaml_logger("event_edits.yaml", self._edit_logger)

		## AI Generated -- a no-op unless Experiment.git_tracking.active is set.
		## Everything above is already flushed to disk (pickle, experiment.yaml,
		## logs), so this is the right point to snapshot the close.
		self.git_commit(f"Session {Session.current.name}: experiment closed")

		Experiment._set_current(None)
		if self.active:
			self.active = False

			if isinstance(self.schedule.thread, Thread):
				self.schedule.thread.join()

			os.chdir(self.lastwd)	
			print(f"Working directory changed to: {os.getcwd()}")
			Share.updateps1(exp="")

			
		from rich.rule import Rule
		print(Rule(title="Experiment closed", align="center", style="red"))


	def newfile(self, filename, attribs={}, abspath=True, eid=True):
		"""
		filename: relative path from the exp_dir.
		attribs: attributes to add to the event.
		abspath: whether to return the absolute path from filesystem home.
		eid: prepend eid to the path name.
		"""

		## Clean
		filename = self.__sanatize__(filename)

		## Combine
		if abspath:
			eid_ = f"{self.eid}_"
			filename = os.path.join(self.exp_dir, f"{eid_*eid}{filename}")
		else:
			filename = f"{self.eid}_{filename}"

		if self.__node_validator__(filename):
			### Log
			attribs.update({"filename": filename})
			self.log("filename_created", attribs=attribs)
			return filename
		else:
			log.critical(f"File name invalid: {filename}")
			return None

	def filetree(self):
		"""AI Generated -- the current experiment directory's file tree as
		a plain, nested data structure (core.utilities.filetree.build_tree()).
		Returns data, doesn't print anything -- use drawfiletree() for a
		formatted, directly-printed view. Replaces the old
		subprocess.run(["tree", "-a"]) -- `tree` is a Linux-only CLI
		dependency this doesn't need, and its raw stdout string was only
		usable by printing it verbatim."""
		from core.utilities.filetree import build_tree
		return build_tree(self.exp_dir)

	def drawfiletree(self):
		"""AI Generated -- prints a formatted (rich) file tree of the
		experiment directory. If this experiment is git-tracked
		(self._git_active), each file is annotated with its git status
		(committed/modified/staged/untracked/ignored) and the root label
		shows a commit summary. Prints directly -- unlike filetree(), no
		need to wrap this in print()."""
		from core.utilities.filetree import build_tree, git_file_statuses, git_summary, render_tree
		tree = build_tree(self.exp_dir)
		statuses, summary = None, None
		if getattr(self, "_git_active", False):
			statuses = git_file_statuses(self._git_dir, tree)
			summary = git_summary(self._git_dir)
		print(render_tree(tree, statuses, summary))

	FILETREE_FILENAME = "filetree.yaml"  # AI Generated

	def generate_filetree(self):
		"""AI Generated -- (re)writes FILETREE_FILENAME: a YAML snapshot of
		this experiment directory's structure, each file's git status, and
		an explicit git_status summary block. Called by ExpGit.git_commit()
		right before every commit (baseline, manual, close, or an
		on-the-spot enable_git_tracking()) -- see expgit.py's module
		docstring for why this file exists at all: heavy data files are
		deliberately excluded from the repo's actual content, so this is
		the human-readable, git-tracked trail of what existed and changed
		across sessions instead."""
		from core.utilities.filetree import build_tree, git_file_statuses, git_summary, render_tree_yaml_data
		tree = build_tree(self.exp_dir)
		git_active = getattr(self, "_git_active", False)
		statuses = git_file_statuses(self.exp_dir, tree) if git_active else {}
		summary = git_summary(self.exp_dir) if git_active else None
		## AI Generated -- per-file location, derived from the sync ledger.
		data = {"name": self.name,
				"policies": self.policies(),
				**render_tree_yaml_data(tree, statuses, summary, self.locations())}
		with open(os.path.join(self.exp_dir, Experiment.FILETREE_FILENAME), "w") as f:
			yaml.dump(data, f, default_flow_style=False, sort_keys=False)

	@autosave
	def dirstat(self):
		"""Does not stat the sub-folders"""
		stat = {file:os.stat(file) for file in os.listdir(".")}
		self.log("files_stat", attribs=stat)

	## AI Generated -- set_sync_flag()/unset_sync_flag() removed here. Both were
	## dead (no callers; set_sync_flag was already marked ":depreciated") and both
	## wrote `.sync` in a *different* format than ExpSync.set_sync_logfile() did --
	## two competing writers of one filename. `.sync` is gone entirely; the ledger
	## that replaces it is sync.yaml (docs/notes/sync_rework.md §7).


	#def log(self, action, attrib={}):
	#	if action in self.logs:
	#		action = f"{action}-{time.time_ns()}"
	#	log_ = {"mtime": time.time_ns(), "dt":datetime.datetime.now()}
	#	log_.update(attrib)
	#	self.logs[action] = log_
	#	return action

	def log(self, event, attribs={}):
		self.logs["events"].append(dict(ExpEvent(kind=event, attribs=attribs, experiment=self)))  # AI Generated -- see ExpEvent.__init__

	## AI Generated -- events()/recordset()/measurements()/_log_edit()
	## below, added by Claude (Anthropic) 2026-09-08/09 for the
	## event-editing feature. See docs/notes/protocols.md §8 and
	## docs/notes/experiment_architecture_and_actions.md.
	def events(self):
		"""The plain event log -- the old idiom, restored: just the list,
		no wrapping. For filtering/editing/tabulating it, use
		recordset() instead."""
		return self.logs["events"]

	## AI Generated -- ExpEvent.__init__ (below) calls super().__init__()
	## with no arguments, so the `attribs` it receives never actually
	## reaches TSEvent's own "attribs" slot (which stays permanently {})
	## -- self.update(attribs) instead merges it straight onto the
	## event's top level. Confirmed against a real logged event, not
	## assumed. So the real, user-supplied fields on any event
	## (name/duration/note/label/...) live at the top level, not nested
	## under "attribs" -- container_path=() below, with an explicit
	## deny-list of the system-computed fields (plus "attribs" itself,
	## which is always {} and never worth touching), matches that reality
	## instead of an aspirational nesting that was never actually true.
	## Yatharth is reviewing the Event classes themselves separately --
	## REMIND HIM OF THIS before the next audit.
	_EVENT_SYSTEM_FIELDS = frozenset({
		"type", "scopeid", "mid", "sid", "dt", "sessiontime", "machinetime",
		"eid", "scriptid", "exptime", "attribs",
	})

	def recordset(self):
		"""A core.idioms.recordeditor.RecordSet over this experiment's own
		event log -- editing through it only ever reaches each event's
		real, user-supplied fields, never the system-computed ones (dt,
		machinetime, eid, ... -- see _EVENT_SYSTEM_FIELDS just above for
		exactly why this isn't attribs-scoped), and persists via
		__save__() same as everything else here (see
		docs/notes/protocols.md §2/§8 for why that's enough --
		__save__() re-dumps self.logs whole every time). Split out from
		events() (which now just returns the plain list again) so a
		caller wanting the heavier, editable view asks for it explicitly."""
		return RecordSet(self.logs["events"], denied_fields=self._EVENT_SYSTEM_FIELDS,
						  on_change=self.__save__, on_edit=self._log_edit)

	def measurements(self):
		"""A RecordSet over this experiment's own measurement results --
		only "success" is editable here, on request (a measurement's
		actual recorded values shouldn't be touched after the fact).

		NOT the way to change a reading's values. This edits the rows already
		serialised into logs["results"], which is a copy -- the stream's own
		self.readings is unaffected and will overwrite nothing. To correct
		what a stream recorded, use MeasurementStream.edit(): set
		auto_update_explogs False so readings are the only copy, edit the
		table, then write() the frame. This stays for marking a row's
		`success` after the fact, which is what the field is for."""
		return RecordSet(self.logs["results"], allowed_fields={"success"},
						  on_change=self.__save__, on_edit=self._log_edit)

	def _log_edit(self, record, changed):
		"""Append one entry to event_edits.yaml (created on first use) --
		a record's own edit trail lives in a separate file rather than
		inline in experiment.yaml, so editing never changes that file's
		shape (see docs/notes/protocols.md §8). Reuses the same
		create_yaml_logger() mechanism as logs.yaml/repl_history.yaml.
		Gated by config.Experiment.record_edit_history (default True) --
		checked here, not inside RecordSet itself, so RecordSet stays
		config-agnostic and reusable outside Experiment."""
		if not TrappyConfig.current.leaf("Experiment", "record_edit_history"):
			return
		if not hasattr(self, "_edit_logger") or self._edit_logger is None:
			import logging as _logging
			edit_logger = _logging.getLogger(f"event_edits.{self.eid}")
			edit_logger.setLevel(_logging.INFO)  # else inherits root's WARNING and .info() is dropped
			edit_logger.propagate = False         # never bubble into root / error_collector
			self._edit_logger = create_yaml_logger("event_edits.yaml", logger=edit_logger)
		self._edit_logger.info("record_edited", extra={
			"record_type": record.get("type"),
			"record_dt": record.get("dt"),
			"changed": changed,
		})

	def log_event(self, string, attribs={}):
		"""
		Format -> Event: datetime. ### Obsolete
		"""
		self.log(string, attribs=attribs)
		return
		if self.active:
			now = datetime.datetime.now() 
			self.logs[str(now)] = string
			self.unsaved = True
		else:
			print("Experiment is not active. Please use exp_close() function or start a new experiment.")

	### User text & metadata entry


	## AI Generated -- two kinds of note. A user_note is written by a human:
	## exp <= "...", exp.notebook = "...", write(), write_lines(). A
	## machine_note is written by code: scripts, scheduled jobs, the
	## framework. Only humans write user_notes. Each records who wrote it
	## in `by`: the logged-in user for a user_note, the scope id for a
	## machine_note. The notebook shows both, with `by` as a column.

	@is_event
	@autosave
	def note(self, string):
		"""A human's note (user_note). Scripts use machine_note()."""
		self.log("user_note", attribs={"note": string, "by": User.name()})
		return Panel(string, title=f"Noted! @ {self.expclock.time_elapsed():.3f}")

	@is_event
	@autosave
	def machine_note(self, string):
		"""AI Generated -- a note written by code (machine_note), signed with
		this scope's id. Every script writes its notes here, never note()."""
		self.log("machine_note", attribs={"note": string, "by": Share.scopeid})
		return Panel(string, style="yellow",
					 title=f"Machine note ({Share.scopeid}) @ {self.expclock.time_elapsed():.3f}")

	def write(self):
		"""
		Wrapper that opens the user prompt. Maybe more modalities - confusion, problem, e
		"""
		inp = Prompt.ask("[blue] User Note >>> ")
		self.note(inp)
		return inp

	def write_lines(self, text=""):
		"""AI Generated -- a multi-line user note, typed in a dialog box.

		Enter starts a new line; Tab reaches the buttons, or Esc then Enter
		saves. The whole text is one user_note, line breaks kept. Cancelling,
		or saving an empty box, records nothing. `text` pre-fills the box.
		"""
		from core.idioms.formdialog import text_dialog
		typed = text_dialog("User note", text=text, ok_text="Note")
		if typed is None or not typed.strip():
			print("[yellow]Nothing noted.")
			return None
		print(self.note(typed.rstrip()))
		return None

	@is_event
	@autosave
	def add_attrib(key, value):
		"""
		Is this a useful function?
		Add an attribute to the Experiment object.
		"""
		self.attribs[key] = value

	###

	def unique(self, string):
		return not (string in self.logs)

	def __sanatize__(self, name):
		return name

	def __node_validator__(self, name, type_=None):
		"""
		Validate node/acquisition/filenames
		"""
		return True
	def __head_validator__(self, name):
		"""
		Validate experiment directory name.
		"""
		flag = True
		matchers = ["()", ".", "\n", "\r", "\\n", "\\r"]
		matching = [partstr for partstr in name if any((matcher in name) 
					for matcher in matchers)]
		if matching:
			flag = False
		return flag


	## ----- Measurements ----------------------------
	@autosave
	def new_measurementstream(self, name, detections=[], measurements=[], monitors=[]):
		"""
		Returns a stream wrapper aroind a given measurement object.
		"""
		from .measurement import MeasurementStream

		ms = MeasurementStream(name=name)
		for detection in detections:
			ms.add_detection(detection)
		for measurement in measurements:
			ms.add_measurement(measurement)
		for monitor in monitors:
			ms.add_monitor(monitor)

		ms.auto_update_tables = True
		ms.auto_update_explogs = True
		ms.auto_update_df = True

		self.mstreams[name] = ms
		log.info(f"Added measurment stream: {name}")

		## AI Generated -- the stream's full schema, into experiment.yaml.
		##
		## Stored BY REFERENCE, not copied: fields are often declared after the
		## stream exists (`ms = exp.new_measurementstream("tosses")` then
		## `ms.add_measurement(...)`), so a snapshot taken here would record an
		## empty schema for exactly those streams. descriptors is mutated in
		## place by add_field, and __save__() re-dumps self.logs whole, so this
		## one binding keeps experiment.yaml current for the life of the run --
		## the same trick as logs["attribs"] = self.attribs.
		##
		## Until now only field NAMES were recorded, so units, axis labels,
		## descriptions and dtypes died with the process and a finished
		## experiment could not say that `density` was in cells/mL.
		self.logs.setdefault("mstreams", {})[name] = ms.descriptors

		## The EVENT shape is deliberately unchanged -- every reader of a
		## recorded experiment, including the legacy explorer, joins results to
		## streams through these three keys. The schema above is additive.
		self.log("measurement_stream", attribs={"name":name, "measureid": ms.uid,
				 "detections":ms.fields("detection"),
				 "measurements":ms.fields("measurement"),
				 "monitors":ms.fields("monitor")})
		print(Panel(Pretty(self.mstreams[name]), 
					title=f"Measurement stream created: {name}", style="white on blue"))
		return self.mstreams[name]

	@autosave
	def new_measurement(self, **kwargs):
		from expframework.measurement import Measurement

		self.logs["results"].append(Measurement(**kwargs))
		return self.logs["results"][-1]


	### ----- Event Model -----------------------------

	
	@is_event
	@autosave
	def delay(self, name, seconds):
		"""
		AI Generated -- rewritten to use core.idioms.precisetiming.precise_sleep
		(PsychoPy's drift-free wait pattern) instead of the old subdivided
		time.sleep(seconds/steps) loop, which accumulated OS scheduling
		jitter across every step instead of measuring real elapsed time --
		drifting rather than correcting drift, despite this method's own
		former `Todo: Correct processor drift.` comment. See
		docs/notes/experiment_architecture_and_actions.md §E/§F.

		Still shows a progress bar and logs the same event shape as
		before; the bar is now driven by measured elapsed time
		(precise_sleep's on_tick), not by counting loop iterations, so it
		no longer has any bearing on the actual wait's precision.
		"""
		from core.idioms.precisetiming import precise_sleep
		interrupted = False
		start = time.time_ns()
		with Progress() as progress:
			task = progress.add_task(
				f"exp-step: blocking delay: [red]{name}[default] | [cyan]{seconds}s[default] >> ",
				total=seconds)
			try:
				precise_sleep(seconds, on_tick=lambda elapsed: progress.update(task, completed=elapsed))
			except KeyboardInterrupt:
				interrupted = True
				print(f"[red]Delay interrupted @ {((time.time_ns()-start)*10**-9):.3f}/{seconds}")
		self.log("delay", attribs={"name":name, "duration":seconds, "start_ns":start,
				 "end_ns": time.time_ns(), "interrupted": interrupted})

	
	@is_event
	@autosave
	def track(self, name, task, *args, **kwargs):
		"""
		Track execution of anhy function and log.
		## Add option to serialise the task?
		"""

		if "description" not in kwargs:
			kwargs["description"] = "No description."
		desc = kwargs["description"]
		print(Rule())
		print(f"exp-step: Tracking task >> [purple]{name}[reset]")
		print(f"Task: {task}\nDescription: {kwargs.pop('description')}")
		
		
		#print(desc)
		interrupted = False
		start = time.time_ns()
		try:
			
			#####################
			ret = task(*args, **kwargs)
			#####################
			
			end = time.time_ns()
			print(f"Task duration: {float(end-start)*10**-9} s")
		except KeyboardInterrupt:
			end = time.time_ns()
			interrupted = True
		finally:
			self.log("tracked_task", attribs={"name":name, "duration":float(end-start)*(10**-9), "start_ns":start, 
					 "end_ns": end, "interrupted": interrupted,
					 "description": desc, "task_description": task.__doc__})
		print(Rule())
		return ret
	
	@is_event
	@autosave
	def user_prompt(self, prompt, label=None):
		start = time.time_ns()

		prompt_ = prompt
		if prompt == None:
			prompt_ = "!!Any key!!"
		prompt_string = Rule(title=f"Waiting for prompt : <<<{prompt_}>>> ", style="red")
		
		def conditional(inp):
			print(inp)
			if isinstance(inp, str):
				inp = inp.strip()
			if prompt != None:
				return inp == prompt
			else:
				return True

		name = prompt
		if prompt == None:
			name = "prompt"

		attribs={"name": name, "prompt":prompt, "label":label}
		
		
		attribs["prompt_requested"] = datetime.datetime.now()
		
		inp = "no_inp"
		print(prompt_string)
		inp = Prompt.ask("Response >>")
		while not conditional(inp):
			print(prompt_string)
			inp = Prompt.ask("Response >>")

		
		print(Rule(title=f"prompt accepted : {prompt_}", style="green"))
		
		attribs["prompt_received"] = datetime.datetime.now()
		event = self.log("user_prompt", attribs=attribs)
		print("Time elapsed: ", f"{(self.logs['events'][-1]['machinetime']-start)/10**9:.3f}", "s")


	@is_event
	@autosave
	def multiprompt(self, callables, labels=[]):
		"""
		The received prompt is sent through all callable functions in sequence.
		A callable that accepts the prompt must return True.
		A callbale function takes one arguement : the prompt which has been type deducted and cleaned.
		"""
		#labels = [str(l) for l in labels]
		startdt = datetime.datetime.now()
		inp = Prompt.ask(f"Experiment user-multiprompt :: [cyan]choices: {labels}[default]", default=False)
		
		inp = resolve_type(inp)

		callableid = -1
		for i, call in enumerate(callables):
			response = call(inp)
			#print("closure: ", call.__closure__)
			if response == True:
				callableid = i
				break
		accepted = False
		if callableid == -1:
			print(Rule(title=f"Exp multiprompt >> Prompt not accepted : {inp}!", align="center", style="red"))
		else:
			print(Rule(title=f"Exp multiprompt >> Prompt accepted: {inp} : {callables[callableid]}", align="center", style="green"))
			accepted = True
		self.log("user_multiprompt", attrib={"prompt":inp, \
			     "choices":labels, "accepted": accepted, "prompt_requested":startdt, 
			     "prompt_received": datetime.datetime.now()})
		return inp


	@is_event
	@autosave
	def interrupted(self):
		"""
		Marks an interrupt event - Experiment flow was interrupted by the user.
		"""
		self.log("exp_interrupted")





if __name__ == "__main__":
	exp = Experiment("test")
	pprint(exp.list_all())
