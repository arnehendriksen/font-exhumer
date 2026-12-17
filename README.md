# font-exhumer

![Font Exhumer](.github/social-preview.jpg)

**Unearth fonts from any website.**

Download the fonts a web page loads, then generate a specimen, a drop-in
stylesheet, and a provenance manifest.

font-exhumer fetches a page and its linked stylesheets (following `@import`),
finds every font URL in `@font-face` rules and `<link rel="preload" as="font">`
tags, and downloads each font into an isolated `data/<host>/<page>/` directory.
It then:

- **Deduplicates** byte-identical files (the same font served under several
  `@font-face` family aliases).
- **Merges** `unicode-range` subsets of the same family, weight, style and format
  into one file, including variable fonts. Subsets that cannot be merged safely
  stay separate and keep their `unicode-range`.
- **Renames** each file from its own metadata — `<family-slug>-<weight>[-italic].<ext>`,
  with family taken from the name table and weight from `OS/2.usWeightClass` — so
  the filename reflects the font's real weight rather than any remapped
  `@font-face` `font-weight`. A variable font is named after the range of its
  `wght` axis, for example `tasa-orbiter-400-800.woff2`. If a webfont kit blanked
  the family name, family, weight and italic come from the full name (for example
  `Alliance No.1 Bold Italic`) when it ends in a known style.
- Writes a **`specimen.html`** showing, per face, the characters it actually
  contains (read from its cmap), with a weight slider for variable fonts.
- Writes a **`style.css`** with one reusable `@font-face` rule per face, keyed on
  the font's real family and weight (or weight range), using relative paths — so
  the folder can be dropped into a website as-is.
- Writes a **`manifest.json`** with source URLs, stylesheets, hashes, font
  metadata, variable axes, unicode ranges, licensing fields, transformations,
  and any partial failures.

Every download is checked using its MIME type, binary signature, and fontTools,
so an HTML error page served from a `.woff2` URL is rejected. Font URLs without
an extension are supported through CSS `format()` hints, response headers, and
binary detection.

A variable font is one file that contains every weight in its range, so a weight
such as 720 does not appear as a separate file. Files holding the same face in
different formats stay on disk, and share one specimen section and one
`@font-face` rule that lists woff2 first.

## Requirements

- Python 3.10+
- Dependencies (installed via `make env/setup` or `pip install .`): [`fonttools`](https://github.com/fonttools/fonttools),
  `brotli` (for reading `woff2`), and `tinycss2` (for standards-aware CSS parsing).

## Setup

```sh
make env/setup
```

This creates a `.venv`, installs the dependencies, and registers the `font-exhumer` command inside it.

To inspect fonts that are injected by JavaScript, install the optional browser
support and Chromium once:

```sh
make env/setup-browser
```

To install the command globally into your user environment, use [`pipx`](https://pipx.pypa.io/):

```sh
pipx install git+https://github.com/arnehendriksen/font-exhumer.git
```

Once installed, `font-exhumer` is available on your `PATH`.

## Usage

```sh
font-exhumer https://example.com
```

This writes the result for the root page to `data/example.com/index/`. A page
such as `/products/type` gets its own directory, so runs for the same host do
not contaminate each other.

Capture runtime-loaded fonts as well:

```sh
font-exhumer --browser https://example.com
```

Choose an exact destination:

```sh
font-exhumer --output ./fonts https://example.com/type
```

Generated output is built in a sibling temporary directory and moved into place
only after processing succeeds. A destination containing an earlier
`manifest.json` can be replaced atomically. For any other existing directory,
choose explicitly between replacing it with `--force` and retaining its files
with `--keep-existing`.

With the local virtual environment created by `make env/setup`, run:

```sh
.venv/bin/font-exhumer https://example.com
```

Or use the Make target:

```sh
make fonts/exhume URL=https://example.com
```

Output contains the downloaded font files, `specimen.html`, `style.css`, and
`manifest.json`.

The standalone Python script is also still supported:

```sh
.venv/bin/python font-exhumer.py https://example.com
```

## Make targets

| Target                     | Description                                                                 |
| -------------------------- | --------------------------------------------------------------------------- |
| `make env/setup`           | Create the venv and install dependencies                                    |
| `make env/setup-browser`   | Install optional browser mode and Chromium                                  |
| `make fonts/exhume URL=…`  | Unearth a page's fonts into isolated output with specimen, CSS, and manifest |
| `make env/clean`           | Remove the venv                                                             |
| `make data/clean`          | Remove the `data/` output directory                                         |

`make fonts/download` still works as an alias for `make fonts/exhume`.

## Useful options

```text
--browser                  Capture fonts requested by headless Chromium
--browser-wait SECONDS     Wait for delayed JavaScript font loads
-o, --output DIRECTORY     Choose the exact output directory
--force                    Replace an unmanaged output directory
--keep-existing            Retain and include existing output files
--timeout SECONDS          Set the network and browser timeout
--max-fonts COUNT          Limit the number of font downloads
--max-font-bytes BYTES     Limit each font response size
--max-stylesheets COUNT    Limit stylesheet traversal
--max-import-depth DEPTH   Limit recursive @import traversal
```

Exit status `0` means complete success, `2` means usable output was produced
with one or more issues, and `1` means the run failed without replacing prior
output. Details are always preserved in `manifest.json` when output is produced.

## Limitations

Static mode cannot see fonts injected at runtime; use `--browser` for those.
Browser mode captures fonts requested during the initial page load and the
configured wait period. It does not automatically click through every state or
route in an application.

## Legal

Downloading fonts from a website does not grant you a license to use them. Check
each font's license before reusing it in your own project. License fields in the
manifest are copied from font metadata and are informational, not legal advice.

## License

font-exhumer itself is released under the [MIT License](LICENSE).
