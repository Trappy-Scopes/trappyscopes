# Light: LED illumination and the TSL2561 light meter (lux1)

| File | What it does | Kind |
|---|---|---|
| `tsl2561_control_volt_vs_sample_intensity.py` | Sweeps each LED's PWM control voltage (four up/down sweeps) and reads the light at the sample plane with the light meter; fits PFD = slope × V + intercept per colour and stores it on the scope. | Standalone experiment |
| `tsl2561_light_stability.py` | Holds the LEDs at a fixed setting and logs the TSL2561 light meter (not the camera) and temperature once a minute for 24 h, to measure long-term drift. | Standalone experiment |
| `tsl2561_lightmeter_live.py` | Live terminal panel for lux1: samples ch0/ch1, converts to PFD for red, green, blue, any wavelength or white, plots it, and records into the open experiment. | Standalone experiment |
| `tsl2561_mount.py` | `mount(board_name)` connects the light meter's Pico by its board name (`exp.params["board_name"]`, default `lux1`) and returns its `lightmeter` proxy; used by all the scripts above. | Support code |
| `tsl2561_pfd.py` | TSL2561 counts → photon flux: one spectral formula (datasheet responsivity, CIE LED-B3 for white) plus the datasheet lux formula. | Support code |
| `data/` | Digitised TSL2561 spectral responsivity (TAOS059N Fig. 4), CIE LED-B3 spectrum, CIE V(λ). | Support data |
