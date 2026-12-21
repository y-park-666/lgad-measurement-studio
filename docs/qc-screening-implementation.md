# QC sweep presets and row/column screening

Implemented 2026-12-01 in the Matrix and Single pad browser workspaces. The QC
sweep preset is the default; combined row/column screening is selected separately.
Manual sweeps and fixed-bias C–V stability comparison remain available. No
physical measurement was performed while implementing this change.

## QC acquisition profile

**QC preset** is selected by default. Enter the sensor's positive nominal voltage magnitudes.
The application supplies no guessed nominal values. I–V requires Ufd and UBD;
C–V requires Ugl and Ufd. The command polarity is negative chuck bias.

On the first load after the default change, saved browser settings migrate to
QC sweep mode and 10 kHz while retaining sensor identity, instrument resources,
current limits and existing nominal values. An old AC level outside the QC range
is reset to the valid 0.1 V example. The migration is versioned; a subsequent
explicit Manual selection is retained across reloads. Nominals remain blank if
none were previously supplied. Measurement API requests also default to QC and
must supply the required nominals, or explicitly select `sweep_profile=manual`.
Instrument discovery and matrix connection checks do not require those nominals.

| Measurement | Bias magnitude interval | Step | Post-command wait |
|---|---|---|---|
| I–V | 0 to Ufd + 5 | 2 V | 0.5 s |
| I–V | Ufd + 5 to UBD − 30 | 10 V | 2 s |
| I–V | UBD − 30 to UBD | 2 V | 0.5 s |
| C–V | 0 to max(0, Ugl − 10) | 5 V | 2 s |
| C–V | max(0, Ugl − 10) to Ufd + 10 | 0.2 V | 0.5 s |

Endpoints are included exactly once. If the I–V fine regions overlap, the coarse
interval is omitted and 2 V steps are used. If Ugl ≤ 10 V, C–V starts in its fine
region at 0 V. An optional measured return reverses the same grid without
duplicating the turnaround. Boundaries belong to the segment arriving there.

C–V QC requires 10 kHz, AC level strictly below 0.6 V, and Cp–Rp parallel mode.
The source does not specify RMS/peak/Vpp; the entered value is passed to the
instrument without an invented amplitude conversion. The suitability of 10 kHz
still requires the source's fixed-bias C–f check. This change does not implement
that separate frequency sweep. Guard-ring grounding, electrode conditions,
room temperature and the non-irradiated C–V scope must be checked physically.

The reference is `QC_setups_Specifications.pdf`, printed date 05/02/2026,
I–V p10 and C–V pp17–18. Its “setting time” is interpreted here as a software wait
after the voltage command returns, not as integration time or total point time.
The document calls the listed parameters upper limits; the application does not
relabel the waits as normative minimums. Current compliance, NPLC, read speed,
averaging and acceptance limits are independent settings, not PDF prescriptions.

`lgad_web.sweep.acquisition_schedule` supplies preview, simulation, Matrix and
Single pad acquisition. QC command dispatches are paced at ≤5 V/s, including
unmeasured approaches and controlled shutdown returns. This is a command timing
limit, not verification of physical transient slew. Applying this rate cap to
C–V is an engineering choice; the explicit PDF rate statement concerns I–V.
Stop interrupts pending acquisition waits; controlled return and output shutdown
still finish before releasing the hardware session.

`points.csv` records segment, requested step/wait/rate, measured terminal voltage
where actually available, and monotonic command/read timestamps. `meta.json`
stores the complete normalized schedule, nominal settings and source notes.
Monotonic timestamps are seconds, not UTC. Accelerated simulation exercises the
same schedule and data contract, without reproducing hardware wait duration or
predicting physical stability. The 6487 VSO remains source-voltage data and is
never promoted to an independent terminal-voltage measurement.

Manual Matrix I–V retains its legacy immediate reading behavior; its schedule
records zero added post-command wait. Existing manual paths retain their timing.

## Combined row/column screening

In Matrix, choose **Row + column**. One run measures rows A–P, then columns 00–15,
with 16 channels connected simultaneously per group. I–V requires an explicit
assignment of PAU or SMU to the selected COM path; software cannot verify that
wiring. Assigning PAU requires PAU enabled. There is no automatic current-channel
fallback and no automatic individual-pad follow-up measurement.

CSV rows keep `selection_mode=row|column` and local `target=0..15`, with a distinct
`screening_target=0..31`. Completion progress counts all 32 groups. The report
reads the full saved CSV rather than the last group's live trace. It compares
groups at one common commanded bias, without interpolation. This does not prove
that all groups reached the same physical terminal voltage. Missing
groups remain unavailable. If a bias is recorded twice, the first outward
observation is used, including an unavailable first observation.

The measured row and column magnitudes are shown separately. Each axis is
normalized to its valid-group median, and the dimensionless suspect score at an
intersection is half the row ratio plus half the column ratio. It is a screening
heuristic, not a measured or uniquely reconstructed pad current. Zero medians
and missing groups produce unavailable scores. Multiple defect arrangements can
give identical projections. The ideal additive model has 31 independent
projections for 256 unknown pad values; that rank is not a calibrated C–V model.
Group capacitance also depends on AC guard/REF and parasitics.

Group scans count as zero individual-pad measurements. The PDF's individual-pad
sample minima remain 52/256 for I–V leakage and 26/256 for C–V Vgl. Screening
does not certify acceptance or substitute for those measurements.

Read-only report API: `GET /api/screening/<run_id>?voltage=-50`. Existing result
downloads and analysis retain measured group identities, simulation labels and
unmeasured gaps.
