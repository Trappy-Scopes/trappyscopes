from abc import abstractmethod
import logging as log
import os
from ..physical import PhysicalObject, shelf_exists
import datetime

class ProcessorGroup:

	def __init__(self, name):
		self.name = name
		self.config = {}

	@abstractmethod
	def exec(self, command):
		pass

	@abstractmethod
	def close(self):
		pass

	@abstractmethod
	def shell(self, command):
		pass

	@abstractmethod
	def __call__(self, command):
		pass

	def set_time(self):
		"""Bring this processor group's clock to the right time.

		Each kind decides what that means: a Linux machine checks that NTP keeps
		its clock right, a MicroPython board copies the time of the machine it is
		attached to. Nothing calls this on its own: the caller chooses, and checks
		the machine first when a board inherits its time.

		Returns a dict of what was found or done, or None when the group has no
		clock of its own (this default).

		AI Generated (Claude, Anthropic), 2026-11-16.
		"""
		return None

	def emit_proxy(self, object_, *args, **kwargs):
		return ProcessorGroup.Proxy(object_, self)

	def __getattr__(self, fn):
		return self.emit_proxy(fn)

	class Proxy:
		def __init__(self, object_, device):
			self.obj = object_ ## Name of the object on the parent "device"
			self.device = device
			self.config = {}
			self._params = None
			## Set by ScopeAssembly while another device has a child of the
			## same name: the shelf is keyed by the bare name, so the two would
			## share one file. 9 Dec 2026, AI Generated (Claude).
			self.shelf_blocked = False

			log.debug(f"Created ProcessorGroup.Proxy: {self.obj}")

		## The shelf is attached on first use, not when the proxy is made:
		## every attribute access (scope.pico.pumpset.state) builds a proxy,
		## and the old check ran a stat for each one.
		@property
		def params(self):
			if (self._params is None and not self.shelf_blocked
					and shelf_exists(self.obj)):
				self._params = PhysicalObject(self.obj, persistent=True)
			return self._params

		@params.setter
		def params(self, value):
			self._params = value

		def make_persist(self):
			if self.shelf_blocked:
				log.error(f"{self.obj}: no shelf -- another device has a child of "
						  f"the same name. Rename one board first.")
				return None
			self.params = PhysicalObject(self.obj, persistent=True)
			self.params["created"] = datetime.datetime.now()
			print(self.params)
			return self.params

		def close(self):
			log.debug(f"Closed proxy object: {self.obj}")


		def __getitem__(self, key):
			if isinstance(key, str):
				return self.__getattr__(f"__getitem__('{key}')")
			else:
				return self.__getattr__(f"__getitem__({key})")


		def __getattr__(self, fn, *args, **kwargs):
			if fn != "print":
				return ProcessorGroup.Proxy(f"{self.obj}{'.'*bool(self.obj)}{fn}", self.device)
			else:
				def __print_implementer__(*args, **kwargs): ## maybe return a recursive
					return self.device(f"print{self.__getattr__(*args,  **kwargs)}")
				return __print_implementer__

		def __call__(self, *args, **kwargs):
			return self.device(self.__exec_str__("", *args, **kwargs))
			
		def __exec_str__(self, fn, *args, **kwargs):
			args_str = ""
			kwargs_str = ""

			if len(args) != 0:
				args_str = str(list(args)).strip('[').strip(']')
			optional_comma = ', '*(len(args)!=0 and len(kwargs) != 0)
			if len(kwargs) != 0:
				for i, key in enumerate(kwargs):
					if isinstance(kwargs[key], str):
						obj = f"'{str(kwargs[key])}'"
					else:
						obj = str(kwargs[key])
					kwargs_str += (str(key) + "=" + obj)
					if i != len(kwargs)-1:
						kwargs_str += ", "

			construction = f"{self.obj}{fn}({args_str}{optional_comma}{kwargs_str})"
			log.debug(f"Construction: {construction}")
			return construction

		def __repr__(self):
			return f"< {self.device} :: ProcessorGroup.Proxy on {self.device} >"

		def __getstate__(self):
			if self.params is not None:
				return {"config":self.config, "params":self.params.__getstate__()} ## If it is indeed defined
			else:
				return {"config":self.config, "params":self.params}


		def close(self):
			log.debug(f"Proxy device closed: {self}.")