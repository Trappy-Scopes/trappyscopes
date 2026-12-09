import logging as log
import yaml
import atexit
from copy import deepcopy

from rich.tree import Tree
from rich import print
from importlib import import_module, __import__

from core.exceptions import TSDeviceNotRegistered
# API v1.0

from core.idioms.dicttools import absent_key_false

## Directory local imports
from .rpycserver import RpycServer
from .physical import PhysicalObject
from .processorgroups.linux import ProcessorGroup as LinuxProcessorGroup
from .actuator import Actuator
from .detector import Detector
from .exchange import CodeExchange

## ---------------------------------------------------------------- device trees
## 9 Dec 2026. Every device mounts its own subtree: a Pico's handshake brings
## its objects (pumpset, buzzer, beacon, ...) as CHILDREN of the Pico, so two
## Picos that both have a `pumpset` no longer overwrite each other.
##
##   scope.tree["pico_2ch"]              DeviceNode: a dict of child proxies
##   scope.tree["pico_2ch"].device       the Pico itself
##   scope.tree["pico_2ch"]["pumpset"]   that Pico's pumpset
##
## A child name is PROMOTED to scope.devices / scope.<name> only while exactly
## one tree has it and no top-level device or scope attribute uses it. A clash
## is logged once with its tree paths; scope.alias() mounts one by hand.
## AI Generated (Claude).

class DeviceNode(dict):
	"""One mounted device and the children it brought, by name."""

	def __init__(self, device, children=None):
		super().__init__(children or {})
		self.device = device

	def __getattr__(self, name):
		## node.pumpset as well as node["pumpset"]; dunder lookups stay normal
		if name.startswith("__"):
			raise AttributeError(name)
		try:
			return self[name]
		except KeyError:
			raise AttributeError(name)

	def __repr__(self):
		return f"<DeviceNode {self.device!r} :: {', '.join(self) or 'no children'}>"


def _children_of(obj):
	"""The `children` dict a device brought, read without triggering a
	ProcessorGroup's __getattr__ (which would emit a remote proxy)."""
	children = getattr(obj, "__dict__", {}).get("children")
	return children if isinstance(children, dict) else None


#from rpyc.core.service import SlaveService
class ScopeAssembly():
	"""
	A ScopeAssembly is a collection of peripheral objects, which are shared
	between different `abstracts`, that create virtual devices.

	Open questions
	--------------

	Does the assembly inherit a basedevice object?
	"""
	current = None
	def __init__(self, name, scopeconfig=None):
		"""
		Create a ScopAssembly object with a given name.
		"""
		self.name = name
		self.abs_name = "Undefined-mystery-detector"
		self.processors = []
		self.actuators = []
		self.detectors = []
		self.devices = {}

		self.all_rep = {"processors": self.processors, 
						"actuators" : self.actuators,
						"detectors" : self.detectors,
						"devices": self.devices}
		self.tree = {}
		self._promoted = {}     ## child name -> device it was promoted from
		self._aliases = {}      ## alias -> (device, child), see alias()
		self._clashes = {}      ## child name -> devices that share it, logged once

		self.main_pg = LinuxProcessorGroup("node")
		self.add_device("node", self.main_pg)
		self.processors.append("node")


		self.exchange = None

		
		## Rewired configuration of the current machine
		if not scopeconfig:
			self.abstractions= {}
		else:
			self.abstractions = scopeconfig["abstractions"]
		ScopeAssembly.current = self

	@atexit.register
	def close():
		"""
		Call the close function on all attached devices.
		"""
		scope = ScopeAssembly.current
		if scope is None:
			return
		seen = set()
		for path, obj in scope.walk():
			if id(obj) in seen:
				continue
			seen.add(id(obj))
			if hasattr(obj, "close"):
				try:
					obj.close()
					log.info(f"Device closed by ScopeAssembly: {path}")
				except Exception as e:
					print(e)
					log.error(f"Device closure failed by ScopeAssembly: {path}")
		log.info(f"ScopeAssmebly {ScopeAssembly.current.name}` dissolved.")

	def __del__(self):
		ScopeAssembly.close()

	def lights(self, a, b, c):
		self.lit.setVs(a, b, c)


	def start_server(self):
		"""
		Start the rpyc server.
		"""
		self.start_rpycserver()

	def open(self, scopeconfig, abstraction=None, raise_exceptions=True):
		"""
		Open the ScopeAssembly with a given scope configuration.
		The scopeconfig provides "expectations" for the attached
		peripherals.

		This block expects configuration snippets of the form:
		devices
			...
			- name
				- kind: detectors.cameras.nullcamera.Camera
				- args: ...
				- kwargs ...
		"""
		log.info("Scanning scope configuration...")

		import sys
		sys.path.append("'/Users/byatharth/code/Trappy-Scopes/scope-cli/")
		for device, device_params in scopeconfig["devices"].items():
			kind = device_params["kind"]
			
			## Try importing the constructor
			try:
				package = kind.rsplit(".", 1)[0]
				object_ = kind.rsplit(".", 1)[1]
				constructor = getattr(import_module(package),object_)
			except ImportError as e:
				log.error(f"Import failed for device: {kind}")
				if raise_exceptions:
					raise e

			## Instantiate constructor
			try:
				build = constructor(*device_params["args"], **device_params["kwargs"])
				self.add_device(device, build, description=device_params["description"])
				log.info(f"Device mounted successfully: {device}")
			except Exception as e:
				log.error(f"Device mount failed: {device} :: {str(e)}")
				if raise_exceptions:
					raise e

	def __abstraction__(self, abstract):
		if abstract in self.abstractions:
			log.info(f"Selected abstraction: {abstract}. Asserting device list:")
			self.abs_name = abstract

			tree = deepcopy(self.abstractions[abstract])
			abstraction = self.abstractions[abstract]
			
			for device in abstraction:
				if not device in self.devices:
					if str(abstraction[device]).lower() == "physical":
						tree[device] = self.add_device(device, PhysicalObject(device))
					elif str(abstraction[device]).lower() == "physical-persistent":
						tree[device] = self.add_device(device, PhysicalObject(device, persistent=True))
					else:
						log.warning("Device creation not formalised yet into abstraction.")
			return tree
		else:
			log.error(f"Abstraction recipie `{abstract}` not found.")


	def __repr__(self):
		return f"< Scope Assembly :: {len(self.devices)} devices :: {self.abs_name}>"

	def __call__(self, command):
		self.main_pg.shell(command)

	def __getitem__(self, device):
		"""scope["lit"], or a tree path for a clashing child: scope["pico_2ch/pumpset"]."""
		if device in self.devices:
			return self.devices[device]
		if isinstance(device, str) and "/" in device:
			dev, child = device.split("/", 1)
			node = self.tree.get(dev)
			if isinstance(node, DeviceNode) and child in node:
				return node[child]
		raise KeyError(device)

	def __contains__(self, device):
		return device in self.devices

	def get_config(self):

		def read_config(device):
			if hasattr(device, "__getstate__"):
				return device.__getstate__()
			elif hasattr(device, "config"):
				return device.config
			else:
				log.warning(f"Device does not contain any configuration: {device}")
				return {}
		return {"processors": list(self.processors), 
				"actuators" : list(self.actuators),
				"detectors" : list(self.detectors),
				"devices": {key: read_config(device) for key, device 
							   in self.devices.items()},
				## every board's children, clashing names included
				"tree": {dev: {child: read_config(obj) for child, obj in node.items()}
						 for dev, node in self.tree.items()
						 if isinstance(node, DeviceNode)}}


	#def __getattr__(self, device):
	#	if device in self.tree:
	#		return self.tree[device]
	#	else:
	#		raise TSDeviceNotRegistered(f"Device not found: {device}")


	def assert_device(self, device):
		"""
		Check whether the device is present, if not, raise an exception.
		"""
		if not device in self.tree:
			### ----- well something went wrong. Dealing with hardware
			raise TSDeviceNotRegistered(f"{device} :: assertion failed. Not registered to the machine.")
			## ------ sucks. Be a big boy and deal with it.
		else:
			return True

	def draw_tree(self):
		"""
		Draws the current tree.
		"""
		from rich.panel import Panel
		tree = Tree(Panel.fit(f"{self.name} :: [blue bold]{self.abs_name}[default] running on [yellow]{self.main_pg.name}[default]", style="yellow", border_style="bold"))
		
		def add_dict_to_tree(tree, dictionary):
			for key, value in dictionary.items():
				if isinstance(value, DeviceNode):
					subtree = tree.add(f"[bold]{key}[/bold]: {value.device}")
					add_dict_to_tree(subtree, value)
				elif isinstance(value, dict):
					subtree = tree.add(f"[bold]{key}[/bold]")
					add_dict_to_tree(subtree, value)
				else:
					type_ = [list_name for list_name, lst in self.all_rep.items() if key in lst]
					kind = type_[0] if type_ else "child"
					tree.add(f"[yellow]{key}[default]: {value} :: [green] [[ {kind} ]] [default]")

		## Start recursion
		add_dict_to_tree(tree, self.tree)
		from rich.align import Align
		print(Align.center(Panel(tree, style="yellow", title="ScopeAssembly")))

	## Names a mounted device may never take as scope.<name>.
	CORE_ATTRS = {"name", "abs_name", "processors", "actuators", "detectors",
				  "devices", "all_rep", "tree", "main_pg", "exchange",
				  "abstractions", "current", "CORE_ATTRS"}

	def _reserved(self, name):
		return (name.startswith("_") or name in ScopeAssembly.CORE_ATTRS
				or name in dir(ScopeAssembly))

	def add_device(self, name, deviceobj, description=None):
		"""
		Mount a device at the top of the tree.

		A device that brought children (a Pico after its handshake) becomes a
		DeviceNode; its children are promoted to scope.<name> when unique. The
		device itself is always scope.devices[name], and scope.<name> unless the
		name is a scope attribute. Mounting the same name again replaces it.
		"""
		children = _children_of(deviceobj)
		if children is not None:
			self.tree[name] = DeviceNode(deviceobj, children)
			deviceobj.__dict__["scope_key"] = name     ## re-handshake finds its node
		else:
			self.tree[name] = deviceobj
		self.devices[name] = deviceobj
		if self._reserved(name):
			log.error(f"ScopeAssembly: `{name}` is a scope attribute -- mounted as "
					  f"scope['{name}'] only, not scope.{name}.")
		else:
			setattr(self, name, deviceobj)
		self._promote()
		return self.devices[name]

	def walk(self):
		"""(path, object) for every top-level device and every child."""
		for dev, node in self.tree.items():
			if isinstance(node, DeviceNode):
				yield dev, node.device
				for child, obj in node.items():
					yield f"{dev}/{child}", obj
			else:
				yield dev, node

	def _promote(self):
		"""Recompute which child names are reachable as scope.<name>.

		Order independent: run after every mount, so a later board that brings
		a clashing name takes the earlier promotion back down.
		"""
		## take every previous promotion down
		for child in list(self._promoted):
			self.devices.pop(child, None)
			self.__dict__.pop(child, None)
		self._promoted = {}

		owners = {}
		for dev, node in self.tree.items():
			if isinstance(node, DeviceNode):
				for child in node:
					owners.setdefault(child, []).append(dev)

		for child, devs in owners.items():
			blocked = len(devs) > 1
			for dev in devs:
				proxy = self.tree[dev][child]
				if "shelf_blocked" in getattr(proxy, "__dict__", {}):
					proxy.shelf_blocked = blocked
			if child in self.tree or self._reserved(child):
				self._log_clash(child, devs, "top-level device or scope attribute")
				continue
			if blocked:
				self._log_clash(child, devs, "several devices")
				continue
			obj = self.tree[devs[0]][child]
			self.devices[child] = obj
			setattr(self, child, obj)
			self._promoted[child] = devs[0]

		for alias, (dev, child) in self._aliases.items():
			node = self.tree.get(dev)
			if isinstance(node, DeviceNode) and child in node:
				self.devices[alias] = node[child]
				setattr(self, alias, node[child])
				self._promoted[alias] = dev

	def _log_clash(self, child, devs, why):
		key = (tuple(devs), why)
		if self._clashes.get(child) == key:
			return
		self._clashes[child] = key
		paths = ", ".join(f"scope.tree['{d}']['{child}']" for d in devs)
		log.warning(f"ScopeAssembly: `{child}` not mounted as scope.{child} -- "
					f"name used by {why}. Reach it as {paths}, or "
					f"scope.alias('<new name>', '<device>', '{child}').")

	def alias(self, alias, device, child):
		"""Mount tree[device][child] as scope.<alias>, e.g. after a clash:

		    scope.alias("pumpset_2ch", "pico_2ch", "pumpset")
		"""
		node = self.tree.get(device)
		if not isinstance(node, DeviceNode) or child not in node:
			raise KeyError(f"{device}/{child} is not in the tree")
		if self._reserved(alias) or alias in self.tree:
			raise ValueError(f"`{alias}` is taken by the scope or a device")
		self._aliases[alias] = (device, child)
		self._promote()
		return node[child]




	def __device_type__(self, device):
		"""
		Autoscans and appends the device type to its respectie list.
		Assumes that the devices have an attribute called "name" and the name is unique.
		"""
		devmap = {"actuator": BaseActuator, "sensor": BaseSensor, "device": BaseDevice}
		desmap = {"actuator": self.actuators, "sensor": self.sensors, "basedevice": self.devices}

		for id_, devtype in devmap.items():
			if isinstance(device, devtype) or ("proxy" in device.__repr__().lower() 
												and
												id_     in device.__repr__().lower()):
				desmap[id_][device.name] = device
				log.info(f"{device.name} : is identified as a(n) {id_}.")
				return True
		log.error(f"{device.name} : could not be identified. Ignoring it.")
		return False


	#### -------------- #####
