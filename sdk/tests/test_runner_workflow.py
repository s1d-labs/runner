"""runner.yml: the run page is the only copy of the worker log. The workflow does not send worker output to a pipe or a file and has
no upload-artifact step."""
import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/runner.yml"


def problems(text):
    """What in the workflow text would keep a second copy of the worker log. Plain text, so that the tests need no YAML parser."""
    text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    out = ["an upload-artifact step"] if "upload-artifact" in text else []
    # the script of each step that starts workers; other steps may use pipes and files
    scripts = [step.split("run:", 1)[1].lstrip(" |>+-") for step in re.split(r"\n +- ", text) if "runner.worker" in step]
    if not scripts:
        out.append("no step runs runner.worker: update this test")
    for script in scripts:
        rest = re.sub(r"\|\||\d*>&\d|&?\d*> ?/dev/null", "", script)   # allowed: a || b, 2>&1, > /dev/null
        out += [f"pipe or redirect in the worker step: {ln.strip()}" for ln in rest.splitlines() if re.search(r"[|>]", ln)]
    return out


def test_the_run_page_is_the_only_copy_of_the_worker_log():
    assert problems(WORKFLOW.read_text()) == []


def test_a_second_copy_is_found():
    text, worker = WORKFLOW.read_text(), "python -m runner.worker"
    assert worker in text
    for tail in ("2>&1 | tee w.log", "|& tee w.log", "| cat", "> w.log 2>&1", "&> w.log", ">> w.log", ">& w.log", "2> w.log", "> >(tee w.log)"):
        assert problems(text.replace(worker, f"{worker} {tail}")), tail
    assert problems(text.replace(worker, f"exec > w.log; {worker}"))
    assert problems(text.replace(worker, "bash worker.sh"))   # no worker step to check: not a silent pass
    assert problems(text + "      - uses: actions/upload-artifact@v4\n")


def test_harmless_forms_are_allowed():
    text, worker = WORKFLOW.read_text(), "python -m runner.worker"
    for tail in ("2>&1", "|| true", "> /dev/null", "2>/dev/null"):
        assert problems(text.replace(worker, f"{worker} {tail}")) == [], tail
