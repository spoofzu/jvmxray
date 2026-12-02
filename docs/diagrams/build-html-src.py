"""Prepare HTML sources for docs/quick-start.md and docs/architecture.md.

Usage: python3 docs/diagrams/build-html-src.py <out-dir>
Then run Otto's Document tool on <out-dir>/quick-start.md and <out-dir>/architecture.md
(style technical) with outputs docs/quick-start.html and docs/architecture.html.

What it changes in the copies (the .md files are left alone):
- Each ```mermaid block becomes a ```plantuml block from this folder, in document order
  (the startup sequence is split in two so it stays legible at page width).
  skinparam lines are dropped so Document draws the diagrams in Otto's look.
- The chart PNG and its collapsed source in quick-start.md become the ```chart block itself,
  so Document draws it in the page's theme.
- Links between the two docs point at the .html files.
"""
import pathlib
import re
import sys

here = pathlib.Path(__file__).resolve().parent
docs = here.parent
out = pathlib.Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)

# Mermaid blocks in architecture.md, in order -> PlantUML files that replace them.
ARCH_DIAGRAMS = [
    ["architecture-overview.puml"],
    ["architecture-startup-1.puml", "architecture-startup-2.puml"],
    ["architecture-classloaders.puml"],
    ["architecture-event-flow.puml"],
    ["architecture-sensor-classes.puml"],
]


# Layout skinparams that keep long sequence messages wrapped; all other skinparams
# (colors, fonts) are dropped.
KEEP_SKINPARAMS = ("maxmessagesize", "participantpadding", "sequencemessagealign")


def plantuml_block(name):
    lines, depth = [], 0
    for line in (here / name).read_text().splitlines():
        s = line.strip()
        if depth:  # inside a "skinparam x {" block
            depth += s.count("{") - s.count("}")
            continue
        if s.startswith("skinparam"):
            if s.split()[1].lower() in KEEP_SKINPARAMS:
                lines.append(line)
            else:
                depth = s.count("{") - s.count("}")
            continue
        lines.append(line)
    return "```plantuml\n" + "\n".join(lines) + "\n```\n"


def fix_links(text):
    return re.sub(r"\]\((quick-start|architecture)\.md(#[^)]*)?\)",
                  lambda m: f"]({m.group(1)}.html{m.group(2) or ''})", text)


arch = (docs / "architecture.md").read_text()
blocks = re.findall(r"```mermaid\n.*?```\n", arch, flags=re.S)
if len(blocks) != len(ARCH_DIAGRAMS):
    sys.exit(f"architecture.md has {len(blocks)} mermaid blocks, expected {len(ARCH_DIAGRAMS)}: update ARCH_DIAGRAMS")
it = iter(ARCH_DIAGRAMS)
arch = re.sub(r"```mermaid\n.*?```\n",
              lambda m: "\n".join(plantuml_block(n) for n in next(it)), arch, flags=re.S)
(out / "architecture.md").write_text(fix_links(arch))

qs = (docs / "quick-start.md").read_text()
qs, n = re.subn(r'<img src="images/quick-start-event-volume\.png"[^>]*>\s*<details><summary>Chart source</summary>\s*(```chart\n.*?```)\s*</details>\n',
                lambda m: m.group(1) + "\n", qs, flags=re.S)
if n != 1:
    sys.exit("quick-start.md: chart image and source block not found")
(out / "quick-start.md").write_text(fix_links(qs))
print("wrote", out / "architecture.md", "and", out / "quick-start.md")
