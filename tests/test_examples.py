"""The runnable examples in examples/ work and print what their READMEs say."""
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(path: str) -> dict:
    return runpy.run_path(str(ROOT / path), run_name="example")         # not "__main__": nothing runs on load


def test_synthetic_failures_finds_the_four_supported_failure_modes_read_only():
    example = load("examples/synthetic-failures/run.py")
    out = []
    report = example["detect"](out.append)
    found = sorted((w["email"], w["check"]) for w in report["would"])
    assert found == [("alex.example@example.com", "form_no_contact"), ("blake.sample@example.com", "no_owner"),
                     ("casey.placeholder@example.com", "no_reply_remind"), ("devon.demo@example.com", "no_reply_escalate"),
                     ("devon.demo@example.com", "no_reply_remind")]
    assert report["acted"] == [] and out[-1] == "CRM writes made: 0."
    assert "Not reported: emery.test@example.com (answered in time)." in out
    readme = (ROOT / "examples/synthetic-failures/README.md").read_text(encoding="utf-8")
    assert "\n".join(out) in readme, "the README's expected output is not what the script prints"


def test_the_custom_check_runs_next_to_the_built_in_checks():
    example = load("examples/custom-check/stale_lead.py")
    out = []
    report = example["run"](out.append)
    assert [(w["check"], w["email"]) for w in report["would"]][-1] == ("stale_lead", "old.lead@example.com")
    assert not any(w["email"] == "fresh.lead@example.com" for w in report["would"]) and report["acted"] == []
    readme = (ROOT / "examples/custom-check/README.md").read_text(encoding="utf-8")
    assert "\n".join(out) in readme, "the README's expected output is not what the script prints"


def test_the_readme_first_check_output_is_what_check_prints_on_the_demo_requests():
    example = load("examples/synthetic-failures/run.py")
    out = []
    assert example["check"](out.append) == 5                            # reliability failures detected
    text = "\n".join(out)
    assert "GTM-001" in text and "Read-only: nothing was changed in the CRM" in text
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert text in readme, "the README's first-check output is not what `dexraflow check` prints"
