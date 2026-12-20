from pathlib import Path
import unittest


_FORBIDDEN_HOME_MARKERS = (
    "onecode-linux-" + "test",
    "work" + "buddy-exam",
)
_FORBIDDEN_MACHINE_MARKERS = (
    "/Vol" + "umes/",
    "Mac" + "SSD",
    "\u9879\u76ee\u5f00\u53d1",
)


class SourceHygieneTests(unittest.TestCase):
    def test_scripts_do_not_hardcode_external_home_workdirs(self) -> None:
        scripts_dir = Path("scripts")
        for script_path in sorted(scripts_dir.glob("*.py")):
            text = script_path.read_text(encoding="utf-8")
            for marker in _FORBIDDEN_HOME_MARKERS:
                self.assertNotIn(marker, text, f"{script_path} hardcodes external home workdir")

    def test_tracked_scripts_do_not_hardcode_personal_machine_paths(self) -> None:
        guards = (
            (Path("scripts"), "*.py"),
            (Path("scripts"), "*.sh"),
            (Path("benchmarks"), "*.py"),
            (Path("benchmarks"), "*.sh"),
        )
        for base_dir, pattern in guards:
            if not base_dir.is_dir():
                continue
            for script_path in sorted(base_dir.glob(pattern)):
                text = script_path.read_text(encoding="utf-8")
                for marker in _FORBIDDEN_MACHINE_MARKERS:
                    self.assertNotIn(marker, text, f"{script_path} hardcodes a personal machine path")


if __name__ == "__main__":
    unittest.main()
