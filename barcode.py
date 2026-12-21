"""Code 128 (set B) barcodes as inline SVG, for garment / probe / equipment labels. No external libraries."""
from __future__ import annotations

from html import escape

_P = ("212222 222122 222221 121223 121322 131222 122213 122312 132212 221213 221312 231212 112232 122132 "
      "122231 113222 123122 123221 223211 221132 221231 213212 223112 312131 311222 321122 321221 312212 "
      "322112 322211 212123 212321 232121 111323 131123 131321 112313 132113 132311 211313 231113 231311 "
      "112133 112331 132131 113123 113321 133121 313121 211331 231131 213113 213311 213131 311123 311321 "
      "331121 312113 312311 332111 314111 221411 431111 111224 111422 121124 121421 141122 141221 112214 "
      "112412 122114 122411 142112 142211 241211 221114 413111 241112 134111 111242 121142 121241 114212 "
      "124112 124211 411212 421112 421211 212141 214121 412121 111143 111341 131141 114113 114311 411113 "
      "411311 113141 114131 311141 411131 211412 211214 211232 2331112").split()
assert len(_P) == 107 and all(sum(map(int, p)) == 11 for p in _P[:106]) and sum(map(int, _P[106])) == 13
START_B, STOP = 104, 106


def codes(text: str) -> list[int]:
    if not text or any(not 32 <= ord(ch) <= 126 for ch in text):
        raise ValueError("Code 128-B supports printable ASCII only")
    vals = [ord(ch) - 32 for ch in text]
    check = (START_B + sum(i * v for i, v in enumerate(vals, start=1))) % 103
    return [START_B, *vals, check, STOP]


def modules(text: str) -> str:
    """'1' for bar, '0' for space, one character per module (quiet zones included)."""
    out = ["0" * 10]
    for c in codes(text):
        for i, w in enumerate(_P[c]):
            out.append(("1" if i % 2 == 0 else "0") * int(w))
    out.append("0" * 10)
    return "".join(out)


def svg(text: str, module_px: float = 2.0, height: int = 60, label: bool = True) -> str:
    m = modules(text)
    w = len(m) * module_px
    rects, i = [], 0
    while i < len(m):
        if m[i] == "1":
            j = i
            while j < len(m) and m[j] == "1":
                j += 1
            rects.append(f'<rect x="{i * module_px:g}" y="0" width="{(j - i) * module_px:g}" height="{height}"/>')
            i = j
        else:
            i += 1
    h = height + (18 if label else 0)
    txt = (f'<text x="{w / 2:g}" y="{height + 14}" font-family="monospace" font-size="13" '
           f'text-anchor="middle">{escape(text)}</text>') if label else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:g}" height="{h}" viewBox="0 0 {w:g} {h}">'
            f'<rect width="100%" height="100%" fill="#fff"/><g fill="#000">{"".join(rects)}</g>{txt}</svg>')
