#!/usr/bin/env python3
"""Regenerate the maintaining-projects tables and their badge images.

Requires an authenticated gh CLI and badgers-cli (cargo install badgers-cli).
Badges are written as SVG files under badges/ because GitHub strips inline
<svg> from a README; the tables link to those files.
"""

import base64
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from urllib.parse import quote

OWNER = os.environ.get("OWNER", "Delnegend")
README = Path(os.environ.get("README", "README.md"))
BADGES = Path(os.environ.get("BADGES", "badges"))
BADGERS = os.environ.get("BADGERS_CLI", "badgers-cli")
# Full address of the badges folder, for the images that switch with the GitHub theme:
# with repo-relative paths github.com showed both the dark and the light copy, while the
# full raw.githubusercontent.com addresses used by the stats images at the top of the
# README switch correctly. This repo is the profile repo (named after its owner) and its
# default branch is main.
RAW_BADGES = f"https://raw.githubusercontent.com/{OWNER}/{OWNER}/main/{BADGES.as_posix()}"
# Logos come from Simple Icons (the set shields.io draws from), pinned so a new
# release of it cannot change the badges unannounced.
LOGO_URL = "https://raw.githubusercontent.com/simple-icons/simple-icons/16.38.1/icons/{slug}.svg"
BLUE, GREY, ORANGE, RED = "005a9c", "555555", "a64000", "c62828"
COLORS = {"success": BLUE, "unknown": GREY}
# Corner radius in pixels at the badge's 20px height (shields.io's flat style uses 3).
CORNER_RADIUS = 3
# Languages shown as their mascot alone, at badge height, instead of a badge.
# Each entry is the pinned drawing and the part of its canvas the mascot fills
# (x, y, width, height in the drawing's own units), so no empty margin is kept.
# Rust gets its official single-colour logo (Rust Foundation, CC BY 4.0,
# https://creativecommons.org/licenses/by/4.0/) from rust-lang/rust-artwork; Ferris the
# crab read as too wide at badge height. The Go gopher (mascot by Renee French, drawing
# by Takuya Ueda, CC BY 3.0) comes from golang-samples/gopher-vector. Python has no
# mascot, so it gets its two-snake logo (a Python Software Foundation trademark) from
# the CPython repo. Just publishes its logo only as a PNG, so it comes from Simple Icons,
# which traces the same design.
MASCOTS = {
    "Just": (LOGO_URL.format(slug="just"), (0, 0, 24, 24)),
    "Python": (
        "https://raw.githubusercontent.com/python/cpython/a32f37ed99a37d188897b6071020007ec91cdb29/PC/icons/logo.svg",
        (0, 1, 238, 236),
    ),
    "Rust": (
        "https://raw.githubusercontent.com/rust-lang/rust-artwork/7b54b6689dc310db2f301d7bcda847f016bd447c/logo/rust-logo-single-path.svg",
        (0, 0, 27.781801, 27.781572),
    ),
    "Go": (
        "https://raw.githubusercontent.com/golang-samples/gopher-vector/9fe99fbf17b019125bf649f8a921882b54e151a6/gopher-front.svg",
        (8, 10, 201, 258),
    ),
}
BADGE_HEIGHT = 20
# Mascots are drawn this tall, centred in a badge-height canvas so they line up with the badges.
MASCOT_HEIGHT = 20
# Single-colour mascots, drawn once per GitHub theme in that theme's colour. GitHub
# shows only the copy whose address ends in #gh-<theme>-mode-only for the reader's theme.
THEMED = {language: {"dark": "#fff", "light": "#000"} for language in ("Just", "Rust")}
RENDERED: dict[str, str] = {}
START = "<!-- maintaining-projects:start -->"
END = "<!-- maintaining-projects:end -->"
GROUPS = {
    "Apps": ["artefact", "differ", "freshdesk"],
    "Services": [
        "dpi-proxy", "hath-server-container",
        "l4d2-server-container", "mikrotik-mcp-server", "rsRPC",
        "segotep-digital", "zero-g",
    ],
    "Libraries": ["axum-auth-gate"],
}
QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    primaryLanguage { name }
    issues(states: OPEN) { totalCount }
    pullRequests(states: OPEN) { totalCount }
  }
}"""


def api(endpoint, *args):
    result = subprocess.run(
        ["gh", "api", endpoint, *args], capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout)


def collect(repo):
    path = f"repos/{OWNER}/{repo}"
    details = api(path)
    counts = api("graphql", "-f", f"owner={OWNER}", "-f", f"name={repo}", "-f", f"query={QUERY}")["data"]["repository"]
    extension = "yaml" if repo == "l4d2-server-container" else "yml"
    branch = quote(details["default_branch"], safe="")

    def conclusion(workflow):
        runs = api(f"{path}/actions/workflows/{workflow}.{extension}/runs?branch={branch}&status=completed&per_page=1")["workflow_runs"]
        return (runs[0]["conclusion"] or "unknown") if runs else "unknown"

    try:
        latest = api(f"{path}/releases/latest")
        version, date = latest["tag_name"], latest["published_at"]
    except subprocess.CalledProcessError:
        tags = api(f"{path}/tags")
        version = tags[0]["name"] if tags else "-"
        date = api(f"{path}/commits/{quote(version, safe='')}")["commit"]["committer"]["date"] if tags else ""

    return {
        "repo": repo, "description": details["description"] or "-",
        "version": version, "date": date or "", "extension": extension,
        "language": counts["primaryLanguage"]["name"] if counts["primaryLanguage"] else None,
        "ci": conclusion("ci"), "release": conclusion("release"),
        "issues": counts["issues"]["totalCount"],
        "prs": counts["pullRequests"]["totalCount"],
    }


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def download_svg(url, what):
    """The SVG at url from its root element on, or None (with a warning) if unavailable."""
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            svg = response.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        print(f"warning: no {what}: {error}", file=sys.stderr)
        return None
    # Drop any XML prolog, doctype and comments an editor left in front of the root element.
    start = re.search(r"<svg\s", svg)
    if start is None:
        print(f"warning: {what} is not an SVG", file=sys.stderr)
        return None
    return svg[start.start():]


def data_uri(svg):
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def recolor(svg, fill):
    """Give a single-colour drawing (one without colours of its own) the colour fill."""
    return f'<svg fill="{fill}" ' + svg[len("<svg"):].lstrip()


@cache
def logo(language):
    """Simple Icons logo, drawn white, as a data URI, or None if there is no such logo."""
    svg = download_svg(LOGO_URL.format(slug=quote(language.lower().replace(" ", ""), safe="")), f"logo for {language}")
    return data_uri(recolor(svg, "#fff")) if svg else None


@cache
def mascot(language, fill, name):
    """The language's mascot alone as a badge-height SVG, or None if unavailable.

    fill recolours a single-colour mascot. The drawing is downloaded only when
    badges/<name> is missing or was drawn with other settings, which a fingerprint
    of them inside the file tells; delete the file to force a fresh download.
    """
    url, (x, y, width, height) = MASCOTS[language]
    stamp = f"<!-- drawn from {hashlib.sha256(repr((url, x, y, width, height, fill, MASCOT_HEIGHT, BADGE_HEIGHT)).encode()).hexdigest()[:16]} -->"
    existing = BADGES / name
    if existing.exists() and stamp in (kept := existing.read_text(encoding="utf-8")):
        return kept
    svg = download_svg(url, f"mascot for {language}")
    if svg is None:
        return None
    if fill:
        svg = recolor(svg, fill)
    # Place the whole drawing at its own size, then let the outer viewBox crop it to the mascot.
    # The drawing's size is its viewBox, or failing that its plain width and height.
    root = svg[:svg.find(">")]
    canvas = re.search(r'viewBox="([^"]+)"', root)
    plain_width = re.search(r'width="([\d.]+)"', root)
    plain_height = re.search(r'height="([\d.]+)"', root)
    if canvas:
        left, top, full_width, full_height = canvas.group(1).replace(",", " ").split()
    elif plain_width and plain_height:
        left, top, full_width, full_height = "0", "0", plain_width.group(1), plain_height.group(1)
    else:
        print(f"warning: mascot for {language} has no viewBox or size", file=sys.stderr)
        return None
    # Empty space above and below, in the drawing's units, to pad the mascot out to badge height.
    pad = height * (BADGE_HEIGHT - MASCOT_HEIGHT) / MASCOT_HEIGHT / 2
    return (
        f'<svg width="{MASCOT_HEIGHT * width / height:.1f}" height="{BADGE_HEIGHT}"'
        f' viewBox="{x} {y - pad:g} {width} {height + 2 * pad:g}"'
        ' xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" role="img">'
        f'<title>{language}</title>{stamp}'
        f'<image x="{left}" y="{top}" width="{full_width}" height="{full_height}" xlink:href="{data_uri(svg)}"/>'
        "</svg>"
    )


def label_only(svg):
    """Cut the status segment off a badge rendered with an empty status.

    badgers-cli always draws that segment, even when empty, which leaves a
    lopsided stub on the right. The segment is the last rect and the last
    stretch of the canvas, so drop it and shrink the canvas to match.
    """
    rect = re.search(r'<rect fill="[^"]*" x="([\d.]+)" width="[\d.]+" height="200" ?/>', svg)
    size = re.search(r'<svg width="[\d.]+" height="20" viewBox="0 0 [\d.]+ 200"', svg)
    if rect is None or size is None:
        raise RuntimeError("badgers-cli output changed: cannot find the status segment to remove")
    width = float(rect.group(1))
    svg = svg.replace(rect.group(0), "", 1)
    # The rounded-corner mask spans the whole canvas, so it shrinks with it.
    mask = re.search(r'(<rect rx="[\d.]+" ry="[\d.]+" width=")[\d.]+(")', svg)
    if mask:
        svg = svg.replace(mask.group(0), f"{mask.group(1)}{width:g}{mask.group(2)}", 1)
    return svg.replace(size.group(0), f'<svg width="{width / 10:g}" height="20" viewBox="0 0 {width:g} 200"', 1)


def badge(name, alt, url, *, status, label=None, color=GREY, label_color=None, icon=None,
          drop_status=False):
    """Render one badge to badges/<name> (written later) and return its markdown.

    With drop_status the badge is just its label; pass status="" for it.
    """
    args = [BADGERS, "badge", f"--status={status}", f"--color={color}", f"--corner-radius={CORNER_RADIUS}"]
    if label_color:
        args.append(f"--label-color={label_color}")
    if label:
        args.append(f"--label={label}")
    if icon:
        args.append(f"--icon={icon}")
    try:
        result = subprocess.run(args, capture_output=True, encoding="utf-8", check=True)
    except FileNotFoundError:
        raise SystemExit(f"{BADGERS} not found; install it with: cargo install badgers-cli --locked")
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{BADGERS} failed for {name}: {error.stderr.strip()}") from error
    RENDERED[name] = label_only(result.stdout) if drop_status else result.stdout
    return f"[![{alt}]({BADGES.as_posix()}/{name})]({url})"


def write_badges():
    """Write the rendered badges and delete any that are no longer wanted."""
    BADGES.mkdir(exist_ok=True)
    changed = False
    for name, svg in RENDERED.items():
        path = BADGES / name
        if not path.exists() or path.read_text(encoding="utf-8") != svg:
            path.write_text(svg, encoding="utf-8")
            changed = True
    for stale in BADGES.glob("*.svg"):
        if stale.name not in RENDERED:
            stale.unlink()
            changed = True
    return changed


def row(project):
    repo = project["repo"]
    base = f"https://github.com/{OWNER}/{repo}"
    extension = project["extension"]
    color = COLORS.get(project["release"], ORANGE)
    age = ""
    if project["date"]:
        published = datetime.fromisoformat(project["date"])
        days = int((datetime.now(UTC) - published).total_seconds() / 86400)
        age = "today" if days == 0 else f"{days}d ago"
    label = f"{project['version']} · {age}" if age else project["version"]
    badges = [badge(
        f"{repo}-release.svg", f"Release {label}: {project['release']}",
        f"{base}/actions/workflows/release.{extension}",
        label=age or "release", status=project["version"], color=color,
    )]
    language_cell = ""
    if project["language"]:
        language = project["language"]
        name = f"language-{slug(language)}.svg"
        # Each copy of the mascot to draw, as (file name, colour, theme marker): one per
        # theme for single-colour mascots, else one for both themes.
        copies: list[tuple[str, str | None, str]] = []
        if language in THEMED:
            copies = [(name.replace(".svg", f"-{theme}.svg"), fill, f"#gh-{theme}-mode-only")
                      for theme, fill in THEMED[language].items()]
        elif language in MASCOTS:
            copies = [(name, None, "")]
        drawn = [(file, marker, drawing) for file, fill, marker in copies
                 if (drawing := mascot(language, fill, file))]
        if copies and len(drawn) == len(copies):
            for file, marker, drawing in drawn:
                RENDERED[file] = drawing
                # No space between the copies: the hidden one would still leave it, off-centring the shown one.
                # Theme copies need the full address (see RAW_BADGES); the others can stay relative.
                folder = RAW_BADGES if marker else BADGES.as_posix()
                language_cell += f"[![{language}]({folder}/{file}{marker})]({base})"
        else:
            icon = logo(language)
            language_cell = badge(
                name, language, base, status=language,
                # badgers-cli needs a label or an icon; fall back to a label if the logo is missing.
                label=None if icon else "language", icon=icon,
            )
    if project["ci"] == "failure":
        # A plain red "CI": the colour says it failed, the alt text spells it out.
        badges.append(badge(
            f"{repo}-ci.svg", "CI: failure", f"{base}/actions/workflows/ci.{extension}",
            label="CI", status="", color=RED, label_color=RED, drop_status=True,
        ))
    elif project["ci"] != "success":
        badges.append(badge(
            f"{repo}-ci.svg", f"CI: {project['ci']}", f"{base}/actions/workflows/ci.{extension}",
            label="CI", status=project["ci"], color=COLORS.get(project["ci"], ORANGE),
        ))
    if project["issues"]:
        badges.append(badge(
            f"{repo}-issues.svg", "Open issues", f"{base}/issues",
            label="🐛", status=project["issues"], color=BLUE,
        ))
    if project["prs"]:
        badges.append(badge(
            f"{repo}-prs.svg", "Open pull requests", f"{base}/pulls",
            label="PRs", status=project["prs"], color=BLUE,
        ))
    return [f"[{repo}]({base})", language_cell, project["description"], " ".join(badges)]


def widest(cells):
    """Width in pixels of the widest badge image in any of the cells, or 0."""
    names = re.findall(rf"\]\((?:{re.escape(RAW_BADGES)}|{re.escape(BADGES.as_posix())})/([^)#]+)[^)]*\)", " ".join(cells))
    widths: list[float] = []
    for name in names:
        width = re.match(r'<svg width="([\d.]+)"', RENDERED[name])
        if width is None:
            raise RuntimeError(f"{name} does not start with its width")
        widths.append(float(width.group(1)))
    return max(widths, default=0)


def title(text, width):
    """A column title padded with non-breaking spaces to hold the column at least width pixels wide.

    GitHub caps images at 100% of their column, and a column with only images in it
    collapses to its title's width, squashing them. Text cannot shrink, so the padding
    keeps the column open. Bold title text at GitHub's 14px runs about 3.8-4.2px per
    space and at least two spaces' worth per letter, so both are counted low on purpose.
    """
    return text + "&nbsp;" * max(0, math.ceil(width / 3.8) - 2 * len(text))


def main():
    projects = [repo for group in GROUPS.values() for repo in group]
    with ThreadPoolExecutor(max_workers=len(projects)) as pool:
        data = dict(zip(projects, pool.map(collect, projects)))

    rows = {repo: row(data[repo]) for repo in projects}
    tables = []
    for group, repos in GROUPS.items():
        ordered = sorted(repos, key=lambda repo: (data[repo]["date"], rows[repo]), reverse=True)
        language = title("", widest(rows[repo][1] for repo in repos))
        badges = title("Badges", widest(rows[repo][3] for repo in repos))
        # The unnamed second column holds the main language, centred.
        tables.extend([f"### {group}", "", f"| Project | {language} | Description | {badges} |", "| --- | :---: | --- | --- |"])
        tables.extend(f"| {' | '.join(rows[repo])} |" for repo in ordered)
        tables.append("")

    original = README.read_text(encoding="utf-8")
    if original.count(START) != 1 or original.count(END) != 1 or original.index(START) > original.index(END):
        raise ValueError(f"Expected one ordered pair of {START} and {END} in {README}")
    before, rest = original.split(START, 1)
    _, after = rest.split(END, 1)
    updated = before + START + "\n" + "\n".join(tables) + "\n" + END + after
    badges_changed = write_badges()
    if updated == original and not badges_changed:
        print(f"{README} and {BADGES}/ are already up to date")
    else:
        README.write_text(updated, encoding="utf-8")
        print(f"{README} and {BADGES}/ updated")


if __name__ == "__main__":
    main()
