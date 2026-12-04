import re
from pathlib import Path
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
SVG_NS = "{http://www.w3.org/2000/svg}"


def test_readme_header_matches_brigade_tools_brand() -> None:
    # The wordmark has no panel, so it sits on the page background. GitHub picks the
    # light-ink file for dark themes through the <picture> source; PyPI uses the <img>.
    inks = {"brigade-wordmark.svg": "#0f1216", "brigade-wordmark-dark.svg": "#e9ecef"}
    for name, ink in inks.items():
        root = ElementTree.fromstring((ROOT / "docs" / "assets" / name).read_text(encoding="utf-8"))
        assert root.attrib["role"] == "img"
        assert root.attrib["viewBox"] == "0 0 920 200"
        assert root.attrib["width"] == "920"
        assert root.attrib["height"] == "200"
        assert root.attrib["aria-labelledby"].split() == ["title", "desc"]
        title = root.find(f"{SVG_NS}title[@id='title']")
        description = root.find(f"{SVG_NS}desc[@id='desc']")
        assert title is not None
        assert title.text == "BrigadeStack by Escoffier Labs"
        assert description is not None and description.text

        # No direct child rect: a full-size panel would stop the mark blending in.
        assert root.find(f"{SVG_NS}rect") is None
        stack_mark, lettering = root.findall(f"{SVG_NS}g")
        assert stack_mark.attrib["fill"] == ink
        assert len(stack_mark.findall(f"{SVG_NS}rect")) == 3
        labels = lettering.findall(f"{SVG_NS}text")
        assert [label.text for label in labels] == ["BrigadeStack", "by Escoffier Labs"]
        assert labels[0].attrib["fill"] == ink
        for label in labels:
            assert 0 < float(label.attrib["x"]) < 920
            assert 0 < float(label.attrib["y"]) < 200

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    # Images use absolute raw URLs on main because relative paths break on the PyPI project page.
    raw_assets = "https://raw.githubusercontent.com/escoffier-labs/brigadestack/main/docs/assets/"
    assert f'<img src="{raw_assets}brigade-wordmark.svg" alt="BrigadeStack by Escoffier Labs"' in readme
    assert f'<source media="(prefers-color-scheme: dark)" srcset="{raw_assets}brigade-wordmark-dark.svg">' in readme
    assert "Run agents anywhere. Give them a shared memory." in readme
    # The CI badge is GitHub's own, filtered to merge queue runs. The push run on main
    # is cancelled whenever another pull request merges, so a badge on it never settles.
    ci_badge = "https://github.com/escoffier-labs/brigadestack/actions/workflows/ci.yml/badge.svg?event=merge_group"
    assert readme.count(ci_badge) == 1
    # PyPI points at `brigadestack`, the package the install line uses. `brigade-cli` is the engine underneath.
    shield_urls = (
        "https://shieldcn.dev/pypi/v/brigadestack.svg?label=pypi&size=xs",
        "https://shieldcn.dev/https/raw.githubusercontent.com/escoffier-labs/brigadestack/download-metrics/downloads.json.svg?size=xs",
        "https://shieldcn.dev/badge/python-3.11+-blue.svg?logo=python&logoColor=white&size=xs",
        "https://shieldcn.dev/badge/rust-code_graph-b7410e.svg?logo=rust&logoColor=white&size=xs",
        "https://shieldcn.dev/badge/go-evidence_log-00add8.svg?logo=go&logoColor=white&size=xs",
        "https://shieldcn.dev/badge/license-MIT-4e7247.svg?size=xs",
    )
    assert readme.count("https://shieldcn.dev/") == len(shield_urls)
    for shield_url in shield_urls:
        assert readme.count(shield_url) == 1


def _svg_labels(filename: str, group_id: str | None = None) -> list[str]:
    root = ElementTree.parse(ROOT / "docs" / "assets" / filename).getroot()
    if group_id is not None:
        group = root.find(f".//{SVG_NS}g[@id='{group_id}']")
        assert group is not None
        root = group
    labels = []
    for element in root.iter(f"{SVG_NS}text"):
        label = " ".join("".join(element.itertext()).split())
        if label:
            labels.append(label)
    return labels


def test_handoff_diagram_labels_appear_in_the_walkthrough() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    how_it_works = readme.split("## How it works\n", 1)[1].split("\n## Install\n", 1)[0]
    quick_start = readme.split("## Quick start with a shared handoff\n", 1)[1].split("\n## ", 1)[0]
    walkthrough = how_it_works + quick_start
    walkthrough = re.sub(r"<!--.*?-->|<picture\b.*?</picture>", "", walkthrough, flags=re.DOTALL)
    walkthrough = re.sub(r"<(?:img|source)\b[^>]*>", "", walkthrough)
    walkthrough = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", walkthrough)
    walkthrough = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", walkthrough)
    visible = " ".join(walkthrough.replace("`", "").replace("**", "").split())

    dark_labels = _svg_labels("readme-handoff-flow.svg")
    light_labels = _svg_labels("readme-handoff-flow-light.svg")
    assert dark_labels and dark_labels == light_labels
    for label in dark_labels:
        assert label in visible, label


def test_hero_tool_labels_match_the_readme_tables() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    tools = []
    for section in ("Tools that share memory", "Worker dispatch"):
        table = readme.split(f"## {section}\n", 1)[1].split("\n## ", 1)[0]
        for row in table.splitlines():
            if row.startswith("| ") and not row.startswith(("| Tool ", "| --- ")):
                first_cell = row.split("|")[1].strip()
                tools.extend(re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", first_cell).split(", "))

    for filename in ("readme-hero.svg", "readme-hero-dark.svg"):
        assert _svg_labels(filename, group_id="tools") == tools


def test_diagram_variants_share_geometry_and_copy() -> None:
    assets = ROOT / "docs" / "assets"
    for light, dark in (
        ("readme-hero.svg", "readme-hero-dark.svg"),
        ("readme-handoff-flow-light.svg", "readme-handoff-flow.svg"),
    ):
        light_source = (assets / light).read_text(encoding="utf-8")
        dark_source = (assets / dark).read_text(encoding="utf-8")
        color = r'(?<==")#[0-9a-f]{6}(?=")'
        assert re.sub(color, "#000000", light_source) == re.sub(color, "#000000", dark_source)
