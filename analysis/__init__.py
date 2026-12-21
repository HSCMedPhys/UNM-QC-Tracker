"""Analysis plug-in registry.

To add a new phantom: write a module with `VERSION` and `analyze(datasets, params) ->
AnalysisResult`, register it here, and reference it from a protocol's `analysis:` key.
"""
from . import ct_phantom, ct_water, dx_flat, mammo_acr, mri_acr, nm_bars, nm_flood, pet_uniform, roi_phantom
from .common import AnalysisError, AnalysisResult, ROI

REGISTRY = {
    "ct_water": ct_water,
    "mri_acr": mri_acr,
    "mammo_acr": mammo_acr,
    "ct_phantom": ct_phantom,   # ACR CT (Gammex 464) and Catphan 504/600/604
    "nm_flood": nm_flood,       # gamma camera NEMA flood uniformity
    "dx_flat": dx_flat,         # DR detector flat-field
    "pet_uniform": pet_uniform, # PET uniform cylinder SUV / uniformity
    "nm_bars": nm_bars,         # gamma camera 4-quadrant bar phantom resolution
    "roi_phantom": roi_phantom, # any insert-in-background phantom designed in the browser (phantom builder)
}

def load_plugins(folder) -> list[str]:
    """Load site-written analysis modules from `plugins_dir` (installed on the server by IT/physics,
    never uploaded through the web page). Each module needs VERSION, NAME and analyze(images, params)."""
    import importlib.util
    import logging
    from pathlib import Path
    loaded = []
    if not folder or not Path(folder).is_dir():
        return loaded
    for f in sorted(Path(folder).glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"qc_plugin_{f.stem}", f)
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
            name = getattr(mod, "NAME", f.stem)
            if not callable(getattr(mod, "analyze", None)) or not hasattr(mod, "VERSION"):
                raise ValueError("needs VERSION and analyze(images, params)")
            REGISTRY[name] = mod
            loaded.append(name)
        except Exception:
            logging.getLogger("qcapp.plugins").exception("Could not load plugin %s", f)
    return loaded


__all__ = ["REGISTRY", "load_plugins", "AnalysisError", "AnalysisResult", "ROI"]
