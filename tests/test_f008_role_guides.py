"""Role bundles must work independently, with only the caller's own tools."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

from strathive.remote.access import Principal, ROLES, TOOLS

ROOT = Path(__file__).resolve().parents[1]
BUNDLES = {"assistant": "assistant", "manager": "strategy", "manager-openclaw": "strategy", "advisor": "advisor"}


@pytest.mark.parametrize("bundle,role", BUNDLES.items())
def test_review_guide_uses_the_roles_tools(bundle, role):
    skill = ROOT / "skills" / f"strathive-{bundle}"
    pages = [skill / "references/inputs.md"]
    if role == "strategy":
        pages.extend([skill / "references/mcp.md", skill / "references/manager.md"])
    else:
        pages.append(skill / "references" / ("ledger.md" if role == "assistant" else "advisory.md"))
    guide = "\n".join(page.read_text() for page in pages)
    named = set(re.findall(r"`([a-z_]+)(?=[`(.])", guide)) & TOOLS
    assert named <= Principal(bundle, frozenset(ROLES[role])).tools
    assert {"performance_period", "position_cycles", "position_history", "review_query"} <= named
    global_actions = {"review_save", "performance_compare", "strategy_monitoring_configure",
                      "assessment_record", "tenure_record", "benchmark_record"}
    assert global_actions & named == (global_actions if role == "assistant" else set())
    assert ("advisory_review_save" in named) == (role == "advisor")
    if role == "strategy":
        assert set(re.findall(r'instruction_transition\(action="(\w+)"', guide)) == {"cancel"}
    assert 'performance_period(view="summary")' in guide
    assert 'position_cycles(view="summary")' in guide
    assert "review_visualization" not in guide and "service_record" not in guide


def test_review_script_is_standalone_and_only_shipped_to_reviewers(tmp_path):
    source = (ROOT / "scripts/skills/review.py").read_bytes()
    for bundle in BUNDLES:
        skill = ROOT / "skills" / f"strathive-{bundle}"
        assert (skill / "scripts/review.py").read_bytes() == source
        assert "python3 scripts/review.py --help" in (skill / "references/inputs.md").read_text()
    for bundle in ("instruction", "data-agent", "admin"):
        assert not (ROOT / "skills" / f"strathive-{bundle}/scripts/review.py").exists()
    script = tmp_path / "review.py"
    script.write_bytes(source)
    result = subprocess.run([sys.executable, "-I", str(script), "--help"], cwd=tmp_path,
                            capture_output=True, text=True, check=True)
    assert "hold" in result.stdout and "price" in result.stdout
