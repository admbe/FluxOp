"""The inline theme bootstrap in frontend/index.html, the CSP that allows it, and theme.ts must agree.

A stale hash does not fail the build: the browser silently refuses the script and every page paints the wrong theme
until React mounts. The boot script and theme.ts also have to pick the same default variant, or the page flashes
one variant and then switches.
"""
import base64
import hashlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8").replace("\r\n", "\n")


def _inline_script() -> str:
    match = re.search(r"<script>(.*?)</script>", _read("frontend", "index.html"), re.S)
    if match is None:
        raise AssertionError("frontend/index.html has no inline script")
    return match.group(1)


class ThemeBootstrapTests(unittest.TestCase):
    def test_csp_hash_matches_the_inline_theme_script(self):
        digest = hashlib.sha256(_inline_script().encode("utf-8")).digest()
        expected = "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"
        self.assertIn(expected, _read("api", "main.py"))

    def test_boot_script_and_theme_share_the_default_and_version(self):
        script = _inline_script()
        theme = _read("frontend", "src", "theme.ts")
        self.assertIn('export const DEFAULT_VARIANT: ThemeVariant = "slit-scan";', theme)
        self.assertIn('root.dataset.variant = "slit-scan";', script)
        version = re.search(r'const THEME_VERSION = "(\d+)";', theme)
        self.assertIsNotNone(version)
        self.assertIn(f'localStorage.getItem("flux-theme-version") === "{version.group(1)}"', script)
        self.assertIn('const THEME_VERSION_KEY = "flux-theme-version";', theme)

    def test_light_stays_the_default_theme(self):
        self.assertIn('saved === "dark" ? "dark" : "light"', _inline_script())
        self.assertIn('return saved === "dark" ? "dark" : "light";', _read("frontend", "src", "theme.ts"))

    def test_vibe_code_is_retired(self):
        sources = [ROOT / "frontend" / "index.html", *(ROOT / "frontend" / "src").rglob("*")]
        leftovers = [
            str(path.relative_to(ROOT))
            for path in sources
            if path.is_file()
            and path.suffix in {".html", ".ts", ".tsx", ".css"}
            and "vibe-code" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(leftovers, [])

    def test_wordmark_has_no_subtitle(self):
        logo = _read("frontend", "src", "components", "Logo.tsx")
        self.assertNotIn("logo-subtitle", logo)
        self.assertNotIn("Cloud intelligence", logo)
        self.assertEqual(logo.count('<span className="logo-name">FLUX</span>'), 2)


if __name__ == "__main__":
    unittest.main()
