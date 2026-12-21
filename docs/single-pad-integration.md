# Single-pad integration

## Source and boundaries

The Tk GUI uses `standard_I-V.py` for I–V and `cv_measurement_runner.py` with the shared `lgad_ivcv.ivcv.CVMeasurement` core for C–V.

The new `/single-pad` tab uses `lgad_web.config.voltage_plan`, `RunManager`, and `lgad_web.single_pad`. It connects through the existing lazy instrument backend and physical lock, with no switching-matrix connection, relay selection or reset. The matrix page retains its existing limits, selection modes and CSV format. Discovery and all acquisitions remain serialized across both pages, and the known Tk process blocks browser hardware use.

## Timing comparison

| Work | Tk I–V | Integrated direct path |
| --- | --- | --- |
| Output startup | Fixed 10 s | Explicit `startup_delay`; Tk timing 10 s, Browser timing 1 s |
| Voltage settling | Fixed 0.5 s per voltage | Explicit `settle_time`; Tk timing 0.5 s, Browser timing 0 s extra |
| PAU reading | INIT, 0.12 s wait, READ?, 0.08 s wait | Existing driver READ? with ranging when needed |
| SMU reading | Separate current and voltage queries | Combined measured voltage and current query |
| Persistence | Rewrites all collected CSV rows per point | Appends and flushes one row |
| Integration / averaging | Instrument setup and configured repetitions | Explicit saved NPLC and repetitions |
| Display | Subprocess stream into Tk | Server-owned acquisition with browser polling |

The Tk default coarse plan contains 66 points. Its fixed software delays alone are `10 + 66 × (0.5 + 0.12 + 0.08) = 56.2 s` with one reading per voltage, excluding device conversions, bus latency, initialization and shutdown. This is a source-derived delay budget, not an observed performance benchmark. Browser timing removes the additional per-reading sleeps and chooses a shorter stabilization period explicitly; it does not establish equivalent sensor settling or accuracy.

## Behavior retained and clarified

- Sensor, campaign and pad identification, optional PAU sensing for I–V, external PAU sourcing for C–V, and partial-result saving are retained.
- Single-pad I–V supports both sweep directions and signs, coarse middle regions and up to 300 µA compliance, independently of matrix settings.
- The server includes an exact endpoint even when a range is not divisible by its step. The Tk GUI rejected that case. Valid divisible forward plans match the Tk planner.
- Measured return to 0 V is optional and off by default; the Tk application disabled measured return. Output shutdown still runs independently of the measured sweep.
- Repetitions average valid readings; C–V retry attempts do not count as extra averaged samples. The Tk C–V label said ten readings, while its core retried up to ten times and stopped at the first valid response.
- I–V retains both commanded and measured SMU voltage. The Tk I–V callback emitted measured voltage but its final CSV omitted it. C–V stores the 6487 VSO field as `voltage_source`, preserving its source-data meaning without claiming independent terminal-voltage measurement.
- I–V tracking beyond `max(0.5 V, 2% of commanded voltage)` fails after saving the final reading. An enabled 95%-of-compliance threshold ends the sweep and records `completed` after successful shutdown and saving. The final reading and threshold reason are retained.
- The 6487 C–V source limit is validated against its supported discrete values and read back before output ON. Its minimum is 25 µA; the Tk runner requested 10 µA. See the [official reference manual](https://www.tek.com/en/-/media/documents/6487-901-01d_oct2020.pdf), section 3, page 3-18. The 25 mA option requires the 10 V source range.
- Every shutdown action is attempted; failed commands or OFF readbacks make the session failed even after another fallback succeeds.

## Verification scope

Automated tests use temporary result stores, simulated acquisitions and fake instrument drivers. They check shared preview/acquisition plans, signed/coarse sweeps, matrix/single-pad exclusion, dispatch, averaging, persistence, malformed responses, compliance and tracking stops, partial data, and shutdown failures. Browser verification exercises the page and API using simulation. No physical measurement is initiated by development or verification.

Verified on 19 November 2026: 116 automated tests passed; JavaScript syntax checks passed for all three pages. Browser verification on port 8768 completed a 66-point I–V simulation and 51-point C–V simulation (three samples/point), downloaded and inspected the 51-row CSV, displayed both sessions in Results analysis, and preserved 512 points after an explicit simulation Stop. A final66-point I–V simulation provides the visible demonstration. All demonstration sessions are labeled Simulation. The existing Tk process remained open; no instrument output was enabled.
