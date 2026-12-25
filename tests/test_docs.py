"""What the README and the docs promise must be true."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md")),
         *(ROOT / n for n in ("CONNECTORS.md", "CONTRIBUTING.md", "ROADMAP.md", "TROUBLESHOOTING.md", "AGENTS.md", "SECURITY.md"))]


def section(text: str, heading: str) -> str:
    return text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0].strip()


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


def test_the_readme_images_exist_have_alt_text_and_follow_the_colour_scheme():
    readme = re.sub(r"<!--.*?-->", "", (ROOT / "README.md").read_text(encoding="utf-8"), flags=re.S)
    assert "```mermaid" not in readme, "the diagram is the branded image, not Mermaid"
    for target in re.findall(r'(?:src|srcset)="(?!https?://)([^"]+)"', readme):
        assert (ROOT / target).exists(), f"the README shows {target}, which does not exist"
    for img in re.findall(r"<img [^>]*>", readme):
        assert re.search(r'alt="[^"]{2,}"', img), f"an image has no alt text: {img}"
    pictures = re.findall(r"<picture>.*?</picture>", readme, re.S)
    assert any("how-it-works-dark.png" in p and "prefers-color-scheme: dark" in p for p in pictures)


def test_the_readme_code_blocks_and_folding_sections_close():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme.count("```") % 2 == 0, "a code block is not closed"
    assert readme.count("<details>") == readme.count("</details>"), "a folding section is not closed"


def _help_commands() -> set[str]:
    """Every command `dexraflow --help` lists, such as "audit" or "connector new"."""
    from dexraflow import cli
    parser = cli._parser()
    found = set(next(a for a in parser._actions if a.dest == "command").choices)
    for line in parser.format_help().splitlines():
        m = re.match(r"\s+dexraflow ((?:[a-z][a-z-]* ?)+)", line)
        if m:
            found.add(m.group(1).strip())
    return found


def test_every_command_in_the_help_is_in_the_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = sorted(c for c in _help_commands() if f"dexraflow {c}" not in readme)
    assert missing == [], f"`dexraflow --help` lists commands the README does not mention: {missing}"


def test_planned_things_are_only_named_in_the_planned_section():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    planned = section(readme, "What is planned")
    assert "hosted version is planned" in planned.lower()
    for word in ("goal mode", "dashboard", "hosted version"):
        assert word in planned.lower(), f"the planned section should name {word}"
    rest = readme.replace(planned, "")
    found = re.findall(r"goal mode|dashboard|hosted", rest, re.I)
    assert found == [], f"the README names planned things outside 'What is planned': {found}"


def test_the_readme_lists_every_connector_with_its_real_status():
    from dexraflow import connector_kit
    readme = section((ROOT / "README.md").read_text(encoding="utf-8"), "Supported integrations")
    listed = dict(re.findall(r"^\| `(\w+)` \| [^|]+ \| (\w+) \|", readme, re.M))
    shipped = [r for r in connector_kit.all_connectors() if r["module"].startswith("dexraflow.")]     # other tests define made-up ones
    assert listed == {r["name"]: r["status"] for r in shipped}
