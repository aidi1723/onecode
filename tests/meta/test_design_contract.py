import unittest
from pathlib import Path


class DesignContractTests(unittest.TestCase):
    def test_design_md_covers_web_gateway_and_librechat_shell_surfaces(self):
        text = Path("DESIGN.md").read_text(encoding="utf-8")

        self.assertIn("Scope: `src/onecode/web`", text)
        self.assertIn("Web Gateway", text)
        self.assertIn("LibreChat v0.8.9", text)
        self.assertIn("shared dark terminal palette", text)
        self.assertIn("inline HTML", text)


if __name__ == "__main__":
    unittest.main()
