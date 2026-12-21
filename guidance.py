"""Built-in guidance text: first-fail steps, pick-list reasons, page help and protocol card defaults.

Everything here can be replaced in the config file:

    reasons:            {repeat: [...], void: [...], fault: [...]}
    first_fail_steps:   {<protocol id | analysis | modality | default>: [step, ...]}

Protocol cards (set-up text and photo) are edited in the app by physicists and stored in the database;
the defaults below are only shown until someone writes a card.
"""
from __future__ import annotations

DEFAULT_REASONS = {
    "repeat": [
        "Phantom mis-positioned", "Wrong protocol / technique selected", "Phantom not at room temperature",
        "Air bubble in phantom", "Image artefact (repeat to confirm)", "Incomplete series sent from PACS",
        "Coil / detector not connected properly",
    ],
    "void": [
        "Wrong phantom imaged", "Duplicate send from PACS", "Test scan / training", "Wrong machine matched",
        "Phantom mis-positioned (repeated)", "Superseded by repeat on the same day", "Entered in error",
    ],
    "fault": [
        "Artefact on phantom images", "Value outside limits after repeat", "Hardware error message",
        "Tube / detector warm-up problem", "Coil element failure", "Table / laser alignment problem",
        "Monitor display problem",
    ],
}

_COMMON_FIRST = [
    "Check the phantom position and that the right protocol was used. Most first failures are set-up problems.",
    "Repeat the scan once with the phantom re-positioned.",
]
_COMMON_LAST = [
    "If the repeat passes, add a comment saying what was corrected. The physicist reviews it.",
    "If the repeat also fails, do not use the machine for the affected exams until the physicist is told. "
    "Log a fault and call service.",
]
DEFAULT_FIRST_FAIL = {
    "ct_water": _COMMON_FIRST[:1] + [
        "Make sure the water phantom is centred in the gantry and at room temperature, with no air bubble.",
        "Run an air calibration (or the vendor's daily calibration) and repeat.",
    ] + _COMMON_LAST,
    "ct_phantom": _COMMON_FIRST + [
        "Check the phantom is level and aligned to the lasers; a tilted phantom moves the modules.",
    ] + _COMMON_LAST,
    "mri_acr": _COMMON_FIRST + [
        "Let the phantom settle for a few minutes after moving it (vibration and fluid motion cause ghosting).",
        "Check the head coil is connected and all elements are active; re-run pre-scan / shim.",
        "For center-frequency or transmit-gain warnings, compare with last week and note any service work.",
    ] + _COMMON_LAST,
    "mammo_acr": _COMMON_FIRST + [
        "Check the phantom is centred left-right and flush with the chest wall edge; compression paddle down.",
        "Check the technique (target/filter, kVp, AEC) matches the protocol card.",
    ] + _COMMON_LAST,
    "mammo_flat": [
        "Check the acrylic block covers the whole detector and the paddle is clean.",
        "Repeat once. If artefacts persist, run detector calibration (flat-field) per the vendor and repeat.",
    ] + _COMMON_LAST,
    "dx_flat": [
        "Check nothing is in the beam (grid, paddle, tape) and the SID and field size match the protocol card.",
        "Repeat once. If non-uniformity persists, run detector calibration per the vendor and repeat.",
    ] + _COMMON_LAST,
    "nm_flood": [
        "Check the source is centred and the count total was reached; check the energy window and peaking.",
        "Re-peak the detector and repeat the flood.",
    ] + _COMMON_LAST,
    "nm_bars": [
        "Check the bar phantom is flat on the detector and the orientation matches the protocol card.",
        "Repeat once.",
    ] + _COMMON_LAST,
    "pet_uniform": [
        "Check the activity was entered correctly and the phantom is centred in the field of view.",
        "Repeat the daily QC scan per the vendor; record any detector block errors shown by the system.",
    ] + _COMMON_LAST,
    "form": [
        "Re-check the item that failed. If it was entered by mistake, edit the entry and give a reason.",
        "If it is a real failure, add a comment with what you saw and who you told.",
    ] + _COMMON_LAST[1:],
    "default": _COMMON_FIRST + _COMMON_LAST,
}

# Page help: section (first path segment) -> (title, [short lines])
HELP = {
    "": ("Dashboard", [
        "Each card is one machine; the coloured badge is its latest status.",
        "Use the view buttons at the top to switch between your saved views; Customize to change them.",
        "Click any point on a chart to open that result.",
    ]),
    "sessions": ("Result", [
        "Values outside limits are highlighted. Previous shows the last result for comparison.",
        "If this is a first failure, follow the steps in the box, then repeat the test.",
        "Comments are kept with the record. Type @username to notify someone.",
        "Signing off locks the record; a physicist can unlock it with a reason (logged).",
    ]),
    "results": ("Results", [
        "Filter by machine, test, status and dates. Save a filter to reuse it.",
        "Reviewers can sign off all passing results shown in one step; failures stay for individual review.",
    ]),
    "reviews": ("Reviews & sign-off", [
        "Each row is a machine, each column a period. Green means signed for that role.",
        "Physicists sign the year, technologists the month, and physicians the quarter (mammography only).",
        "'Sign all with no exceptions' signs every machine with no misses or open failures and lists the rest.",
    ]),
    "scanners": ("Machine", [
        "Due/overdue is based on each test's frequency and the machine's operating days.",
        "Pin a chart to your dashboard with the pin button. Protocol cards show phantom set-up for each test.",
    ]),
    "forms": ("Checklist entry", [
        "Settings and choices are pre-filled from the last entry; check them. Pass/fail items are never pre-filled.",
        "The grey 'last' hint shows the previous value for comparison.",
    ]),
    "protocols": ("Protocol card", [
        "How to set up the phantom and scan for this test. Physicists can edit the text and add a photo.",
    ]),
    "wall": ("Wall display", [
        "Full-screen status board that refreshes every minute. Open it on a screen in the department.",
    ]),
    "notifications": ("Notifications", [
        "Everything that needs your attention. Choose what is e-mailed under Alert settings.",
    ]),
    "account": ("Account", [
        "Change your password and your alert settings (what is e-mailed, digest time, quiet hours).",
    ]),
    "phantoms": ("Phantom builder", [
        "Use it when a vendor (or you) wants a phantom the app does not already know: no software change is needed.",
        "Upload one good image, click to place ROIs on the inserts, background and uniformity regions, then choose measurements and limits.",
        "Tick 're-centre' for inserts and pins; the app then finds them on each scan and also corrects small rotations.",
        "Test on the reference and on a few stored scans, then tick the machines that use it. Each save is a new audited version.",
        "For ramps, MTF, bar groups, low-contrast objects and pin geometry, add a tool in section 2, then pick its results as measurements.",
    ]),
    "equipment": ("Equipment", ["Every machine under QC, with service contacts and the tests assigned."]),
    "service": ("Service log", ["Faults and service visits. A fault stays open until it is resolved with a note."]),
    "staff": ("Staff, CE & experience", ["Credentials, CE and MQSA/ACR experience with expiry warnings."]),
}

# Default protocol card text by analysis (shown until a physicist writes the card)
DEFAULT_CARD = {
    "ct_water": ("Place the water phantom in its holder at the end of the table. Level it and centre it with the "
                 "lasers. Check for air bubbles.",
                 "Run the daily QC protocol (axial, head kernel, 120 kV). Send the series to PACS with the "
                 "description containing the QC keyword."),
    "ct_phantom": ("Place the ACR CT (or Catphan) phantom in its holder. Level it and align the lasers to the "
                   "module 1 markings.",
                   "Run the ACR phantom protocol (adult head and abdomen techniques). Send all series to PACS."),
    "mri_acr": ("Put the ACR phantom in the head coil, label 'NOSE' up and 'CHIN' toward the feet. Pad it so it "
                "does not move. Landmark on the centre. Wait 2 to 3 minutes before scanning.",
                "Run the ACR sagittal localizer, then the T1 and T2 axial series (11 slices). Send to PACS."),
    "mammo_acr": ("Place the ACR mammography phantom flush with the chest-wall edge, centred left-right. Lower the "
                  "compression paddle to touch the phantom.",
                  "Expose with the clinical AEC technique used for a 4.2 cm breast. Then expose the 4 cm acrylic "
                  "block covering the detector for the flat-field. Send both to PACS."),
    "mammo_flat": ("Place the 4 cm acrylic block so it covers the whole detector.", "Expose with the clinical AEC technique."),
    "dx_flat": ("Remove the grid if the protocol says so. Set the SID and open the field to cover the detector.",
                "Expose with the flat-field technique on the card (e.g. 70 kV with copper filtration). Send to PACS."),
    "nm_flood": ("Place the flood source on the collimator (or Co-57 sheet, or point source at 5 x UFOV for intrinsic).",
                 "Acquire the counts on the card (e.g. 5 M for daily). Send to PACS."),
    "nm_bars": ("Place the bar phantom on the detector with the flood source on top. Note the quadrant orientation.",
                "Acquire the counts on the card. Rotate 90 degrees each week."),
    "pet_uniform": ("Load the daily QC phantom (Ge-68 or F-18 cylinder) in the holder and centre it.",
                    "Run the vendor daily QC, then the uniformity acquisition. Send to PACS."),
    "form": ("Follow the checklist items in order.", "Enter the values on the tablet or PC at the machine."),
}


def reasons(cfg, kind: str) -> list[str]:
    custom = ((getattr(cfg, "raw", None) or {}).get("reasons") or {}).get(kind)
    return [str(x) for x in custom] if isinstance(custom, list) and custom else list(DEFAULT_REASONS.get(kind, []))


def _family(protocol) -> str:
    if protocol is None:
        return "default"
    return "form" if protocol.kind == "form" else protocol.analysis


def first_fail_steps(cfg, protocol, scanner=None) -> list[str]:
    custom = (getattr(cfg, "raw", None) or {}).get("first_fail_steps") or {}
    keys = [getattr(protocol, "id", None), _family(protocol), getattr(scanner, "modality", None), "default"]
    for k in keys:
        if k and isinstance(custom.get(k), list) and custom[k]:
            return [str(x) for x in custom[k]]
    fam = _family(protocol)
    return list(DEFAULT_FIRST_FAIL.get(fam) or DEFAULT_FIRST_FAIL["default"])


def default_card(protocol) -> tuple[str, str]:
    return DEFAULT_CARD.get(_family(protocol), ("", ""))


def help_for(path: str):
    sec = path.strip("/").split("/")[0] if path else ""
    return HELP.get(sec)
