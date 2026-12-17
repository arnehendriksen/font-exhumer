"""Core and end-to-end tests for font-exhumer."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import font_exhumer as exhumer
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont


def make_font(path, codepoints=(65,), variable=False, family="Test Sans"):
    builder = FontBuilder(1000, isTTF=True)
    glyph_order = [".notdef"] + [f"g{codepoint}" for codepoint in codepoints]
    builder.setupGlyphOrder(glyph_order)
    builder.setupCharacterMap({codepoint: f"g{codepoint}" for codepoint in codepoints})

    glyphs = {}
    for index, name in enumerate(glyph_order):
        pen = TTGlyphPen(None)
        if index:
            pen.moveTo((50, 0))
            pen.lineTo((550, 0))
            pen.lineTo((550, 700))
            pen.lineTo((50, 700))
            pen.closePath()
        glyphs[name] = pen.glyph()
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({name: (600, 0) for name in glyph_order})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({
        "familyName": family,
        "styleName": "Regular",
        "uniqueFontIdentifier": f"{family} Regular",
        "fullName": f"{family} Regular",
        "psName": family.replace(" ", "") + "-Regular",
        "version": "Version 1.0",
        "licenseDescription": "Test fixture license",
        "licenseInfoURL": "https://example.test/license",
    })
    builder.setupOS2(
        sTypoAscender=800,
        sTypoDescender=-200,
        usWinAscent=800,
        usWinDescent=200,
        usWeightClass=400,
    )
    builder.setupPost()
    builder.setupMaxp()
    if variable:
        builder.setupFvar([("wght", 100, 400, 900, "Weight")], [])
        builder.setupGvar({name: [] for name in glyph_order})
    builder.save(path)


class CssParsingTests(unittest.TestCase):
    def test_import_nested_rule_and_extensionless_source(self):
        css = """
            @import url("theme.css") screen;
            @media screen {
              @font-face {
                font-family: "Example Sans";
                font-weight: 400;
                src: local("Example Sans"), url(font?id=1) format("woff2");
              }
            }
        """
        self.assertEqual(
            exhumer.imported_stylesheets("https://example.test/css/main.css", css),
            ["https://example.test/css/theme.css"],
        )
        self.assertEqual(
            list(exhumer.named_fonts("https://example.test/css/main.css", css)),
            [("https://example.test/css/font?id=1", "example-sans-400.woff2", "")],
        )

    def test_rel_is_parsed_as_tokens(self):
        collector = exhumer.LinkCollector()
        collector.feed(
            '<link rel="notstylesheet" href="bad.css">'
            '<link rel="preload stylesheet" href="good.css">'
            '<style>@font-face{font-family:X;src:url(x.woff2)}</style>'
        )
        self.assertEqual(collector.stylesheets, ["good.css"])
        self.assertEqual(len(collector.inline_styles), 1)


class FontPipelineTests(unittest.TestCase):
    def test_header_lookup_and_dotted_directory_extension(self):
        self.assertEqual(
            exhumer._header_value({"Content-Type": "font/woff2"}, "content-type"),
            "font/woff2",
        )
        self.assertEqual(exhumer.ext_of("https://x/assets.v1/font?id=1"), "")

    def test_download_validates_and_recovers_extension(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "fixture.ttf"
            make_font(source)
            data = source.read_bytes()
            with mock.patch.object(
                exhumer._module,
                "fetch_response",
                return_value=(data, {"Content-Type": "application/octet-stream"}, "https://x/font"),
            ):
                result = exhumer.download_all(
                    {"https://x/font": "download"},
                    {},
                    root / "out",
                    discoveries={"https://x/font": [{"url": "https://x/font", "method": "test"}]},
                )
            hash_ranges, failures, lineage, operations = result
            self.assertEqual(hash_ranges, {})
            self.assertEqual(failures, [])
            self.assertTrue((root / "out" / "download.ttf").is_file())
            self.assertIn("download.ttf", lineage)
            self.assertEqual(operations[0]["sha256"], hashlib.sha256(data).hexdigest())

    def test_download_rejects_non_font_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(
                exhumer._module,
                "fetch_response",
                return_value=(
                    b"<html>error</html>",
                    {"Content-Type": "text/html"},
                    "https://x/font.woff2",
                ),
            ):
                _, failures, _, operations = exhumer.download_all(
                    {"https://x/font.woff2": "font.woff2"}, {}, Path(temporary)
                )
            self.assertEqual(len(failures), 1)
            self.assertEqual(operations, [])
            with self.assertRaisesRegex(ValueError, "not recognizable"):
                exhumer._validated_extension(
                    "https://x/font.eot", "font.eot", {"Content-Type": "text/html"}, b"<html>"
                )

    def test_static_and_variable_subsets_merge(self):
        for variable in (False, True):
            with self.subTest(variable=variable), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                first, second = root / "first.ttf", root / "second.ttf"
                make_font(first, (65,), variable=variable)
                make_font(second, (66,), variable=variable)
                merged = exhumer.merge_font_files([first, second])
                output = root / "merged.ttf"
                merged.save(output)
                reopened = TTFont(output)
                self.assertEqual(set(reopened.getBestCmap()), {65, 66})
                if variable:
                    self.assertIn("fvar", reopened)
                    self.assertIn("HVAR", reopened)
                reopened.close()

    def test_unmanaged_output_requires_explicit_choice(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            destination = root / "output"
            destination.mkdir()
            (destination / "keep.txt").write_text("keep", encoding="utf-8")
            stage = exhumer.prepare_output(destination)
            (stage / "new.txt").write_text("new", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "unmanaged"):
                exhumer.commit_output(stage, destination)
            self.assertEqual((destination / "keep.txt").read_text(encoding="utf-8"), "keep")

    def test_refuses_workspace_as_output(self):
        with self.assertRaisesRegex(RuntimeError, "unsafe output"):
            exhumer.prepare_output(Path.cwd())

    def test_default_output_isolated_by_page_and_query(self):
        self.assertEqual(
            exhumer.default_output_dir("https://example.test/products/type"),
            Path("data/example.test/products-type"),
        )
        first = exhumer.default_output_dir("https://example.test/search?q=one")
        second = exhumer.default_output_dir("https://example.test/search?q=two")
        self.assertNotEqual(first, second)


class EndToEndTests(unittest.TestCase):
    def test_page_output_manifest_and_subset_merge(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, second = root / "first.ttf", root / "second.ttf"
            make_font(first, (65,), variable=True)
            make_font(second, (66,), variable=True)
            html = b'<link rel="stylesheet" href="/fonts.css">'
            css = b"""
                @font-face { font-family: Test Sans; font-weight: 100 900;
                  src: url(/font-a) format('truetype'); unicode-range: U+0041; }
                @font-face { font-family: Test Sans; font-weight: 100 900;
                  src: url(/font-b) format('truetype'); unicode-range: U+0042; }
            """
            base = "https://example.test"
            text_routes = {f"{base}/page": html.decode(), f"{base}/fonts.css": css.decode()}
            font_routes = {
                f"{base}/font-a": (
                    first.read_bytes(), {"Content-Type": "font/ttf"}, f"{base}/font-a"
                ),
                f"{base}/font-b": (
                    second.read_bytes(), {"Content-Type": "font/ttf"}, f"{base}/font-b"
                ),
            }
            destination = root / "result"
            with mock.patch.object(
                exhumer._module, "fetch_text", side_effect=lambda url, **_kwargs: text_routes[url]
            ), mock.patch.object(
                exhumer._module,
                "fetch_response",
                side_effect=lambda url, **_kwargs: font_routes[url],
            ):
                result = exhumer.main([f"{base}/page", "--output", str(destination)])

            self.assertEqual(result, 0)
            self.assertTrue((destination / "specimen.html").is_file())
            self.assertTrue((destination / "style.css").is_file())
            manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["summary"]["files"], 1)
            self.assertEqual(len(manifest["fonts"][0]["sources"]), 2)
            self.assertEqual(manifest["fonts"][0]["variable_axes"][0]["tag"], "wght")
            self.assertEqual(manifest["fonts"][0]["license"], "Test fixture license")
            self.assertIn("merge-subsets", {item["type"] for item in manifest["operations"]})
            final_font = next(destination.glob("*.ttf"))
            reopened = TTFont(final_font)
            self.assertEqual(set(reopened.getBestCmap()), {65, 66})
            reopened.close()

    def test_partial_download_returns_two_and_keeps_valid_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            font_path = root / "fixture.ttf"
            make_font(font_path)
            base = "https://example.test"
            text_routes = {
                base: '<link rel="stylesheet" href="/fonts.css">',
                f"{base}/fonts.css": (
                    "@font-face{font-family:X;src:url(/good) format('truetype'),"
                    "url(/missing) format('woff2')}"
                ),
            }

            def font_response(url, **_kwargs):
                if url.endswith("/missing"):
                    raise RuntimeError("HTTP 404: Not Found")
                return font_path.read_bytes(), {"Content-Type": "font/ttf"}, url

            destination = root / "result"
            with mock.patch.object(
                exhumer._module, "fetch_text", side_effect=lambda url, **_kwargs: text_routes[url]
            ), mock.patch.object(exhumer._module, "fetch_response", side_effect=font_response):
                result = exhumer.main([base, "--output", str(destination)])
            self.assertEqual(result, 2)
            manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["summary"]["files"], 1)
            self.assertEqual(manifest["summary"]["issues"], 1)

    def test_failed_run_keeps_previous_managed_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "result"
            destination.mkdir()
            original = '{"previous": true}\n'
            (destination / "manifest.json").write_text(original, encoding="utf-8")
            (destination / "previous.ttf").write_bytes(b"previous")
            base = "https://example.test"
            text_routes = {
                base: '<link rel="stylesheet" href="/fonts.css">',
                f"{base}/fonts.css": "@font-face{font-family:X;src:url(/bad.woff2)}",
            }
            with mock.patch.object(
                exhumer._module, "fetch_text", side_effect=lambda url, **_kwargs: text_routes[url]
            ), mock.patch.object(
                exhumer._module,
                "fetch_response",
                return_value=(b"not a font", {"Content-Type": "text/plain"}, f"{base}/bad.woff2"),
            ):
                result = exhumer.main([base, "--output", str(destination)])
            self.assertEqual(result, 1)
            self.assertEqual(
                (destination / "manifest.json").read_text(encoding="utf-8"), original
            )
            self.assertEqual((destination / "previous.ttf").read_bytes(), b"previous")


if __name__ == "__main__":
    unittest.main()
