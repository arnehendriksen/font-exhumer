# font-exhumer

![Font Exhumer](.github/social-preview.jpg)

**Unearth fonts from any website.**

Download the fonts a web page loads, then generate a specimen and a drop-in
stylesheet.

font-exhumer fetches a page and its linked stylesheets (following `@import`),
finds every font URL in `@font-face` rules and `<link rel="preload" as="font">`
tags, and downloads each font into `data/<host>/`. It then:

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

A variable font is one file that contains every weight in its range, so a weight
such as 720 does not appear as a separate file. Files holding the same face in
different formats stay on disk, and share one specimen section and one
`@font-face` rule that lists woff2 first.

## Requirements

- Python 3.10+
- Dependencies (installed via `make env/setup` or `pip install .`): [`fonttools`](https://github.com/fonttools/fonttools)
  and `brotli` (for reading `woff2`).

## Setup

```sh
make env/setup
```

This creates a `.venv`, installs the dependencies, and registers the `font-exhumer` command inside it.

To install the command globally into your user environment, use [`pipx`](https://pipx.pypa.io/):

```sh
pipx install git+https://github.com/arnehendriksen/font-exhumer.git
```

Once installed, `font-exhumer` is available on your `PATH`.

## Usage

```sh
font-exhumer https://example.com
```

With the local virtual environment created by `make env/setup`, run:

```sh
.venv/bin/font-exhumer https://example.com
```

Or use the Make target:

```sh
make fonts/exhume URL=https://example.com
```

Output is written to `data/<host>/`, containing the downloaded font files,
`specimen.html`, and `style.css`.

The standalone Python script is also still supported:

```sh
.venv/bin/python font-exhumer.py https://example.com
```

## Make targets

| Target                     | Description                                                                 |
| -------------------------- | --------------------------------------------------------------------------- |
| `make env/setup`           | Create the venv and install dependencies                                    |
| `make fonts/exhume URL=…`  | Unearth the fonts a page loads into `data/<host>/`, with `specimen.html` and `style.css` |
| `make env/clean`           | Remove the venv                                                             |
| `make data/clean`          | Remove the `data/` output directory                                         |

`make fonts/download` still works as an alias for `make fonts/exhume`.

## Limitations

This is a static fetch. Fonts injected at runtime by JavaScript are not
discovered, since the tool only reads the page's initial HTML and its linked
stylesheets.

## Legal

Downloading fonts from a website does not grant you a license to use them. Check
each font's license before reusing it in your own project.

## License

font-exhumer itself is released under the [MIT License](LICENSE).
