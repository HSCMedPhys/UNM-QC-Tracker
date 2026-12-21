# Imaging QC: UNM copy

Separate copy of Imaging QC v1.12 for UNM. Its database, users, keys and settings are its own, and it shares nothing with the One Physics copy.
At install, set `site_name`, `web.app_name` and the DICOM/LDAP settings in `config/qc_config.yaml`.
Make this site's own signing key for offline updates (see `config/update_keys/README.txt`).

UNM branding (2026-12-21): UNM logo in the side bar and on the sign-in page (`qcapp/web/static/unm_lockup.png`, `unm_mark.png` for phones), UNM Cherry #BA0C2F and Lobo Gray #63666A theme in `qcapp/web/templates/base.html`.
