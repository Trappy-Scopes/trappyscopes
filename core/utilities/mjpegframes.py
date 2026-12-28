"""
Frames of a raw .mjpeg recording by number, without converting it first.

    video = MjpegFrames("trapped/sample_video.mjpeg")
    len(video); video[10]          # 2D uint8 array

The scopes' .mjpeg files are JFIF images one after the other. The file is scanned
once for the start of each image; a frame is then read and decoded when asked for.

AI generated (Claude, Anthropic), 2026-12. The indexing and decoding code is Yatharth's, from
trackyscope.io.mjpeg (MjpegSplit), as in scripts/calibration/camtests/mjpeg_random_access_test.py.
"""

import os

import numpy as np

try:
	import cv2                        ## what MjpegSplit uses
	DECODER = "cv2"
except ImportError:                   ## not a declared dependency of the scopes
	import simplejpeg                 ## comes with picamera2; also libjpeg-turbo
	DECODER = "simplejpeg"


JPEG_SIGNATURE = b"\xff\xd8\xff\xe0\x00\x10JFIF"   # JFIF start-of-image + APP0 header
_SCAN_CHUNK = 64 << 20


def build_index(path) -> np.ndarray:
	"""Byte offset of every frame."""
	offsets, overlap, pos = [], len(JPEG_SIGNATURE) - 1, 0
	with open(path, "rb") as fh:
		while True:
			buf = fh.read(_SCAN_CHUNK)
			if not buf:
				break
			i = 0
			while (j := buf.find(JPEG_SIGNATURE, i)) >= 0:
				offsets.append(pos + j)
				i = j + 1
			if len(buf) < _SCAN_CHUNK:
				break
			pos += len(buf) - overlap          # step back so a signature on the chunk boundary is seen
			fh.seek(pos)
	return np.asarray(offsets, dtype=np.int64)


def decode(raw) -> np.ndarray:
	"""JPEG bytes -> 2D uint8 array (the red channel of a colour image)."""
	if DECODER == "simplejpeg":
		return simplejpeg.decode_jpeg(raw, colorspace="GRAY")[..., 0]
	frame = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
	if frame is None:
		raise ValueError("cv2 could not decode this frame")
	return frame[..., 2] if frame.ndim == 3 else frame


class MjpegFrames:
	"""Read-only sequence of the frames of an .mjpeg file."""

	def __init__(self, path):
		self.path = path
		self.offsets = build_index(path)
		if len(self.offsets) == 0:
			raise ValueError(f"No JPEG frames found in {path}")
		self.ends = np.append(self.offsets[1:], os.path.getsize(path))
		## A recording cut short ends in a partial image: leave it out.
		if b"\xff\xd9" not in self._raw(len(self.offsets) - 1)[-64:]:
			self.offsets, self.ends = self.offsets[:-1], self.ends[:-1]

	def __len__(self):
		return len(self.offsets)

	def _raw(self, i):
		with open(self.path, "rb") as fh:
			fh.seek(int(self.offsets[i]))
			return fh.read(int(self.ends[i] - self.offsets[i]))

	def __getitem__(self, i):
		if not -len(self) <= i < len(self):
			raise IndexError(i)               ## also what ends a for loop
		return decode(self._raw(i))
