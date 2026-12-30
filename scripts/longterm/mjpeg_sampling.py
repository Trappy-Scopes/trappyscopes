# +----------------------------------------------------------------------------+
# |                                                                            |
# |       .-"""""""-.             ___                                          |
# |     .'           '.       _,~"                                             |
# |    /          .##.  \   ,~"                                                |
# |   |           '##'  |~"                                                    |
# |    \                /~,                                                    |
# |     '.            .'   "~,_                                                |
# |       '-........-'        "~,__                                            |
# |                                                                            |
# | Author    : Yatharth Bhasin (yatharth1997+ts@gmail.com)                    |
# | Date      : June 2026                                                      |
# | Copyright (c) 2026 Yatharth Bhasin                                         |
# | License-Identifier: MIT                                                    |
# +----------------------------------------------------------------------------+

from datetime import timedelta
import datetime
import time
from rich import print
from rich.panel import Panel
from rich.pretty import Pretty
import ast
import os

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly
from functools import partial

from expframework.protocol import Protocol


__decription__ = \
"""Long term measurement using periodic video sampling

print("Use create_exp() to open a new experiment. Use exp = findexp() to open an old one.")
print("Use start_acq() to start acquiring.")
print("Use cleanup() to sync and offload. Then call exp.close() to finish.")
"""


def create_exp():
	global exp
	dt = str(datetime.date.today()).replace("-", "_")
	t = time.localtime(time.time())
	time_str = f"{t.tm_hour}hh_{t.tm_min}mm"
	exp = Experiment.Construct(["sampled_longterm_traj"])

	exp.new_measurementstream("tandh", measurements=["temp", "humidity"])
	exp.new_measurementstream("acq", monitors=["acq"])

	## Gap between the end of one clip and the start of the next: 9 min gap + 1 min clip = 1 clip every 10 min
	exp.params["sampling_period_hours"] = 9/60
	exp.params["sampling_hours"] = 18
	exp.params["tandh_sampling_period_minutes"] = 5

	
	exp.attribs["chunk_size_sec"] = 60
	exp.attribs["quality"] = 100
	exp.attribs["light"] = (0.5,0,0)
	exp.attribs["camera_mode"] = "vid_mjpeg_tpts"
	exp.attribs["group"] = "red_light"
	exp.attribs["sync_files"] = True
	exp.attribs["auto_cleanup"] = True
	exp.attribs["beacon_stabilization_delay_s"] = 1
	print(Panel(Pretty(exp.attribs), title="Experiment Attributes"))


	# Protocol
	Protocol.add_to_experiment("experiments/masterprotocols/masterprotocol_Dec26.md",
							   "experiments/selectswimmers.md")

 


## Split number
global split_no
split_no = 0

global capturefilelist, syncidx
syncidx = 0
capturefilelist = []

def sync_file():
	global exp, capturefilelist, syncidx
	if len(capturefilelist) > 1:
		exp.sync_file_bg(capturefilelist[syncidx], remove_source=True)
		syncidx = syncidx + 1

def filename_fn(split_no):
	global exp
	global capturefilelist
	filename=exp.newfile(f'{str(datetime.datetime.now()).split(".")[0].replace(" ", "__").replace(":", "_").replace("-", "_")}__{time.time_ns()}__split_{split_no}.mjpeg', abspath=False)
	capturefilelist.append(filename)
	#if split_no >= 1 and exp.params["sync_files"]:
	#	sync_file()
	return filename



def capture():
	"""Function that records videos"""
	scope = ScopeAssembly.current
	exp = Experiment.current
	scope.beacon.on()
	time.sleep(exp.params["beacon_stabilization_delay_s"])

	exp = Experiment.current
	split = len(exp.mstreams["acq"].readings)
	
	global split_no
	filename=filename_fn(split_no)
	acq = exp.mstreams["acq"](acq=filename)
	
	### Capture
	try:
		scope.cam.close()     ## may have been left open since the last clip; open() would fail
		scope.cam.open()
		scope.cam.configure()
		scope.cam.read(exp.attribs["camera_mode"], 
					   filename,
					   tsec=exp.attribs["chunk_size_sec"], 
					 	show_preview=False,
						quality=exp.attribs["quality"])
		scope.cam.close()
	except Exception as e:
		## Not raised: that would end the scheduler's thread, and with it the run.
		scope.cam.close()
		exp.note(f"{split_no} :: acq failed: {type(e).__name__}: {e}")

	split_no = split_no + 1
	#acq.panel()
	scope.beacon.off()
	if exp.params["sync_files"]:
		exp.sync_file_bg(filename, remove_source=True)


def record_sensor():
	"""Read temperature sensor"""
	tandh = Experiment.current.mstreams["tandh"]
	try:
		value = scope.tandh.read()
	except:
		print("[red]TandH reading failed![default]")
		value =  {"temp": 0, "humidity":0}
	r = tandh(**value)
	r.panel()


def cleanup():
	"""Offload the experiment and stop the schedule. Does NOT close.

	cleanup() is itself a scheduled job, so it runs on the exp.schedule.loop
	thread. exp.close() ends with self.schedule.thread.join(), and a thread
	cannot join itself -- that raised `RuntimeError: cannot join current
	thread`, which killed the scheduler thread and skipped everything after the
	join in close(): os.chdir(self.lastwd) and Share.updateps1().

	So closing is left to the operator. Once this has run, type:

	    exp.close()
	"""
	global exp, scope
	exp = Experiment.current
	scope = ScopeAssembly.current
	exp.logs.update(ScopeAssembly.current.get_config())
	exp.schedule.clear()            ## removes the current job as well
	exp.schedule.end_thread = True  ## stop the loop once this job returns
	exp.__save__()
	exp.sync_dir()
	exp.note("Data offloaded and schedule stopped. Experiment left open")
	print(Panel("[yellow]Data offloaded, schedule stopped.\n"
				"The experiment is still OPEN. Type [bold]exp.close()[/bold] "
				"to finish it.", title="cleanup"))

def start_acq():
	global exp, scope, capture
	scope = ScopeAssembly.current

	## Clear all other scheduled job for safety...
	print("[red]Clearing experiment scheduler...")
	exp.schedule.clear()


	## Read tandh
	record_sensor()
	Experiment.current.schedule.every(exp.params["tandh_sampling_period_minutes"]).minutes.until(timedelta(hours=exp.params["sampling_hours"])).do(record_sensor)

	## Set lights and capture
	scope.lit.setVs(*exp.params["light"])
	capture()
	Experiment.current.schedule.every(exp.params["sampling_period_hours"]).hours.until(timedelta(hours=exp.params["sampling_hours"])).do(capture)

## Cleanup
	if exp.attribs["auto_cleanup"]:
		Experiment.current.schedule.every(exp.params["sampling_hours"]+1).hours.until(timedelta(hours=exp.params["sampling_hours"]+2)).do(cleanup)
	



if __name__ == "__main__":
	global scope
	scope = ScopeAssembly.current
	#scope.lit.setVs(2.4,0,0)
	print("Lights ready...")
	#scope.cam.config["controls"]["ExposureTime"] = 3000
	scope.cam.close()
	scope.cam.open()
	scope.cam.configure()
	scope.beacon.off()

