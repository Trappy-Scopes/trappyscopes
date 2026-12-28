"""
Copied from trackyscope, branch `restructure`, commit 8001667, trackyscope/trap/fit.py (only
`trap_from_hdf` left out), so that a scope does not need the trackyscope package. Keep the two the
same: change it there first, then copy it here.
Only here so far (2026-12-28, to be added there): `Trap.rays`, the measured rays, for plotting.

The trap boundary as a hard geometric prior.

The trap is a thin dark ring (the PDMS wall edge) on a bright disk, radius
~700 px. Outside it there is often broken PDMS debris -- dark, high-contrast,
and completely static, so it survives any imperfection in the background
subtraction. Nothing outside the wall can be the cell, so we mask it away
before detection rather than hoping the feature filter rejects it.

Detection is two-stage: a coarse Hough vote on a 4x-downsampled Canny edge map
to get within a few pixels, then a radial refinement that finds the darkest
pixel along 720 rays and least-squares fits a circle to them with outlier
rejection. The refinement is what gives sub-pixel accuracy and, as a
by-product, the wall's radial thickness -- which sets how wide the exclusion
annulus needs to be.

Conventions: `xc` is the column coordinate, `yc` the row coordinate, matching
trackpy's `x`/`y`.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.ndimage import gaussian_filter, map_coordinates
from skimage.feature import canny
from skimage.transform import hough_circle, hough_circle_peaks


@dataclass
class Trap:
    """
    Fitted trap boundary. All lengths in full-resolution pixels.

    The boundary is *not* a perfect circle -- on this data it is elliptical by
    about 4 px peak-to-peak. That matters more than it sounds: the cell swims
    right up against the wall (boundary accumulation is the behaviour of
    interest), so a circular mask cut conservatively enough to contain the
    ellipse would mask away the cell exactly when it is at the wall, and one
    cut tightly enough to keep the cell would leak wall residual back in.

    So the wall radius is stored as a function of angle, `wall_profile`, and
    all masks and normalised radii use it. The mask then hugs the real wall
    with a small uniform margin at every angle.
    """

    xc: float
    yc: float
    r: float
    """Mean wall radius -- a summary; the profile is the truth."""
    #: Wall radius sampled on `n_theta` angles evenly spanning [0, 2*pi).
    wall_profile: np.ndarray
    #: Half-width of the dark wall band, from the radial intensity profile.
    wall_halfwidth: float
    #: RMS residual of the circle fit; a stability/quality indicator.
    fit_rms: float
    #: Fraction of rays that produced a usable wall detection.
    fit_coverage: float

    def __post_init__(self):
        self.wall_profile = np.asarray(self.wall_profile, dtype=np.float64)
        self._cache: dict = {}
        #: The rays behind the fit, set by `_refine_radial`: start (x0, y0), angle, search band r_lo to r_hi,
        #: darkest point (x, y) and whether it is used in the circle fit.
        self.rays: dict | None = None

    # -- geometry ----------------------------------------------------------

    @property
    def r_in(self) -> float:
        """Mean inner edge of the wall band."""
        return self.r - self.wall_halfwidth

    def wall_radius_at(self, theta: np.ndarray | float) -> np.ndarray:
        """Wall radius at angle(s) `theta`, by periodic linear interpolation."""
        n = len(self.wall_profile)
        pos = (np.asarray(theta) % (2 * np.pi)) / (2 * np.pi) * n
        i0 = np.floor(pos).astype(int) % n
        i1 = (i0 + 1) % n
        frac = pos - np.floor(pos)
        return self.wall_profile[i0] * (1 - frac) + self.wall_profile[i1] * frac

    def radial_map(self, shape: tuple[int, int]) -> np.ndarray:
        """Per-pixel distance from the trap centre."""
        key = ("radial", shape)
        if key not in self._cache:
            yy, xx = np.ogrid[: shape[0], : shape[1]]
            self._cache[key] = np.hypot(xx - self.xc, yy - self.yc).astype(np.float32)
        return self._cache[key]

    def wall_map(self, shape: tuple[int, int]) -> np.ndarray:
        """Per-pixel wall radius along that pixel's own angle."""
        key = ("wall", shape)
        if key not in self._cache:
            yy, xx = np.mgrid[: shape[0], : shape[1]]
            theta = np.arctan2(yy - self.yc, xx - self.xc)
            self._cache[key] = self.wall_radius_at(theta).astype(np.float32)
        return self._cache[key]

    def interior_mask(self, shape: tuple[int, int], margin: float = 0.0) -> np.ndarray:
        """Boolean mask, True inside the wall band minus `margin`."""
        limit = self.wall_map(shape) - self.wall_halfwidth - margin
        return self.radial_map(shape) <= limit

    def taper_mask(
        self, shape: tuple[int, int], margin: float = 0.0, taper: float = 12.0
    ) -> np.ndarray:
        """
        Float mask in [0, 1]: 1 in the interior, ramping linearly to 0 over
        `taper` pixels, reaching 0 at the wall band minus `margin`.

        Kept for diagnostics. **Not** used for tracking -- see `exterior_mask`
        for why attenuating the image near the wall is the wrong tool.
        """
        limit = self.wall_map(shape) - self.wall_halfwidth - margin
        radial = self.radial_map(shape)
        if taper <= 0:
            return (radial <= limit).astype(np.float32)
        return np.clip((limit - radial) / taper, 0.0, 1.0).astype(np.float32)

    def exterior_mask(
        self, shape: tuple[int, int], keep_beyond: float = 8.0, taper: float = 12.0
    ) -> np.ndarray:
        """
        Float mask in [0, 1]: 1 everywhere the cell could possibly be, ramping
        to 0 over `taper` pixels starting `keep_beyond` px outside the wall.

        This is the mask the tracker uses, and the distinction from
        `taper_mask` was forced by the data. A mask that ramps down *inside*
        the wall attenuates the cell precisely when the cell is at the wall --
        which is both the behaviour of interest and the situation the whole
        rewrite exists to survive. Measured on `split_12`, an interior taper
        reaching zero 10 px inside the wall produced an apparent 3x "fade" of
        the cell at r/r_wall ~ 0.98, and every single tracking gap in the split
        occurred at that radius. The mask was manufacturing the loss.

        Suppressing the wall band is also unnecessary: after temporal-median
        subtraction the residual there yields candidates of mass ~0.24 against
        the cell's ~1.7, which the identity gate separates without help. What
        masking *is* needed for is the broken-PDMS debris outside the trap --
        high-contrast, static, and in a region where nothing legitimate can
        ever be. So the mask only cuts there, where it cannot cost anything.

        A hard cut-off would itself be a step edge that trackpy's bandpass
        would ring on, so the edge is ramped.
        """
        limit = self.wall_map(shape) + keep_beyond
        radial = self.radial_map(shape)
        if taper <= 0:
            return (radial <= limit).astype(np.float32)
        return np.clip((limit - radial) / taper, 0.0, 1.0).astype(np.float32)

    def r_norm(self, x: np.ndarray | float, y: np.ndarray | float) -> np.ndarray | float:
        """
        Radial position normalised by the *local* wall radius: 0 at the centre,
        1 at the wall. This is the coordinate QC uses to detect wall-pinning,
        so it has to follow the real boundary rather than a mean circle.
        """
        dx = np.asarray(x, dtype=float) - self.xc
        dy = np.asarray(y, dtype=float) - self.yc
        return np.hypot(dx, dy) / self.wall_radius_at(np.arctan2(dy, dx))

    def as_dict(self) -> dict:
        return {
            "xc": self.xc,
            "yc": self.yc,
            "r": self.r,
            "r_in": self.r_in,
            "wall_halfwidth": self.wall_halfwidth,
            "wall_r_min": float(self.wall_profile.min()),
            "wall_r_max": float(self.wall_profile.max()),
            "fit_rms": self.fit_rms,
            "fit_coverage": self.fit_coverage,
        }


def coarse_circles(image: np.ndarray, n: int = 1, r_min: float | None = None, r_max: float | None = None,
                   downsample: int = 4, r_step: int = 2, min_dist: float | None = None) -> list[tuple[float, float, float]]:
    """
    The `n` strongest circles of a Hough vote on a `downsample`x-smaller Canny edge map, as (xc, yc, r) in
    full-resolution pixels, strongest first. `r_min`/`r_max` (full-resolution px) bound the radius; default:
    a third to a half of the frame edge (one trap filling the frame). `min_dist` (full-resolution px) keeps
    two centres apart (several traps in one field of view); default: the skimage default.
    """
    small = image[::downsample, ::downsample].astype(np.float32)
    small = (small - small.min()) / max(float(np.ptp(small)), 1e-6)
    edges = canny(small, sigma=2.0)
    m = min(small.shape)
    lo = int(0.30 * m) if r_min is None else int(r_min / downsample)
    hi = int(0.52 * m) if r_max is None else int(r_max / downsample)
    radii = np.arange(lo, hi, r_step)
    accum = hough_circle(edges, radii)
    kw = {} if min_dist is None else {"min_xdistance": int(min_dist / downsample), "min_ydistance": int(min_dist / downsample)}
    _, cx, cy, rad = hough_circle_peaks(accum, radii, total_num_peaks=n, **kw)
    if len(cx) == 0:
        raise RuntimeError("coarse trap detection found no circle")
    return [(float(x * downsample), float(y * downsample), float(r * downsample)) for x, y, r in zip(cx, cy, rad)]


def _coarse_circle(image: np.ndarray, downsample: int = 4) -> tuple[float, float, float]:
    # The trap fills most of the frame: its radius is between a third and a
    # half of the frame edge. Searching that band keeps the vote cheap.
    return coarse_circles(image, 1, downsample=downsample)[0]


def _fit_circle_algebraic(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    """Kasa least-squares circle fit: linear in (a, b, c) for x^2+y^2 = ax+by+c."""
    A = np.column_stack([x, y, np.ones_like(x)])
    b = x**2 + y**2
    sol, *_ = np.linalg.lstsq(A, b, rcond=None)
    xc = sol[0] / 2
    yc = sol[1] / 2
    r = np.sqrt(sol[2] + xc**2 + yc**2)
    return float(xc), float(yc), float(r)


def _refine_radial(
    image: np.ndarray,
    xc: float,
    yc: float,
    r: float,
    n_rays: int = 720,
    band: float = 0.08,
    drop_edge_rays: bool = False,
) -> Trap:
    """
    Walk `n_rays` rays outward from the coarse centre, find the darkest sample
    in a band around the coarse radius, and fit a circle to those points.
    """
    smooth = gaussian_filter(image.astype(np.float32), 1.0)

    r_lo, r_hi = r * (1 - band), r * (1 + band)
    radii = np.arange(r_lo, r_hi, 0.5)
    angles = np.linspace(0, 2 * np.pi, n_rays, endpoint=False)

    # Sample a (n_rays, n_radii) polar image.
    rr = radii[None, :]
    aa = angles[:, None]
    sx = xc + rr * np.cos(aa)
    sy = yc + rr * np.sin(aa)
    polar = map_coordinates(smooth, [sy.ravel(), sx.ravel()], order=1, mode="nearest")
    polar = polar.reshape(sx.shape)
    # `drop_edge_rays`: a ray whose search band leaves the frame samples the clamped edge pixels, not the wall, and
    # is left out -- for a trap cut by the frame edge (Mjet, 2026-12-07). Off by default: scope traps near the frame
    # edge (M1, M4) would move by up to 0.7 px against every fit made so far.
    h, w = smooth.shape
    in_frame = ((sx >= 0) & (sx <= w - 1) & (sy >= 0) & (sy <= h - 1)).all(axis=1)
    if not drop_edge_rays:
        in_frame[:] = True

    # The wall is the darkest thing along the ray. Reject rays where the dip is
    # shallow (debris shadowing the wall, or the wall running off-frame).
    baseline = np.median(polar, axis=1)
    idx = np.argmin(polar, axis=1)
    depth = baseline - polar[np.arange(n_rays), idx]
    good = (depth > 0.25 * np.median(depth[in_frame])) & (idx > 0) & (idx < len(radii) - 1) & in_frame

    # Sub-pixel dip position by parabolic interpolation on the three samples
    # around the minimum.
    i0 = idx[good]
    rows = np.arange(n_rays)[good]
    y_m, y_0, y_p = polar[rows, i0 - 1], polar[rows, i0], polar[rows, i0 + 1]
    denom = y_m - 2 * y_0 + y_p
    shift = np.where(np.abs(denom) > 1e-9, 0.5 * (y_m - y_p) / np.where(denom == 0, 1, denom), 0.0)
    shift = np.clip(shift, -1, 1)
    r_hit = radii[i0] + shift * (radii[1] - radii[0])

    px = xc + r_hit * np.cos(angles[good])
    py = yc + r_hit * np.sin(angles[good])

    kept = rows.copy()

    # Two rounds of fit-and-reject; debris that shadows the wall pulls the fit
    # otherwise.
    for _ in range(2):
        fx, fy, fr = _fit_circle_algebraic(px, py)
        resid = np.hypot(px - fx, py - fy) - fr
        keep = np.abs(resid) < 3 * (1.4826 * np.median(np.abs(resid - np.median(resid))) + 1e-6)
        if keep.sum() < 0.3 * len(px):
            break
        px, py = px[keep], py[keep]
        kept = kept[keep]

    fx, fy, fr = _fit_circle_algebraic(px, py)
    resid = np.hypot(px - fx, py - fy) - fr
    rms = float(np.sqrt(np.mean(resid**2)))

    # Wall thickness: width of the dip at half its depth, averaged over rays.
    mean_profile = polar.mean(axis=0)
    dip = mean_profile.max() - mean_profile
    half = dip.max() / 2
    above = np.flatnonzero(dip >= half)
    halfwidth = (
        float((above[-1] - above[0] + 1) * (radii[1] - radii[0]) / 2) if len(above) else 3.0
    )

    # Angular wall-radius profile, measured from the *fitted* centre so that it
    # captures only the boundary's departure from circularity, not an offset.
    #
    # Fitted as a low-order Fourier series rather than interpolated: typically
    # ~13% of rays fail because debris shadows the wall, and interpolating
    # across those gaps invents a bulge that pushes the mask edge *outside* the
    # real wall -- precisely the leak we are trying to close. A truncated
    # series cannot bulge: the wall is a moulded circle, its only real
    # departure from one is a low-order ellipticity.
    theta_kept = np.arctan2(py - fy, px - fx)
    r_kept = np.hypot(px - fx, py - fy)
    grid = np.linspace(0, 2 * np.pi, n_rays, endpoint=False)
    profile = _fit_fourier_radius(theta_kept, r_kept, grid, n_harmonics=4)

    trap = Trap(
        xc=fx,
        yc=fy,
        r=float(profile.mean()),
        wall_profile=profile,
        wall_halfwidth=max(halfwidth, 2.0),
        fit_rms=rms,
        fit_coverage=float(len(px) / n_rays),
    )
    used = np.zeros(n_rays, dtype=bool)
    used[kept] = True
    r_dark = radii[idx].astype(float)
    r_dark[good] = r_hit
    trap.rays = {"x0": xc, "y0": yc, "angle": angles, "r_lo": r_lo, "r_hi": r_hi, "used": used,
                 "x": xc + r_dark * np.cos(angles), "y": yc + r_dark * np.sin(angles)}
    return trap


def _fourier_design(theta: np.ndarray, n_harmonics: int) -> np.ndarray:
    cols = [np.ones_like(theta)]
    for k in range(1, n_harmonics + 1):
        cols.append(np.cos(k * theta))
        cols.append(np.sin(k * theta))
    return np.column_stack(cols)


def _fit_fourier_radius(
    theta: np.ndarray, radius: np.ndarray, grid: np.ndarray, n_harmonics: int = 4
) -> np.ndarray:
    """
    Robustly fit `radius(theta)` as a truncated Fourier series and evaluate it
    on `grid`. Three IRLS rounds with a MAD cut remove rays that found debris
    instead of the wall.
    """
    keep = np.ones(len(theta), dtype=bool)
    coef = None
    for _ in range(3):
        A = _fourier_design(theta[keep], n_harmonics)
        coef, *_ = np.linalg.lstsq(A, radius[keep], rcond=None)
        resid = radius - _fourier_design(theta, n_harmonics) @ coef
        mad = 1.4826 * np.median(np.abs(resid - np.median(resid))) + 1e-6
        new_keep = np.abs(resid) < 2.5 * mad
        if new_keep.sum() < 0.3 * len(theta):
            break
        keep = new_keep
    return _fourier_design(grid, n_harmonics) @ coef


def detect_trap(image: np.ndarray, n_rays: int = 720, r_min: float | None = None, r_max: float | None = None,
                drop_edge_rays: bool = False) -> Trap:
    """
    Fit the trap circle in a single frame (or, better, a background model --
    it has no cell in it and less shot noise). `r_min`/`r_max` (px) bound the coarse search; default a third to
    a half of the frame edge. A trap larger than the frame (Mjet at 2X) needs a larger `r_max`; rays that leave the
    frame are left out with `drop_edge_rays`, so it is fitted from the visible arcs (Mjet chunk 1: r 0.45-0.80 x frame
    + drop_edge_rays, fit rms 5 px; without them 40 px).
    """
    xc, yc, r = (_coarse_circle(image) if r_min is None and r_max is None
                 else coarse_circles(image, 1, r_min=r_min, r_max=r_max)[0])
    return _refine_radial(image, xc, yc, r, n_rays=n_rays, drop_edge_rays=drop_edge_rays)
