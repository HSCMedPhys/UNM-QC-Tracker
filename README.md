# QC Tracker: radiology QC program (CT, MRI, mammography, X-ray, fluoro, ultrasound, nuclear medicine, displays)

QC Tracker receives phantom images from PACS, measures them automatically, scores every
measurement against your tolerances, and keeps the full history with trend charts, sign-off
and a fault log, for diagnostic radiology. The name shown in the browser is set with
`web.app_name` (default "Imaging QC").

```
 Scanner ──► PACS ──auto-route (C-STORE)──► QC Tracker receiver (AE QCTRACK, port 11112)
                                               │  waits until the series is complete
                                               ▼
                                   match scanner + protocol (DICOM tag rules)
                                               │                         └─ no match → "Unassigned" inbox
                                               ▼
                                   phantom analysis (CT / MR / MG module)
                                               ▼
                                   score vs tolerances / baselines ──► alert e-mail / webhook on FAIL
                                               ▼
                                   database ──► web dashboard, trends, sign-off, CSV export
```

## What it measures today

| Protocol | Phantom | Automated | Entered by the tech |
|---|---|---|---|
| CT daily | Water phantom (any diameter) | Water CT number, noise (SD), uniformity (4 edge ROIs), artifact index, phantom diameter, kVp | – |
| MRI weekly | ACR large, medium or small phantom (`params.phantom`): axial series + sagittal localizer | Central frequency, transmit gain (GE / Siemens header, or any tag you name), table position (head-foot and ant-post from the sag localizer, left-right from the axial), phantom length on the localizer, geometric accuracy (4 diameters), high-contrast spatial resolution (slice 1 hole arrays), percent integral uniformity, percent-signal ghosting, SNR | Low-contrast spokes, artifacts |
| Mammo weekly | ACR digital mammography phantom + 4 cm acrylic flat-field (e.g. Hologic) | Phantom SNR, CNR, background uniformity, kVp, mAs, AGD. Acrylic: SNR, ROI mean / SNR deviation, local non-uniformity, spot artifacts, line artifacts, bad pixels | Fibers, specks, masses |
| CT ACR phantom | ACR CT phantom (Gammex 464) | CT number of water, air, polyethylene, acrylic, bone; uniformity and noise (module 3); low-contrast CNR (module 2); phantom diameter; CTDIvol and kVp from the header | High-contrast resolution (lp/cm), low-contrast groups seen |
| CT Catphan | Catphan 504 / 600 / 604 (`params.phantom`) | CT numbers of the 7 CTP404 inserts, uniformity and noise (CTP486), low-contrast CNR (CTP515), module diameter | Resolution (CTP528) |
| NM daily flood | Intrinsic or extrinsic flood, one frame per head | NEMA NU 1 integral and differential uniformity in UFOV and CFOV (worst head; each head in the notes), counts | – |
| DR flat-field | Uniform exposure of the detector | SNR, ROI mean deviation, local non-uniformity, blob and line artifacts, bad pixels, exposure index | – |

Modules of the multi-module CT phantoms are found from the images (the slice with the air and
bone/Teflon inserts, the most uniform slice, and the low-contrast module at its nominal spacing),
so a fixed table position is not needed. Check `low_contrast_offset_mm` for your Catphan model.

Everything that is not an image (checklists, compression force, repeat/reject, dose calibrator
constancy, monitor checks...) is a **form test**: see "QC program beyond phantom images" below.

MRI phantom sizes (from the ACR phantom test guidance): large 190 mm / 148 mm long, 11 slices,
PIU ROI 200 cm², holes 1.1–0.9 mm; medium 165 mm / 134 mm, 11 slices, PIU ROI 160 cm², holes
1.1–0.8 mm; small 100 mm / 100 mm, 7 slices (geometry slice 3, PIU/ghosting slice 4), PIU ROI
55 cm², 3 cm² 8:1 ghosting ROIs, holes 0.9–0.7 mm. The example config has a protocol for each
size with its ACR pass criteria. If a phantom of the wrong size is routed to a protocol, the
session is flagged as an error that names the phantom it looks like.

One session can combine several series or images. Each protocol lists image *roles* with their
own matching rules (for example `axial` and `localizer` for MRI, `phantom` and `flat` for mammo).
Images of the same study are analysed together, and with `group_by: day` images taken the same
day are combined even when they were sent as separate studies.

Measurement methods follow the ACR CT, MRI and digital mammography QC manuals (ROI sizes,
PIU on slice 7, ghosting ROIs of 10 cm² at 4:1, etc.). Each module is a short Python file in
`qcapp/analysis/`.

## Quick start (try it with demo data)

```bash
python -m venv venv && . venv/bin/activate
pip install -r requirements-dev.txt
cp config/qc_config.example.yaml config/qc_config.yaml
python -m qcapp demo          # 60 days of synthetic QC + demo logins (admin/tech/doctor/physicist, password Demo-pass-2026)
python -m qcapp serve         # dashboard on http://localhost:8000, DICOM receiver on port 11112
```

Run the tests with `python -m pytest`. They include an end-to-end test that sends a series over
DICOM the same way PACS would.

Docker: `docker compose up -d` (edit `config/qc_config.yaml` and the time zone in
`docker-compose.yml` first).

## Setting it up at a site

1. **Install** on a small server or VM on the imaging network (2 CPU / 4 GB is plenty).
   Give it a fixed IP.
2. **Configure scanners** in `config/qc_config.yaml`. Each scanner has `match` rules (regular
   expressions against DICOM tags such as `StationName` or `DeviceSerialNumber`) and a list of
   protocols. Each protocol has `identify` rules (usually `SeriesDescription`) and metric
   tolerances. Run `python -m qcapp check-config` to validate.
3. **Add a PACS destination**: AE title `QCTRACK`, the server's IP, port `11112`. Then create an
   auto-routing rule so that QC studies go to it. Most sites route on the patient ID or name used
   for phantoms (for example `QC*` or `PHANTOM*`) plus the station. Routing from PACS rather than
   from each scanner means one rule covers every scanner and nothing changes on the modalities.
   Restrict who can send with `receiver.allowed_calling_aets`.
4. **Acquire the first QC on each scanner**, review it, and on the session page click
   **Set as baseline**. Metrics with `baseline` tolerances (noise, SNR, CNR, central frequency, mAs)
   are then scored against it.
5. **Turn on alerts** (`alerts.email` and/or `alerts.webhook`). Set `alerts.base_url` to the
   dashboard address so alerts contain a link.
6. **Users.** On first start the browser asks you to create an administrator. Add everyone else
   on the **Users** page (full name and credentials appear on signatures). Roles: viewer,
   technologist, physician, medical physicist, administrator. Anyone in the organization can use it
   from a browser on the hospital network; no install on their PCs.

If a series arrives that matches no rule, it is kept in **Unassigned**, where it can be assigned
to a scanner/protocol in one click. Then tighten the rules so it does not happen again.

## Tolerances

Every metric in the config can use one of these forms:

```yaml
water_hu:   {nominal: 0, warn: 4, fail: 7}                       # |value - nominal|
piu:        {warn_low: 89, fail_low: 87.5}                        # absolute bounds
snr:        {baseline: {warn: 0.10, fail: 0.20, relative: true}}  # vs scanner baseline
kvp:        {}                                                    # recorded and trended only
fibers:     {manual: true, fail_low: 2}                           # entered by the tech
```

The shipped values are starting points from common ACR/vendor guidance. **A qualified medical
physicist must review and set the final limits for each scanner.**

## Adding another phantom or test

Write `qcapp/analysis/<name>.py` with a `VERSION` string and
`analyze(datasets, params) -> AnalysisResult` (a dict of metric values plus ROIs for the overlay
image), register it in `qcapp/analysis/__init__.py`, and add a protocol that uses it. The
synthetic generator in `qcapp/synthetic.py` makes it easy to write tests with known answers.

Good next modules: CT slice thickness (ramps), ACR MRI slice thickness / slice position,
automated object scoring for the mammo phantom, ultrasound phantom depth of penetration.

Tests that are entered by hand need no code: build them in the browser (next section).

## QC program beyond phantom images

**Checklists and forms.** `config/builtin_tests.yaml` ships ready-made tests that are loaded the
first time the app starts:

| Area | Tests |
|---|---|
| Reading / acquisition monitors | Monitor daily check, monitor weekly check (TG18-QC / SMPTE pattern, luminance steps, low-contrast letters, uniformity, optional Lmax) |
| Mammography (MQSA) | Monthly visual checklist, semiannual compression force (111–200 N) and thickness indicator (±0.5 cm), quarterly repeat/reject analysis (rates calculated), weekly reading workstation check |
| CT / MR | CT daily warm-up checklist, MR weekly visual checklist (with helium level) |
| Radiography / fluoroscopy | X-ray room daily checklist, quarterly reject analysis (AAPM TG-151 targets), fluoroscopy monthly checklist, annual lead apron inspection |
| Ultrasound | Monthly visual inspection and phantom image quality |
| Nuclear medicine | Dose calibrator daily constancy (±10 %, decay-corrected), gamma camera daily peaking/flood, survey meter and area survey |

Technologists open a test from the dashboard (**Enter**), tick pass/fail, type numbers, and submit.
The page is laid out for tablets (large touch targets). Calculated items (e.g. reject rate) are
worked out automatically and scored. Entries are attributed, audited, can be edited with a reason
until they are signed, and count towards compliance exactly like image results.

**Test builder (Tests menu).** Physicists and admins create or copy a test, add items (pass/fail,
number, choice, text, or a calculation such as `100 * rejects / total`), set limits and the
frequency (daily to annual), and assign it to equipment. Every save creates a new version with a
change history; retired tests stay attached to old records. **Limits of the image analyses** can
also be changed here (with a required reason, audited); new results use the new limits and
recorded results keep the limits they were scored with.

**Equipment and sites (Equipment menu).** An inventory of every machine and display under QC:
site, room, make, model, serial, install date, service vendor, contract number and end date,
accreditation expiry, QC days, documents and service history. Scanners that send images are
defined in the config file; anything else can be added in the browser. Give each scanner a `site:`
and the dashboard shows a strip per site (fail / warn / pass counts) with a filter; users can be
given a default site.

**Control limits.** Trend charts show the tolerance lines and, in purple, control limits from the
machine's own history (mean ± 3 SD of the first 20 results after the baseline). Results that break
a Western Electric rule (beyond 3 SD, 2 of 3 beyond 2 SD, 8 in a row on one side, 6 rising or
falling) are drawn as triangles and listed under "Statistical signals" on the scanner page, so a
slow drift is visible before it fails.

**Staff credentials and CE (Staff & CE menu, physicians, physicists and admins).** Track ARRT,
state license, MQSA qualification, ABR, BLS and other credentials with expiry dates, and CE hours
against rolling requirements (defaults: ARRT 24 h / 2 years; MQSA technologist, interpreting
physician and physicist 15 h / 36 months in mammography; edit to match your rules). Expired and
expiring items (credentials, CE shortfalls, service contracts, accreditation, documents) appear on
the dashboard, and an optional daily digest goes to your internal mail relay
(`alerts.digest_hour`, `alerts.email.digest_to`, `alerts.expiry_warn_days`).

**Documents and accreditation packets.** Upload the annual physicist survey, acceptance tests,
accreditation certificates, MQSA inspection reports, service reports and corrective-action records
against equipment, a QC result, a fault or a person. Files are stored on the server with a SHA-256
fingerprint, always downloaded (never opened inside the app), never deleted (voided with a reason),
and limited by type and size (`web.max_upload_mb`). Each equipment page has an **accreditation
packet**: QC performed vs required by month, failures and corrective action, period sign-offs,
documents on file (flags a missing or overdue annual survey), service log. It prints to PDF, or
downloads as one .zip with the packet, a CSV of every result and all stored documents.

**Corrective action report (Reviews → Corrective actions).** Every failed result with what was done
and how long it took: closed by its linked fault being resolved or by the next passing result of
the same test. Shows open items, median time to fix and the share fixed within 24 h / 7 days;
CSV export.

## Programs added in v1.5

- **Compare machines** (`/compare`). Any measurement that two or more machines share (same analysis
  or same test) on one chart, with mean / SD per machine. "Difference from own normal" lines up
  drifts on machines with different baselines.
- **Lead aprons and shielding** (*Programs > Shielding*). Inventory with barcode tags (Code 128,
  printed from the app on any label printer: *Print labels*). Scan a tag with a USB scanner to
  open the inspection form, record visual / fluoroscopic result, defect size and location and
  the action (removed, repaired, recheck). Due / overdue counts and an annual inspection report
  for TJC / state surveys. Removed garments stay on record.
- **Ultrasound probes** (*Programs > US probes*). Each probe is its own equipment item under its
  scanner, with a barcode and the ACR transducer check (housing, cable, connector, air-scan
  dropout, phantom uniformity, depth, leakage; semiannual). Intracavitary probes get a
  high-level disinfection log (method, indicator pass/fail, cycle or lot, contact time and
  temperature, accession, operator) with CSV export.
- **FDA EQUIP for mammography** (`/equip`). A quarterly grid per mammo unit showing whether the
  lead interpreting physician has signed the quarter (as Physician on the quarterly review),
  with missed QC and corrective actions. A clinical image-quality feedback log (deficiency,
  technologist, corrective action, closed by). A printable inspection summary.
- **Scheduled notices** (*Setup > Notices*, all through your internal mail relay only):
  - The day before a monitor test is due, the monitor's contact (set on its equipment page;
    home workstations too) is asked to leave the workstation on.
  - Each morning, managers get the missed or failed display tests.
  - On the 1st, last month's summary per site and machine (done / expected, failures, open
    faults, signatures) with a CSV goes to `alerts.email.monthly_to`.
  - Escalation: a failure with no passing repeat and no resolved fault after
    `alerts.escalate_after_hours` is e-mailed to the equipment's escalation contact (Biomed or
    vendor). Any failed result also has an *Escalate* button. Every escalation is audited.
  - The page previews what would be sent, even with e-mail off.
- **More equipment and tests.** The automatic analyses now include a PET daily uniform cylinder
  (SUV from the DICOM dose information, axial uniformity, noise) and a gamma camera four-quadrant
  bar phantom (smallest bars resolved, modulation, estimated FWHM). New checklists: PET daily
  detector check, SPECT Jaszczak (quarterly), dose calibrator linearity, survey meter annual
  calibration.
- **Per-role dashboards.** Technologists see a *To do today* list with Enter buttons;
  physicists and admins see this week's statistical-process-control signals.
- **Control chart view** (`/scanners/<id>/control`), e.g. the mammo weekly phantom as a control
  chart with its limits and table.
- **Custom labels and colours** for pass / warn / fail (`web.status_labels`,
  `web.status_colors`).
- **Custom calculations, done safely.**
  - A metric can have a `formula` (e.g. `formula: "(measured - expected) / expected * 100"`) using
    other metric keys. It is parsed with a restricted arithmetic evaluator (no code runs), works
    in the test builder too, and is checked when the config loads.
  - Bigger site analyses go in `plugins_dir` as Python modules with `VERSION` and
    `analyze(images, params)`. Only the server administrator can install them; nothing can be
    uploaded through the browser.

## Physics audit changes (v1.6)

- **Role home pages.** Physicists get an exceptions-first overview (results awaiting review, trend
  forecasts, control-chart signals, overdue tests, signatures due). Technologists get today's to-do list and
  today's results, with setup pages hidden.
- **Trend forecasts** (`qcapp/insight.py`). A straight-line fit of the last 5 to 10 results flags a drift
  that reaches its next limit within 21 days, only when the slope exceeds 3 standard errors.
- **Exception e-mails.** `alerts.physics_digest_hour` sends physicists only what needs them, and nothing
  on a clean day. `alerts.missed_qc_hour` tells a machine's contact when its daily QC has not arrived.
- **Calculation fixes.**
  - NEMA flood: the 75 % rule applies to edge pixels only, so interior cold spots count, and the result
    reports a counting-noise floor.
  - PET SUV follows DecayCorrection and RadiopharmaceuticalStartDateTime.
  - ACR CT water can be measured on the water insert (`acr_water_insert_mm`).
  - A missing automated value is a warning, not a pass.
  - Control charts have a minimum SD and minimum effect sizes.
  - Daily due dates follow operating days.
- **Limits** now match the ACR 2022 MRI guidance (LCD, PIU, geometry) and the MQSA AGD limit of 3.0 mGy.
  Mammo repeat and reject rates warn only.

## Commissioning support (v1.7)

- **Analysis validation** (Setup > Analysis validation, physicists only). For each scanner and protocol,
  enter your own measurements on a few real phantom sessions and confirm the ROI overlay. The app compares
  them with its automated values (agreement limit: 10 % of the tolerance half-width). After 3 sessions a
  physicist signs a statement, which is kept with the records. Until then the session page shows a red
  "not yet validated" banner and the physics dashboard counts it.
- **Field-strength and image-type limits.** A metric can carry `when:` limits for a context. Built in:
  `3t` (MagneticFieldStrength 2.5 T or more), `low_field` (below 1.4 T) and `processed` (a FOR PRESENTATION
  image). MRI LCD and PIU use the ACR 3 T and low-field values; processed mammo and DR flat-field images
  are scored against their own baseline instead of absolute limits. The result says which limits were used.
- **One-sided baselines.** `baseline: {side: high}` flags only a worsening (for example NM integral and
  differential uniformity), and absolute caps still apply.
- **ACR CT water insert from the browser.** Enter the insert offset once from an overlay; it is saved as
  an analysis setting for that protocol and the session is re-analysed.
- **Limits from acceptance data** (Validation page > Suggest limits). Proposes warn at mean ± 3 SD and fail
  at mean ± 5 SD of the first N results, or sets the baseline to their mean. Nothing changes until a
  physicist ticks the metrics and gives a reason; the change is audited.
- **Mammography reading-station check.** New `display_weekly_mammo` test (Lmax 420 cd/m² warning and an
  ACR phantom view check) is assigned to displays whose name or location mentions mammo, breast or tomo.

## Internal-only operation (v1.8)

The app is built to run with no connection outside the hospital network. See [docs/NETWORK.md](docs/NETWORK.md)
for the firewall setup to give IT (default deny, with only PACS-to-app DICOM and staff-to-app HTTPS allowed in).

- **Support & self-test page** (physicists and admins). One button checks the DICOM receiver, PACS link
  (optional C-ECHO, `support.pacs_echo`), database integrity, disk space, mail relay, certificate expiry,
  clock (OS sync or an internal NTP server, `support.ntp_server`), unassigned series and recent analysis
  errors, and says what to do about each. Also `python -m qcapp selftest` (exit code 0/1/2 for monitoring).
- **Network plan.** The same page lists the only connections the current configuration needs, ending with
  "block everything else", ready to hand to IT.
- **Diagnostic bundle** (admins). Preview, then download a .zip with the self-test, recent errors and
  warnings, unassigned series (equipment tags only), system audit events, table counts, the app log
  (`data/logs/qcapp.log`, rotated daily) and the configuration with passwords, keys and user hashes removed.
  Host names, IPs and e-mails are masked by default. No images or patient identifiers are ever included.
  Also `python -m qcapp diagnostics`. Every download is audited.
- **Signed offline updates.** `python -m qcapp update keygen|build` on the publisher's machine;
  `update verify|apply|rollback` on the hospital server, with the service stopped. Packages are signed with
  ECDSA P-256 / SHA-256 and checked against public keys in `config/update_keys/`; any changed, added or
  missing file, unsafe path or attempt to write `config/qc_config.yaml` or `data/` is refused. `apply` backs up
  the code and database first; `rollback` restores the code (and the database only with
  `--restore-database`). Docker installs use `update extract-image`, then `docker load`. The app never
  downloads anything and cannot be updated from the browser.
- **Patient-data guard.** Every incoming image is checked before it is stored. If the patient name (or ID)
  does not look like a phantom registration, identifiers are removed from the stored copy and the result
  notes it (`privacy.on_patient_data: strip`), or the series is held in Unassigned (`quarantine`) or not
  stored (`reject`). The audit trail records the station and which attributes were removed, never the values.
  Add your own phantom naming words with `privacy.extra_phantom_words`.

## Experience, menu and personal dashboards (v1.9)

- **Continuing experience** (Staff, CE & experience). Physicist surveys (units and facilities), and exams read or
  performed, are logged per person or pasted from a RIS export ("name or login, YYYY-MM, modality, count").
  Built-in rules, all editable: MQSA physicist 6 units at 2 facilities in 24 months; MQSA interpreting physician
  960 mammograms in 24 months; MQSA technologist 200 mammograms in 24 months (21 CFR 900.12); ACR CT, MRI, US and
  NM interpreting physician 200 exams in 36 months, or ABR certification/MOC. Neither MQSA nor ACR sets an exam
  minimum for non-mammography technologists; add a state or facility rule if you have one. Shortfalls and
  upcoming lapses appear on the expiry panel and in the digest.
- **Menu**: a left sidebar with collapsible groups (Machines, Programs, People & records, Setup); a Menu button on
  narrow screens.
- **Change since the previous result**: a metric can be scored on its change from the last non-voided result with
  `previous: {warn: 1.5, fail: ..., units: ppm | relative | abs}`. The example config uses this for MRI center
  frequency (fails at a 1.5 ppm change week to week, about 96 Hz at 1.5 T). Change it, or add a warning level, under
  Tests & limits ("Change vs previous" columns).
- **Personal dashboards** (Dashboard > Customize). Each person keeps up to 8 named views (e.g. "CT", "IR /
  fluoro"), switched by tabs. A view chooses modalities or individual machines, which panels show and in what
  order, chart period, cards or a compact machine table, and pinned charts: one measurement's trend on one machine,
  or one measurement compared across machines. "Pin to dashboard" sits under every chart on a machine page and on
  Compare machines. Presets: CT, MRI, mammography, IR/fluoroscopy and NM/PET physicist, technologist. Views are
  stored on the user's own record on the server; "Everything" always shows every machine.
- **Build-your-own tiles** (Customize > Build a tile, `web/tiles.py`). Number tiles: result counts by status, pass
  rate, tests due now, unreviewed warnings/failures, open faults, latest value of a measurement per machine. Charts:
  pass/warn/fail per machine, status share, weekly pass rate, one measurement over time across machines, histogram,
  % of scheduled QC performed, and median hours to correct a failure. Each tile picks its machines (modalities or
  individual machines) and period; every bar and point shows its value on hover and opens the result, machine,
  review period or corrective-action list on click. Tile data is computed on the server and embedded in the page.
- **Sign-off periods by role**: `signoff:` (default physicist `survey`, physician quarterly, technologist monthly) and
  `signoff_modalities:` (default: physician sign-off expected for mammography only).
- Every chart has titled axes, hover values and click-through to the underlying result.

## Day-to-day workflow (v1.10)

- **First-fail steps.** A failed result shows what to do now: check set-up, repeat once, then what to do if the
  repeat fails. Steps are specific to the analysis (CT water, ACR CT/MRI/mammo, NM, PET, DR, checklists) and can be
  replaced per protocol, analysis or modality with `first_fail_steps:` in the config. "Record repeat" saves the
  reason as a comment and in the audit trail. The box says "Failed again" when the previous result also failed.
- **Pick-list reasons.** Void, fault and repeat boxes have one-click reason chips (`reasons:` in the config).
- **Pre-filled checklists.** A new checklist entry carries over choices and text from the last entry, and numbers
  only for items marked `carry: true`. Pass/fail items are never pre-filled. Every item shows a grey "last" hint,
  and the form header shows the machine's make, model, serial number and location.
- **Wall display** (`/wall`): full-screen status board, failures first, refreshes every minute; `?site=` per site.
- **Bulk sign-off.** Results & search lists passing, unreviewed results, which a reviewer can sign in one step
  (warnings and failures are never included). On Reviews & sign-off, "Sign all with no exceptions" signs the last
  completed period for every machine with no missed tests, unreviewed failures or open faults, and lists the rest.
- **Annual survey summary** (`/reports/<machine>/annual?year=`): routine QC performance, per-measurement statistics
  with drift per year and baseline, failures with comments and sign-off, service events, the year's sign-offs, and
  a blank physicist evaluation block. Printable.
- **Comments with @mentions** on every result. They are append-only and audited; `@username` notifies that person.
- **Notifications and personal alert rules.** Menu → Notifications lists everything for you. Under
  Account → Alert settings, each person chooses, for each kind (fail, warning, mention, missed daily QC, sign-off
  due), whether it is e-mailed right away, in a daily digest at a chosen hour, or kept in the app. They also choose
  modalities and quiet hours. E-mail goes only through the internal relay.
- **Results & search** with saved searches, and **keyboard shortcuts** (`?` shows them): `g d/r/s/n/u/w`, `/`,
  `j`/`k`/Enter, `n`/`p` for the next or previous result of the same test, and `c` to comment.
- **Help.** Every page has a short "? Help" panel. `/help` collects them, and `/help/quickstart` is a printable
  one-page technologist quick-start.
- **Protocol cards** (`/protocols/<test>/card`): phantom set-up text, scan protocol and a set-up photo for each
  test. Physicists edit them; photos are JPEG/PNG only (checked by content), up to 5 MB, stored in `data/cards`,
  and served only to logged-in users. Default text is shown until a card is written.

- **Physicist sign-off follows the survey date** (v1.10.1). Set "Annual physics survey date" on each equipment page.
  The physicist's survey year for that machine runs from that date's anniversary to the next, for Reviews, the
  dashboard reminder, bulk sign-off and the annual survey summary. Machines with no date use the calendar year.
  Use `signoff: {physicist: year}` to go back to calendar years for everyone.

## Phantom builder: new or vendor phantoms without code (v1.11, tools v1.12)

When a vendor asks you to use their own QC phantom, set it up in the browser under **Setup > Phantom builder**:

1. Upload one good image (or the whole series) of the phantom. Patient fields are removed when it is stored.
2. Click the image to place ROIs: circles or rectangles, in mm from the phantom centre. Tick "re-centre" for
   inserts and pins, so the app finds them on each scan within a search margin. Drag to move, arrow keys to nudge.
3. Choose measurements: mean, SD, SNR, difference, contrast %, CNR, non-uniformity %, largest deviation from a
   reference ROI, distance between two re-centred ROIs (geometry), and phantom diameter. Add limits (low/high bounds,
   or nominal ± warn/fail). "Suggest measurements" fills in a sensible starting set.
4. Give the header rule that recognises the series (series description, protocol name, image type).
5. Test on the reference and on stored scans, then tick the machines that use it.

On each new scan the phantom is found, the ROIs are placed from its centre using that image's pixel size (so a
different matrix or field of view is fine), rotation up to a set limit is corrected from the inserts, and the
results are scored, trended and signed off like any other test. ROIs can instead be placed from the image centre
for flat-field or detector tests. Each save is a new audited version, and results record the design version used
(`roi_phantom/1.0 v3`). Phantom-builder rules are tried before the built-in rules, so keep them specific.
Everything stays on the server.

**Tools beyond ROIs (v1.12).** Section 2 of the builder adds tools that are placed and rotated with the phantom:

| Tool | Placed as | Results |
|---|---|---|
| Line profile | a line (or a crossed pair) across a ramp, wedge or wire | FWHM and FWTM × factor (0.1 for a 10:1 ramp, tan θ for a wire or wedge), peak centre; crossed pair gives 2ab/(a+b), centre and length differences |
| MTF | a box over an edge tilted 2–8° (slanted edge, 4× oversampled ESF) or over a wire/bead | MTF50, MTF10, MTF at a chosen frequency, Nyquist |
| Bar / hole groups | one box per group, with its lp/mm (or hole size, "finer = lower") | modulation of each group's own frequency, relative to the coarsest group or to two reference ROIs; finest group resolved (coarse to fine, stops at the first below the threshold) |
| Low contrast | one circle per object | Rose score (CNR × √N) or CNR per object against a ring background; number seen (in order, or all) |
| Geometry | pins or markers (found automatically) | distances a-b, angles a-b-c, phantom diameters at chosen angles; pins also correct rotation |

A measurement of type "Result of a tool" picks one result and gives it limits, trends and sign-off like any other.
Checked against synthetic images with known answers (ramp length, Gaussian blur plus pixel aperture for the MTF,
known bar frequencies, disc contrasts, pin positions). Correlated noise (CT kernels) makes the Rose score optimistic,
so set low-contrast thresholds against your own visual scoring. Truly special methods (for example ACR low-contrast
spoke counting exactly as the ACR manual describes it) can still be added as an analysis module in `plugins_dir`.

## Records, sign-off and accreditation

Neither The Joint Commission nor the ACR (nor FDA under MQSA) certifies or approves QC software.
Surveyors check that the **records** show QC was done at the required frequency, against defined
limits, that failures got corrective action, and that the right people reviewed it. Electronic
records are accepted when they are complete, attributable, protected from silent change and can
be produced on request. QC Tracker is built for that:

| Surveyors look for | Where it is |
|---|---|
| QC done at the required frequency | **Reviews → period page**: required vs done for each test, list of missed days/weeks (`operating_days` per scanner) |
| Results against defined limits | Every value stored with its tolerance, reference/baseline and pass/warn/fail |
| Corrective action for failures | Faults are logged against the failing result; resolution, who and when are recorded and shown in the report |
| Review by technologist / physician / physicist | Each result can be signed off; each scanner's **week, month, quarter or year** is signed by tech, physician and physicist separately, with name and credentials |
| Records can't be silently changed | Signing locks the records. Changing one needs a physicist to unlock it with a reason; this is logged and any period signature covering it is marked superseded and must be re-signed. Each signature stores a SHA-256 hash of what was reviewed |
| Nothing deleted | Results are voided with a reason, never deleted (enforced in the database). Users are deactivated, never deleted |
| Audit trail | Append-only log (enforced in the database) of logins, entries, sign-offs, unlocks, baseline changes, exports; per result and per scanner, CSV export |
| Produce records on request | **Printable report** per scanner and period (browser "Save as PDF"): compliance, all results, faults and corrective action, signatures, baselines, change history |

Retention: the app never deletes QC records or images. Set your retention by policy (for
mammography, MQSA requires QC records to be kept at least until the next annual inspection has
verified compliance, or until the test has been done two more times, whichever is longer; many
sites simply keep everything). Back up `data/` regularly.

Before relying on it for accreditation, your physicist should validate each analysis against
manual measurements on your phantoms (keep that validation record), set the tolerances, and your
department should write a short procedure stating that QC Tracker is the official QC record.
ACR accreditation submissions (phantom images and forms sent to the ACR) are still done through
the ACR's own process.

## Security and air-gapped deployment

The app is designed to run entirely inside the hospital network with no internet access:

- **No outbound connections.** All page assets (including Chart.js) are served from the app
  itself; there are no CDNs, web fonts, analytics or update checks. The API docs page is disabled
  because it would load from a CDN. Alerts are off by default and, if enabled, go only to an
  internal SMTP relay or on-prem webhook you configure.
- **Offline install.** `scripts/build_offline_bundle.sh` (run on a connected machine) produces a
  Docker image and config bundle to carry to the server; `docker load` + `docker compose up -d`
  there. Or install from a local wheel folder with `pip install --no-index --find-links wheels`.
- **HTTPS** with a certificate from your internal CA (`web.tls`), or behind your existing reverse
  proxy; set `web.secure_cookies: true`. Strict security headers (CSP `default-src 'self'`,
  no framing, no referrer, no caching).
- **Logins.** Role-based accounts managed in the app; PBKDF2-SHA256 password hashes; 10+ character
  passwords; temporary passwords must be changed at first sign-in; lockout after repeated failures;
  idle timeout (30 min) and maximum session length (8 h). Log-ins and failures are audited.
- **Single sign-on, on-prem only.** Either (a) Active Directory / LDAP: users sign in with their
  Windows password, checked by your domain controller over LDAPS (`web.ldap`, AD groups mapped to
  roles, role re-synced at each login), or (b) Windows integrated / SAML login done by an on-prem
  reverse proxy (IIS, Apache `mod_auth_gssapi` / `mod_auth_mellon` with ADFS) that passes the user
  in a header (`web.header_auth`; accepted only from the proxy's IP). Neither uses a cloud identity
  provider. Keep one local admin account as break-glass access.
- **DICOM receiver.** Accepts only associations addressed to its AE title, optionally only from
  listed calling AE titles (`allowed_calling_aets`) and IP addresses / subnets (`allowed_ips`, e.g.
  the PACS servers). Optional DICOM TLS with client-certificate verification (`receiver.tls`).
  It only stores images; it never queries or sends anything.
- **Container hardening.** Runs as a non-root user, read-only filesystem, all Linux capabilities
  dropped, no privilege escalation.
- **Network placement.** Put the server on the imaging VLAN; firewall it so only the hospital LAN
  can reach the web port and only the PACS can reach the DICOM port. Encrypt the disk (LUKS /
  BitLocker) and back up `data/` to your normal backup system.
- **FIPS-ready cryptography.** Session cookies are signed with HMAC-SHA256, passwords use
  PBKDF2-SHA256 and record hashes use SHA-256: all FIPS-approved algorithms. On a FIPS-enabled
  OS (e.g. RHEL with `fips-mode-setup --enable`, which puts Python's OpenSSL in FIPS mode) the
  app runs unchanged; `/api/health` reports whether the kernel is in FIPS mode. Use TLS from your
  FIPS-validated reverse proxy or OS OpenSSL.
- **PHI.** QC phantom studies normally contain no patient data. Use phantom patient names/IDs and
  route only QC studies to the app.

## Before clinical use

- Validate every analysis against manual measurements on **real phantom images from each
  scanner** (the automated tests use synthetic images with known values). Keep the validation
  record.
- Pixel offsets matter for mammo SNR on raw images: set `params.detector_offset` per vendor.
- The transmit gain tag is vendor specific. GE (0019,1094) and the Siemens reference amplitude are
  read automatically; for Philips or others set `params.transmit_gain_tag`.
- MRI spatial resolution uses an approximate ACR insert geometry (`params.resolution`). Check the
  slice 1 overlay on your own images and adjust the offset if the boxes are not on the hole arrays.
  At ~1 mm pixels the result depends on sampling phase, exactly as with visual scoring.
- Table position assumes the phantom centre is landmarked at isocentre; change
  `params.expected_centre_mm` if your setup differs.
- Back up `data/` (database, archived DICOM, overlays). SQLite is fine for one site;
  set `QC_DB_URL` to use PostgreSQL for larger installs.
- Times are shown in the server's local time zone, as DICOM acquisition times are local.
- The CT phantom, NM flood, NM bar, PET uniformity and DR flat-field modules have only been run on synthetic images.
  Check the overlays on your own images first (insert ROIs on the inserts, the right modules
  picked). NM flood images must be uncorrected-for-display raw counts.
- Checklist limits in `builtin_tests.yaml` (compression force, reject-rate targets, dose
  calibrator ±10 %, monitor luminance) are typical published values: confirm them against your
  current ACR manuals, state rules and license conditions.

This software is a QC record-keeping and measurement aid, not a medical device, and does not
replace the physicist's review.

## Layout

```
qcapp/
  receiver.py      DICOM C-STORE SCP + series assembly
  pipeline.py      routing, analysis, scoring, archiving
  analysis/        ct_water.py, ct_phantom.py (ACR CT, Catphan), mri_acr.py, mammo_acr.py,
                   mammo_flat.py, nm_flood.py, nm_bars.py, pet_uniform.py, dx_flat.py, common.py
  catalog.py       merges config with equipment / tests / limits edited in the browser
  forms.py         checklist / form scoring;  spc.py  control limits and rules
  records.py       compliance, sign-off, corrective-action report, due dates
  insight.py       trend forecasts (early warning)
  expiry.py        credential / CE / contract / document expiry and daily digest
  auth_ldap.py     Active Directory / LDAP sign-in
  scoring.py       tolerance logic
  alerts.py        e-mail / webhook;  mailer.py  internal SMTP relay
  notices.py       monitor reminders, manager summary, monthly report, escalation
  barcode.py       Code 128 labels (aprons, probes)
  privacy.py       patient-data guard;  support.py  self-test, diagnostic bundle, network plan
  updates.py       signed offline update packages (verify / apply / rollback)
  web/             FastAPI app (app.py, program.py, extras.py, dashprefs.py, support_pages.py), templates, Chart.js
  synthetic.py     synthetic phantom generator (tests + demo)
config/qc_config.example.yaml   receiver, scanners, image protocols
config/builtin_tests.yaml       checklist tests loaded at first start
config/update_keys/             publisher public key(s) for signed updates
docs/NETWORK.md                 firewall and network setup for internal-only operation
tests/
```
