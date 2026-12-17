#!/usr/bin/env python3
"""font-exhumer — Unearth fonts from any website.

Usage: font-exhumer [options] <url>

Setup once:  pipx install git+https://github.com/arnehendriksen/font-exhumer.git

Fetches the page and its linked stylesheets (following @import), extracts every
font URL it can find in @font-face rules and <link rel="preload" as="font"> tags,
and downloads each font into data/<host>/<page>/. Byte-identical files (the same font
served under several @font-face family aliases) are deduplicated, unicode-range
subsets of one face are merged into a single file, and each file is then named
from its own metadata as <family-slug>-<weight>[-italic].<ext> —
family from the name table, weight from OS/2.usWeightClass — so the filename
reflects the font's real weight rather than any remapped @font-face font-weight.
A variable font covers a range of weights, read from its wght axis, and is named
<family-slug>-<low>-<high>[-italic].<ext>. Colliding names get a -2, -3 suffix.
Some foundries (e.g. Monotype's fast.fonts.net) strip the name table, leaving no
family and no italic bit. Webfont kits may also reset the weight and italic bits
while keeping a full name such as "Alliance No.1 Bold Italic"; family and style
are then read from that name. Otherwise the family, weight and italic flag are
recovered from the @font-face-derived filename.

Afterwards three files are written beside the fonts: a specimen.html specimen
showing for each downloaded face the characters it actually contains (read from
its cmap), with a weight slider for variable fonts, and a style.css with a
reusable @font-face rule per face — keyed on the font's real family name and
weight or weight range — so the folder can be dropped into a website as-is. One
face served in several formats (e.g. woff2 and woff) shares a section and a rule.
Legacy .eot files are downloaded but left out of both, since no current browser
can use them. manifest.json records provenance, hashes, metadata, licensing
fields, transformations and any partial failures.

The default static fetch can be extended with --browser to capture fonts loaded
at runtime by JavaScript in headless Chromium.
"""

import argparse
import hashlib
import heapq
import io
import json
import re
import shutil
import sys
import tempfile
import unicodedata
import urllib.request
from datetime import datetime, timezone
from html import escape
from html.parser import HTMLParser
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from unittest import mock
from urllib.parse import urljoin, urlsplit

import tinycss2
from fontTools.merge import Merger
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.ttLib import TTFont, newTable
from fontTools.varLib.hvar import add_HVAR
from fontTools.varLib.varStore import NO_VARIATION_INDEX

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
TIMEOUT = 30
MAX_FONT_BYTES = 50 * 1024 * 1024
MAX_STYLESHEETS = 100
MAX_IMPORT_DEPTH = 10
MAX_FONTS = 250
MANIFEST_NAME = "manifest.json"
try:
    TOOL_VERSION = version("font-exhumer")
except PackageNotFoundError:
    TOOL_VERSION = "development"

# Font file extensions we care about (query/fragment stripped before matching).
FONT_EXT_RE = re.compile(r"\.(woff2|woff|ttf|otf|eot)$", re.IGNORECASE)

# Extension -> CSS @font-face format() hint, and the set we treat as fonts.
FORMATS = {".woff2": "woff2", ".woff": "woff", ".ttf": "truetype", ".otf": "opentype"}
FONT_EXTS = set(FORMATS) | {".eot"}
CONTENT_TYPE_EXTS = {
    "font/woff2": ".woff2",
    "application/font-woff2": ".woff2",
    "font/woff": ".woff",
    "application/font-woff": ".woff",
    "application/x-font-woff": ".woff",
    "font/ttf": ".ttf",
    "application/x-font-ttf": ".ttf",
    "font/otf": ".otf",
    "application/x-font-opentype": ".otf",
    "application/vnd.ms-fontobject": ".eot",
}
FORMAT_EXTS = {
    "woff2": ".woff2",
    "woff": ".woff",
    "truetype": ".ttf",
    "ttf": ".ttf",
    "opentype": ".otf",
    "otf": ".otf",
    "embedded-opentype": ".eot",
}


class FetchError(RuntimeError):
    """A remote resource could not be fetched safely."""


def _header_value(headers, name):
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        direct = headers.get(name, "") or headers.get(name.lower(), "")
        if direct:
            return direct
    if hasattr(headers, "items"):
        lowered = name.lower()
        for key, value in headers.items():
            if str(key).lower() == lowered:
                return value
    return ""


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #

def fetch_response(url, timeout=TIMEOUT, max_bytes=MAX_FONT_BYTES):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise FetchError(f"resource exceeds {max_bytes} bytes")
        return data, dict(resp.headers.items()), resp.geturl()


def fetch_bytes(url, timeout=TIMEOUT, max_bytes=MAX_FONT_BYTES):
    return fetch_response(url, timeout=timeout, max_bytes=max_bytes)[0]


def fetch_text(url, timeout=TIMEOUT, max_bytes=MAX_FONT_BYTES):
    data = fetch_bytes(url, timeout=timeout, max_bytes=max_bytes)
    return data.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- #
# HTML parsing
# --------------------------------------------------------------------------- #

class LinkCollector(HTMLParser):
    """Collect stylesheet and font-preload hrefs from <link> tags."""

    def __init__(self):
        super().__init__()
        self.stylesheets = []
        self.font_preloads = []
        self.inline_styles = []
        self._style_parts = None

    def handle_starttag(self, tag, attrs):
        if tag == "style":
            self._style_parts = []
            return
        if tag != "link":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        href = a.get("href")
        if not href:
            return
        rel = set(a.get("rel", "").lower().split())
        if "stylesheet" in rel:
            self.stylesheets.append(href)
        if a.get("as", "").lower() == "font":
            self.font_preloads.append(href)

    def handle_data(self, data):
        if self._style_parts is not None:
            self._style_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "style" and self._style_parts is not None:
            self.inline_styles.append("".join(self._style_parts))
            self._style_parts = None


# --------------------------------------------------------------------------- #
# Naming helpers
# --------------------------------------------------------------------------- #

def slugify(family):
    family = family.split(",")[0]
    family = family.strip().strip("\"'").lower()
    return re.sub(r"(^-+|-+$)", "", re.sub(r"[^a-z0-9]+", "-", family))


def norm_weight(weight):
    w = weight.strip().strip("\"'").lower()
    if w == "normal":
        return "400"
    if w == "bold":
        return "700"
    if not w:
        return ""
    return re.sub(r"\s+", "-", w)


def ext_of(url):
    return Path(urlsplit(url).path).suffix.lower()


def base_of(url):
    return urlsplit(url).path.rsplit("/", 1)[-1]


def is_font_url(url):
    return bool(FONT_EXT_RE.search(urlsplit(url).path))


# --------------------------------------------------------------------------- #
# CSS parsing and @font-face extraction
# --------------------------------------------------------------------------- #


def _function_value(token):
    return tinycss2.serialize(token.arguments).strip().strip("\"'")


def _url_token_value(token):
    if token.type == "url":
        return token.value
    if token.type == "function" and token.lower_name == "url":
        return _function_value(token)
    return None


def _walk_css_rules(text):
    """Yield parsed rules, including rules nested in @media/@layer blocks."""
    pending = list(tinycss2.parse_stylesheet(text, skip_comments=True, skip_whitespace=True))
    while pending:
        rule = pending.pop(0)
        yield rule
        if (
            rule.type == "at-rule"
            and rule.content is not None
            and rule.lower_at_keyword not in ("font-face", "page", "keyframes")
        ):
            pending[0:0] = tinycss2.parse_rule_list(
                rule.content, skip_comments=True, skip_whitespace=True
            )


def _font_src_entries(tokens):
    """Return (URL, format hint) entries from a parsed src declaration."""
    entries = []
    for index, token in enumerate(tokens):
        ref = _url_token_value(token)
        if not ref or ref.lower().startswith("data:"):
            continue
        format_hint = ""
        for following in tokens[index + 1:]:
            if following.type == "literal" and following.value == ",":
                break
            if following.type == "function" and following.lower_name == "format":
                format_hint = _function_value(following).lower()
                break
        entries.append((ref, format_hint))
    return entries


def font_faces(base, text):
    """Yield parsed font-face descriptions with resolved source URLs."""
    for rule in _walk_css_rules(text):
        if rule.type != "at-rule" or rule.lower_at_keyword != "font-face" or rule.content is None:
            continue
        declarations = tinycss2.parse_declaration_list(
            rule.content, skip_comments=True, skip_whitespace=True
        )
        props = {
            declaration.lower_name: declaration
            for declaration in declarations
            if declaration.type == "declaration"
        }
        family = (
            tinycss2.serialize(props["font-family"].value).strip()
            if "font-family" in props else ""
        )
        weight = (
            tinycss2.serialize(props["font-weight"].value).strip()
            if "font-weight" in props else ""
        )
        style = (
            tinycss2.serialize(props["font-style"].value).strip()
            if "font-style" in props else ""
        )
        urange = (
            re.sub(r"\s+", " ", tinycss2.serialize(props["unicode-range"].value)).strip()
            if "unicode-range" in props else ""
        )
        sources = _font_src_entries(props["src"].value) if "src" in props else []
        yield {
            "family": family,
            "weight": weight,
            "style": style,
            "unicode_range": urange,
            "sources": [(urljoin(base, ref), hint) for ref, hint in sources],
        }


def named_fonts(base, text):
    """Yield the legacy tuple form for every named @font-face source."""
    for face in font_faces(base, text):
        slug = slugify(face["family"])
        if not slug:
            continue
        weight = norm_weight(face["weight"])
        italic = "-italic" if "italic" in face["style"].lower() else ""
        for url, format_hint in face["sources"]:
            suffix = ext_of(url) or FORMAT_EXTS.get(format_hint, "")
            name = slug + (f"-{weight}" if weight else "") + italic + suffix
            yield url, name, face["unicode_range"]


def fallback_fonts(base, text):
    """Yield every @font-face source, including faces without a family name."""
    for face in font_faces(base, text):
        for url, format_hint in face["sources"]:
            name = base_of(url) or "font"
            if not ext_of(name):
                name += FORMAT_EXTS.get(format_hint, "")
            yield url, name


def imported_stylesheets(base, text):
    """Return resolved URLs from parsed top-level @import rules."""
    imports = []
    for rule in tinycss2.parse_stylesheet(text, skip_comments=True, skip_whitespace=True):
        if rule.type != "at-rule" or rule.lower_at_keyword != "import":
            continue
        for token in rule.prelude:
            ref = token.value if token.type == "string" else _url_token_value(token)
            if ref:
                imports.append(urljoin(base, ref))
                break
    return imports


# --------------------------------------------------------------------------- #
# Canonical naming from font metadata
# --------------------------------------------------------------------------- #

WEIGHT_NAMES = {
    "thin": 100, "extralight": 200, "ultralight": 200, "light": 300,
    "regular": 400, "book": 400, "medium": 500, "semibold": 600, "demibold": 600,
    "bold": 700, "extrabold": 800, "ultrabold": 800, "heavy": 800, "black": 900,
}
FULL_NAME_RE = re.compile(
    r"^(.*?\S)\s+((?:(?:(?:extra|ultra|semi|demi)[\s-]?)?"
    r"(?:thin|light|regular|book|medium|bold|heavy|black)(?:\s+italic)?)|italic)$",
    re.IGNORECASE,
)


def _full_name_parts(font):
    """Return (family, style) from the full name of a font without a family name.

    Webfont kits can blank the family name and reset the weight and italic bits
    while the full name still reads "Alliance No.1 Bold Italic". Returns None if
    the font has a family name or its full name ends in no known style.
    """
    name = font["name"]
    if (name.getDebugName(16) or name.getDebugName(1) or "").strip():
        return None
    match = FULL_NAME_RE.match((name.getDebugName(4) or "").strip())
    return match.groups() if match else None


def _font_names(font):
    parts = _full_name_parts(font)
    if parts:
        return parts
    name = font["name"]
    family = name.getDebugName(16) or name.getDebugName(1) or ""
    subfamily = name.getDebugName(17) or name.getDebugName(2) or ""
    return family.strip(), subfamily.strip()


def _weight_range(font):
    """Return the (low, high) weights a font covers; equal for a static font.

    For a variable font OS/2.usWeightClass only describes the default instance,
    so the wght axis is the source of truth. A weight named in the full name of a
    font without a family name beats usWeightClass, which is then unreliable.
    """
    if "fvar" in font:
        for axis in font["fvar"].axes:
            if axis.axisTag == "wght":
                return round(axis.minValue), round(axis.maxValue)
    parts = _full_name_parts(font)
    if parts:
        named = WEIGHT_NAMES.get(re.sub(r"italic|[\s-]", "", parts[1].lower()))
        if named:
            return named, named
    weight = font["OS/2"].usWeightClass if "OS/2" in font else 0
    return weight, weight


def _format_weight(weight, separator):
    low, high = weight
    return str(low) if low == high else f"{low}{separator}{high}"


def _is_italic(font):
    """True if the font's own metadata marks it italic."""
    if "OS/2" in font and font["OS/2"].fsSelection & 0x01:
        return True
    if "head" in font and font["head"].macStyle & 0x02:
        return True
    _, subfamily = _font_names(font)
    return "italic" in subfamily.lower()


def canonical_name(path):
    """Name a font from its own metadata: <family-slug>-<weight>[-italic].<ext>.

    The truth about a font's family and weight lives in its name table and
    OS/2.usWeightClass (or wght axis, giving <low>-<high> for a variable font),
    not in the site's @font-face declaration (which may remap weights — e.g.
    bird.com serves "TWK Lausanne 450" as font-weight:500).
    Returns None if the metadata is unreadable or incomplete.
    """
    meta = _face_metadata(path)
    if meta is None:
        return None
    family, weight, is_italic = meta
    slug = slugify(family)
    if not slug:
        return None
    italic = "-italic" if is_italic else ""
    return f"{slug}-{_format_weight(weight, '-')}{italic}{path.suffix.lower()}"


# --------------------------------------------------------------------------- #
# Specimen generation
# --------------------------------------------------------------------------- #


def _visible_codepoints(cmap):
    out = []
    for cp in sorted(cmap):
        if unicodedata.category(chr(cp))[0] not in ("C", "Z"):
            out.append(cp)
    return out


def _font_src(paths, quote=str):
    """Return an @font-face src value listing each file with its format."""
    return ", ".join(
        f'url("{quote(path.name)}") format("{FORMATS[path.suffix.lower()]}")'
        for path in paths
    )


def _render_font(paths, index):
    """Return an HTML section for one face, or (None, error)."""
    path = paths[0]
    font = None
    try:
        font = TTFont(str(path), fontNumber=0, lazy=True)
        cmap = font.getBestCmap() or {}
        low, high = _weight_range(font)
        family, subfamily = _font_names(font)
    except Exception as exc:  # unreadable / no unicode cmap
        return None, f"{path.name}: {exc}"
    finally:
        if font is not None:
            font.close()

    label = " ".join(p for p in (family, subfamily) if p) or path.stem
    visible = _visible_codepoints(cmap)
    face_id = f"ff-{index}"
    src = _font_src(paths, escape)
    file_names = ", ".join(escape(p.name) for p in paths)

    cells = "".join(
        f'<div class="cell"><span class="glyph">{escape(chr(cp))}</span>'
        f'<span class="cp">{cp:04X}</span></div>'
        for cp in visible
    )
    weight_css = weight_meta = slider = ""
    if low != high:
        start = min(max(400, low), high)
        weight_css = f"font-weight:{low} {high};"
        weight_meta = f" &middot; variable weight {low}&ndash;{high}"
        slider = (
            f'\n    <label class="weight">Weight <input type="range" min="{low}" '
            f'max="{high}" value="{start}" oninput="'
            "this.closest('section').querySelector('.grid').style.fontWeight=this.value;"
            f'this.nextElementSibling.value=this.value"><output>{start}</output></label>'
        )
    css = f"@font-face{{font-family:'{face_id}';src:{src};{weight_css}font-display:swap;}}"
    return (
        f"""<section>
  <style>{css}</style>
  <header>
    <h2 style="font-family:'{face_id}',system-ui,sans-serif">{escape(label)}</h2>
    <p class="meta">{file_names} &middot; {len(cmap)} characters ({len(visible)} shown){weight_meta}</p>{slider}
  </header>
  <div class="grid" style="font-family:'{face_id}',system-ui,sans-serif">{cells}</div>
</section>""",
        None,
    )


SPECIMEN_CSS = """
  :root { color-scheme: light dark;
    --bg:#fff; --fg:#111; --muted:#666; --line:#e5e5e5; --cell:#fafafa; }
  @media (prefers-color-scheme: dark) { :root {
    --bg:#16161a; --fg:#eee; --muted:#999; --line:#2a2a30; --cell:#1e1e24; } }
  * { box-sizing: border-box; }
  body { margin:0; padding:2rem; background:var(--bg); color:var(--fg);
    font-family:system-ui,-apple-system,sans-serif; line-height:1.4; }
  h1 { font-size:1.5rem; margin:0 0 .25rem; }
  .lede { color:var(--muted); margin:0 0 2rem; }
  section { border-top:1px solid var(--line); padding:1.5rem 0; }
  header h2 { font-size:1.6rem; margin:0 0 .25rem; font-weight:500; }
  .meta { color:var(--muted); font-size:.85rem; margin:0 0 1rem;
    font-family:ui-monospace,monospace; }
  .weight { display:flex; align-items:center; gap:.5rem; margin:0 0 1rem;
    color:var(--muted); font-size:.85rem; }
  .grid { display:grid; gap:4px;
    grid-template-columns:repeat(auto-fill,minmax(56px,1fr)); }
  .cell { display:flex; flex-direction:column; align-items:center;
    justify-content:center; aspect-ratio:1; background:var(--cell);
    border:1px solid var(--line); border-radius:6px; }
  .glyph { font-size:1.6rem; line-height:1; }
  .cp { font-family:ui-monospace,monospace; font-size:.6rem;
    color:var(--muted); margin-top:.35rem; }
"""


def write_specimen(out_dir, host, faces):
    sections = []
    for index, paths in enumerate(faces):
        section, err = _render_font(paths, index)
        if section:
            sections.append(section)
        elif err:
            print(f"  (skipped in specimen) {err}", file=sys.stderr)

    if not sections:
        return
    plural = "s" if len(sections) != 1 else ""
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Font specimen — {escape(host)}</title>
<style>{SPECIMEN_CSS}</style>
</head>
<body>
<h1>Font specimen — {escape(host)}</h1>
<p class="lede">{len(sections)} font{plural}, each showing the characters it actually contains.</p>
{''.join(sections)}
</body>
</html>"""
    (out_dir / "specimen.html").write_text(page, encoding="utf-8")
    print(f"→ Wrote {out_dir / 'specimen.html'} ({len(sections)} fonts)")


# --------------------------------------------------------------------------- #
# Stylesheet generation
# --------------------------------------------------------------------------- #


FILENAME_RE = re.compile(r"^(.*?)-(\d{2,4})(-italic)?(?:-\d+)?$")


def _family_from_filename(path):
    """Reconstruct (family, weight, italic) from a canonical filename.

    Some foundries (e.g. Monotype's fast.fonts.net) ship webfonts with the name
    table stripped, so the font itself carries no family name. The filename is
    the next best source: it was either derived from the site's @font-face
    font-family or is the served basename.
    """
    m = FILENAME_RE.match(path.stem)
    if m:
        family, weight, italic = m.group(1), int(m.group(2)), bool(m.group(3))
    else:
        family, weight, italic = path.stem, 400, "italic" in path.stem.lower()
    family = " ".join(w.capitalize() for w in family.split("-") if w)
    return (family, weight, italic) if family else None


def _face_metadata(path):
    """Return (family, (low, high), italic) for a font, or None if unusable.

    Like canonical_name, this prefers the truth from the font's own name table
    and weight metadata over any @font-face declaration, falling back to the
    filename for fonts whose metadata was stripped by the foundry.
    """
    try:
        font = TTFont(str(path), fontNumber=0, lazy=True)
    except Exception:
        return None
    try:
        family = _font_names(font)[0]
        weight = _weight_range(font)
        italic = _is_italic(font)

        # A stripped font reports no family/weight and no italic bit, so the
        # filename is the only remaining source for all three.
        if not family or not weight[0]:
            fallback = _family_from_filename(path)
            if fallback is None:
                return None
            family = family or fallback[0]
            weight = weight if weight[0] else (fallback[1], fallback[1])
            italic = italic or fallback[2]
        return family, weight, italic
    finally:
        font.close()


def write_stylesheet(out_dir, host, faces, hash_ranges=None):
    """Write style.css with one reusable @font-face rule per face.

    Each rule uses the font's real family name and weight (a range for a variable
    font), so a site can select a family by name and let the browser pick the
    matching weight/style. Its src lists every format of the face. Paths
    are relative, so style.css works wherever the font files sit beside it.
    A subset that was not merged keeps its unicode-range (looked up in
    hash_ranges by the file's content); a merged file needs none.
    """
    hash_ranges = hash_ranges or {}
    described = []
    for paths in faces:
        meta = _face_metadata(paths[0])
        if meta is None:
            print(f"  (skipped in style.css) {paths[0].name}: unreadable font", file=sys.stderr)
            continue
        urange = hash_ranges.get(hashlib.sha256(paths[0].read_bytes()).hexdigest(), "")
        described.append((paths, *meta, urange))

    if not described:
        return

    # Group by family, then weight, upright before italic.
    described.sort(key=lambda f: (f[1].lower(), f[2], f[3]))

    rules = []
    for paths, family, weight, italic, urange in described:
        css_family = family.replace("\\", "\\\\").replace('"', '\\"')
        range_line = f"  unicode-range: {urange};\n" if urange else ""
        rules.append(
            "@font-face {\n"
            f'  font-family: "{css_family}";\n'
            f"  font-style: {'italic' if italic else 'normal'};\n"
            f"  font-weight: {_format_weight(weight, ' ')};\n"
            "  font-display: swap;\n"
            f"  src: {_font_src(paths)};\n"
            f"{range_line}"
            "}"
        )

    header = f"/* Fonts foraged from {host} — {len(rules)} face(s). */\n\n"
    (out_dir / "style.css").write_text(header + "\n\n".join(rules) + "\n", encoding="utf-8")
    print(f"→ Wrote {out_dir / 'style.css'} ({len(rules)} faces)")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def _candidate_name(url, family="", weight="", style="", format_hint=""):
    suffix = ext_of(url) or FORMAT_EXTS.get(format_hint, "")
    slug = slugify(family)
    if slug:
        normalized_weight = norm_weight(weight)
        italic = "-italic" if "italic" in style.lower() else ""
        return slug + (f"-{normalized_weight}" if normalized_weight else "") + italic + suffix
    name = base_of(url) or "font"
    return name if ext_of(name) else name + suffix


def collect_font_map(
    page_url,
    timeout=TIMEOUT,
    max_stylesheets=MAX_STYLESHEETS,
    max_import_depth=MAX_IMPORT_DEPTH,
):
    """Collect static font candidates and their discovery provenance."""
    print(f"→ Fetching page: {page_url}")
    page_html = fetch_text(page_url, timeout=timeout)

    links = LinkCollector()
    links.feed(page_html)

    sources = [(page_url, css) for css in links.inline_styles]
    pending = [(urljoin(page_url, ref), 1) for ref in links.stylesheets]
    for css in links.inline_styles:
        pending += [(url, 1) for url in imported_stylesheets(page_url, css)]
    seen = set()
    issues = []
    while pending:
        css_url, depth = pending.pop(0)
        if css_url in seen:
            continue
        if depth > max_import_depth:
            issues.append(f"skipped stylesheet beyond import depth {max_import_depth}: {css_url}")
            continue
        if len(seen) >= max_stylesheets:
            issues.append(f"stopped after {max_stylesheets} stylesheets")
            break
        seen.add(css_url)
        print(f"  · stylesheet: {css_url}")
        try:
            css = fetch_text(css_url, timeout=timeout)
        except Exception as exc:
            print(f"    (failed) {exc}", file=sys.stderr)
            issues.append(f"stylesheet failed: {css_url}: {exc}")
            continue
        sources.append((css_url, css))
        pending += [(url, depth + 1) for url in imported_stylesheets(css_url, css)]

    mapping = {}
    ranges = {}
    discoveries = {}
    for source_url, text in sources:
        for face in font_faces(source_url, text):
            for url, format_hint in face["sources"]:
                name = _candidate_name(
                    url,
                    face["family"],
                    face["weight"],
                    face["style"],
                    format_hint,
                )
                urange = face["unicode_range"]
                discovery = {
                    "url": url,
                    "source": source_url,
                    "method": "font-face",
                    "declared_family": face["family"].strip("\"'"),
                    "declared_weight": face["weight"],
                    "declared_style": face["style"],
                    "declared_format": format_hint,
                    "unicode_range": urange,
                }
                if discovery not in discoveries.setdefault(url, []):
                    discoveries[url].append(discovery)
                mapping.setdefault(url, name)
                if urange:
                    ranges.setdefault(url, urange)

    for ref in links.font_preloads:
        url = urljoin(page_url, ref)
        if url.lower().startswith("data:"):
            continue
        mapping.setdefault(url, _candidate_name(url))
        discoveries.setdefault(url, []).append({
            "url": url,
            "source": page_url,
            "method": "preload",
            "declared_family": "",
            "declared_weight": "",
            "declared_style": "",
            "declared_format": "",
            "unicode_range": "",
        })

    return mapping, ranges, discoveries, issues


def collect_browser_fonts(
    page_url,
    wait_seconds=2,
    timeout=TIMEOUT,
    max_bytes=MAX_FONT_BYTES,
    max_fonts=MAX_FONTS,
):
    """Capture font response bodies from a real Chromium page load."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "browser mode needs `pip install 'font-exhumer[browser]'` and "
            "`playwright install chromium`"
        ) from exc

    responses = []
    issues = []
    print(f"→ Opening browser: {page_url}")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(user_agent=UA)

        def remember(response):
            content_type = _header_value(response.headers, "content-type").split(";", 1)[0].lower()
            if response.request.resource_type == "font" or content_type in CONTENT_TYPE_EXTS:
                responses.append(response)

        page.on("response", remember)
        try:
            page.goto(page_url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
            page.wait_for_timeout(max(0, wait_seconds) * 1000)
        except PlaywrightTimeoutError as exc:
            issues.append(f"browser navigation timed out: {exc}")

        mapping, discoveries, captured = {}, {}, {}
        for index, response in enumerate(responses, 1):
            url = response.url
            if url in captured:
                continue
            if len(captured) >= max_fonts:
                issues.append(f"browser capture stopped after {max_fonts} fonts")
                break
            try:
                data = response.body()
            except Exception as exc:
                issues.append(f"browser response failed: {url}: {exc}")
                continue
            if len(data) > max_bytes:
                issues.append(f"browser font exceeds {max_bytes} bytes: {url}")
                continue
            content_type = _header_value(response.headers, "content-type").split(";", 1)[0].lower()
            suffix = (
                ext_of(url)
                or CONTENT_TYPE_EXTS.get(content_type, "")
                or _sniff_extension(data)
            )
            name = base_of(url) or f"browser-font-{index}"
            if not ext_of(name):
                name += suffix
            mapping[url] = name
            captured[url] = (data, dict(response.headers), response.url)
            discoveries[url] = [{
                "url": url,
                "source": page_url,
                "method": "browser-network",
                "declared_family": "",
                "declared_weight": "",
                "declared_style": "",
                "declared_format": suffix.lstrip("."),
                "unicode_range": "",
            }]
        browser.close()
    return mapping, discoveries, captured, issues


def _combine_lineage(lineage, keep_name, removed_name):
    if lineage is None:
        return
    keep = lineage.setdefault(keep_name, [])
    for source in lineage.pop(removed_name, []):
        if source not in keep:
            keep.append(source)


def dedupe_identical(out_dir, lineage=None, operations=None):
    """Remove byte-identical font files (the same font loaded under several
    @font-face family aliases). Keeps one name per identical set. Returns the
    number of files removed."""
    by_hash = {}
    for path in sorted(out_dir.iterdir()):
        if path.suffix.lower() not in FONT_EXTS:
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        by_hash.setdefault(digest, []).append(path)

    removed = 0
    for paths in by_hash.values():
        if len(paths) < 2:
            continue
        keep = min(paths, key=lambda p: p.name)  # deterministic; prefers "twk-lausanne" over "twklausanne"
        for path in paths:
            if path != keep:
                _combine_lineage(lineage, keep.name, path.name)
                path.unlink()
                print(f"  · deduped {path.name} (identical to {keep.name})")
                if operations is not None:
                    operations.append({
                        "type": "deduplicate",
                        "removed": path.name,
                        "kept": keep.name,
                    })
                removed += 1
    return removed


def _combine_var_stores(fonts):
    """Move each font's GDEF VarStore into one and return it.

    Mark positions in GPOS vary by weight through indices into this store, so
    the indices are shifted to where each font's data ends up.
    """
    combined = None
    for font in fonts:
        gdef = font["GDEF"].table if "GDEF" in font else None
        store = getattr(gdef, "VarStore", None)
        if store is None:
            continue
        gdef.VarStore = None
        if combined is None:
            combined = store
            continue

        outer_offset = len(combined.VarData)
        region_offset = len(combined.VarRegionList.Region)
        combined.VarRegionList.Region.extend(store.VarRegionList.Region)
        combined.VarRegionList.RegionCount = len(combined.VarRegionList.Region)
        for data in store.VarData:
            data.VarRegionIndex = [region_offset + i for i in data.VarRegionIndex]
            combined.VarData.append(data)
        combined.VarDataCount = len(combined.VarData)

        tables = [gdef] + ([font["GPOS"].table] if "GPOS" in font else [])
        indices = set()
        for table in tables:
            table.collect_device_varidxes(indices)
        mapping = {
            index: index if index == NO_VARIATION_INDEX else index + (outer_offset << 16)
            for index in indices
        }
        for table in tables:
            table.remap_device_varidxes(mapping)
    return combined


def _shared_glyph_keys(font):
    """Return {glyph id: [key, ...]} identifying each encoded glyph across subsets.

    A key combines the code point with the glyph's outline and advance, at the
    default location and at both ends of every variation axis. Only TrueType
    outlines are shared; other subsets keep Merger's separate glyph copies.
    """
    if "glyf" not in font:
        return {}
    locations = [{}]
    if "fvar" in font:
        for axis in font["fvar"].axes:
            locations += [{axis.axisTag: axis.minValue}, {axis.axisTag: axis.maxValue}]
    glyph_sets = [font.getGlyphSet(location=location) for location in locations]

    fingerprints, keys = {}, {0: [".notdef"]}
    for codepoint, name in font.getBestCmap().items():
        if name not in fingerprints:
            shapes = []
            for glyph_set in glyph_sets:
                pen = DecomposingRecordingPen(glyph_set)
                glyph_set[name].draw(pen)
                shapes.append((repr(pen.value), glyph_set[name].width))
            fingerprints[name] = tuple(shapes)
        keys.setdefault(font.getGlyphID(name), []).append((codepoint, fingerprints[name]))
    return keys


def _combined_glyph_order(orders):
    """Return one glyph order that preserves the relative order of every input.

    Layout coverage tables list glyphs by ascending glyph id, and browsers reject
    fonts where they do not, so no subset's glyphs may change relative position.
    """
    rank, successors, blockers = {}, {}, {}
    for order in orders:
        for name in order:
            rank.setdefault(name, len(rank))
            successors.setdefault(name, set())
            blockers.setdefault(name, 0)
        for before, after in zip(order, order[1:]):
            if before != after and after not in successors[before]:
                successors[before].add(after)
                blockers[after] += 1

    ready = [(rank[name], name) for name in rank if not blockers[name]]
    heapq.heapify(ready)
    combined = []
    while ready:
        _, name = heapq.heappop(ready)
        combined.append(name)
        for successor in successors[name]:
            blockers[successor] -= 1
            if not blockers[successor]:
                heapq.heappush(ready, (rank[successor], successor))
    if len(combined) != len(rank):
        raise ValueError("subsets order their shared glyphs differently")
    return combined


def _shared_glyph_order(glyph_keys):
    """Build a replacement for Merger's glyph naming step.

    Merger keeps a separate copy of every glyph that occurs in several subsets.
    Each subset's mark positioning then only reaches its own copy, and only one
    copy is encoded, so accents can lose their position. Giving identical glyphs
    one name makes all subsets' layout rules apply to the same glyph.
    """
    def order_glyphs(merger, glyph_orders):
        shared, used_names = {}, set()
        for order, keys in zip(glyph_orders, glyph_keys):
            for glyph_id, name in enumerate(order):
                glyph_keys_here = keys.get(glyph_id, [])
                unique = next((shared[k] for k in glyph_keys_here if k in shared), None)
                if unique is None:
                    unique, suffix = name, 1
                    while unique in used_names:
                        unique, suffix = f"{name}.{suffix}", suffix + 1
                    used_names.add(unique)
                shared.update((key, unique) for key in glyph_keys_here)
                order[glyph_id] = unique
        merger.glyphOrder = _combined_glyph_order(glyph_orders)
        renamed_orders.extend(glyph_orders)

    renamed_orders = []
    return order_glyphs, renamed_orders


def merge_font_files(paths):
    """Merge subset files of one font into a single TTFont.

    fontTools' Merger cannot handle variation data, so for variable fonts that
    data is set aside, the static parts are merged, and it is then restored
    under the merged glyph names.
    """
    fonts = [TTFont(str(path)) for path in paths]
    flavor = fonts[0].flavor
    variable = "fvar" in fonts[0]
    shared_tables, glyph_variations, var_store = {}, [], None
    order_glyphs, glyph_orders = _shared_glyph_order([_shared_glyph_keys(f) for f in fonts])

    if variable:
        axes = [
            [(a.axisTag, a.minValue, a.defaultValue, a.maxValue) for a in font["fvar"].axes]
            if "fvar" in font else None
            for font in fonts
        ]
        if any(a != axes[0] for a in axes):
            raise ValueError("subsets have different variation axes")
        shared_tables = {t: fonts[0][t] for t in ("fvar", "avar", "MVAR", "STAT") if t in fonts[0]}
        glyph_variations = [
            [font["gvar"].variations[g] for g in font.getGlyphOrder()] for font in fonts
        ]
        var_store = _combine_var_stores(fonts)
        for font in fonts:
            for tag in ("fvar", "avar", "gvar", "HVAR", "MVAR", "STAT"):
                if tag in font:
                    del font[tag]

    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for index, font in enumerate(fonts):
            font.flavor = None
            files.append(f"{tmp}/{index}")
            font.save(files[-1])
        with mock.patch("fontTools.merge.computeMegaGlyphOrder", order_glyphs):
            merged = Merger().merge(files)
        merged.flavor = flavor
        merged.recalcTimestamp = False
        if "glyf" in merged:  # Merger sums these, counting shared glyphs repeatedly
            merged["glyf"].glyphOrder = merged.getGlyphOrder()
            merged["maxp"].numGlyphs = len(merged.getGlyphOrder())

        if variable:
            gvar = newTable("gvar")
            gvar.version, gvar.reserved = 1, 0
            gvar.variations = {
                name: variations
                for order, font_variations in zip(glyph_orders, glyph_variations)
                for name, variations in zip(order, font_variations)
            }
            merged["gvar"] = gvar
            for tag, table in shared_tables.items():
                merged[tag] = table
            if var_store is not None:
                merged["GDEF"].table.VarStore = var_store
                merged["GDEF"].table.Version = max(merged["GDEF"].table.Version, 0x00010003)
            add_HVAR(merged)
    return merged


def merge_subsets(out_dir, hash_ranges, lineage=None, operations=None):
    """Merge unicode-range subsets of the same face into one file.

    Only files served with a unicode-range are candidates, so the same font in
    another format or an unrelated file with matching metadata stays separate.
    A group that cannot be merged keeps its subset files. Returns the number of
    files removed.
    """
    groups = {}
    for path in sorted(out_dir.iterdir()):
        suffix = path.suffix.lower()
        if suffix not in FORMATS:
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() not in hash_ranges:
            continue
        meta = _face_metadata(path)
        if meta is not None:
            family, weight, italic = meta
            groups.setdefault((family, weight, italic, suffix), []).append(path)

    removed = 0
    for (family, *_), paths in groups.items():
        if len(paths) < 2:
            continue
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=".merge-", suffix=paths[0].suffix, dir=out_dir, delete=False
            ) as handle:
                temporary = Path(handle.name)
            merged_font = merge_font_files(paths)
            merged_font.save(str(temporary))
            merged_font.close()
            _validate_modern_font(temporary.read_bytes())
            temporary.replace(paths[0])
            temporary = None
        except Exception as exc:
            print(f"  (kept {len(paths)} subsets of {family} separate) {exc}", file=sys.stderr)
            continue
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        input_names = [path.name for path in paths]
        for path in paths[1:]:
            _combine_lineage(lineage, paths[0].name, path.name)
            path.unlink()
        print(f"  · merged {len(paths)} subsets of {family} into {paths[0].name}")
        if operations is not None:
            operations.append({
                "type": "merge-subsets",
                "inputs": input_names,
                "output": paths[0].name,
                "family": family,
            })
        removed += len(paths) - 1
    return removed


def rename_to_canonical(out_dir, lineage=None, operations=None):
    """Rename font files to match their own metadata (see canonical_name).
    Distinct fonts that resolve to the same name get a -2, -3 suffix. Renames
    happen via temporary names so files can safely swap names."""
    fonts = sorted(p for p in out_dir.iterdir() if p.suffix.lower() in FONT_EXTS)

    # Resolve a unique final name for each file.
    final, used = {}, set()
    for path in fonts:
        base = canonical_name(path) or path.name
        name = base
        if name in used:
            stem, _, ext = base.rpartition(".")
            n = 2
            while f"{stem}-{n}.{ext}" in used:
                n += 1
            name = f"{stem}-{n}.{ext}"
        used.add(name)
        final[path] = name

    # Apply via temp names to avoid clashes when two files swap names.
    pending = [(p, final[p]) for p in fonts if final[p] != p.name]
    moved_lineage = {}
    if lineage is not None:
        moved_lineage = {path.name: lineage.pop(path.name, []) for path, _ in pending}
    for i, (path, _) in enumerate(pending):
        path.rename(out_dir / f".rename-{i}.tmp")
    for i, (path, name) in enumerate(pending):
        (out_dir / f".rename-{i}.tmp").rename(out_dir / name)
        if lineage is not None:
            lineage[name] = moved_lineage[path.name]
        if operations is not None:
            operations.append({"type": "rename", "from": path.name, "to": name})
        print(f"  · renamed {path.name} → {name}")
    return len(pending)


def group_face_files(out_dir):
    """Return the usable font files as one list per face, best format first.

    Sites commonly serve one face as both woff2 and woff. Files are the same face
    when their metadata, code points and advance widths match. Drawn outlines are
    not compared: woff2 can store different glyph bounds than woff, which shifts
    them. An unreadable file stays on its own, for the specimen and stylesheet
    writers to report.
    """
    faces = {}
    format_rank = list(FORMATS)
    for path in sorted(p for p in out_dir.iterdir() if p.suffix.lower() in FORMATS):
        font = None
        try:
            font = TTFont(str(path), fontNumber=0, lazy=True)
            advances = font["hmtx"]
            widths = tuple(
                (codepoint, advances[name][0])
                for codepoint, name in sorted(font.getBestCmap().items())
            )
            face = (_face_metadata(path), widths)
        except Exception:
            face = path
        finally:
            if font is not None:
                font.close()
        faces.setdefault(face, []).append(path)
    return [
        sorted(paths, key=lambda p: format_rank.index(p.suffix.lower()))
        for paths in faces.values()
    ]


def _sniff_extension(data):
    signature = data[:4]
    if signature == b"wOF2":
        return ".woff2"
    if signature == b"wOFF":
        return ".woff"
    if signature in (b"\x00\x01\x00\x00", b"true"):
        return ".ttf"
    if signature == b"OTTO":
        return ".otf"
    if len(data) >= 36 and data[34:36] == b"LP":
        return ".eot"
    return ""


def _validate_modern_font(data):
    font = TTFont(io.BytesIO(data), fontNumber=0, lazy=False)
    try:
        font.ensureDecompiled()
    finally:
        font.close()


def _validated_extension(url, name, headers, data):
    """Validate modern font bytes and return their trustworthy extension."""
    sniffed = _sniff_extension(data)
    content_type = _header_value(headers, "content-type").split(";", 1)[0].lower()
    if sniffed == ".eot":
        return sniffed
    if sniffed:
        try:
            _validate_modern_font(data)
        except Exception as exc:
            raise ValueError(f"invalid font data: {exc}") from exc
        return sniffed
    if data[:4] == b"ttcf":
        raise ValueError("font collections are not supported yet")
    raise ValueError(
        f"response is not recognizable font data (content-type {content_type or 'unknown'})"
    )


def _unique_download_name(name, extension, used):
    name = Path(name).name or "font"
    suffix = Path(name).suffix.lower()
    if suffix not in FONT_EXTS or (extension in FORMATS and suffix != extension):
        name = str(Path(name).with_suffix(extension)) if suffix else name + extension
    candidate = name
    stem, suffix = Path(name).stem, Path(name).suffix
    number = 2
    while candidate in used:
        candidate = f"{stem}-{number}{suffix}"
        number += 1
    used.add(candidate)
    return candidate


def download_all(
    mapping,
    ranges,
    out_dir,
    discoveries=None,
    captured=None,
    timeout=TIMEOUT,
    max_bytes=MAX_FONT_BYTES,
    max_fonts=MAX_FONTS,
):
    """Download and validate candidates, returning provenance and diagnostics."""
    out_dir.mkdir(parents=True, exist_ok=True)
    used = {path.name for path in out_dir.iterdir()}
    hash_ranges = {}
    failures, lineage, operations = [], {}, []
    captured = captured or {}
    discoveries = discoveries or {}
    candidates = list(mapping.items())
    if len(candidates) > max_fonts:
        failures.append(f"stopped after {max_fonts} fonts; skipped {len(candidates) - max_fonts}")
        candidates = candidates[:max_fonts]
    for url, requested_name in candidates:
        try:
            if url in captured:
                data, headers, final_url = captured[url]
            else:
                data, headers, final_url = fetch_response(url, timeout=timeout, max_bytes=max_bytes)
            extension = _validated_extension(url, requested_name, headers, data)
            name = _unique_download_name(requested_name, extension, used)
            (out_dir / name).write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            if url in ranges:
                hash_ranges.setdefault(digest, ranges[url])
            sources = []
            default_discovery = [{"url": url, "source": url, "method": "direct"}]
            for discovery in discoveries.get(url, default_discovery):
                source = dict(discovery)
                source.update({
                    "resolved_url": final_url,
                    "content_type": _header_value(headers, "content-type"),
                    "download_sha256": digest,
                })
                sources.append(source)
            lineage[name] = sources
            operations.append({
                "type": "download",
                "url": url,
                "file": name,
                "bytes": len(data),
                "sha256": digest,
            })
            print(f"  ✓ {name}")
        except Exception as exc:
            print(f"  ✗ {url} ({exc})", file=sys.stderr)
            failures.append(f"font failed: {url}: {exc}")
    return hash_ranges, failures, lineage, operations


def _font_manifest_entry(path, sources):
    entry = {
        "file": path.name,
        "format": path.suffix.lower().lstrip("."),
        "bytes": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "sources": sources,
    }
    if path.suffix.lower() not in FORMATS:
        return entry
    font = None
    try:
        font = TTFont(str(path), fontNumber=0, lazy=True)
        family, subfamily = _font_names(font)
        low, high = _weight_range(font)
        axes = []
        if "fvar" in font:
            axes = [
                {
                    "tag": axis.axisTag,
                    "minimum": axis.minValue,
                    "default": axis.defaultValue,
                    "maximum": axis.maxValue,
                }
                for axis in font["fvar"].axes
            ]
        name = font["name"] if "name" in font else None
        cmap = font.getBestCmap() or {}
        entry.update({
            "family": family,
            "subfamily": subfamily,
            "weight": low if low == high else [low, high],
            "style": "italic" if _is_italic(font) else "normal",
            "variable_axes": axes,
            "codepoints": len(cmap),
            "license": (name.getDebugName(13) or "").strip() if name else "",
            "license_url": (name.getDebugName(14) or "").strip() if name else "",
            "embedding_fs_type": font["OS/2"].fsType if "OS/2" in font else None,
            "unicode_ranges": sorted({
                source.get("unicode_range", "") for source in sources
                if source.get("unicode_range")
            }),
        })
    except Exception as exc:
        entry["metadata_error"] = str(exc)
    finally:
        if font is not None:
            font.close()
    return entry


def write_manifest(out_dir, page_url, mode, lineage, operations, issues):
    fonts = [
        _font_manifest_entry(path, lineage.get(path.name, []))
        for path in sorted(out_dir.iterdir())
        if path.suffix.lower() in FONT_EXTS
    ]
    manifest = {
        "schema_version": 1,
        "tool": "font-exhumer",
        "tool_version": TOOL_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "page_url": page_url,
        "mode": mode,
        "summary": {
            "files": len(fonts),
            "issues": len(issues),
            "downloaded_bytes": sum(
                operation.get("bytes", 0)
                for operation in operations
                if operation["type"] == "download"
            ),
        },
        "issues": issues,
        "operations": operations,
        "fonts": fonts,
    }
    (out_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"→ Wrote {out_dir / MANIFEST_NAME} ({len(fonts)} files)")
    return manifest


def _safe_slug(value, fallback):
    slug = re.sub(r"(^-+|-+$)", "", re.sub(r"[^a-zA-Z0-9._-]+", "-", value))
    return (slug or fallback)[:100]


def default_output_dir(page_url):
    parsed = urlsplit(page_url)
    host = parsed.hostname or "unknown"
    if parsed.port and parsed.port not in (80, 443):
        host += f"-{parsed.port}"
    path = parsed.path.strip("/") or "index"
    page = _safe_slug(path, "index")
    if parsed.query:
        page += "-" + hashlib.sha256(parsed.query.encode()).hexdigest()[:8]
    return Path("data") / _safe_slug(host, "unknown") / page


def _safe_destination(destination):
    destination = Path(destination)
    if destination.is_symlink():
        raise RuntimeError(f"refusing symlink output directory: {destination}")
    resolved = destination.resolve()
    cwd = Path.cwd().resolve()
    root = Path(resolved.anchor)
    home = Path.home().resolve()
    if resolved in {root, home, cwd} or resolved in cwd.parents:
        raise RuntimeError(f"refusing unsafe output directory: {resolved}")
    return resolved


def prepare_output(destination, keep_existing=False):
    destination = _safe_destination(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{destination.name}-stage-", dir=destination.parent))
    if keep_existing and destination.exists():
        shutil.copytree(destination, stage, dirs_exist_ok=True)
    return stage


def commit_output(stage, destination, force=False, keep_existing=False):
    destination = _safe_destination(destination)
    if destination.exists() and not (
        force or keep_existing or (destination / MANIFEST_NAME).is_file()
    ):
        raise RuntimeError(
            f"refusing to replace unmanaged directory {destination}; use --force or --keep-existing"
        )

    backup = None
    if destination.exists():
        backup = Path(tempfile.mkdtemp(
            prefix=f".{destination.name}-backup-", dir=destination.parent
        ))
        backup.rmdir()
        destination.rename(backup)
    try:
        stage.rename(destination)
    except Exception:
        if backup is not None and not destination.exists():
            backup.rename(destination)
        raise
    if backup is not None:
        shutil.rmtree(backup)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="font-exhumer",
        description="Unearth fonts from any website.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {TOOL_VERSION}")
    parser.add_argument("url", help="HTTP(S) page to inspect")
    parser.add_argument("-o", "--output", type=Path, help="exact output directory")
    output_mode = parser.add_mutually_exclusive_group()
    output_mode.add_argument(
        "--force", action="store_true", help="replace an unmanaged output directory"
    )
    output_mode.add_argument(
        "--keep-existing",
        action="store_true",
        help="retain and include files already in the output directory",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="also capture fonts loaded at runtime in headless Chromium",
    )
    parser.add_argument(
        "--browser-wait", type=float, default=2, metavar="SECONDS",
        help="extra wait after the browser page load (default: 2)",
    )
    parser.add_argument("--timeout", type=float, default=TIMEOUT, metavar="SECONDS")
    parser.add_argument("--max-fonts", type=int, default=MAX_FONTS)
    parser.add_argument("--max-font-bytes", type=int, default=MAX_FONT_BYTES)
    parser.add_argument("--max-stylesheets", type=int, default=MAX_STYLESHEETS)
    parser.add_argument("--max-import-depth", type=int, default=MAX_IMPORT_DEPTH)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        parsed = urlsplit(args.url)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        print(f"font-exhumer: invalid URL: {exc}", file=sys.stderr)
        return 1
    if parsed.scheme not in ("http", "https") or not hostname:
        print("font-exhumer: URL must start with http:// or https://", file=sys.stderr)
        return 1
    if (
        args.timeout <= 0
        or args.browser_wait < 0
        or args.max_fonts <= 0
        or args.max_font_bytes <= 0
        or args.max_stylesheets <= 0
        or args.max_import_depth <= 0
    ):
        print(
            "font-exhumer: limits and timeout must be greater than zero; "
            "browser wait cannot be negative",
            file=sys.stderr,
        )
        return 1

    try:
        destination = _safe_destination(args.output or default_output_dir(args.url))
    except RuntimeError as exc:
        print(f"font-exhumer: {exc}", file=sys.stderr)
        return 1
    if destination.exists() and not (
        args.force or args.keep_existing or (destination / MANIFEST_NAME).is_file()
    ):
        print(
            f"font-exhumer: refusing to replace unmanaged directory {destination}; "
            "use --force or --keep-existing",
            file=sys.stderr,
        )
        return 1
    mapping, ranges, discoveries, issues = {}, {}, {}, []
    try:
        mapping, ranges, discoveries, static_issues = collect_font_map(
            args.url,
            timeout=args.timeout,
            max_stylesheets=args.max_stylesheets,
            max_import_depth=args.max_import_depth,
        )
        issues.extend(static_issues)
    except Exception as exc:
        if not args.browser:
            print(f"font-exhumer: page fetch failed: {exc}", file=sys.stderr)
            return 1
        issues.append(f"static page fetch failed: {exc}")

    captured = {}
    if args.browser:
        try:
            browser_map, browser_discoveries, captured, browser_issues = collect_browser_fonts(
                args.url,
                wait_seconds=args.browser_wait,
                timeout=args.timeout,
                max_bytes=args.max_font_bytes,
                max_fonts=args.max_fonts,
            )
        except Exception as exc:
            print(f"font-exhumer: browser mode failed: {exc}", file=sys.stderr)
            return 1
        # Prefer actually requested browser fonts when the global font limit is
        # reached, while preserving richer static CSS-derived filenames.
        prioritized = {
            url: mapping.get(url, name) for url, name in browser_map.items()
        }
        for url, name in mapping.items():
            prioritized.setdefault(url, name)
        mapping = prioritized
        for url, found in browser_discoveries.items():
            existing = discoveries.setdefault(url, [])
            existing.extend(item for item in found if item not in existing)
        issues.extend(browser_issues)

    if not mapping:
        print("No fonts found.")
        return 1

    stage = prepare_output(destination, keep_existing=args.keep_existing)
    try:
        print(f"→ Downloading {min(len(mapping), args.max_fonts)} font(s) into staging output")
        hash_ranges, download_issues, lineage, operations = download_all(
            mapping,
            ranges,
            stage,
            discoveries=discoveries,
            captured=captured,
            timeout=args.timeout,
            max_bytes=args.max_font_bytes,
            max_fonts=args.max_fonts,
        )
        issues.extend(download_issues)
        downloaded = sum(1 for operation in operations if operation["type"] == "download")
        if downloaded == 0 and not args.keep_existing:
            print(
                "font-exhumer: every font download failed; previous output was left untouched",
                file=sys.stderr,
            )
            return 1

        removed = dedupe_identical(stage, lineage, operations)
        if removed:
            print(f"→ Removed {removed} duplicate file(s)")
        merged = merge_subsets(stage, hash_ranges, lineage, operations)
        if merged:
            print(f"→ Merged subsets, removing {merged} file(s)")
        renamed = rename_to_canonical(stage, lineage, operations)
        if renamed:
            print(f"→ Renamed {renamed} file(s) to match font metadata")

        faces = group_face_files(stage)
        write_specimen(stage, hostname, faces)
        write_stylesheet(stage, hostname, faces, hash_ranges)
        write_manifest(
            stage,
            args.url,
            "browser+static" if args.browser else "static",
            lineage,
            operations,
            issues,
        )
        commit_output(stage, destination, force=args.force, keep_existing=args.keep_existing)
        stage = None
    except Exception as exc:
        print(f"font-exhumer: {exc}", file=sys.stderr)
        return 1
    finally:
        if stage is not None and stage.exists():
            shutil.rmtree(stage)

    if issues:
        print(f"Partial success ({len(issues)} issue(s)) → {destination}/")
        return 2
    print(f"Done → {destination}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
