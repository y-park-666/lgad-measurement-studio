# Torino reference and KNU analysis adaptations

References checked again on 2026-12-02:

- [PRE-SERIE_FBK_ETL-site_16x16](https://github.com/icosivi/Torino_ETL_QAQC/tree/98653e1cbb8a5daa170a6745c03bf7fa3291c733), commit `98653e1cbb8a5daa170a6745c03bf7fa3291c733`. All seven notebooks were inspected in the original review; the I–V extraction and correlation notebooks were rechecked for this update.
- [PRE-SERIE_FBK_ETL-site_QC-TS](https://github.com/icosivi/Torino_ETL_QAQC/tree/30b52a1e68418dbdde9a5c27a3ef791f86f026af), commit `30b52a1e68418dbdde9a5c27a3ef791f86f026af`. The Vgl uniformity, test-array C–V, C–V plotting, and ROOT import notebooks were inspected as source.

No notebook was executed. Cell numbers below are zero based.

The reference supplies useful analysis concepts rather than a reusable application: I–V overlays, dimensionless slope diagnostics, interpolated leakage metrics, location maps, distributions, and comparisons. The browser analysis page adapts these concepts to KNU saved measurements. It is an independent implementation; notebook source was not copied. The reviewed branch contains no license file.

## Breakdown candidate method

[ETL-site_IV.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/98653e1cbb8a5daa170a6745c03bf7fa3291c733/ETL-site_IV.ipynb), cells 4–5, uses the dimensionless quantity

`k(V) = (V / I) × dI/dV`.

At interior sample `i`, the notebook evaluates two interval estimates using the same normalization:

```text
k_left  = ((I[i] - I[i-1]) / (V[i] - V[i-1])) × V[i] / I[i]
k_right = ((I[i+1] - I[i]) / (V[i+1] - V[i])) × V[i] / I[i]
```

A candidate occurs when `k_left < k_threshold` and `k_right >= k_threshold`; the reported voltage is `V[i]`. The notebook searches the same vector in both index directions: `VBD_qa_d` is the first crossing and `VBD_qa_u` is the last crossing. These names do **not** identify separately acquired outward and return sweeps.

Its product-specific gates are: threshold 20, minimum bias 100 V, skip the first five samples, require final current above 50 µA, and consider samples below 1000 µA. It interpolates leakage at the last candidate minus 10 V. GOOD additionally requires a candidate strictly between 210 and 270 V and no leakage above 30 µA in the specified operating interval. These acceptance rules, the expected breakdown `240 ± 10 V`, and the unconditional current division by 1.22 are vendor-study assumptions, not universal LGAD defaults. No temperature correction is justified without recorded temperature and an explicit model.

For KNU data, slope crossings are reported as **candidates**, not confirmed physical breakdown. Preserve acquisition order and distinguish sweep legs before computing derivatives or interpolation. Zero current, repeated bias, nonfinite values, and insufficient coverage must produce explicit unavailable results rather than artificial zero metrics. A current plateau or measured/commanded voltage divergence can be a diagnostic but cannot alone confirm compliance or breakdown.

## Data, plots, and spatial meaning

[IV_plot.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/98653e1cbb8a5daa170a6745c03bf7fa3291c733/IV_plot.ipynb), cells 1–3, motivates trace overlays and logarithmic current plots. KNU physical I–V analysis uses measured SMU voltage when available; commanded voltage remains separately identifiable. Preserve signed linear current and use magnitudes for logarithmic views. SMU and PAU currents remain separate channels; their wiring roles are not inferred from names.

[root-file-producer_ETL-site.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/98653e1cbb8a5daa170a6745c03bf7fa3291c733/root-file-producer_ETL-site.ipynb), cell 0, imports analyzer TXT into ROOT with bias, back current, three pad currents, and guard-ring current. Its fixed 114-line header offset, positional columns, sign removal, and termination at the first nonincreasing absolute bias are analyzer-specific. KNU imports use their own headers and preserve the distinction between requested and measured bias.

ETL-site_IV cells 11, 18–22, and 37–42 provide JSON provenance, leakage/breakdown distributions, mean-and-standard-deviation plots, and location maps. The reference grid is **8 columns × 7 rows of sensor positions on a wafer**, across 13 wafers. It supplies no 256-channel pixel mapping or exclusion list. KNU pixel maps must use individually measured pixel channels only; row/column group measurements are not individual-pixel observations and must not be divided or replicated as pixel values. Missing locations remain unobserved.

Comparison metrics require matching component identities, units, acquisition conditions, and method settings. Descriptive standard deviation is not a confidence interval. Exported analysis should retain source/run identity and method parameters so plots and metrics can be reproduced.

## C–V depletion extraction from the QC-TS branch

[Vgl_uniformity_ETL-site_CV.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/30b52a1e68418dbdde9a5c27a3ef791f86f026af/Vgl_uniformity_ETL-site_CV.ipynb), cells 1–2, and [Test_Array_ETL-site_CV.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/30b52a1e68418dbdde9a5c27a3ef791f86f026af/Test_Array_ETL-site_CV.ipynb), cells 2–3, supply the C–V method missing from the 16×16 branch. They fit three straight lines to **1/C² versus reverse-bias magnitude**: the gain-layer region, steep bulk-depletion transition, and final trail. Fitting is linear in 1/C², even when the result is displayed on a logarithmic y-axis.

The source LC2 settings are gain-layer fit `15 ≤ |V| ≤ 45 V`, bulk candidates `45 < |V| < 55 V`, and trail fit `55 < |V| < final |V|`. The declared `47.5–49.5 V` bulk limits are not the active fitting limits: the current extraction chooses the steepest adjacent slope among bulk candidates, extends through adjacent slopes at least half the peak magnitude, then expands to at least three points. These voltage windows describe the reference dataset and require review for a different sensor; they are not QC sweep limits or general acceptance criteria.

For fitted lines `y = m_GL V + q_GL`, `y = m_bulk V + q_bulk`, and `y = m_trail V + q_trail`:

```text
Vgl = (q_bulk - q_GL) / (m_GL - m_bulk)
Vfd = (q_trail - q_bulk) / (m_bulk - m_trail)
incremental bulk depletion voltage = Vfd - Vgl
```

The notebook calls the last quantity `Vbulk_CV`; it must not be relabeled as total Vfd. Constant capacitance scaling changes the slopes and intercepts but not these voltage intersections. [CV_plot.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/30b52a1e68418dbdde9a5c27a3ef791f86f026af/CV_plot.ipynb), cell 1, labels its capacitance input in F and the inverse-square axis in F⁻². KNU analysis preserves F internally and labels any displayed pF-based inverse-square scaling explicitly.

The uniformity notebook uses Vgl histograms and wafer mean/spread plots (cells 4, 8–9); the test-array notebook additionally compares matching component identities with vendor Vgl and plots their differences (cells 1, 7, 9). These motivate separate C–V Vgl/Vfd/fit views and I–V leakage/onset/K views. Their fixed histogram bounds, Gaussian fits, detector mappings, tender ranges, and component-specific selection rules are not portable defaults.

### Meaning of row/column Vgl views

A row or column scan yields an aggregate C–V trace and therefore an **effective group Vgl**. Plotting the 16 row values and 16 column values as separate profiles and distributions is a useful screening view. It does not measure 256 individual-pad depletion voltages, and the group Vgl is not necessarily the mean Vgl of its 16 pads: even for ideal parallel capacitances, `1/(sum C_pad)²` is not `sum(1/C_pad²)`.

Any visual combination of row and column values is an explicitly labeled projection or model estimate. It must retain the two measured group values and their fit quality, preserve missing/invalid cells, and must not be exported as an individual-pad measurement or used to claim the QC document's individual-pad coverage. Neither Torino branch supplies a validated row/column inversion for a 16×16 Vgl map. An actual PAD Vgl map requires individually measured PAD curves.

The supplied `QC_setups_Specifications.pdf`, pages 18–20, remains the acquisition reference: 10 kHz, Cp–Rp, AC amplitude below 600 mV, 5 V steps with 2 s setting time up to nominal Vgl−10 V, then 0.2 V steps with 0.5 s setting time through nominal Vfd+10 V. It describes a standard three-line intersection method and at least 10% individually measured pads distributed over a large device. A row/column screening visualization does not alter those acquisition or sampling requirements.

## Limits and source defects

- ETL-site_IV cell 5 does not guard zero denominators, unequal vectors, or nonmonotonic data. For a final voltage below 100 V, one path substitutes the last voltage as breakdown; this is not a general extraction rule.
- Its active cells 5/11 preserve some invalid or unclassified records with null metrics/category through negative sentinels, despite introductory comments saying they are BAD. Numeric averaging of repeat category codes is not a reliable general classification policy.
- Cell 18 writes the current **mean** array into the current-sigma JSON. It also replaces zero/singleton groups with zero mean and zero spread. Preserve valid singleton means and represent undefined spread explicitly.
- [Vendor_IV_GR.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/98653e1cbb8a5daa170a6745c03bf7fa3291c733/Vendor_IV_GR.ipynb), cell 2, uses `1e9` while describing A-to-µA conversion; `1e9` converts A to nA. Cell 7 evaluates guard-ring current at final recorded bias minus 10 V, not an independently determined breakdown minus 10 V.
- IV_plot cell 15 accesses `j+1` for every sample, including the final index. [comparison_Vendor_ETL-site.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/98653e1cbb8a5daa170a6745c03bf7fa3291c733/comparison_Vendor_ETL-site.ipynb) contains an unfinished `if`; its lookup helper ignores its wafer argument and returns the first GOOD component.
- [plotter.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/98653e1cbb8a5daa170a6745c03bf7fa3291c733/plotter.ipynb) loads precomputed VGL/Vbulk JSON for correlations. The **16×16 branch** contains no C–V fitting or depletion-voltage extraction implementation; the separate QC-TS branch supplies the method described above.
- [optical inspection.ipynb](https://github.com/icosivi/Torino_ETL_QAQC/blob/98653e1cbb8a5daa170a6745c03bf7fa3291c733/optical%20inspection.ipynb), cell 3, emits optical passes from non-BAD electrical categories rather than recorded optical observations. Electrical data does not establish an optical inspection result.
- QC-TS extraction has no general guards for too few bulk/trail points, repeated voltages, zero capacitance, degenerate slopes, or out-of-range intersections. Its active acceptance gate is only `Vgl > low_GL_bias` and `Vbulk > 0`; computed fit chi-square values do not gate acceptance. KNU fitting needs explicit validity/quality flags and finite bounds rather than adopting this as a validated QC verdict.
- QC-TS calculates nominal voltage/capacitance error arrays but fits ordinary `TGraph`, not `TGraphErrors`; these arrays are not measurement uncertainty used by the fit. The neighbor-difference capacitance estimate and 0.06 V constant are not independently measured errors.
- QC-TS uniformity cell 8 writes the bulk mean into the bulk-sigma JSON and attempts sample standard deviation for singleton groups. Several per-location accumulation statements are disabled in cell 2 although downstream cells expect those arrays; vendor paths, geometry labels, and plot titles also mix dataset-specific settings. Only valid, explicitly identified observations should enter KNU maps and descriptive statistics, and undefined spread remains null.

These adaptations concern saved-file analysis only. They do not establish hardware validation or authorize a new measurement.
