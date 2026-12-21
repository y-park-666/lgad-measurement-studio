# LGAD Measurement Studio

A local browser workspace for 256-channel and single-pad I–V/C–V, WK43100 resistance with programmable bias, Keithley 2470 four-terminal resistance, and offline results analysis.

The measurement server and results analysis use the Python standard library. Standalone plot exports use Matplotlib. The frontend uses HTML, CSS, and JavaScript with no external CDN or build step.

Matrix and Single pad default to the **QC preset** with sensor-specific nominal voltages and segmented I–V/C–V timing. Enter the required nominal Ugl/Ufd/UBD magnitudes before starting; the specification does not supply universal values. C–V defaults to 10 kHz, Cp–Rp and an AC level of 0.1 V (an allowed example, not a prescribed amplitude). Matrix **Row + column** performs 32 group sweeps and shows measured group metrics plus an explicitly inferred suspect-location score. See [QC and screening operation notes](docs/qc-screening-implementation.md) for conditions, exports and validation boundaries.

Interrupted Matrix Pixel, row, column and combined screening sweeps can be continued
with the **Resume** action in Recent results, or `POST /api/resume`
and `{"run_id":"the-source-run-id"}` using the normal loopback/CSRF API protections.
The server validates the saved grids and C–V raw averages, restores the original
acquisition settings, and schedules only missing targets. Complete source targets
are copied into a **new** session CSV before appending new observations; source
files remain unchanged and their hashes/lineage are recorded. `checkpoint.json`
distinguishes acquired data from verified output shutdown. Partial or invalid
targets are measured again in full. A current QC default never replaces an old
Manual recipe during resume.

Hardware sessions install a runtime NI USB-HS adapter wrapper with complete
query serialization, strict compact/full response-frame validation, explicit
controller timeouts, and raw failure diagnostics. C–V OFF verification permits
three bounded attempts; unreadable replies require verified transport recovery
before another query. Unresolved synchronization or output-state errors stop
acquisition. Acquired target data is exported even when shutdown confirmation
fails, with export errors recorded separately from the acquisition failure.

C–V equivalent-circuit and readout-speed verification use bounded recovery
in Matrix and QC Single Pad setup. Matrix configuration is scoped to the live
LCR resource generation: initialization and identical AC level/frequency writes
are reused, while every target gets fresh CpRp, speed, frequency and AC level
readbacks. Changing a valid setting unexpectedly is a visible failure.
A blank, malformed or failed setting query must pass cached-identity stream
resynchronization before a fresh query, with at most three attempts. A valid
but unexpected circuit/speed fails immediately. Stop interrupts retry waits;
cleanup still verifies output shutdown. The policy is recorded in subsequent
C–V run logs and exposed by `/api/config` for deployment checks. A latched uncertain
instrument identity is cleared only by explicit cached-IDN verification, never
by a successful ordinary OFF query. This is exposed separately as
`transport_recovery_policy` in `/api/config`.
The NI-backed Wayne Kerr resource now uses LF plus EOI for every command,
including its first identity query and explicit recovery probes. Other GPIB
instruments keep their original framing. An output-OFF comparison reproduced
the failure after 167 EOI-only setup cycles; the same settings passed 512
LF+EOI cycles. This is a measured compatibility mitigation, not proof of the
instrument/adapter's internal fault mechanism or long biased-run reliability.

## Run

From the repository directory on Linux:

```bash
python3 run_web.py
```

Open [the local workspace](http://127.0.0.1:8768). Running `run_web.py` without flags enables **simulation only** and works without a hardware checkout. Use `python3 launch_desktop.py` to start the hardware-capable local server and open the browser. The default selection is Simulation. Acquisition requires an explicit Start. The legacy engine's `Dry run` operates physical relays.

Simulation requires Python 3.10 or later and a modern Chrome or Firefox browser. PNG/SVG plot exports use the optional package in `requirements-analysis.txt`:

```bash
python3 -m pip install -r requirements-analysis.txt
```

## Use the workspace

1. In **Run details**, enter the campaign, sensor name, and hardware result directory. Choose I–V or C–V and set the voltage range, step, and current compliance.
2. Select individual pixels, rows, or columns. Row and column measurements connect all 16 channels in that group, following the existing engine's behavior.
3. Click **Start simulation** below the plots, next to the instrument connections. The setup bar links to **Instruments**, **Run controls**, and **System log**.
4. Click **Stop measurement** to stop acquiring additional points and preserve the points already collected.
5. Use **Open run folder** to open the latest measurement folder or download the complete acquisition using **CSV** in Recent results.

Live plots show the current target. C–V overlays capacitance and 1/C² in one chart in both Matrix and Single pad workspaces: the solid green C curve uses the left axis (pF), and the dashed amber 1/C² curve uses the right axis (pF⁻²). Resistance (Ω) remains in its own chart. The inverse plot uses 1/(C × 10¹²)² for C recorded in F; missing, non-finite and nonpositive capacitance readings remain gaps. I–V plots and live current readouts use µA. Log Y is enabled by default. It shows magnitudes with decade ticks and displays the absolute bias voltage on the I–V horizontal axis. CSV files record current in A. Disabled PAU readings are shown as unavailable. The optional return sweep measures from the end voltage to 0 V without duplicating the turnaround point.

Settings are saved in the browser. Closing a browser tab does not stop a server-owned acquisition. Use Ctrl+C in the server terminal to stop acquisition and shut down the server.

## Matrix C–V stability and averaging

Matrix C–V now applies **LCR speed**, **Extra settling**, and **Valid readings per voltage** to the physical acquisition path as well as the simulation. The settling wait happens after a voltage change. A value of 5 or 10 readings means the arithmetic mean of exactly that many valid C/R responses; malformed, non-finite, and overload responses are recorded and retried separately. Signed values are retained. No smoothing or outlier clipping is applied. Each averaged point includes its actual sample count and sample standard deviations; dispersion is unavailable for one reading.

Select **C–V acquisition → Fixed-bias stability comparison** with exactly one pixel to compare repeated readings at −40, −50 and −60 V. Default settings acquire 30 summary points per voltage and condition:

| Condition | LCR speed | Extra wait after reaching the hold voltage | Valid readings per point |
| --- | --- | --- | --- |
| Baseline | MED | 0 s | 1 |
| Slow | SLOW | 0 s | 1 |
| Settled | MED | 0.5 s | 1 |
| Averaged | MED | 0 s | 10, configurable |

Every condition returns to 0 V and approaches the hold voltage using the configured voltage step. Repeated readings at that voltage do not rewrite the bias setting. The time axis starts when the final bias command is dispatched; source-driver waits and integration time remain included. The point interval is an additional wait between completed summary points, not a fixed sampling period. Different averaging counts and speeds consequently cover different elapsed-time spans. The four conditions run in the table's fixed order; they help inspect noise and settling but are not a randomized experiment that independently proves causality.

The time plots show signed C and R, with a hold-voltage filter and separate condition curves. `points.csv` contains averaged results; **Raw readings CSV** downloads `readings.csv`, including every successful or failed attempt, raw response, timestamp, time after the bias command, profile, and sample/attempt indices. Invalid attempts do not count toward the average. Stop preserves raw readings already collected and omits an unfinished average. The browser metadata records `cv_calibration_status: unverified`: the program does not claim that the instrument's existing compensation is disabled or that a failed trim cleared older values. No trim commands are issued by this acquisition workflow.

Fixed-bias sessions are excluded from ordinary voltage-sweep/QC analysis; their repeated time traces are available in the measurement workspace and CSV files. Hardware diagnostics use a separate `CV_STABILITY...` result folder and CSV/JSON, rather than a misleading C(V) sweep plot. Regular averaged C–V sweeps remain available in Results analysis.

Matrix C–V with the 6487 accepts the instrument's supported source-current limits: 25 µA, 250 µA, 2.5 mA, and 25 mA only within 10 V. The default when omitted is 25 µA. An unsupported saved value such as 1 mA requires an explicit valid selection. The adapter verifies source range/current limit before output enable, and verifies 0 V/output OFF during shutdown. Simulation never opens the instrument transport. Current validation of these additions uses fake instruments and browser simulation; improvement of the physical sensor's noise has not been demonstrated.

## Single-pad acquisition

Open **Single pad** in the workspace tabs, or visit [the single-pad workspace](http://127.0.0.1:8768/single-pad). Matrix and single-pad acquisitions share one server owner; measurements cannot run simultaneously. The single-pad adapter connects directly to the instruments and never opens or resets the switching matrix.

The tab carries over the Tk application's sensor, campaign, pad, signed I–V sweep, coarse region, repeated readings, and external-PAU C–V workflow. The default is now the QC segmented plan determined by sensor nominal voltages. Selecting Manual exposes the retained Tk I–V settings: 0 to −250 V, 2 V fine steps, −50 to −200 V at 10 V steps, 66 points, and a 100 µA limit. Single-pad I–V retains the Tk 300 µA ceiling. The optional measured return to 0 V is off by default. All sweep previews, simulations and hardware acquisitions use the same server-side endpoint-inclusive plan.

For Manual sweeps, **Tk timing** selects 10 s startup and 0.5 s settling per voltage; **Browser timing** selects 1 s startup and no extra software settling. The default QC profile uses its segment-specific settling times regardless of these manual settling fields. Startup, integration and averaging are independent settings (initially 10 s, 1 NPLC and one reading per voltage), saved in session metadata. Shorter settling can change the result for a sensor/load that has not stabilized; physical accuracy and elapsed time require a real comparison under matching conditions.

The direct adapter reuses the browser's combined SMU voltage/current read, PAU ranging and 2470 configuration, while appending and flushing each result row. It replaces the Tk subprocess, separate SMU queries, fixed per-reading waits and repeated whole-file CSV rewrites. The C–V repeat setting means actual averaged valid readings; LCR retries are separate.

Single-pad C–V uses the Wayne Kerr with external Keithley 6487 bias. Its default source-current limit is 25 µA, the lowest supported 6487 setting; the legacy Tk runner requested 10 µA. The browser validates supported limits and verifies the instrument's limit readback before enabling output. The [6487 reference manual, section 3](https://www.tek.com/en/-/media/documents/6487-901-01d_oct2020.pdf) lists 25 µA, 250 µA and 2.5 mA on the 50/500 V ranges, with 25 mA additionally available on the 10 V range.

Hardware acquisition requires `--allow-hardware` and the Tk desktop application to be closed. Opening this tab, previewing a plan, and running a simulation do not issue hardware commands. Source integration and fake-driver tests do not constitute a physical hardware test.

Each single-pad browser CSV retains commanded voltage, measured SMU voltage for I–V, PAU source-voltage data for C–V, current in A, actual sample count, pad, campaign and environment. C–V source-voltage data is stored separately from independently measured terminal voltage. Hardware runs also append a raw TXT under `result/YYYY-MM-DD/sensor/IV_SINGLE_...` or `CV_SINGLE_...`. Saved sessions are available from **Results analysis**, including measured-voltage I–V plots and plot exports. A compliance threshold stop preserves its final point and stop reason; communication and shutdown failures retain an explicit failed status.

See [the source comparison and validation notes](docs/single-pad-integration.md).

## Resistance

Open [Resistance](http://127.0.0.1:8768/resistance) to measure between two electrodes with the WK43100 at `GPIB0::6::INSTR`. Connect H Force and H Sense to one electrode and L Force and L Sense to the other. For hardware mode, use the direct LCR connection with the Bias Tee and external bias removed from the measurement path, then confirm that connection on the page.

**AC resistance** measures series resistance `Rs` at internal DC bias setpoints of 0 V and 0.5 V in that order. Both points use the selected AC drive, frequency, and number of readings. The 0.5 V step requires firmware that accepts and reads back the programmable internal bias. The reported bias values are instrument setpoints. Hardware runs return the bias to 0 V/OFF and restore the original AC measurement settings.

**DC resistance** measures `Rdc` with a nominal 1 V or 2 V drive. Both modes support simulation and show the median, the observed range, and individual readings. The readings use the instrument's existing compensation.

Enter a local folder in the **Save location** card or use the displayed server default. Each run saves its readings and settings automatically in a unique subfolder. The page shows the saved path and can open the run folder or download the CSV.

For Kelvin resistance on a Keithley 2470, open [4-point](http://127.0.0.1:8768/four-point) and see the [four-point setup guide](docs/four-point.md).

## Connect the existing measurement engine

Hardware mode requires the separate `lgad_ivcv` and `swm_ctrl` checkouts and the instrument drivers used by those projects:

```text
~/LGAD_measurement/
  lgad_ivcv/
  swm_ctrl/
```

Close the desktop LGAD application, restart this server with hardware control enabled, and select **Hardware** in the interface:

```bash
python3 run_web.py --allow-hardware
```

To use an engine installed elsewhere, specify the common parent directory:

```bash
LGAD_ENGINE_ROOT=/absolute/path/to/engine-parent python3 run_web.py --allow-hardware
```

Enter the SMU, LCR, and PAU resource addresses and switching matrix URL for your setup. The prefilled values are lab defaults. **Find** checks instrument identity. **Check** requests gateway and Pico responses. **Reset** restarts the physical Pico in hardware mode. Connection indicators show the last check result. Simulated device states are labeled separately.

The server serializes measurements, discovery, and matrix operations. It also uses an interprocess hardware lock and detects the known desktop launchers. The original `lgad_ivcv` source is unchanged. A separate adapter preserves C–V Stop requests, shares the validated voltage plan, rejects malformed C/R responses, synchronizes the 6487 range state, and reports output shutdown command failures.

For I–V, the adapter checks SMU output status before connecting to the matrix. It reads back the configured current compliance before enabling output and verifies the SMU reports OFF during shutdown. An OFF readback is the instrument's reported output state. Model-specific instrument configuration remains with the existing drivers.

## Results

Every acquisition creates `data/runs/<run-id>/` in this project:

| File | Contents |
| --- | --- |
| `points.csv` | Points written as they arrive, including simulation and target fields |
| `meta.json` | Configuration, completion status, point counts, and output location |
| `events.jsonl` | Timestamped session events |

Hardware mode also writes the legacy engine's TXT/PNG files to the configured Result directory. Select **Open folder** beside that field to open the entered directory in the computer's file manager. Points collected before a communication failure remain in the browser CSV. For I–V, the CSV `voltage` is the input voltage from the engine callback; the legacy TXT additionally includes measured SMU voltage. C–V uses the bias voltage supplied by the existing callback.

Recent results are restored when the server restarts. A run without a normal completion record is marked **Interrupted**; this does not establish the instrument's output state. Historical files retain their original contents and language. Known legacy messages are translated for display without rewriting stored data.

## Analyze measurement results

Open [Results analysis](http://127.0.0.1:8768/analysis) from the workspace tabs. Analysis reads saved files and does not access instruments. It discovers browser acquisitions plus legacy TXT runs under `~/LGAD_measurement/result`. Use **Rescan** after saving new measurements, or import local TXT/CSV files. Imported files are copied into `data/analysis_imports`; source measurements are preserved. A custom source directory can be set with `--analysis-root /absolute/path/to/results`.

The Matrix measurement page's **Row / column screening** card also displays C–V **Vgl distribution** directly: row/column profiles, separate histograms, mean/sample SD, fit-status counts and the labeled spatial projection. Select a saved group scan in the card to inspect an earlier result without changing the acquisition settings. Row-only or column-only scans show their available distribution; incomplete or unidentifiable groups remain unavailable. **Capacitance at bias** retains the former fixed-bias comparison. The Vgl view fits the whole first outward curve and is independent of the fixed comparison bias. I–V screening retains its selected-COM current and suspect-score view.

Results analysis has separate **C–V analysis** and **I–V analysis** tabs, each with its own session selection and settings. Use **Search sessions** above the session selectors to filter by sensor, date, scan type, run ID/path, campaign or pad. Search ignores case and separators, and multiple words must all match. It filters both the measurement and comparison lists while keeping their current selections and analyzed curves unchanged. **Clear search** restores the full list. Each analysis tab remembers its own search while the page remains open. C–V includes a dual-axis C / 1/C² overlay, three-line depletion-fit review, Vgl / total Vfd / incremental Vbulk, row and column Vgl profiles and distributions, an explicitly assumed additive spatial projection, and individually measured PAD maps. I–V retains leakage overlays, normalized derivative k diagnostics, voltage tracking, target maps and distributions. Compare sessions using matching target identities. Export the full summary CSV or PNG/SVG charts; curve exports follow the selected traces, while the dedicated Vgl charts include the analyzed session.

Legacy I–V files use `Vsmu(V)` by default; browser CSVs record commanded voltage, so they display an explicit readback-unavailable warning. Signed currents remain available on linear plots; log plots use current magnitude. Interpolation uses consecutive points within the selected sweep branch, without extrapolating or sorting across voltage foldback. SMU and PAU remain separate readings without an inferred sensor/guard assignment. Row/column acquisitions remain group measurements, with no division by 16 or invented pixel values. Missing readings and unreached thresholds stay unavailable.

Current-threshold voltages and k crossings are operational diagnostics. A plateau or lost voltage tracking is only suspected current limiting: recorded data cannot establish physical breakdown, compliance status, or wiring. Device-specific acceptance gates and temperature factors from the reference notebooks are not applied automatically. C–V fitting reports valid, provisional or unavailable candidates with the actual fit windows, R² and window-perturbation span (method sensitivity, not a confidence interval). Automatic windows can be replaced by three ordered voltage ranges. Nonpositive C/Rp and missing data break fitting continuity. Sparse or poor fits remain flagged. A row/column Vgl projection assumes additive voltage shifts; it is not an individually measured PAD Vgl map and does not meet individual-PAD QC sampling requirements. Unidentifiable groups remain missing; hardware, simulation and unknown provenance are not combined into one projection.

The workflow references the requested [16×16 I–V branch](https://github.com/icosivi/Torino_ETL_QAQC/tree/PRE-SERIE_FBK_ETL-site_16x16), pinned to `98653e1cbb8a5daa170a6745c03bf7fa3291c733`, and [QC-TS C–V branch](https://github.com/icosivi/Torino_ETL_QAQC/tree/PRE-SERIE_FBK_ETL-site_QC-TS), pinned to `30b52a1e68418dbdde9a5c27a3ef791f86f026af`. Independent methods, assumptions and source issues are documented in [docs/torino-reference.md](docs/torino-reference.md). The measurement QC preset and sweep conditions are unchanged by offline analysis.

An analysis-only process can serve the updated analysis while the measurement process continues acquiring:

```bash
python3 run_web.py --port 8770 --analysis-only --acquisition-url http://127.0.0.1:8768/
```

This mode rejects all acquisition, reset and instrument-control requests. `static/analysis-runtime.json` can specify `{"analysis_url":"http://127.0.0.1:8770/analysis"}` to route an older running measurement process's analysis page to this worker without restarting acquisition. The updated main server advertises analysis version 2 and serves its own analysis after its next normal restart. The worker's measurement links return to the acquisition server.

```bash
python3 run_web.py --port 8870 --data-dir /absolute/path/to/browser-results
```

The server binds only to `127.0.0.1` and checks Host, Origin, and a session token. Public hosting and authenticated remote instrument control are outside the current implementation.

## Validation

```bash
python3 -m pip install -r requirements-analysis.txt
python3 -m unittest discover -s tests -v
node --test tests/*.js
```

Tests cover voltage planning, Stop and partial saving, mutual exclusion, HTTP APIs and CSV downloads, input/request validation, and fake-instrument adapter behavior. Adapter tests skip when their legacy checkout or optional NI driver is unavailable.

Analysis tests cover mixed whitespace/CSV headers, missing readings, measured-voltage interpolation, sustained/censored crossings, multiple sweep legs, provenance, safe imports, and CSV/PNG/SVG exports. Browser checks include real saved 256-pixel data, repeat-session comparison, row-group maps, signed/log plots, C–V, imports, downloads, and responsive layout. Loading or analyzing a saved run does not validate a physical instrument connection.

The server's local-use scope follows the [official Python HTTP server documentation](https://docs.python.org/3.12/library/http.server.html).
