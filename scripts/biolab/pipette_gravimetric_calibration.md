---
kind: protocol
authors: [Yatharth Bhasin]
editors: []
description: >
  Gravimetric calibration of a set of four air-displacement pipettes
  (P2, P20, P200, P1000) after ISO 8655-6. Run by pipette_gravimetric.py,
  next to this file in trappyscopes/scripts/biolab, which takes its standard
  from this file and walks its steps in order. Local protocol: kept with its
  script until it moves to the protocols repo.
outcome: [Mean volume, systematic error, random error (SD, CV) and a verdict per pipette and test volume]
requires_protocols: []
see_also: []
references:
  - "ISO 8655-2:2002, Table 1 (Sartorius copy): https://www.sartorius.co.rs/contentFiles/files/ISO_8655-2_2002.pdf"
  - "Gilson pipette specifications chart: https://row.gilson.com/pub/media/docs/Pipette_Specs_Chart_LT380069-12.pdf"
  - "Gilson Guide to Pipetting, Z equation: https://plytix-files.com/api/v1.1/file/public_files/pim/assets/18/5f/3d/63/633d5f18d71dc7000113d8fd/texts/7c/63/bb/6a/6abb637c297b642bb0aa6dbe/LT800550-I_Guide_to_Pipetting.pdf"
  - "BRAND Titrette SOP, DIN EN ISO 8655 Z table at 1013 hPa: https://assets.fishersci.com/TFS-Assets/CCG/EU/Brand/Instructions/SOP_Titrette_EN.pdf"
  - "VWR pipette manual, ISO Z table across pressures: digitalassets.avantorsciences.com"
  - "ISO 8655-6:2022 balance readability, 2022 changes, 25 % cap: https://certorum.com/guides/iso-8655-pipette-calibration"
  - "Equilibration, pre-wetting, delivery and tare: https://www.peptidesinfo.uk/articles/pipette-calibration-gravimetric-verification"
  - "Temperature and humidity: https://labsupplies.com/blogs/guides/micropipette-calibration-maintenance"
  - "Tanaka et al. (2001), Metrologia 38, 301 (water density); OIML R 111-1:2004, E.3 (air density)"
---

# Gravimetric calibration of a pipette set (ISO 8655-6)

Water delivered by the pipette is weighed; volume = mass × Z. A pipette is calibrated with its tips: another tip brand needs a new calibration. `pipette_gravimetric.py` takes every number from this file, stops if the file changes mid-run, and walks the steps in order, halting at any step whose conditions are not met. Start with `run_plan()`.

## Requirements

1. Analytical balance with a draft shield and the readability *d* in the standard, keyed to the pipette's nominal volume. On a coarser balance that pipette gets a consistency check, not a calibration.
2. Distilled water; thermometer (0.5 °C), barometer, hygrometer; lidded vessels that hold ten deliveries; the tips used daily with each pipette.
3. Room at 15–25 °C, RH ≥ 50 %. Pipettes, tips, water, vessels and balance in the room for at least 2 h.
4. The standard. Change it only as a new version:

```yaml
standard: pipette_gravimetric/1
replicates: 10              # weighed deliveries per test volume
prewet: 3                   # deliveries to waste before each test volume
fractions: [1.0, 0.5, 0.1]  # of nominal; 0.1 becomes the lowest volume if that is higher
room: {temperature_c: [15, 25], rh_min_pct: 50, equilibration_h: 2}  # temperature: water and air
pressure_hpa: 1013.25       # used when no barometer reading is entered
pct_cap: 25                 # no MPE above this % of the test volume
z_check: {20: 1.0029, 21: 1.0031, 22: 1.0033, 23: 1.0035, 24: 1.0038, 25: 1.0040}
pipettes:   # nominal uL, lowest uL, MPE systematic uL, MPE random SD uL, balance d mg
  P2:    [2,    0.2, 0.08, 0.04, 0.001]
  P20:   [20,   2,   0.2,  0.1,  0.01]
  P200:  [200,  20,  1.6,  0.6,  0.1]
  P1000: [1000, 100, 8.0,  3.0,  0.1]
```

## Steps

### Conditions and balance

1. Read water and air temperature, pressure and humidity; enter when equilibration began.
   ```python
   conditions("start")
   ```
2. Enter the balance model and its readability.
   ```python
   balance()
   ```

### Calibrate each pipette

1. P2. Enter its serial number, tip brand and the water temperature. At each test volume (100 %, 50 %, 10 % or lowest): set it; pre-wet 3 times to waste; put a little water in the vessel, close the shield, tare; deliver 10 times, typing the cumulative reading after each (`t` after re-taring, `r` restarts the volume). Each delivery: tip 2–3 mm under the surface, vertical, aspirate smoothly, wait 1 s, withdraw; dispense against the wall to the first stop, wait 1 s, blow out, touch off; lid on.
   ```python
   calibrate("P2")
   ```
2. P20, the same way.
   ```python
   calibrate("P20")
   ```
3. P200.
   ```python
   calibrate("P200")
   ```
4. P1000.
   ```python
   calibrate("P1000")
   ```

### Close

1. Read the conditions again and review the verdicts; then close the run by hand with `close_exp()`.
   ```python
   conditions("end"); verdicts()
   ```

## Additional Information

- **Calculation.** Each delivery V = m · Z, Z from water temperature, pressure and humidity (ISO 8655-6 equation, balance weights 8 g/cm³), checked against `z_check`. Systematic error *e* = V̄ − set volume; random error *s* (SD); CV = *s* / V̄. MPEs keep their µL value at 50 % and 10 %, capped at `pct_cap`. A volume passes if |*e*| and *s* are within its MPEs, a pipette if all its volumes pass.
- **Reading a failure.** Only the lowest volume fails: seal or O-ring. Same % offset at every volume: adjustment. High *s*: tip fit, piston or technique. Rule out first: cold water, no equilibration or pre-wetting, draughts, evaporation, wrong tips.
- **Limits.** ISO 8655-2:2002 Table 1 (types A, D1), a floor: the maker's sheet is usually tighter, and holds only with its own tips. Provisional until checked against ISO 8655-2:2022.
- **Sources** (links in the frontmatter). ISO 8655-2:2002; ISO 8655-6:2022 summary (Certorum); Gilson spec chart, Guide to Pipetting; BRAND and VWR Z tables; Tanaka et al. 2001; OIML R 111-1.
