# +----------------------------------------------------------------------------+
# | Author    : Yatharth Bhasin (yatharth1997+ts@gmail.com)                    |
# | Date      : December 2026                                                  |
# | Copyright (c) 2026 Yatharth Bhasin                                         |
# | License-Identifier: MIT                                                    |
# +----------------------------------------------------------------------------+
"""
AI Generated -- new file, Claude (Anthropic), 2026-12.

Allied Vision Alvium cameras (USB3, Vimba X through vmbpy), with the same
interface as detectors/cameras/rpi_hq_picam2.py, so scripts written for the Pi
camera run unchanged:

    devices:
      cam:
        kind: detectors.cameras.alliedvision.Camera
        args: []
        kwargs: {}

    scope.cam.read("vid_mjpeg_tpts", "a.mjpeg", tsec=60, quality=95)
    scope.cam.cam.video_configuration.controls.ExposureTime = 10000

Two layers, as on the Pi:
  Camera            scope.cam       read() modes, open/close/configure, config,
                                    controls, options
  Picamera2Compat   scope.cam.cam   the part of Picamera2 the scripts use:
                                    video/still_configuration, options, frames,
                                    pre/post_callback, start/stop, recording,
                                    capture_array/_file/_metadata

Files are the Pi's: .mjpeg (concatenated JPEGs) with a .tpts beside it
("# timecode format v2", one line per frame, ms since the file's first
frame). Lossless counterparts with the same signatures write a raw .npy
stack instead: stack_tpts <-> vid_mjpeg_tpts, stack_tpts_multi <->
vid_mjpeg_tpts_multi. Every stack and MJPEG file also gets <stem>.frames.csv
(frame id, camera ns, host ns) so dropped frames are visible as id gaps.

Defaults (Mjet, 2026-12-02): Mono8, a centred 3072x3072 crop at 25.0 fps
(the sensor's limit at 3072 rows is 25.4), DeviceLinkThroughputLimit 450 MB/s.
The frame rate depends only on the number of rows; width only changes data.

One VmbSystem session for the object's life: Vimba X can fail to initialise
a camera when the API is started and stopped repeatedly in one process.
"""

import csv
import gc
import logging as log
import math
import os
import queue
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from detectors.cameras.abstractcamera import Camera as AbstractCamera

try:
	import simplejpeg
except ImportError:                     # MJPEG modes need it; the rest do not
	simplejpeg = None


def _gentl_path():
	"""Make sure GENICAM_GENTL64_PATH is set before Vimba X starts. A login
	shell sets it from /etc/profile.d (Vimba X's Install_GenTL_Path.sh), but a
	process started without one (tmux, systemd, cron) does not, and vmbpy then
	fails with "Encountered an error loading Transport Layers". Falls back to
	that profile.d file, then to the cti folder of a Vimba X install."""
	import glob
	import re
	if os.environ.get("GENICAM_GENTL64_PATH", "").strip(":"):
		return os.environ["GENICAM_GENTL64_PATH"]
	found = []
	for prof in glob.glob("/etc/profile.d/*GenTL*"):
		try:
			found += [p for p in re.findall(r'"([^"]+/cti)"', open(prof).read()) if os.path.isdir(p)]
		except OSError:
			pass
	if not found:
		found = sorted(glob.glob("/opt/VimbaX*/cti") + glob.glob(os.path.expanduser("~/*/VimbaX*/VimbaX_*/cti")))[-1:]
	if found:
		os.environ["GENICAM_GENTL64_PATH"] = ":".join(found)
		log.info(f"TS::Camera::Alvium GENICAM_GENTL64_PATH was unset; using {found}")
	return os.environ.get("GENICAM_GENTL64_PATH")


def _vmbpy():
	"""Imported lazily, so this module loads (and its tests run) without Vimba X."""
	_gentl_path()
	import vmbpy
	return vmbpy


def _guarded(fn, timeout, what):
	"""Run fn on a daemon thread; TimeoutError if it does not return in time
	(same helper as rpi_hq_picam2)."""
	box = {}

	def run():
		try:
			box["value"] = fn()
		except BaseException as e:
			box["error"] = e

	t = threading.Thread(target=run, daemon=True, name=f"guarded-{what}")
	t.start()
	t.join(timeout)
	if t.is_alive():
		raise TimeoutError(f"{what} did not return within {timeout} s")
	if "error" in box:
		raise box["error"]
	return box.get("value")


# ------------------------------------------------------------ configuration --

class _Controls:
	"""Attribute-style controls (`cfg.controls.ExposureTime = 10000`) backed by
	a plain dict, which is what Camera.controls and config["controls"] are."""

	def __init__(self, d):
		object.__setattr__(self, "_d", d)

	def __getattr__(self, k):
		try:
			return self._d[k]
		except KeyError:
			raise AttributeError(k)

	def __setattr__(self, k, v):
		self._d[k] = v

	def __repr__(self):
		return f"Controls({self._d})"


class _Configuration:
	"""picamera2-style configuration: .size, .buffer_count, .queue, .sensor,
	.controls; also usable as a dict (config["controls"], config["main"])."""

	def __init__(self, d):
		object.__setattr__(self, "_d", d)

	@property
	def controls(self):
		return _Controls(self._d["controls"])

	@property
	def size(self):
		return tuple(self._d["main"]["size"])

	@size.setter
	def size(self, v):
		self._d["main"]["size"] = tuple(v)

	def __getattr__(self, k):
		if k in self._d:
			return self._d[k]
		raise AttributeError(k)

	def __setattr__(self, k, v):
		if k in ("size",):
			object.__setattr__(self, k, v)
		else:
			self._d[k] = v

	def __getitem__(self, k):
		return self._d[k]

	def __setitem__(self, k, v):
		self._d[k] = v

	def get(self, k, default=None):
		return self._d.get(k, default)

	def items(self):
		return self._d.items()

	def copy(self):
		return self


class _Request:
	"""What pre_callback/post_callback receive, like a picamera2 request."""

	def __init__(self, array, metadata):
		self.array, self.metadata = array, metadata

	def make_array(self, name="main"):
		return self.array

	def get_metadata(self):
		return self.metadata


# ------------------------------------------------------------------ encoders --

class JpegEncoderGrayChannel:
	"""JPEG encoder with the constructor of rpi_hq_picam2.JpegEncoderGrayChannel.
	The Alvium is monochrome, so every channel is the one plane; `channel`
	and `intensity_channels` are accepted for compatibility."""

	def __init__(self, *args, q=95, num_threads=4, channel="r", intensity_channels=(), **kwargs):
		self.q, self.num_threads, self.channel = int(q), int(num_threads), channel
		self.intensity_channels = tuple(intensity_channels)

	def __repr__(self):
		return f"{type(self).__name__}(q={self.q}, num_threads={self.num_threads})"

	def encode(self, array):
		if simplejpeg is None:
			raise RuntimeError("simplejpeg is not installed (AlliedVisionCamera profile)")
		a = array if array.ndim == 3 else array[..., None]
		return simplejpeg.encode_jpeg(np.ascontiguousarray(a), quality=self.q, colorspace="GRAY")

	def record(self, array, metadata):
		"""Per-frame hook, called from the encoder threads."""

	def drain(self):
		return []


class JpegEncoderGrayRedCh(JpegEncoderGrayChannel):
	pass


class JpegEncoderRedWithBGStats(JpegEncoderGrayChannel):
	"""Keeps rpi_hq_picam2's interface. On a mono camera there is no blue or
	green: each batch row is (camera ns, mean, max) of the one plane."""

	def __init__(self, *args, flush_fn=None, flush_interval_s=60.0, **kwargs):
		super().__init__(*args, **kwargs)
		self.flush_fn, self.flush_interval_s = flush_fn, flush_interval_s
		self._rows, self._lock, self._t = [], threading.Lock(), time.monotonic()

	def record(self, array, metadata):
		row = (metadata.get("SensorTimestamp"), float(array.mean()), int(array.max()))
		with self._lock:
			self._rows.append(row)
			due = self.flush_fn and time.monotonic() - self._t >= self.flush_interval_s
			batch = self.drain_locked() if due else None
		if batch:
			self.flush_fn(batch)

	def drain_locked(self):
		batch, self._rows, self._t = self._rows, [], time.monotonic()
		return batch

	def drain(self):
		with self._lock:
			return self.drain_locked()


# ------------------------------------------------------------------- outputs --

def _tpts_open(path):
	f = open(path, "w")
	f.write("# timecode format v2\n")
	return f


def _frames_csv_open(path):
	f = open(path, "w", newline="")
	f.write("frame_id,camera_ns,host_ns\n")
	return f


class _FileSet:
	"""One output file (.mjpeg or .npy) with its .tpts and .frames.csv."""

	def __init__(self, filename, tpts=None):
		self.filename = filename
		stem = os.path.splitext(filename)[0]
		self.tpts_path = tpts or stem + ".tpts"
		self.csv_path = stem + ".frames.csv"
		self.first_ns = None
		self.frames = 0
		self.tpts = _tpts_open(self.tpts_path)
		self.csv = _frames_csv_open(self.csv_path)

	def stamp(self, meta):
		ts = meta["SensorTimestamp"]
		if self.first_ns is None:
			self.first_ns = ts
		us = (ts - self.first_ns) // 1000
		self.tpts.write(f"{us // 1000}.{us % 1000:03d}\n")
		self.csv.write(f"{meta['FrameId']},{ts},{meta['HostNs']}\n")
		self.frames += 1

	def close(self):
		for f in (self.tpts, self.csv):
			try:
				f.close()
			except Exception:
				pass


class _MjpegFile(_FileSet):
	def __init__(self, filename, tpts=None):
		super().__init__(filename, tpts)
		self.f = open(filename, "wb")

	def write(self, jpeg, meta):
		self.f.write(jpeg)
		self.stamp(meta)

	def close(self):
		try:
			self.f.close()
		finally:
			super().close()


_NPY_HEADER = 256        # fixed size, so the true frame count can be written at the end


def _npy_header(shape, dtype):
	d = "{'descr': %r, 'fortran_order': False, 'shape': %r, }" % (np.dtype(dtype).str, tuple(shape))
	body = d.ljust(_NPY_HEADER - 10 - 1) + "\n"
	return b"\x93NUMPY\x01\x00" + len(body).to_bytes(2, "little") + body.encode("latin1")


def finalize_npy(path, frame_shape=None, dtype=None):
	"""Write the true frame count into a stack's header, from the file size.
	Also repairs a stack left behind by a crash (its header still says 0)."""
	with open(path, "r+b") as f:
		head = f.read(_NPY_HEADER).decode("latin1")
		if frame_shape is None:
			import ast
			d = ast.literal_eval(head[10:].strip())
			frame_shape, dtype = d["shape"][1:], d["descr"]
		frame_bytes = int(np.prod(frame_shape)) * np.dtype(dtype).itemsize
		size = os.path.getsize(path) - _NPY_HEADER
		n = size // frame_bytes
		f.truncate(_NPY_HEADER + n * frame_bytes)
		f.seek(0)
		f.write(_npy_header((n, *frame_shape), dtype))
	return n


class _NpyFile(_FileSet):
	"""Raw, lossless stack: header first (count fixed at close), then frames."""

	def __init__(self, filename, tpts=None):
		super().__init__(filename, tpts)
		self.f = open(filename, "wb")
		self.f.write(b"\0" * _NPY_HEADER)
		self.shape = self.dtype = None

	def write(self, array, meta):
		if self.shape is None:
			self.shape, self.dtype = array.shape, array.dtype
		self.f.write(memoryview(np.ascontiguousarray(array)).cast("B"))
		self.stamp(meta)

	def close(self):
		try:
			self.f.close()
			if self.shape is not None:
				finalize_npy(self.filename, self.shape, self.dtype)
			else:
				with open(self.filename, "wb") as f:
					f.write(_npy_header((0, 0, 0), np.uint8))
		finally:
			super().close()


class _Recorder:
	"""Frames -> (encoder threads) -> one ordered writer -> the current file.
	split_output() switches files between two frames, without stopping the
	camera, like picamera2's SplittableOutput."""

	def __init__(self, encoder, filename, kind="mjpeg", pre_callback=None, post_callback=None,
				 queue_frames=32):
		self.encoder, self.kind = encoder, kind
		self.pre_callback, self.post_callback = pre_callback, post_callback
		self.q = queue.Queue(maxsize=queue_frames)
		self.pool = ThreadPoolExecutor(max_workers=encoder.num_threads) if kind == "mjpeg" else None
		self.pending = deque()
		self.cv = threading.Condition()
		self.out = self._open(filename)
		self.switch_to = None
		self.switched = threading.Event()
		self.written = self.dropped = 0
		self.error = None
		self.stopping = False
		self.t_in = threading.Thread(target=self._feed, daemon=True, name="recorder-feed")
		self.t_out = threading.Thread(target=self._write, daemon=True, name="recorder-write")
		self.t_in.start()
		self.t_out.start()

	def _open(self, filename, tpts=None):
		return _MjpegFile(filename, tpts) if self.kind == "mjpeg" else _NpyFile(filename, tpts)

	def put(self, array, meta):
		"""Called from the frame handler: never blocks."""
		try:
			self.q.put_nowait((array, meta))
		except queue.Full:
			self.dropped += 1

	def _work(self, array, meta):
		req = _Request(array, meta)
		if self.pre_callback:
			self.pre_callback(req)
		data = self.encoder.encode(req.array) if self.kind == "mjpeg" else req.array
		self.encoder.record(req.array, meta)
		if self.post_callback:
			self.post_callback(req)
		return data

	def _feed(self):
		while True:
			item = self.q.get()
			if item is None:
				with self.cv:
					self.pending.append(None)
					self.cv.notify()
				return
			array, meta = item
			if self.pool:
				fut = self.pool.submit(self._work, array, meta)
			else:
				fut = _Done(self._work, array, meta)
			with self.cv:
				self.pending.append((fut, meta))
				self.cv.notify()

	def _write(self):
		while True:
			with self.cv:
				while not self.pending:
					self.cv.wait()
				item = self.pending.popleft()
			if item is None:
				return
			fut, meta = item
			try:
				data = fut.result()
				if self.switch_to is not None:
					self.out.close()
					self.out = self._open(*self.switch_to)
					self.switch_to = None
					self.switched.set()
				self.out.write(data, meta)
				self.written += 1
			except Exception as e:
				self.error = f"{type(e).__name__}: {e}"
				log.error(f"TS::Camera recorder: {self.error}")

	def split_output(self, filename, tpts=None):
		"""Switch to a new file at the next frame; returns once it is written
		(so a stall shows up here, as on the Pi)."""
		self.switched.clear()
		self.switch_to = (filename, tpts)
		self.switched.wait()

	def stop(self):
		self.q.put(None)
		self.t_in.join()
		self.t_out.join()
		if self.pool:
			self.pool.shutdown(wait=True)
		self.out.close()


class _Done:
	"""A completed 'future' for the lossless path (no encoding)."""

	def __init__(self, fn, *args):
		self.value = fn(*args)

	def result(self):
		return self.value


# --------------------------------------------------------- Picamera2Compat --

class Picamera2Compat:
	"""The part of Picamera2 that trappyscopes scripts reach through
	scope.cam.cam, implemented on vmbpy. Not a full Picamera2."""

	def __init__(self, owner):
		self.owner = owner
		self.options = owner.options
		self.video_configuration = _Configuration(owner.config)
		self.still_configuration = self.video_configuration
		self.pre_callback = None
		self.post_callback = None
		self.frames = 0                 # frames delivered by the camera (stall detection)
		self.dropped = 0
		self.incomplete = 0
		self.is_open = False
		self.started = False
		self.recorder = None
		self._latest = None
		self._want_latest = threading.Event()
		self._got_latest = threading.Event()
		self.title_fields = []

	## -- configurations
	def create_video_configuration(self, main=None, controls=None, buffer_count=None, **kwargs):
		cfg = self.owner.config
		if isinstance(main, dict) and "size" in main:
			cfg["main"]["size"] = tuple(main["size"])
		if controls:
			cfg["controls"].update(controls)
		if buffer_count:
			cfg["buffer_count"] = buffer_count
		return self.video_configuration

	def create_still_configuration(self, main=None, **kwargs):
		if isinstance(main, dict) or main is None:
			return self.create_video_configuration(main=main, **kwargs)
		return self.create_video_configuration(main={"size": main.get("size")}, **kwargs)

	def configure(self, cfg=None):
		self.owner.apply()

	## -- streaming
	def _handler(self, cam, stream, frame):
		vmbpy = _vmbpy()
		try:
			if frame.get_status() != vmbpy.FrameStatus.Complete:
				self.incomplete += 1
				return
			self.frames += 1
			rec, want = self.recorder, self._want_latest.is_set()
			if rec is None and not want:
				return
			meta = {"FrameId": frame.get_id(), "SensorTimestamp": frame.get_timestamp(),
					"HostNs": time.time_ns(), **self.owner.metadata_static}
			array = frame.as_numpy_ndarray()[..., 0].copy()
			if want:
				self._latest = (array, meta)
				self._want_latest.clear()
				self._got_latest.set()
			if rec is not None:
				rec.put(array, meta)
		finally:
			cam.queue_frame(frame)              # always, and last

	def start(self, *args, **kwargs):
		if self.started:
			return
		if not self.is_open:
			self.owner.open()
		self.owner.vcam.start_streaming(self._handler,
										buffer_count=int(self.owner.config.get("buffer_count", 16)))
		self.started = True

	def stop(self):
		if self.started:
			try:
				self.owner.vcam.stop_streaming()
			finally:
				self.started = False

	## -- capture
	def capture_request(self, timeout=10):
		was = self.started
		self.start()
		self._got_latest.clear()
		self._want_latest.set()
		if not self._got_latest.wait(timeout):
			raise TimeoutError(f"no frame within {timeout} s")
		if not was:
			self.stop()
		return self._latest

	def capture_array(self, name="main", timeout=10):
		return self.capture_request(timeout)[0]

	def capture_metadata(self, timeout=10):
		return self.capture_request(timeout)[1]

	def capture_file(self, filename, name="main", **kwargs):
		array, meta = self.capture_request()
		_save_image(filename, array, self.options.get("quality", 95))
		return meta

	def start_and_capture_file(self, filename="image.jpg", delay=1, show_preview=False, **kwargs):
		self.start()
		time.sleep(delay)
		meta = self.capture_file(filename)
		self.stop()
		return meta

	## -- recording
	def start_recording(self, encoder=None, output=None, pts=None, kind="mjpeg"):
		encoder = encoder or JpegEncoderGrayRedCh(q=self.options.get("quality", 95))
		if isinstance(output, str) or output is None:
			output = output or "prerec.mjpeg"
		self.recorder = _Recorder(encoder, output, kind=kind,
								  pre_callback=self.pre_callback, post_callback=self.post_callback)
		self.dropped = 0
		self.start()
		return self.recorder

	def stop_encoder(self, *args):
		rec, self.recorder = self.recorder, None
		if rec is not None:
			rec.stop()
			self.dropped += rec.dropped
		return rec

	def stop_recording(self):
		self.stop()
		return self.stop_encoder()

	## -- no-ops on a headless board
	def start_preview(self, *args, **kwargs):
		pass

	def stop_preview(self, *args, **kwargs):
		pass

	def set_overlay(self, *args, **kwargs):
		pass

	def close(self):
		self.owner.close()


def _save_image(filename, array, quality=95):
	ext = os.path.splitext(filename)[1].lower()
	if ext == ".npy":
		np.save(filename, array)
	elif ext in (".jpg", ".jpeg"):
		with open(filename, "wb") as f:
			f.write(JpegEncoderGrayChannel(q=quality).encode(array))
	else:                                    # .png, .tif(f), .bmp ... through Pillow
		from PIL import Image
		Image.fromarray(array).save(filename)


# --------------------------------------------------------------- the camera --

class Camera(AbstractCamera):
	"""Allied Vision Alvium, with rpi_hq_picam2.Camera's interface."""

	DEFAULT_SIZE = (3072, 3072)
	DEFAULT_FPS = 25.0
	LINK_LIMIT_MBPS = 450

	def __init__(self):
		self.vmb = None
		self.vcam = None
		self.opentime_ns = None
		self.actions = {
			"preview": self.preview,
			"img": self.__image__,
			"timelapse": self.__timelapse__,
			"vid": self.__video__,
			"vid_noprev": self.__video_noprev__,
			"vid_mjpeg_tpts": self.__vid_mjpeg_tpts__,
			"vid_mjpeg_tpts_multi": self.__vid_mjpeg_tpts_multi__,
			"img_formatted": self.__image_fomatted__,
			"lux_estimate": self.__lux_estimate__,
			## lossless counterparts, same signatures
			"stack_tpts": self.__stack_tpts__,
			"stack_tpts_multi": self.__stack_tpts_multi__,
		}
		self.options = {"quality": 95, "compression": 0, "compress_level": 0,
						"link_limit_MBps": self.LINK_LIMIT_MBPS, "pixel_format": "Mono8",
						"encoder_threads": 4,
						## A Vimba X Viewer settings file (File > Save camera settings, XML).
						## When set, apply() loads it into the camera instead of writing
						## config/controls, reads every setting back, and records any value
						## that did not take in config["readback"]["settings_file_mismatches"].
						"settings_file": None}
		self.controls = {"ExposureTime": 18 * 1000, "AnalogueGain": 1.0, "AeEnable": False,
						 "AwbEnable": False, "ColourGains": (0.0, 0.0), "Contrast": 2.0,
						 "FrameRate": self.DEFAULT_FPS}
		self.config = {"main": {"size": self.DEFAULT_SIZE, "format": "Mono8"},
					   "controls": self.controls, "buffer_count": 16, "queue": False,
					   "sensor": {}, "readback": {}}
		self.metadata_static = {}
		self.preview_type = None
		self.preview_options = {}
		self.cam = Picamera2Compat(self)
		self._ignored_logged = set()

	## ------------------------------------------------------ open / close --
	def _system(self):
		if self.vmb is None:
			vmbpy = _vmbpy()
			self.vmb = vmbpy.VmbSystem.get_instance()
			self.vmb.__enter__()
			import atexit
			atexit.register(self._shutdown)
		return self.vmb

	def _shutdown(self):
		try:
			self.close()
		finally:
			if self.vmb is not None:
				try:
					self.vmb.__exit__(None, None, None)
				except Exception:
					pass
				self.vmb = None

	def open(self):
		if self.cam.is_open:
			return
		vmb = self._system()
		cams = vmb.get_all_cameras()
		if not cams:
			raise RuntimeError("no Allied Vision camera found (GENICAM_GENTL64_PATH set? cable?)")
		self.vcam = cams[0]
		self.vcam.__enter__()
		self.cam.is_open = True
		self.opentime_ns = time.perf_counter()
		log.info(f"TS::Camera::Alvium {self.vcam.get_model()} {self.vcam.get_serial()} opened.")

	def is_open(self):
		return self.cam.is_open

	def close(self):
		if not self.cam.is_open:
			return
		try:
			if self.cam.recorder is not None:
				self.cam.stop_recording()
			self.cam.stop()
		finally:
			try:
				self.vcam.__exit__(None, None, None)
			finally:
				self.cam.is_open = False
				dur = f"{time.perf_counter() - self.opentime_ns:.2f} s" if self.opentime_ns else "?"
				log.info(f"TS::Camera::Alvium closed after {dur}.")

	## ----------------------------------------------------------- settings --
	def _f(self, name):
		return self.vcam.get_feature_by_name(name)

	def _has(self, name):
		try:
			self.vcam.get_feature_by_name(name)
			return True
		except Exception:
			return False

	def configure(self, *args, **kwargs):
		"""Apply config/controls/options to the camera (open it if needed)."""
		self.apply()
		log.info("Camera configured.")

	def apply(self):
		if not self.cam.is_open:
			self.open()
		vmbpy = _vmbpy()
		restart = self.cam.started
		self.cam.stop()
		f = self._f
		c = self.controls
		if self.options.get("settings_file"):
			return self._apply_settings_file(restart)
		## throughput limit first: it bounds the frame rate the camera offers
		f("DeviceLinkThroughputLimitMode").set("On")
		lim = f("DeviceLinkThroughputLimit")
		lo, hi = lim.get_range()
		lim.set(int(min(max(self.options["link_limit_MBps"] * 1e6, lo), hi)))
		self.vcam.set_pixel_format(getattr(vmbpy.PixelFormat, self.options.get("pixel_format", "Mono8")))
		## ROI, centred; width in steps of 8, height and offsets in steps of 2
		w, h = self.config["main"]["size"]
		wmax, hmax = f("WidthMax").get(), f("HeightMax").get()
		w = max(8, min(int(w) // 8 * 8, wmax))
		h = max(8, min(int(h) // 2 * 2, hmax))
		f("OffsetX").set(0)
		f("OffsetY").set(0)
		f("Width").set(w)
		f("Height").set(h)
		f("OffsetX").set((wmax - w) // 2 // 2 * 2)
		f("OffsetY").set((hmax - h) // 2 // 2 * 2)
		## exposure
		f("ExposureAuto").set("Continuous" if c.get("AeEnable") else "Off")
		if not c.get("AeEnable") and c.get("ExposureTime"):
			f("ExposureTime").set(float(c["ExposureTime"]))
		## gain: analogue gain (x) -> dB
		if c.get("AnalogueGain"):
			g = f("Gain")
			glo, ghi = g.get_range()
			g.set(min(max(20 * math.log10(max(float(c["AnalogueGain"]), 1e-3)), glo), ghi))
		## frame rate: FrameRate, or FrameDurationLimits (us) as on the Pi
		fps = c.get("FrameRate")
		if not fps and c.get("FrameDurationLimits"):
			fps = 1e6 / max(c["FrameDurationLimits"])
		if fps:
			f("AcquisitionFrameRateEnable").set(True)
			fr = f("AcquisitionFrameRate")
			frlo, frhi = fr.get_range()
			fr.set(min(max(float(fps), frlo), frhi))
		else:
			f("AcquisitionFrameRateEnable").set(False)
		ignored = {k for k in c if k not in ("ExposureTime", "AnalogueGain", "AeEnable",
											 "FrameRate", "FrameDurationLimits")}
		for k in ignored - self._ignored_logged:
			log.info(f"TS::Camera::Alvium control {k} has no effect on this camera; recorded only.")
		self._ignored_logged |= ignored
		## read back what the camera actually does
		rb = {"model": self.vcam.get_model(), "serial": self.vcam.get_serial(),
			  "firmware": f("DeviceFirmwareVersion").get(),
			  "pixel_format": str(self.vcam.get_pixel_format()).split(".")[-1],
			  "width": f("Width").get(), "height": f("Height").get(),
			  "offset_x": f("OffsetX").get(), "offset_y": f("OffsetY").get(),
			  "exposure_us": round(f("ExposureTime").get(), 2),
			  "gain_db": round(f("Gain").get(), 3),
			  "frame_rate": round(f("AcquisitionFrameRate").get(), 3),
			  "link_limit_MBps": lim.get() / 1e6}
		self.config["readback"] = rb
		self.config["sensor"] = {"output_size": (rb["width"], rb["height"])}
		self.metadata_static = {"ExposureTime": int(rb["exposure_us"]),
								"AnalogueGain": round(10 ** (rb["gain_db"] / 20), 4),
								"FrameDuration": int(1e6 / rb["frame_rate"]) if rb["frame_rate"] else None}
		if restart:
			self.cam.start()
		return rb

	## Settings compared after loading a settings file: (feature, selector feature, selector value)
	SETTINGS_CHECK = (("Width", None, None), ("Height", None, None), ("OffsetX", None, None),
					  ("OffsetY", None, None), ("PixelFormat", None, None), ("ExposureAuto", None, None),
					  ("ExposureTime", None, None), ("GainAuto", None, None), ("Gain", "GainSelector", "All"),
					  ("AcquisitionFrameRateEnable", None, None), ("AcquisitionFrameRate", None, None),
					  ("DeviceLinkThroughputLimitMode", None, None), ("DeviceLinkThroughputLimit", None, None),
					  ("Gamma", None, None), ("BlackLevel", "BlackLevelSelector", "All"),
					  ("ContrastEnable", None, None), ("Sharpness", None, None),
					  ("BinningHorizontal", "BinningSelector", "Digital"),
					  ("BinningVertical", "BinningSelector", "Digital"),
					  ("CorrectionMode", "CorrectionSelector", "DefectPixelCorrection"),
					  ("ReverseX", None, None), ("ReverseY", None, None), ("SensorShutterMode", None, None),
					  ("TriggerMode", "TriggerSelector", "FrameStart"))

	@staticmethod
	def _settings_file_values(path):
		"""{(feature, selector, selector value): value} from a Vimba X settings XML."""
		import xml.etree.ElementTree as ET
		dev = ET.parse(os.path.expanduser(path)).getroot().find("CameraInfo/RemoteDevice")
		out = {}
		for el in dev:
			if el.tag == "Feature":
				out[(el.get("Name"), None, None)] = el.get("Value")
			elif el.tag == "SelectorGroup":
				for sub in el.findall("Feature"):
					out[(sub.get("Name"), el.get("Name"), el.get("Value"))] = sub.get("Value")
		return out

	def _apply_settings_file(self, restart):
		"""Load options["settings_file"] into the camera (Vimba X's own loader, all
		features except LUTs, as the Viewer saves them), read the result back and
		take config/controls from it, so get_config() records what is set."""
		vmbpy = _vmbpy()
		path = os.path.expanduser(self.options["settings_file"])
		self.vcam.load_settings(path, vmbpy.PersistType.NoLUT, max_iterations=10)
		f = self._f
		want = self._settings_file_values(path)
		got, mismatches = {}, {}
		for name, sel, selval in self.SETTINGS_CHECK:
			try:
				if sel:
					f(sel).set(selval)
				v = f(name).get()
			except Exception as e:
				got[name] = f"unreadable: {type(e).__name__}"
				continue
			v = str(v).split(".")[-1] if not isinstance(v, (int, float, bool)) else v
			got[name] = v
			w = want.get((name, sel, selval))
			if w is None:
				continue
			if isinstance(v, bool):
				same = v == (w in ("1", "true", "True"))
			elif isinstance(v, (int, float)):
				same = abs(float(v) - float(w)) <= max(1e-6, 1e-4 * abs(float(w)))
			else:
				same = str(v) == w
			if not same:
				mismatches[name] = {"file": w, "camera": v}
		rb = {"model": self.vcam.get_model(), "serial": self.vcam.get_serial(),
			  "firmware": f("DeviceFirmwareVersion").get(), "settings_file": path,
			  "pixel_format": got.get("PixelFormat"),
			  "width": f("Width").get(), "height": f("Height").get(),
			  "offset_x": f("OffsetX").get(), "offset_y": f("OffsetY").get(),
			  "exposure_us": round(f("ExposureTime").get(), 3),
			  "gain_db": round(f("Gain").get(), 3),
			  "frame_rate": round(f("AcquisitionFrameRate").get(), 5),
			  "link_limit_MBps": f("DeviceLinkThroughputLimit").get() / 1e6,
			  "settings": got, "settings_file_mismatches": mismatches}
		self.config["readback"] = rb
		self.config["main"]["size"] = (rb["width"], rb["height"])
		self.config["sensor"] = {"output_size": (rb["width"], rb["height"])}
		self.controls.update({"ExposureTime": rb["exposure_us"], "FrameRate": rb["frame_rate"],
							  "AnalogueGain": round(10 ** (rb["gain_db"] / 20), 4),
							  "AeEnable": got.get("ExposureAuto") not in ("Off", None)})
		self.metadata_static = {"ExposureTime": int(rb["exposure_us"]),
								"AnalogueGain": self.controls["AnalogueGain"],
								"FrameDuration": int(1e6 / rb["frame_rate"]) if rb["frame_rate"] else None}
		if mismatches:
			log.warning(f"TS::Camera::Alvium settings file: values that did not take: {mismatches}")
		else:
			log.info(f"TS::Camera::Alvium settings file loaded, all {len(got)} checked values match: {path}")
		if restart:
			self.cam.start()
		return rb

	def __getstate__(self):
		def plain(v):
			if isinstance(v, (str, int, float, bool, type(None))):
				return v
			if isinstance(v, dict):
				return {k: plain(x) for k, x in v.items()}
			if isinstance(v, (list, tuple)):
				return [plain(x) for x in v]
			return str(v)
		return {"config": plain(self.config), "options": plain(self.options)}

	def pre_action_callback(self, *args, **kwargs):
		pass

	def post_action_callback(self, *args, **kwargs):
		pass

	## ----------------------------------------------------------- helpers --
	def _ensure_ready(self):
		if not self.cam.is_open:
			self.open()
			self.apply()

	def _record(self, filename, tsec, kind, quality=None, encoder=None):
		self._ensure_ready()
		enc = encoder or JpegEncoderGrayRedCh(q=quality or self.options["quality"],
											  num_threads=self.options["encoder_threads"])
		t0, f0 = time.monotonic(), self.cam.frames
		self.cam.start_recording(enc, filename, kind=kind)
		try:
			time.sleep(tsec)
		finally:
			rec = self.cam.stop_recording()
		return self._summary(rec, t0, f0)

	def _summary(self, rec, t0, f0):
		dt = time.monotonic() - t0
		s = {"frames_camera": self.cam.frames - f0, "frames_written": rec.written if rec else 0,
			 "dropped": rec.dropped if rec else 0, "incomplete": self.cam.incomplete,
			 "fps": round((self.cam.frames - f0) / dt, 2) if dt else None,
			 "error": rec.error if rec else None}
		log.info(f"TS::Camera::Alvium acquisition: {s}")
		return s

	## ------------------------------------------------------------ actions --
	def preview(self, tsec=10, **kwargs):
		"""Headless preview: one line per second (fps, min/mean/max, saturation)
		and ~/trappyverse/preview.png refreshed every second."""
		self._ensure_ready()
		path = os.path.expanduser("~/trappyverse/preview.png")
		self.cam.start()
		f0, t_end = self.cam.frames, time.monotonic() + tsec
		try:
			while time.monotonic() < t_end:
				t1, n1 = time.monotonic(), self.cam.frames
				a = self.cam.capture_array()
				small = a[::4, ::4]
				_save_image(path, small)
				time.sleep(max(0, 1 - (time.monotonic() - t1)))
				fps = (self.cam.frames - n1) / max(time.monotonic() - t1, 1e-6)
				print(f"fps {fps:5.1f} | min {int(a.min()):3d} mean {a.mean():6.1f} max {int(a.max()):3d} "
					  f"| saturated {(a >= 255).mean() * 100:5.2f}% | {path}")
		except KeyboardInterrupt:
			print("Preview has ended...")
		finally:
			self.cam.stop()

	def rpreview(self, tsec=10, channel="r", **kwargs):
		return self.preview(tsec=tsec)

	def __image__(self, filename, *args, tsec=3, show_preview=False, **kwargs):
		"""One frame after tsec of streaming; format by extension (.npy, .png,
		.tif, .jpg)."""
		self._ensure_ready()
		self.cam.start()
		time.sleep(tsec)
		self.cam.capture_file(filename)
		self.cam.stop()

	def __image_fomatted__(self, filename, tsec=3, show_preview=True, *args, **kwargs):
		return self.__image__(filename, tsec=tsec)

	def __timelapse__(self, filename, *args, show_preview=True, **kwargs):
		"""Like the Pi: frames written next to `filename` as <nnn>_<stem>.<ext>.
		kwargs: no_frames (default 10), interval_s (default 1)."""
		self._ensure_ready()
		n, interval = int(kwargs.get("no_frames", 10)), float(kwargs.get("interval_s", 1))
		d, base = os.path.split(filename)
		self.cam.start()
		try:
			for i in range(n):
				t = time.monotonic()
				self.cam.capture_file(os.path.join(d, f"{i:03d}_{base}"))
				time.sleep(max(0, interval - (time.monotonic() - t)))
		finally:
			self.cam.stop()

	def __video__(self, filename, show_preview=True, *args, **kwargs):
		"""H.264 on the Pi. The Jetson cannot hardware-encode this sensor, so this
		records MJPEG (+ .tpts) into the given file name, and says so."""
		log.warning("TS::Camera::Alvium 'vid' records MJPEG here (no H.264 encoder for this sensor).")
		return self.__vid_mjpeg_tpts__(filename, tsec=kwargs["tsec"],
									   quality=kwargs.get("quality"), encoder=kwargs.get("encoder")
									   if not isinstance(kwargs.get("encoder"), str) else None)

	def __video_noprev__(self, filename, *args, **kwargs):
		return self.__video__(filename, show_preview=False, **kwargs)

	def __lux_estimate__(self, filename=None, tsec=10, init_delay_s=3, *args, **kwargs):
		"""Mean intensity once per frame for tsec, to CSV (camera ns, mean, max)."""
		self._ensure_ready()
		self.cam.start()
		time.sleep(init_delay_s)
		rows, t_end = [], time.monotonic() + tsec
		while time.monotonic() < t_end:
			a, meta = self.cam.capture_request()
			rows.append((meta["SensorTimestamp"], float(a.mean()), int(a.max())))
		self.cam.stop()
		if filename:
			with open(filename, "w", newline="") as f:
				w = csv.writer(f)
				w.writerow(["camera_ns", "mean", "max"])
				w.writerows(rows)
		return rows

	def __vid_mjpeg_tpts__(self, filename, tsec=30, show_preview=False, quality=100,
						   encoder=None, **kwargs):
		"""MJPEG (concatenated JPEGs) + .tpts, as on the Pi."""
		return self._record(filename, tsec, "mjpeg", quality=quality, encoder=encoder)

	def __stack_tpts__(self, filename, tsec=30, show_preview=False, **kwargs):
		"""Lossless counterpart of vid_mjpeg_tpts: a raw .npy stack + .tpts."""
		if not filename.endswith(".npy"):
			filename = os.path.splitext(filename)[0] + ".npy"
		return self._record(filename, tsec, "npy")

	def __vid_mjpeg_tpts_multi__(self, filename_fn, no_splits=1, tsec=30, show_preview=False, **kwargs):
		"""no_splits files of tsec each, without stopping the camera; stall
		recovery as in rpi_hq_picam2 (recover_after_s, snapshot_before_recovery,
		on_event, recover_attempts)."""
		return self._record_multi(filename_fn, no_splits, tsec, "mjpeg", **kwargs)

	def __stack_tpts_multi__(self, filename_fn, no_splits=1, tsec=30, show_preview=False, **kwargs):
		"""Lossless counterpart of vid_mjpeg_tpts_multi (raw .npy splits)."""
		def npy_name(i):
			name = filename_fn(i)
			return name if name.endswith(".npy") else os.path.splitext(name)[0] + ".npy"
		return self._record_multi(npy_name, no_splits, tsec, "npy", **kwargs)

	## -------------------------------------------------- splits + recovery --
	def _new_encoder(self, kind, kwargs):
		return JpegEncoderGrayRedCh(q=kwargs.get("quality") or self.options["quality"],
									num_threads=self.options["encoder_threads"])

	def _record_multi(self, filename_fn, no_splits, tsec, kind, **kwargs):
		recover_after_s = kwargs.get("recover_after_s")
		on_event = kwargs.get("on_event") or (lambda kind_, **attribs: None)
		snapshot = kwargs.get("snapshot_before_recovery")
		attempts = int(kwargs.get("recover_attempts", 3))
		self._ensure_ready()
		prerec = "prerec.mjpeg" if kind == "mjpeg" else "prerec.npy"
		rec = self.cam.start_recording(kwargs.get("encoder") or self._new_encoder(kind, kwargs),
									   prerec, kind=kind)
		n_recoveries, totals = 0, {"written": 0, "dropped": 0}
		try:
			for file_no in range(no_splits):
				filename = filename_fn(file_no)
				stalled = None
				try:
					if recover_after_s:
						_guarded(lambda: rec.split_output(filename), recover_after_s, "split_output")
					else:
						rec.split_output(filename)
				except TimeoutError:
					stalled = f"split_output waited {recover_after_s} s for a frame"
				log.info(f"Acquiring: {filename}")
				if not stalled:
					stalled = self._wait_frames(tsec, recover_after_s) if recover_after_s else time.sleep(tsec)
				if stalled:
					n_recoveries += 1
					log.error(f"TS::Camera stall in split {file_no}: {stalled}; recovering")
					if snapshot:
						try:
							_guarded(lambda: snapshot(n=n_recoveries, split=file_no, stall=stalled,
													  frames=self.cam.frames), 60, "snapshot_before_recovery")
						except Exception as e:
							log.error(f"TS::Camera stall snapshot failed: {type(e).__name__}: {e}")
					ok = False
					for attempt in range(1, attempts + 1):
						t0 = time.monotonic()
						rec, ok, steps = self._recover(kind, kwargs, prerec)
						on_event("camera_recovery", n=n_recoveries, split=file_no, next_split=file_no + 1,
								 stall=stalled, attempt=attempt, recovered=ok,
								 recover_s=round(time.monotonic() - t0, 2), steps=steps)
						if ok:
							break
						time.sleep(20)
					if not ok:
						on_event("camera_lost", n=n_recoveries, split=file_no, stall=stalled)
						log.error("TS::Camera not recovered; ending the recording")
						break
				gc.collect()
		except KeyboardInterrupt:
			print("Recording interrupted!")
		finally:
			try:
				done = _guarded(self.cam.stop_recording, 30, "stop_recording")
				if done is not None:
					totals["written"] += done.written
					totals["dropped"] += done.dropped
			except Exception as e:
				log.error(f"TS::Camera stop_recording at the end: {e}")
			for p in (prerec, os.path.splitext(prerec)[0] + ".tpts",
					  os.path.splitext(prerec)[0] + ".frames.csv"):
				try:
					os.remove(p)                 # frames before the first split
				except OSError:
					pass
			gc.collect()
		totals["recoveries"] = n_recoveries
		return totals

	def _wait_frames(self, tsec, recover_after_s):
		"""Same as rpi_hq_picam2._wait_frames."""
		deadline = time.monotonic() + tsec
		last, t_last = self.cam.frames, time.monotonic()
		while True:
			now = time.monotonic()
			if now >= deadline:
				return None
			time.sleep(min(1.0, deadline - now))
			n, now = self.cam.frames, time.monotonic()
			if n != last:
				last, t_last = n, now
			elif now - t_last >= recover_after_s:
				return f"no new frame for {recover_after_s} s (frames stuck at {n})"

	def _recover(self, kind, kwargs, prerec):
		"""stop -> close -> open -> configure -> record again; (recorder, ok, steps)."""
		steps = []
		for what, fn, timeout in (("stop_recording", self.cam.stop_recording, 30), ("close", self.close, 15)):
			try:
				_guarded(fn, timeout, what)
				steps.append(what)
			except Exception as e:
				steps.append(f"{what} failed: {type(e).__name__}: {e}")
		rec = None
		try:
			_guarded(self.open, 30, "open")
			steps.append("open")
			_guarded(self.apply, 15, "configure")
			steps.append("configure")
			rec = _guarded(lambda: self.cam.start_recording(self._new_encoder(kind, kwargs), prerec, kind=kind),
						   15, "start_recording")
			steps.append("start_recording")
		except Exception as e:
			steps.append(f"failed: {type(e).__name__}: {e}")
			return rec, False, steps
		start, t0 = self.cam.frames, time.monotonic()
		while time.monotonic() - t0 < 5:
			time.sleep(0.2)
			if self.cam.frames != start:
				steps.append("frames resumed")
				return rec, True, steps
		steps.append("no frames within 5 s")
		return rec, False, steps
