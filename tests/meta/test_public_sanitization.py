"""Guard the public release tree against legacy domain terms and private metadata.

Forbidden tokens are assembled from escapes/fragments so this guard file itself
contains zero raw matches.
"""
from __future__ import annotations

from pathlib import Path
import re
import unittest


_SKIP_PARTS = {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "build", "dist"}
_SKIP_SUFFIXES = {".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".whl", ".zip", ".tar", ".gz"}

_META_ZH = (
    "\u6613\u7ecf",
    "\u516b\u5366",
    "\u7d2b\u5fae",
    "\u7d2b\u8587",
    "\u4e94\u884c",
    "\u5e72\u652f",
    "\u547d\u76d8",
    "\u4e00\u5b57\u8bc0",
    "\u5947\u95e8",
    "\u6cb3\u56fe",
    "\u6d1b\u4e66",
    "\u5366\u8c61",
    "\u723b",
    "\u592a\u6781",
    "\u5bab\u4f4d",
    "\u5929\u5e72",
    "\u5730\u652f",
    "\u7384\u5b66",
    "\u9053\u5bb6",
    "\u9634\u9633",
    "\u56db\u5316",
    "\u5316\u7984",
    "\u5316\u6743",
    "\u5316\u79d1",
    "\u5316\u5fcc",
    "\u6740\u7834\u72fc",
    "\u6885\u82b1",
    "\u751f\u514b",
    "\u4f0f\u7fb2",
    "\u6587\u738b",
    "\u4eac\u623f",
    "\u7eb3\u7532",
    "\u6c14\u6570",
    "\u5927\u884d",
    "\u957f\u751f",
    "\u6597\u541b",
    "\u4e09\u65b9\u56db\u6b63",
    "\u65e2\u6d4e",
    "\u672a\u6d4e",
    "\u5927\u755c",
    "\u4e7e\u7eb2",
    "\u706b\u516d\u5c40",
    "\u9640\u7f57",
    "\u6c34\u751f\u6728",
    "\u683c\u5c40\u7834\u683c",
    "\u79d1\u661f\u89e3\u5fcc",
    "\u6765\u56e0\u5bab",
    "\u4e94\u76f8",
)
_META_EN = (
    "ic" + "hing",
    "i-" + "ching",
    "zi" + "wei",
    "hexa" + "gram",
    "yizi" + "jue",
    "wu" + "xing",
    "gan" + "zhi",
    "qi_" + "shu",
    "qi" + "shu",
    "ba" + "gua",
    "tai" + "ji",
    "pal" + "ace",
    "yin_" + "yang",
    "yin" + "yang",
    "si" + "hua",
    "dou" + "jun",
    "he" + "tu",
    "luo" + "shu",
    "na" + "tal_" + "chart",
    "tri" + "gram",
    "sheng" + "ke",
    "cuo_" + "zong",
    "hu_" + "bian",
    "fu" + "xi",
    "king_" + "wen",
    "mei" + "hua",
    "da" + "yan",
    "da_" + "yan",
    "jing_" + "fang",
    "liu" + "zhu",
    "chang" + "sheng",
    "yang_" + "overload",
    "fire_" + "boundary",
    "network_" + "water",
    "mountain_" + "contains",
    "syn" + "astry",
    "tri" + "adic",
    "tuo_" + "luo",
    "hua_" + "ji",
    "hua_" + "ke",
    "hua_" + "lu",
    "hua_" + "quan",
    "jie_" + "shen",
    "sui" + "po",
    "shen_" + "branch",
    "san_" + "fang",
    "liu" + "he",
    "sym" + "bolic_telemetry",
    "p6-" + "delivery",
    "qing" + "_yang",
    "hyper" + "_yang",
    "pure" + "_yang",
    "pure" + "_yin",
    "yin" + "_excess",
    "yang" + "_excess",
    "huo" + "_ling",
    "di" + "_kong",
    "jie" + "kong",
    "da" + "_hao",
    "tian" + "_zhai",
    "na" + "jia",
    "shi" + "_pi",
    "ten" + "_gods",
    "five" + "_elements",
    "qi" + "_flow",
    "qi" + "_conduction",
    "an" + "he",
    "san_he" + "_harmony",
    "star" + "_brightness",
    "bur" + "eau",
    "astro" + "log",
    "na" + "tal",
    "qian_" + "gang",
    "classical_" + "jiji",
    "zhi_" + "gua",
)
_PRIVACY_TOKENS = (
    "/Vol" + "umes/",
    "Mac" + "SSD",
    "/Users/" + "ai" + "di",
    "\u9879\u76ee\u5f00\u53d1",
    "ai" + "di1723",
    "ai" + "di@",
    "37613" + "6583",
    "@qq" + ".com",
    "happy" + "coding",
    "work" + "buddy",
)

_META_RE = re.compile(
    "|".join([*(re.escape(t) for t in (*_META_ZH, *_META_EN)), r"\b" + "ming_" + r"branch\b"]),
    re.IGNORECASE,
)
_PRIVACY_RE = re.compile(
    "|".join([*(re.escape(t) for t in _PRIVACY_TOKENS), r"sk-[A-Za-z0-9]{10,}"]),
    re.IGNORECASE,
)


class PublicSanitizationTests(unittest.TestCase):
    def test_repo_contains_zero_legacy_domain_or_privacy_tokens(self) -> None:
        root = Path(__file__).resolve().parents[2]
        offenders: list[str] = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if any(part in _SKIP_PARTS or part.endswith(".egg-info") for part in rel.parts):
                continue
            if path.suffix.lower() in _SKIP_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            m1 = _META_RE.findall(text)
            m2 = _PRIVACY_RE.findall(text)
            if m1 or m2:
                offenders.append(f"{rel.as_posix()}: meta={sorted(set(m1))} priv={sorted(set(m2))}")
        self.assertEqual(offenders, [], "Unexpected legacy/privacy hits:\n" + "\n".join(offenders[:30]))


if __name__ == "__main__":
    unittest.main()
