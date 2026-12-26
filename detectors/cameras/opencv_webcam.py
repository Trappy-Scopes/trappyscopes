"""
OpenCV camera: any device cv2.VideoCapture can open (webcams, UVC cameras,
capture cards), or a video file replayed as if it were a camera.

The file source is for hardware-in-the-loop work: point `source` at a
recorded MJPEG/AVI and every script, the CLI and the napari live view run on
real data without a scope attached.

Config (trappyconfig.yaml):

    cam:
      kind: detectors.cameras.opencv_webcam.Camera
      args: []
      kwargs: {source: 0, size: [1280, 720], fps: 30, mono: false}

Same interface as the other drivers: read(action, filename, ...) for scripts,
snap() / frames() / stop() for anything that wants frames (a GUI included).
"""
import os
import threading
import time
import logging as log

import cv2

from detectors.cameras.abstractcamera import Camera as AbstractCamera


## Friendly names for configure(**controls). Whether a camera honours them is
## up to its driver (UVC on Linux: check with `v4l2-ctl --all`).
_PROPS = {"exposure": cv2.CAP_PROP_EXPOSURE, "gain": cv2.CAP_PROP_GAIN,
		  "brightness": cv2.CAP_PROP_BRIGHTNESS, "contrast": cv2.CAP_PROP_CONTRAST,
		  "auto_exposure": cv2.CAP_PROP_AUTO_EXPOSURE, "focus": cv2.CAP_PROP_FOCUS,
		  "autofocus": cv2.CAP_PROP_AUTOFOCUS}


class Camera(AbstractCamera):

	def __init__(self, source=0, size=None, fps=None, mono=False, loop=True, **controls):
		"""
		source:   camera index (0, 1, ...) or a path to a video file.
		size:     (width, height) to request; None keeps the device default.
		fps:      frame rate to request (cameras) or to replay at (files).
		mono:     return 2-D grey frames instead of RGB.
		loop:     files only: rewind at the end instead of stopping.
		controls: initial controls, e.g. exposure=-6, gain=0 (see _PROPS).
		"""
		if isinstance(source, str) and not source.isdigit():
			source = os.path.expanduser(source)
		else:
			source = int(source)
		self.cap = None
		self._lock = threading.Lock()
		self._next_t = None
		self.config = {"kind": "camera-opencv", "source": source,
					   "size": tuple(size) if size else None, "fps": fps,
					   "mono": mono, "loop": loop, "controls": dict(controls),
					   "readback": {}}
		self.actions = {"preview": self.__preview__,
						"img": self.__img__,
						"vid": self.__vid__,
						"video": self.__vid__,              ## old name
						"vid_mjpeg_tpts": self.__vid_mjpeg_tpts__}

	@property
	def is_file(self):
		return isinstance(self.config["source"], str)

	def __repr__(self):
		state = "open" if self.is_open() else "closed"
		return f"OpenCV camera <{self.config['source']}> ({state})"

	## ----------------------------------------------------- open / close --
	def open(self):
		if self.is_open():
			return
		src = self.config["source"]
		cap = cv2.VideoCapture(src)
		if not cap.isOpened():
			hint = ("file missing or unreadable" if self.is_file else
					"wrong index, camera busy, or (macOS) this terminal has no "
					"camera permission: System Settings > Privacy & Security > Camera")
			raise RuntimeError(f"OpenCV could not open {src!r}: {hint}")
		self.cap = cap
		self._next_t = None
		self._apply()

	def close(self):
		self.stop()
		with self._lock:
			if self.cap is not None:
				self.cap.release()
				self.cap = None

	def is_open(self):
		return self.cap is not None and self.cap.isOpened()

	def configure(self, size=None, fps=None, mono=None, **controls):
		"""Change settings; applied at once if the camera is open."""
		if size is not None:
			self.config["size"] = tuple(size)
		if fps is not None:
			self.config["fps"] = fps
		if mono is not None:
			self.config["mono"] = mono
		self.config["controls"].update(controls)
		if self.is_open():
			with self._lock:
				self._apply()
		return self.config

	def set(self, **controls):
		"""Change controls live, e.g. set(exposure=-6, gain=10); same call as the other drivers."""
		return self.configure(**controls)

	def _apply(self):
		cap, c = self.cap, self.config
		if not self.is_file:
			if c["size"]:
				cap.set(cv2.CAP_PROP_FRAME_WIDTH, c["size"][0])
				cap.set(cv2.CAP_PROP_FRAME_HEIGHT, c["size"][1])
			if c["fps"]:
				cap.set(cv2.CAP_PROP_FPS, c["fps"])
			for k, v in c["controls"].items():
				if k not in _PROPS:
					log.warning(f"OpenCV camera: unknown control {k!r} ignored")
				elif not cap.set(_PROPS[k], v):
					log.warning(f"OpenCV camera: {k}={v} not accepted by the device")
		## What the device actually gave us, which can differ from the request.
		c["readback"] = {"size": (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
								  int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))),
						 "fps": cap.get(cv2.CAP_PROP_FPS),
						 "backend": cap.getBackendName()}

	## -------------------------------------------------------- frames --
	def _grab(self):
		with self._lock:
			if not self.is_open():
				self.open()
			if self.is_file:
				self._pace()
			ok, frame = self.cap.read()
			if not ok and self.is_file and self.config["loop"]:
				self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
				ok, frame = self.cap.read()
		if not ok:
			raise RuntimeError(f"OpenCV camera {self.config['source']!r}: no frame")
		if self.config["mono"]:
			return frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
		return cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

	def _pace(self):
		"""Files: deliver frames at the file's (or the configured) frame rate."""
		fps = self.config["fps"] or self.cap.get(cv2.CAP_PROP_FPS) or 25.0
		now = time.monotonic()
		if self._next_t is not None and self._next_t > now:
			time.sleep(self._next_t - now)
		self._next_t = max(now, self._next_t or now) + 1.0 / fps

	@staticmethod
	def _bgr(frame):
		return frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)

	## ------------------------------------------------------- actions --
	def preview(self, tsec=30):
		return self.__preview__(None, tsec=tsec)

	def __preview__(self, filename=None, *args, tsec=30, **kwargs):
		"""Live view in napari for tsec seconds (0 = until the window closes)."""
		from gui.napari_live import show
		show(self, tsec=tsec)

	def __img__(self, filename, *args, quality=95, **kwargs):
		frame = self.snap()
		params = [cv2.IMWRITE_JPEG_QUALITY, int(quality)] if filename.lower().endswith((".jpg", ".jpeg")) else []
		if not cv2.imwrite(filename, self._bgr(frame), params):
			raise IOError(f"could not write {filename}")

	def __vid__(self, filename, *args, tsec=10, **kwargs):
		"""A video file; the container/codec follows the extension (.avi: MJPG, .mp4: mp4v)."""
		fourcc = cv2.VideoWriter_fourcc(*("mp4v" if filename.lower().endswith(".mp4") else "MJPG"))
		fps = self.config["fps"] or self.config["readback"].get("fps") or 25.0
		out = None
		try:
			for frame, meta in self.frames(tsec=tsec):
				if out is None:
					h, w = frame.shape[:2]
					out = cv2.VideoWriter(filename, fourcc, fps, (w, h), frame.ndim == 3)
				out.write(self._bgr(frame))
		finally:
			if out is not None:
				out.release()

	def __vid_mjpeg_tpts__(self, filename, *args, tsec=30, quality=95, **kwargs):
		"""
		The fleet's recording format: concatenated JPEG frames (.mjpeg) plus a
		timecode-v2 .tpts file of capture times in ms, as rpicam-vid --save-pts
		writes, so the fleet's readers and analysis run on webcam data unchanged.
		"""
		tpts_name = filename.rsplit(".", 1)[0] + ".tpts"
		params = [cv2.IMWRITE_JPEG_QUALITY, int(quality)]
		t0 = None
		with open(filename, "wb") as vid, open(tpts_name, "w") as tpts:
			tpts.write("# timecode format v2\n")
			for frame, meta in self.frames(tsec=tsec):
				ok, jpeg = cv2.imencode(".jpg", self._bgr(frame), params)
				if not ok:
					raise IOError("JPEG encoding failed")
				vid.write(jpeg.tobytes())
				t0 = meta["t_ns"] if t0 is None else t0
				us = (meta["t_ns"] - t0) // 1000
				tpts.write(f"{us // 1000}.{us % 1000:03d}\n")
