"""
Counts -> photon flux density for the TSL2561 light meter (lux1). AI Generated (Claude, Anthropic), 2026-12-03.

One formula covers every light. For a source with relative spectrum E(lambda):

    PPFD per count = 0.01 * int_400^700 E(l) l dl / (119.6 * Re * int s(l) E(l) dl)      [umol m-2 s-1 per count]

    Re   = RE_640 * gain/16 * cycles(integration)/81        ch0 counts per uW/cm2 at 640 nm
    s(l) = S0(l) / S0(640)                                   ch0 responsivity relative to 640 nm

A narrow-band source at l0 (E = delta) reduces to 0.01 * l0 / (119.6 * Re * s(l0)).
0.01 converts uW/cm2 to W/m2; 119.6 = h c N_A in units that give umol/m2/s from W/m2 and nm.

Sources
    TAOS TSL2560/TSL2561 datasheet, TAOS059N (March 2009): Re (operating characteristics, T/FN/CL,
    16x, 101 ms, 640 nm: 27.5 counts/(uW/cm2), typical), note 5 (integration cycles 11/81/322), the
    empirical lux formula (T/FN/CL), and Figure 4 (digitised in data/tsl2561_spectral_responsivity.csv).
    CIE 015:2018 LED-B3 (data/cie_led_b3.csv) and CIE 1924 V(lambda) (data/cie_photopic_v.csv).
Absolute accuracy: the datasheet allows 750-1250 counts for a nominal 1000 (+-25% between chips).
"""

import os
import numpy as np

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
RE_640 = 27.5                                   ## counts per uW/cm2, 16x, 101 ms, 640 nm
CYCLES = {13.7: 11, 101: 81, 402: 322}          ## integration cycles (datasheet note 5)
FULL_SCALE = {13.7: 5047, 101: 37177, 402: 65535}
LEDS = {"red": 627.5, "green": 525.0, "blue": 467.5}
PAR = (400.0, 700.0)
HCNA = 119.6


def _read(path):
    """A CSV with '#' provenance lines, then a header, then numbers -> {column: array}."""
    with open(path) as f:
        lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]
    cols = lines[0].split(",")
    vals = np.array([[float(x) for x in l.split(",")] for l in lines[1:]])
    return {c: vals[:, i] for i, c in enumerate(cols)}


def _table(name):
    return _read(os.path.join(DATA, name))

_S = _table("tsl2561_spectral_responsivity.csv")
_S640 = np.interp(640.0, _S["wavelength_nm"], _S["ch0"])


def responsivity(wavelength_nm):
    """ch0 responsivity relative to 640 nm, s(l), from the digitised Figure 4."""
    return np.interp(wavelength_nm, _S["wavelength_nm"], _S["ch0"], left=0.0, right=0.0) / _S640


def re(gain, integration_ms):
    """ch0 counts per uW/cm2 at 640 nm for these settings."""
    return RE_640 * gain / 16.0 * CYCLES[integration_ms] / 81.0


def load_spectrum(path=None):
    """(wavelength_nm, relative_power) from a CSV; None gives CIE LED-B3."""
    t = _read(path or os.path.join(DATA, "cie_led_b3.csv"))
    names = list(t)
    return t[names[0]], t[names[1]]


def _spectral_terms(spectrum):
    l, e = spectrum
    grid = np.arange(300.0, 1100.5, 1.0)
    e = np.interp(grid, l, e, left=0.0, right=0.0)
    par = (grid >= PAR[0]) & (grid <= PAR[1])
    return np.trapz(e[par] * grid[par], grid[par]), np.trapz(responsivity(grid) * e, grid), grid, e


def correction(record=None):
    """Per-chip factor from the sensor's own record (latest calibration entry), 1.0 if none."""
    cals = (record or {}).get("calibrations") or []
    return float(cals[-1].get("factor", 1.0)) if cals else 1.0


def pfd_per_count(light, gain=16, integration_ms=101, wavelength_nm=None, spectrum=None, record=None):
    """umol m-2 s-1 per ch0 count. light: red | green | blue | wavelength | white."""
    k = correction(record) / (HCNA * re(gain, integration_ms))
    if light in LEDS or light == "wavelength":
        l0 = LEDS.get(light, wavelength_nm)
        return 0.01 * l0 * k / responsivity(l0)
    if light == "white":
        num, den, _, _ = _spectral_terms(spectrum or load_spectrum())
        return 0.01 * num * k / den
    raise ValueError(f"unknown light: {light}")


def lux(ch0, ch1, gain=16, integration_ms=101):
    """Datasheet empirical lux (T/FN/CL), counts scaled to 16x and 402 ms first."""
    scale = (16.0 / gain) * (322.0 / CYCLES[integration_ms])
    c0, c1 = ch0 * scale, ch1 * scale
    if c0 <= 0:
        return 0.0
    r = c1 / c0
    if r <= 0.50:
        return max(0.0, 0.0304 * c0 - 0.062 * c0 * r ** 1.4)
    if r <= 0.61:
        return max(0.0, 0.0224 * c0 - 0.031 * c1)
    if r <= 0.80:
        return max(0.0, 0.0128 * c0 - 0.0153 * c1)
    if r <= 1.30:
        return max(0.0, 0.00146 * c0 - 0.00112 * c1)
    return 0.0


def ppfd_per_lux(spectrum=None):
    """umol m-2 s-1 per lux for a spectrum: int_PAR E l dl / 119.6 / (683 int E V dl)."""
    num, _, grid, e = _spectral_terms(spectrum or load_spectrum())
    v = _table("cie_photopic_v.csv")
    V = np.interp(grid, v["wavelength_nm"], v["V"], left=0.0, right=0.0)
    return (num / HCNA) / (683.0 * np.trapz(e * V, grid))
