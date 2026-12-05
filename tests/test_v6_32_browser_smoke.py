"""V6-32 — the shape of the browser acceptance smoke suite.

The Playwright suite itself lives in ``tests/browser/``: its own npm package
with its own pinned ``@playwright/test`` and its own committed lockfile, so
the frontend's build and lint contract (``frontend/package.json``,
``frontend/package-lock.json``) stays untouched and ``npm ci`` there keeps
working.

This module pins that package's *shape* the way ``tests/test_widget_bootstrap.py``
pins the widget's bootstrap: the pinned dependency, the committed lockfile, the
two viewport projects, the environment-sourced URLs, the disposable-database
guard in the runner, and the journeys the specs cover.

The pins are file-based and always run. The one check that actually executes
the browser package skips when Node or the installed package is missing, so
the Python suite stays green on a machine without Playwright — the convention
``tests/test_widget_markdown.py`` uses for its node-absent case.
"""

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BROWSER_DIR = ROOT / "tests" / "browser"
PACKAGE_JSON = BROWSER_DIR / "package.json"
LOCKFILE = BROWSER_DIR / "package-lock.json"
CONFIG = BROWSER_DIR / "playwright.config.ts"
SPECS_DIR = BROWSER_DIR / "specs"
SUPPORT_DIR = BROWSER_DIR / "support"
RUNNER = ROOT / "scripts" / "v6_32" / "run_browser_smoke.py"
README = ROOT / "scripts" / "v6_32" / "README.md"
FRONTEND_PACKAGE = ROOT / "frontend" / "package.json"
FRONTEND_LOCKFILE = ROOT / "frontend" / "package-lock.json"

#: An exact version: no ``^``, ``~``, ``>=`` or a range.
EXACT_VERSION = re.compile(r"^\d+\.\d+\.\d+$")

#: The journeys V6-32 asks for, and the marker each spec file carries.
JOURNEYS = [
    ("public landing page", "public-shell.spec.ts", "/pricing"),
    ("register", "auth.spec.ts", "/register"),
    ("sign in", "auth.spec.ts", "/login"),
    ("protected route and deep link", "auth.spec.ts", "/app/websites"),
    ("hosted chat page", "chat-widget.spec.ts", "/chat/"),
    ("embeddable widget", "chat-widget.spec.ts", "widget.js"),
    ("settings", "console.spec.ts", "/app/settings"),
    ("platform role separation", "console.spec.ts", "/platform"),
    ("keyboard navigation", "keyboard.spec.ts", "keyboard navigation"),
]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class BrowserPackageShapeTests(unittest.TestCase):
    """The browser package is pinned, separate and complete."""

    def test_the_browser_package_pins_playwright_to_an_exact_version(self):
        self.assertTrue(PACKAGE_JSON.is_file(), f"missing {PACKAGE_JSON}")
        package = json.loads(read(PACKAGE_JSON))
        version = (package.get("devDependencies") or {}).get("@playwright/test")
        self.assertIsNotNone(
            version, "@playwright/test must be a devDependency of the browser package"
        )
        self.assertRegex(
            version,
            EXACT_VERSION,
            "@playwright/test must be pinned to an exact version, not a range",
        )
        self.assertTrue(package.get("private"), "the browser package must stay private")

    def test_the_lockfile_is_committed_and_pins_the_same_version(self):
        self.assertTrue(LOCKFILE.is_file(), f"missing {LOCKFILE}")
        lock = json.loads(read(LOCKFILE))
        self.assertGreaterEqual(lock.get("lockfileVersion", 0), 2)
        package = json.loads(read(PACKAGE_JSON))
        pinned = package["devDependencies"]["@playwright/test"]
        entry = (lock.get("packages") or {}).get("node_modules/@playwright/test")
        self.assertIsNotNone(entry, "the lockfile does not contain @playwright/test")
        self.assertEqual(entry.get("version"), pinned)
        self.assertTrue(
            entry.get("integrity"),
            "the lockfile entry must carry an integrity hash",
        )

    def test_the_frontend_package_is_untouched(self):
        """The SPA's build contract must not carry the browser dependency."""
        frontend = read(FRONTEND_PACKAGE)
        self.assertNotIn("@playwright/test", frontend)
        self.assertNotIn("playwright", frontend)
        lock = read(FRONTEND_LOCKFILE)
        self.assertNotIn("@playwright/test", lock)
        self.assertNotIn("node_modules/playwright", lock)

    def test_the_config_defines_a_desktop_and_a_mobile_project(self):
        config = read(CONFIG)
        self.assertIn("1440", config)
        self.assertIn("900", config)
        self.assertIn("390", config)
        self.assertIn("844", config)
        self.assertIn("desktop", config)
        self.assertIn("mobile", config)

    def test_the_config_reads_its_urls_from_the_environment(self):
        config = read(CONFIG)
        self.assertIn("process.env.BASE_URL", config)
        self.assertIn("process.env.API_URL", config)
        # A hardcoded origin would make the suite point at one deployment.
        self.assertNotRegex(config, r"https?://(localhost|127\.0\.0\.1)(:\d+)?")

    def test_the_config_is_deterministic(self):
        config = read(CONFIG)
        self.assertRegex(config, r"retries:\s*0")
        self.assertRegex(config, r"workers:\s*1")

    def test_the_runner_guards_the_database_name(self):
        runner = read(RUNNER)
        self.assertIn("db_guard", runner)
        self.assertIn("require_disposable", runner)
        self.assertIn("v6_browser_", runner)
        # The guard must run before the script connects to anything.
        self.assertLess(
            runner.index("require_disposable"),
            runner.index("db_guard.create_database"),
            "the name guard must run before the database is created",
        )
        self.assertIn("db_guard.drop_database", runner)

    def test_the_runner_migrates_builds_serves_and_runs_the_suite(self):
        runner = read(RUNNER)
        self.assertIn("alembic", runner)
        self.assertIn("upgrade", runner)
        self.assertIn("head", runner)
        self.assertIn("uvicorn", runner)
        self.assertIn("VITE_BACKEND_URL", runner)
        self.assertIn("preview", runner)
        self.assertIn("playwright", runner)

    def test_the_runner_needs_no_provider_credential(self):
        """The suite is provider-free: no key, no Stripe, no SMTP."""
        runner = read(RUNNER)
        self.assertIn('"OPENAI_API_KEY": ""', runner)
        self.assertNotIn("STRIPE_SECRET_KEY", runner)
        self.assertNotIn("MAIL_PASSWORD", runner)
        self.assertIn('"PLATFORM_CONSOLE_ENABLED": "false"', runner)

    def test_the_specs_cover_every_journey(self):
        for label, filename, marker in JOURNEYS:
            with self.subTest(journey=label):
                path = SPECS_DIR / filename
                self.assertTrue(path.is_file(), f"missing spec {path}")
                self.assertIn(
                    marker,
                    read(path),
                    f"{filename} does not cover the {label} journey",
                )

    def test_the_suite_blocks_requests_to_the_public_internet(self):
        fixtures = read(SUPPORT_DIR / "fixtures.ts")
        self.assertIn("ALLOWED_ORIGINS", fixtures)
        self.assertIn("blockedbyclient", fixtures)

    def test_the_readme_says_how_to_run_it(self):
        self.assertTrue(README.is_file(), f"missing {README}")
        readme = read(README)
        self.assertIn("run_browser_smoke.py", readme)
        self.assertIn("npm ci", readme)
        self.assertIn("PostgreSQL", readme)


class BrowserSuiteExecutesTests(unittest.TestCase):
    """The suite loads and lists itself — skipped without Node or Playwright."""

    def test_playwright_lists_every_spec_in_both_projects(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; cannot run the browser package")
        if not (BROWSER_DIR / "node_modules").is_dir():
            self.skipTest(
                "the browser package is not installed; run `npm ci` in tests/browser"
            )

        result = subprocess.run(
            ["npx", "playwright", "test", "--list"],
            capture_output=True,
            text=True,
            cwd=BROWSER_DIR,
            timeout=180,
            # The URLs are only read while the config loads; nothing is started.
            env={
                **os.environ,
                "BASE_URL": "http://127.0.0.1:1",
                "API_URL": "http://127.0.0.1:2",
            },
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        for label, filename, _ in JOURNEYS:
            with self.subTest(journey=label):
                self.assertIn(filename, output)
        self.assertIn("desktop-chromium", output)
        self.assertIn("mobile-chromium", output)


if __name__ == "__main__":
    unittest.main()
