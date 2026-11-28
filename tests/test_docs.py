"""What the README and the docs promise must be true."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md")),
         *(ROOT / n for n in ("CONNECTORS.md", "CONTRIBUTING.md", "ROADMAP.md", "TROUBLESHOOTING.md", "AGENTS.md", "SECURITY.md"))]


def section(text: str, heading: str) -> str:
    return text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0].strip()


def test_the_readme_says_the_hosted_version_is_planned_not_that_it_exists():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert section(readme, "Hosted version") == "A hosted version is planned. Contact us for early access at dexraflow.com."


def test_no_page_claims_a_hosted_version_or_a_live_dashboard_exists():
    claim = re.compile(r"live dashboard|hosted dashboard|offers a hosted|our hosted|the hosted version (is|has|includes|comes)|"
                       r"sign up for the hosted|hosted version with|in the dashboard|open the dashboard", re.I)
    for page in PAGES:
        text = page.read_text(encoding="utf-8")
        found = [m.group(0) for m in claim.finditer(text)]
        assert found == [], f"{page.name} claims something that does not exist yet: {found}"
        for line in text.splitlines():
            if re.search(r"hosted version", line, re.I) and not line.startswith("#"):
                assert "planned" in line, f"{page.name}: {line.strip()}"


def _slug(heading: str) -> str:
    """The anchor GitHub gives a heading."""
    return re.sub(r"[^a-z0-9 -]", "", heading.strip().lower()).replace(" ", "-")


def test_every_link_in_the_readme_goes_somewhere():
    readme = re.sub(r"<!--.*?-->", "", (ROOT / "README.md").read_text(encoding="utf-8"), flags=re.S)   # a comment is not shown
    anchors = {_slug(h) for h in re.findall(r"^#{1,6} (.+)$", readme, re.M)}
    for target in re.findall(r"""(?:href="|\]\()#([\w-]+)""", readme):
        assert target in anchors, f"the README links to #{target}, which is not a heading"
    for target in re.findall(r"\]\((?!https?://|#)([^)#\s]+)", readme):
        assert (ROOT / target).exists(), f"the README links to {target}, which does not exist"


def test_every_command_in_the_readme_exists():
    from dexraflow import cli
    parser = cli._parser()
    commands = set(next(a for a in parser._actions if a.dest == "command").choices)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    named = set(re.findall(r"\bdexraflow ([a-z][a-z-]+)", readme))
    assert named - commands == set(), f"the README names commands that do not exist: {sorted(named - commands)}"
    for flag in re.findall(r"\bdexraflow [a-z-]+(?: [^`\n|]*?)?(--[a-z-]+)", readme):
        assert flag in parser.format_help() or any(flag in sub.format_help()
                                                   for sub in next(a for a in parser._actions if a.dest == "command").choices.values()), flag


def test_the_readme_diagrams_are_mermaid_blocks_that_close():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme.count("```mermaid") >= 3
    assert readme.count("```") % 2 == 0, "a code block is not closed"
    assert readme.count("<details>") == readme.count("</details>"), "a folding section is not closed"
