"""
Fast drift correction for live tracking: the sample moves in the field of view while people
work on the bench, which smears a plain mean background and adds false steps to the tracks.

    trap   = detect_trap(video[ref])
    shifts = measure_drift(video, trap, ref)           # (n, 2): dy, dx of every frame
    bg     = drift_background(video, shifts)           # sharp, in the coordinates of frame `ref`
    fg     = subtract_background(video[i], bg, shifts[i])

Sign: (dy, dx) is where the sample sits relative to frame `ref`: a feature at (y, x) in `ref` is at
(y + dy, x + dx) in frame i. Subtract the shift from a position to undo the drift.

Method: trackyscope's `trap/drift.py` (whole-frame phase correlation at 1/4 resolution, then phase
correlation of the trap wall at 1/2 resolution, in two passes) and `background/mean.py` (aligned mean; the
background is moved to each frame, so the frame's own noise is not interpolated). Differences:
  * the wall is measured on every frame, not once per second: bench shaking is faster than that;
  * jolts are therefore corrected, not masked;
  * scipy.fft instead of cv2, which the scopes do not all have.

AI generated (Claude, Anthropic), 2026-12.
"""

import numpy as np
from scipy import fft

COARSE_DS = 4        ## whole frame, 1/4 resolution
FINE_DS = 2          ## trap wall, 1/2 resolution
BAND_PX = 25.0       ## half-width of the window on the wall, full-resolution px
MIN_PX = 0.1         ## a video that never moves more than this is not corrected
BRIGHT_TOL = 0.05    ## frames this far off the median brightness stay out of the background


def _spectrum(img):
	return fft.rfft2(img, workers=-1)


def _phase_shift(ref_spectrum, img):
	"""(dy, dx) of `img` relative to the reference, by phase correlation (5x5 centroid of the peak)."""
	cross = _spectrum(img) * np.conj(ref_spectrum)
	cross /= np.abs(cross) + 1e-12
	corr = fft.irfft2(cross, s=img.shape, workers=-1)
	h, w = corr.shape
	py, px = np.unravel_index(np.argmax(corr), corr.shape)
	d = np.arange(-2, 3)
	peak = np.clip(corr[np.ix_((py + d) % h, (px + d) % w)], 0, None)
	total = peak.sum()
	dy = py + (peak.sum(axis=1) @ d) / total
	dx = px + (peak.sum(axis=0) @ d) / total
	return (dy - h if dy > h / 2 else dy), (dx - w if dx > w / 2 else dx)


def _small(frame, ds):
	return frame[::ds, ::ds].astype(np.float32)


def normal_light(video):
	"""True for every frame lit like the rest (on some scopes the first frame is brighter)."""
	light = np.array([video[i][::16, ::16].mean() for i in range(len(video))])
	return np.abs(light / np.median(light) - 1) <= BRIGHT_TOL


def measure_drift(video, trap=None, ref=0):
	"""Sample position in every frame relative to frame `ref`: array (n, 2) of dy, dx in px.
	Without a trap fit only the whole-frame estimate is used, which is less accurate."""
	first = video[ref]
	coarse_ref = _spectrum(_small(first, COARSE_DS))
	if trap is not None:
		yy, xx = np.ogrid[:first.shape[0]:FINE_DS, :first.shape[1]:FINE_DS]

		def wall(frame, dy=0.0, dx=0.0):
			off = np.hypot(xx - trap.xc - dx, yy - trap.yc - dy) - trap.r
			window = np.clip(1 - np.abs(off) / BAND_PX, 0, 1).astype(np.float32)
			return _small(frame, FINE_DS) * window

		wall_ref = _spectrum(wall(first))

	shifts = np.zeros((len(video), 2))
	for i in range(len(video)):
		if i == ref:
			continue
		frame = video[i]
		shift = np.multiply(_phase_shift(coarse_ref, _small(frame, COARSE_DS)), COARSE_DS)
		if trap is not None:
			fine = shift
			for _ in range(2):        ## the second pass has the window where the wall really is
				fine = np.multiply(_phase_shift(wall_ref, wall(frame, *fine)), FINE_DS)
			if np.hypot(*(fine - shift)) < BAND_PX:      ## else the wall was not found: keep the first estimate
				shift = fine
		shifts[i] = shift
	if np.hypot(*shifts.T).max() < MIN_PX:
		shifts[:] = 0
	return shifts


def move(img, dy, dx):
	"""`img` moved by (+dy, +dx), linear interpolation; edge pixels are repeated."""
	if not (dy or dx):
		return img
	img = img.astype(np.float32, copy=False)
	for axis, d in ((0, dy), (1, dx)):
		n = img.shape[axis]
		whole = int(np.floor(d))
		part = np.float32(d - whole)
		at = np.arange(n) - whole
		img = ((1 - part) * np.take(img, np.clip(at, 0, n - 1), axis=axis)
			   + part * np.take(img, np.clip(at - 1, 0, n - 1), axis=axis))
	return img


def drift_background(video, shifts, use=None):
	"""Mean of all frames, each moved back by its drift first. In [0, 1], in the coordinates of the
	reference frame. `use`: frames to include (bool per frame), default all."""
	if use is None:
		use = np.ones(len(video), bool)
	total = None
	for i in np.flatnonzero(use):
		dy, dx = shifts[i]
		frame = move(video[i].astype(np.float32), -dy, -dx)
		total = frame.astype(np.float64) if total is None else total + frame
	return (total / use.sum() / 255.0).astype(np.float32)


def subtract_background(frame, background, shift):
	"""Background moved to where the sample is in this frame, minus the frame: cells become bright."""
	return np.clip(move(background, *shift) - frame.astype(np.float32) / 255.0, 0.0, 1.0)
