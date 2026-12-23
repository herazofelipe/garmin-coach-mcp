"""The audit exception for CVE-2026-137940 is the only one, and it is temporary."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")


def test_only_one_ignored_vulnerability():
    assert re.findall(r"--ignore-vuln[ =](\S+)", WORKFLOW) == ["CVE-2026-137940"]


def test_server_never_uses_imagemath():
    name = "Image" + "Math"
    files = [p for p in ROOT.glob("*.py")]
    assert files
    assert [p.name for p in files if name in p.read_text(encoding="utf-8")] == [], (
        "The code uses ImageMath: remove the CVE-2026-137940 exception.")


def test_exception_goes_away_with_the_fixed_pillow():
    pin = re.search(r"^pillow==(\d+)\.(\d+)", (ROOT / "requirements.txt").read_text(), re.M)
    assert (int(pin[1]), int(pin[2])) < (13, 1), (
        "Pillow is fixed: remove --ignore-vuln CVE-2026-137940 from tests.yml and delete this test.")
