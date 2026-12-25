"""runner.yml: the family checkout is skipped only when GitHub clearly says that there is no public repo."""
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/runner.yml"
URL = "https://github.com/s1d-labs/fam"


def probe_script():
    step = WORKFLOW.read_text().split("        id: probe\n", 1)[1].split("\n      - ", 1)[0]
    return textwrap.dedent(step.split("run: |\n", 1)[1])


@pytest.mark.parametrize("code,stderr,skip", [
    (0, "", False),
    (128, f"fatal: could not read Username for '{URL}': terminal prompts disabled", True),      # private, or no such repo
    (128, f"remote: Repository not found.\nfatal: repository '{URL}/' not found", True),
    (128, f"fatal: unable to access '{URL}/': Could not resolve host: github.com", False),
    (128, f"fatal: unable to access '{URL}/': The requested URL returned error: 429", False),
    (128, f"fatal: unable to access '{URL}/': The requested URL returned error: 503", False),
    (124, "", False),                                                                             # timeout
])
def test_the_checkout_is_skipped_only_on_a_clear_answer(tmp_path, code, stderr, skip):
    git = tmp_path / "git"
    git.write_text(f"#!/bin/sh\ncat >&2 <<'EOF'\n{stderr}\nEOF\nexit {code}\n")
    git.chmod(0o755)
    out = tmp_path / "output"
    out.touch()
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAMILY": "fam", "GITHUB_OUTPUT": str(out)}
    # bash -e: how GitHub runs a `run:` step
    subprocess.run(["bash", "-e", "-c", probe_script()], env=env, check=True, timeout=30)
    assert out.read_text() == ("skip=true\n" if skip else "")


def test_a_skipped_or_failed_checkout_leads_to_the_hub_step():
    steps = WORKFLOW.read_text().split("        id: probe\n", 1)[1].split("\n      - ")
    probe, checkout, hub = steps[:3]
    assert "continue-on-error: true" in probe
    assert "id: famco" in checkout and "if: steps.probe.outputs.skip != 'true'" in checkout
    assert hub.startswith("name: Family code from the hub") and "if: steps.famco.outcome != 'success'" in hub
