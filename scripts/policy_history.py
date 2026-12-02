#!/usr/bin/env python3
"""Vooly's privacy policy history: build the history page and check it.

Every published version of the privacy policy is kept word for word in
privacy/<YYYY-MM-DD>.html, listed newest first in privacy/history.json, and
shown with what changed on privacy/history/index.html, a static page with the
site's style.css and no script. This script uses the Python standard library
only.

Commands (both take --root DIR, the site's folder; default: this script's
folder's parent):

  build [--effective YYYY-MM-DD]
      With --effective, move the newest, not yet published version to that
      date: rewrite the "Effective" line of privacy/index.html, rename the
      newest archive (git mv inside a git checkout) and set the newest entry's
      date in privacy/history.json. A version whose entry has a commit is
      published, and its date never moves.
      Then always: write privacy/<date>.html as a byte copy of
      privacy/index.html (the date is index.html's effective date, which must
      be the newest entry's date) and render privacy/history/index.html.

  check
      The release-gate check. Fails (one line "policy-history: FAIL <reason>"
      per problem, exit 1) when index.html's effective date has no archived
      copy or history entry, when an archive differs from what was published,
      when the history page is stale, or when any page carries a script, an
      iframe or an external stylesheet. Prints "policy-history: ok (...)" when
      everything holds. Usage errors exit 2.

Adding a future version:
  1. Edit privacy/index.html and its "Effective D Month YYYY" line.
  2. Add the new entry first in privacy/history.json: the date, two or three
     plain lines on what changed, and "commit": null.
  3. Run `python3 scripts/policy_history.py build`, then
     `python3 scripts/policy_history.py check` (it must print ok), and commit
     everything. Once the version is merged, its entry's "commit" may be set
     to the publishing commit; from then on its date never moves.
"""

import argparse
import difflib
import html
import json
import pathlib
import re
import subprocess
import sys
from datetime import date
from html.parser import HTMLParser

PREFIX = "policy-history:"
REPO_URL = "https://github.com/vooly-app/vooly-app.github.io"
MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]
EFFECTIVE_RE = re.compile(
    r"Effective (\d{1,2}) (" + "|".join(MONTHS) + r") (\d{4})"
)
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
BLOCK_TAGS = ("h2", "p", "li")


class UsageError(Exception):
    """A wrong argument or a missing site folder: exit 2."""


class Failure(Exception):
    """A failed build step: exit 1."""


# Dates


def human_date(iso):
    """'2026-12-01' -> '1 December 2026' (English month, no leading zero)."""
    d = date.fromisoformat(iso)
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def parse_iso(text):
    if not isinstance(text, str) or not ISO_RE.match(text):
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def effective_dates(text):
    """Every 'Effective D Month YYYY' line in a page, as ISO dates (None when the date does not exist)."""
    found = []
    for match in EFFECTIVE_RE.finditer(text):
        day, month, year = match.groups()
        if day.startswith("0"):
            found.append(None)
            continue
        try:
            found.append(date(int(year), MONTHS.index(month) + 1, int(day)).isoformat())
        except ValueError:
            found.append(None)
    return found


def effective_date(path):
    """The one effective date of a page, or raise Failure."""
    found = effective_dates(path.read_text(encoding="utf-8"))
    if len(found) != 1 or found[0] is None:
        raise Failure(f"{path.name} has {len(found)} 'Effective D Month YYYY' lines, needs exactly one valid one")
    return found[0]


# The history file


def load_history(root):
    """privacy/history.json, validated; raise Failure with the reason."""
    path = root / "privacy" / "history.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Failure("privacy/history.json is missing")
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise Failure(f"privacy/history.json does not parse ({type(error).__name__})")
    if not isinstance(data, dict) or set(data) != {"versions"} or not isinstance(data["versions"], list):
        raise Failure('privacy/history.json must be {"versions": [...]}')
    versions = data["versions"]
    if not versions:
        raise Failure("privacy/history.json lists no version")
    seen = []
    for index, entry in enumerate(versions):
        where = f"privacy/history.json entry {index + 1}"
        if not isinstance(entry, dict) or set(entry) != {"date", "summary", "commit"}:
            raise Failure(f"{where} must have exactly date, summary and commit")
        iso = parse_iso(entry["date"])
        if iso is None:
            raise Failure(f"{where} has no valid YYYY-MM-DD date")
        summary = entry["summary"]
        if (not isinstance(summary, list) or not 1 <= len(summary) <= 3
                or not all(isinstance(line, str) and line.strip() for line in summary)):
            raise Failure(f"{where} ({iso}) needs 1 to 3 non-empty summary lines")
        commit = entry["commit"]
        if commit is not None and not (isinstance(commit, str) and COMMIT_RE.match(commit)):
            raise Failure(f"{where} ({iso}) commit must be null or 40 lowercase hex digits")
        if iso in seen:
            raise Failure(f"privacy/history.json lists {iso} twice")
        if seen and iso >= seen[-1]:
            raise Failure(f"privacy/history.json is not newest first ({iso} after {seen[-1]})")
        seen.append(iso)
    return versions


def write_history(root, versions):
    text = json.dumps({"versions": versions}, indent=2, ensure_ascii=False) + "\n"
    (root / "privacy" / "history.json").write_text(text, encoding="utf-8")


# Reading a policy page into text blocks


class BlockParser(HTMLParser):
    """The h2, p and li elements inside main, outside header and nav, with their inline text and links."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []  # dicts: tag, text, hrefs
        self.main = 0
        self.skip = 0
        self.current = None
        self.parts = []
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.main += 1
        elif tag in ("header", "nav"):
            self.skip += 1
        elif tag in BLOCK_TAGS and self.main and not self.skip and self.current is None:
            self.current = tag
            self.parts = []
            self.hrefs = []
        elif tag == "a" and self.current is not None:
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)

    def handle_endtag(self, tag):
        if tag == "main":
            self.main = max(0, self.main - 1)
        elif tag in ("header", "nav"):
            self.skip = max(0, self.skip - 1)
        elif tag == self.current:
            text = " ".join("".join(self.parts).split())
            self.blocks.append({"tag": tag, "text": text, "hrefs": list(self.hrefs)})
            self.current = None

    def handle_data(self, data):
        if self.current is not None:
            self.parts.append(data)


def read_blocks(path):
    parser = BlockParser()
    parser.feed(path.read_text(encoding="utf-8"))
    parser.close()
    return parser.blocks


def sections_of(blocks):
    """The h2 text each block belongs to (an h2 belongs to itself; blocks before the first h2: None)."""
    names, current = [], None
    for block in blocks:
        if block["tag"] == "h2":
            current = block["text"]
        names.append(current)
    return names


# Diffing two versions


def esc(text):
    return html.escape(text, quote=False)


def words(text):
    return text.split()


def similarity(a, b):
    """Shared words over the shorter block's words: high when one block mostly contains the other."""
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    matcher = difflib.SequenceMatcher(None, wa, wb, autojunk=False)
    shared = sum(block.size for block in matcher.get_matching_blocks())
    return shared / min(len(wa), len(wb))


def word_diff(old, new):
    """Inline HTML of new against old: removed words in del, added words in ins."""
    a = re.findall(r"\S+|\s+", old)
    b = re.findall(r"\S+|\s+", new)
    # Runs of change separated only by a space read as one change: merge them.
    merged = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        merged.append([op, i1, i2, j1, j2])
    spans = []
    for index, span in enumerate(merged):
        between = (
            span[0] == "equal" and 0 < index < len(merged) - 1
            and not "".join(a[span[1]:span[2]]).strip()
        )
        if spans and spans[-1][0] != "equal" and (span[0] != "equal" or between):
            spans[-1] = ["replace", spans[-1][1], span[2], spans[-1][3], span[4]]
        else:
            spans.append(list(span))
    out = []
    for op, i1, i2, j1, j2 in spans:
        old_text, new_text = "".join(a[i1:i2]), "".join(b[j1:j2])
        if op == "equal":
            out.append(esc(old_text))
            continue
        if old_text:
            out.append("<del>" + esc(old_text) + "</del>")
        if new_text:
            out.append("<ins>" + esc(new_text) + "</ins>")
    return "".join(out)


def pair_region(old, new):
    """Inside a replaced run of blocks: pair each old block with the most similar later new block of the same tag
    (similarity at least 0.5), in order; the rest are wholly removed or added. Yields (op, old_index, new_index)."""
    ops, j = [], 0
    for i, block in enumerate(old):
        best, best_score = None, 0.5
        for k in range(j, len(new)):
            if new[k]["tag"] != block["tag"]:
                continue
            score = similarity(block["text"], new[k]["text"])
            if score > best_score or (best is None and score >= best_score):
                best, best_score = k, score
        if best is None:
            ops.append(("delete", i, None))
            continue
        ops.extend(("insert", None, k) for k in range(j, best))
        ops.append(("replace", i, best))
        j = best + 1
    ops.extend(("insert", None, k) for k in range(j, len(new)))
    return ops


def changes(old_blocks, new_blocks):
    """(op, section, html) for every changed block, in reading order."""
    old_sections, new_sections = sections_of(old_blocks), sections_of(new_blocks)
    key = lambda block: (block["tag"], block["text"])
    matcher = difflib.SequenceMatcher(
        None, [key(b) for b in old_blocks], [key(b) for b in new_blocks], autojunk=False
    )
    result = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            continue
        for kind, i, j in pair_region(old_blocks[i1:i2], new_blocks[j1:j2]):
            if kind == "delete":
                block = old_blocks[i1 + i]
                result.append((block["tag"], old_sections[i1 + i], "<del>" + esc(block["text"]) + "</del>"))
            elif kind == "insert":
                block = new_blocks[j1 + j]
                result.append((block["tag"], new_sections[j1 + j], "<ins>" + esc(block["text"]) + "</ins>"))
            else:
                block = new_blocks[j1 + j]
                result.append(
                    (block["tag"], new_sections[j1 + j], word_diff(old_blocks[i1 + i]["text"], block["text"]))
                )
    return result


# Rendering the history page


def section_line(section):
    if section is None:
        return '<p class="muted">At the top</p>'
    return f'<p class="muted">In “{esc(section)}”</p>'


def render_change(tag, inline):
    if tag == "li":
        return f"<ul><li>{inline}</li></ul>"
    if tag == "h2":
        return f"<p><strong>{inline}</strong></p>"
    return f"<p>{inline}</p>"


def render(root, versions):
    """The history page's HTML for these versions (deterministic: no timestamps)."""
    privacy = root / "privacy"
    lines = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Vooly Privacy Policy History</title>",
        '<meta name="description" content="Every version of Vooly\'s privacy policy, newest first, with what changed.">',
        '<link rel="stylesheet" href="../../style.css">',
        "</head>",
        "<body>",
        "<main>",
        "<header>",
        '<a class="brand" href="../../index.html">VOOLY</a>',
        "<h1>Privacy policy history</h1>",
        '<p class="muted">Every version of Vooly\'s privacy policy, newest first. '
        'The <a href="../index.html">current policy</a> is the one in effect.</p>',
        "</header>",
    ]
    for index, entry in enumerate(versions):
        iso = entry["date"]
        heading = human_date(iso) + (" (current)" if index == 0 else "")
        if entry["commit"]:
            commit_url = f"{REPO_URL}/commit/{entry['commit']}"
        else:
            commit_url = f"{REPO_URL}/commits/main/privacy/{iso}.html"
        lines.append("")
        lines.append(f"<h2>{esc(heading)}</h2>")
        lines.extend(f"<p>{esc(line.strip())}</p>" for line in entry["summary"])
        lines.append(
            f'<p class="muted"><a href="../{iso}.html">Full text</a> · '
            f'<a href="{html.escape(commit_url)}">Commit on GitHub</a></p>'
        )
        lines.append("<p><strong>What changed</strong></p>")
        if index == len(versions) - 1:
            lines.append("<p>First published version.</p>")
            continue
        older = versions[index + 1]["date"]
        found = changes(read_blocks(privacy / f"{older}.html"), read_blocks(privacy / f"{iso}.html"))
        if not found:
            lines.append("<p>No change in the text.</p>")
        last_section = object()
        for tag, section, inline in found:
            if section != last_section:
                lines.append(section_line(section))
                last_section = section
            lines.append(f'<div class="change">{render_change(tag, inline)}</div>')
    lines += [
        "",
        "<nav>",
        '<a href="../../index.html">Vooly</a>',
        '<a href="../index.html">Privacy Policy</a>',
        '<a href="../../support/index.html">Support</a>',
        "</nav>",
        "</main>",
        "</body>",
        "</html>",
        "",
    ]
    return "\n".join(lines)


# Git


def git(root, *args):
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    except OSError:
        return None


def is_checkout(root):
    result = git(root, "rev-parse", "--show-toplevel")
    if result is None or result.returncode != 0:
        return False
    top = result.stdout.decode("utf-8", "replace").strip()
    return pathlib.Path(top).resolve() == root.resolve()


def is_tracked(root, relative):
    result = git(root, "ls-files", "--error-unmatch", relative)
    return result is not None and result.returncode == 0


# Commands


def move_effective(root, versions, new_iso):
    newest = versions[0]
    if newest["commit"]:
        raise Failure(
            f"the newest version ({newest['date']}) is published (commit {newest['commit'][:7]}); its date never moves"
        )
    if len(versions) > 1 and new_iso <= versions[1]["date"]:
        raise Failure(f"{new_iso} is not after the previous version ({versions[1]['date']})")
    old_iso = newest["date"]
    old_path = root / "privacy" / f"{old_iso}.html"
    new_path = root / "privacy" / f"{new_iso}.html"
    if new_iso != old_iso and new_path.exists():
        raise Failure(f"privacy/{new_iso}.html already exists")
    index = root / "privacy" / "index.html"
    text = index.read_text(encoding="utf-8")
    if len(effective_dates(text)) != 1:
        raise Failure("privacy/index.html needs exactly one 'Effective D Month YYYY' line")
    text = EFFECTIVE_RE.sub("Effective " + human_date(new_iso), text, count=1)
    index.write_text(text, encoding="utf-8")
    if new_iso != old_iso:
        if old_path.exists():
            old_rel, new_rel = f"privacy/{old_iso}.html", f"privacy/{new_iso}.html"
            if is_checkout(root) and is_tracked(root, old_rel):
                result = git(root, "mv", old_rel, new_rel)
                if result is None or result.returncode != 0:
                    raise Failure(f"git mv {old_rel} {new_rel} failed")
            else:
                old_path.rename(new_path)
    newest["date"] = new_iso
    write_history(root, versions)


def build(root, effective):
    versions = load_history(root)
    if effective is not None:
        move_effective(root, versions, effective)
    index = root / "privacy" / "index.html"
    iso = effective_date(index)
    if versions[0]["date"] != iso:
        raise Failure(f"add an entry for {iso} to privacy/history.json first")
    (root / "privacy" / f"{iso}.html").write_bytes(index.read_bytes())
    for entry in versions:
        if not (root / "privacy" / f"{entry['date']}.html").is_file():
            raise Failure(f"privacy/{entry['date']}.html is missing")
    page = root / "privacy" / "history" / "index.html"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(render(root, versions), encoding="utf-8")
    print(f"{PREFIX} built ({len(versions)} versions, effective {iso})")


SCRIPT_RE = re.compile(r"<script\b", re.IGNORECASE)
IFRAME_RE = re.compile(r"<iframe\b", re.IGNORECASE)
LINK_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)


def external_stylesheet(text):
    for tag in LINK_RE.findall(text):
        if re.search(r"stylesheet", tag, re.IGNORECASE) and re.search(
            r"href\s*=\s*[\"']?\s*(https?:|//)", tag, re.IGNORECASE
        ):
            return True
    return False


def check(root):
    failures, notes = [], []
    privacy = root / "privacy"
    index = privacy / "index.html"

    # (a) one parseable effective line
    iso = None
    if not index.is_file():
        failures.append("privacy/index.html is missing")
    else:
        try:
            iso = effective_date(index)
        except Failure as error:
            failures.append(str(error))

    # (b) the history file
    versions = None
    try:
        versions = load_history(root)
    except Failure as error:
        failures.append(str(error))

    archives_ok = False
    if versions is not None:
        # (c) the newest entry is the effective date
        if iso is not None and versions[0]["date"] != iso:
            failures.append(
                f"privacy/index.html is effective {iso}, but the newest history entry is {versions[0]['date']}: "
                f"add an entry for {iso} to privacy/history.json and run build"
            )
        # (d) every archive exists and states its own date; the newest equals index.html
        archives_ok = True
        for entry in versions:
            archive = privacy / f"{entry['date']}.html"
            if not archive.is_file():
                failures.append(f"privacy/{entry['date']}.html is missing (no archived copy)")
                archives_ok = False
                continue
            try:
                stated = effective_date(archive)
            except Failure as error:
                failures.append(str(error))
                continue
            if stated != entry["date"]:
                failures.append(f"privacy/{entry['date']}.html says it is effective {stated}")
        newest = privacy / f"{versions[0]['date']}.html"
        if newest.is_file() and index.is_file() and newest.read_bytes() != index.read_bytes():
            failures.append(f"privacy/{versions[0]['date']}.html differs from privacy/index.html (run build)")
        # (e) archives equal what their commit published
        checkout = is_checkout(root)
        for entry in versions:
            commit = entry["commit"]
            archive = privacy / f"{entry['date']}.html"
            if not commit or not archive.is_file():
                continue
            has_commit = checkout and git(root, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0
            if not has_commit:
                notes.append(f"{PREFIX} note: commit {commit[:7]} not here; word-for-word check skipped")
                continue
            published = git(root, "show", f"{commit}:privacy/index.html")
            if published is None or published.returncode != 0:
                failures.append(f"commit {commit[:7]} has no privacy/index.html")
            elif published.stdout != archive.read_bytes():
                failures.append(
                    f"privacy/{entry['date']}.html is not word for word the policy of commit {commit[:7]}"
                )
        # (f) the history page is current
        page = privacy / "history" / "index.html"
        if archives_ok:
            if not page.is_file():
                failures.append("privacy/history/index.html is missing (run build)")
            elif page.read_text(encoding="utf-8") != render(root, versions):
                failures.append("privacy/history/index.html is stale (run build)")

    # (g) no script, iframe or external stylesheet on any page
    for path in sorted(root.rglob("*.html")):
        if ".git" in path.relative_to(root).parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        relative = path.relative_to(root).as_posix()
        if SCRIPT_RE.search(text):
            failures.append(f"{relative} contains a script element")
        if IFRAME_RE.search(text):
            failures.append(f"{relative} contains an iframe")
        if external_stylesheet(text):
            failures.append(f"{relative} links an external stylesheet")

    # (h) the policy links its history
    if index.is_file():
        section, linked = None, False
        for block in read_blocks(index):
            if block["tag"] == "h2":
                section = block["text"]
            elif section == "Changes to this policy" and "history/index.html" in block["hrefs"]:
                linked = True
        if not linked:
            failures.append("the 'Changes to this policy' section of privacy/index.html does not link history/index.html")

    for line in notes:
        print(line)
    if failures:
        for reason in failures:
            print(f"{PREFIX} FAIL {reason}")
        return 1
    print(f"{PREFIX} ok ({len(versions)} versions, effective {iso})")
    return 0


def main(argv):
    default_root = pathlib.Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Build and check Vooly's privacy policy history.")
    sub = parser.add_subparsers(dest="command", required=True)
    build_parser = sub.add_parser("build", help="write the archive of the current policy and the history page")
    build_parser.add_argument("--root", default=str(default_root), help="the site's folder")
    build_parser.add_argument("--effective", metavar="YYYY-MM-DD", help="move the unpublished newest version to this date")
    check_parser = sub.add_parser("check", help="the release-gate check")
    check_parser.add_argument("--root", default=str(default_root), help="the site's folder")
    args = parser.parse_args(argv)
    try:
        root = pathlib.Path(args.root)
        if not (root / "privacy").is_dir():
            raise UsageError(f"{root} has no privacy folder")
        if args.command == "check":
            return check(root)
        effective = None
        if args.effective is not None:
            effective = parse_iso(args.effective)
            if effective is None:
                raise UsageError("--effective needs a valid YYYY-MM-DD date")
        build(root, effective)
        return 0
    except UsageError as error:
        print(f"{PREFIX} usage: {error}", file=sys.stderr)
        return 2
    except Failure as error:
        print(f"{PREFIX} FAIL {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
