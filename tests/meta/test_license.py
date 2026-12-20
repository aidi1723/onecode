import tomllib
import unittest
from hashlib import sha256
from pathlib import Path


class LicenseTests(unittest.TestCase):
    def test_project_declares_gpl_v3_only_consistently(self):
        license_text = Path("LICENSE").read_text(encoding="utf-8")
        project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
        readme = Path("README.md").read_text(encoding="utf-8")

        self.assertTrue(license_text.lstrip().startswith("GNU GENERAL PUBLIC LICENSE\n                       Version 3"))
        self.assertIn("Everyone is permitted to copy and distribute verbatim copies", license_text)
        self.assertEqual(
            sha256(Path("LICENSE").read_bytes()).hexdigest(),
            "3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986",
        )
        self.assertEqual(project["project"]["license"], "GPL-3.0-only")
        self.assertIn("GNU General Public License, Version 3", readme)
        self.assertNotIn("Apache License, Version 2.0", readme)

    def test_no_markdown_file_claims_a_conflicting_license(self):
        """A historical draft must not silently contradict the repository licence.

        The previous check only read README.md, so four files under release/ kept
        advertising Apache-2.0 while the tree is GPL-3.0-only.
        """
        offenders = []
        for path in Path(".").rglob("*.md"):
            # Hidden directories hold tool state and stale worktrees (.git,
            # .venv, .worktrees, .onecode); they are not published documentation.
            if any(part.startswith(".") and part != "." for part in path.parts[:-1]):
                continue
            if "node_modules" in path.parts or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for line in text.splitlines():
                lowered = line.lower()
                if "apache" not in lowered or "license" not in lowered:
                    continue
                # Historical narrative ("changed ... from Apache ... to GPL") is fine;
                # only a present-tense claim about this project's licence is not.
                if any(marker in lowered for marker in ("gpl", "relicens", "from apache", "superseded", "historical")):
                    continue
                offenders.append(f"{path}: {line.strip()[:120]}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
