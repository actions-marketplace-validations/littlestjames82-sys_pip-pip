#!/usr/bin/env python3
"""PIP - the Performance Improvement Plan for programmers.

Every AI tool reviews your code. PIP reviews *you*.

PIP reads a developer's own git history (locally, read-only, nothing is
uploaded anywhere) and issues a formal, manager-style performance review
with evidence: commit-message quality, late-night and Friday-afternoon
habits, reverts, fix chains, TODOs left to grow old, and "temporary" hacks
that quietly became permanent.

Pure Python standard library. No dependencies, no accounts, no network.

    pip install on-a-pip
    on-a-pip                  # review the top author of the repo in cwd
    on-a-pip ~/some/repo --md review.md --html card.html
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

__version__ = "1.7.0"

# --------------------------------------------------------------------------
# git collection (read-only)
# --------------------------------------------------------------------------

RS = "\x1e"  # record separator
FS = "\x1f"  # field separator


def _git(repo: str, args: list[str], check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", repo] + args,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check and proc.returncode != 0:
        raise PipError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


class PipError(Exception):
    pass


_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def is_clone_target(arg: str) -> bool:
    """True when the positional argument names a remote repo, not a local path:
    a URL (https/git@/ssh/file) or a GitHub shorthand like 'psf/requests'
    that does not exist locally."""
    if arg.startswith(("https://", "http://", "git@", "ssh://", "git://", "file://")):
        return True
    if os.path.isdir(arg):
        return False
    return bool(_SHORTHAND_RE.match(arg)) and not arg.startswith(".")


def expand_clone_url(arg: str) -> str:
    if _SHORTHAND_RE.match(arg) and "://" not in arg and not arg.startswith(("git@", "file:")):
        return f"https://github.com/{arg.removesuffix('.git')}.git"
    return arg


def clone_label(url: str) -> str:
    name = url.rstrip("/").removesuffix(".git")
    # Normalize Windows separators so file://C:\path\repo labels as "repo".
    name = name.replace("\\", "/").split("/")[-1].split(":")[-1]
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name) or "repo"


def clone_repo(url: str, shallow: int | None = None) -> tuple[str, str]:
    """Clone into a fresh temp dir. Returns (repo_path, temp_root)."""
    root = tempfile.mkdtemp(prefix="on-a-pip-")
    dest = os.path.join(root, clone_label(url))
    cmd = ["git", "clone", "--quiet"]
    if shallow:
        cmd += ["--depth", str(shallow)]
    cmd += [url, dest]
    print(f"Cloning {url} ...", file=sys.stderr)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        shutil.rmtree(root, ignore_errors=True)
        raise PipError(
            "could not clone that repository. If it is private or does not exist, "
            "clone it yourself and pass the local folder instead.")
    return dest, root


@dataclass
class Commit:
    sha: str
    author: str
    email: str
    when: datetime          # author date, tz-aware (commit's own offset)
    subject: str
    body: str
    added: int = 0
    deleted: int = 0
    files: int = 0
    parents: int = 1
    paths: tuple = ()


@dataclass
class Marker:
    kind: str               # TODO / FIXME / HACK / TEMP ...
    path: str
    line: int
    text: str
    born: date | None       # date the line was introduced (blame), if known


def _parse_iso(text: str) -> datetime:
    """Parse git's %aI output on any supported Python. Modern git emits a
    'Z' suffix for UTC, which datetime.fromisoformat only accepts from
    Python 3.11; normalize it, and tolerate colon-less offsets too."""
    t = text.strip()
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(t)
    except ValueError:
        m = re.search(r"([+-]\d{2})(\d{2})$", t)
        if m:
            return datetime.fromisoformat(t[:m.start()] + f"{m.group(1)}:{m.group(2)}")
        raise


def collect_commits(repo: str, max_commits: int, branch: str | None = None,
                    path: str | None = None) -> list[Commit]:
    fmt = FS.join(["%H", "%P", "%aN", "%aE", "%aI", "%s", "%b"]) + RS
    args = ["log", "--use-mailmap", f"--max-count={max_commits}", f"--format={fmt}"]
    if branch:
        ok = _git(repo, ["rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"],
                  check=False).strip()
        if not ok:
            raise PipError(f"branch '{branch}' was not found in this repository")
        args.append(branch)
    if path:
        args += ["--", path]
    out = _git(repo, args)
    commits: list[Commit] = []
    for rec in out.split(RS):
        rec = rec.strip("\n")
        if not rec.strip():
            continue
        parts = rec.split(FS)
        if len(parts) < 7:
            continue
        sha, parents, author, email, iso, subject, body = (
            parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], FS.join(parts[6:]))
        try:
            when = _parse_iso(iso)
        except ValueError:
            continue
        commits.append(Commit(sha=sha, author=author, email=email, when=when,
                              subject=subject.strip(), body=body.strip(),
                              parents=len(parents.split()) if parents.strip() else 0))
    return commits


GENERATED_BASENAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml",
                       "Cargo.lock", "poetry.lock", "Pipfile.lock",
                       "composer.lock", "Gemfile.lock", "go.sum", "bun.lockb",
                       "flake.lock", "packages.lock.json"}
GENERATED_SUFFIXES = (".min.js", ".min.css")


def _is_generated(fname: str) -> bool:
    base = fname.rsplit("/", 1)[-1]
    return base in GENERATED_BASENAMES or base.endswith(GENERATED_SUFFIXES)


NUMSTAT_HARD_CAP = 5000


def collect_numstat(repo: str, shas: set[str], cap: int = NUMSTAT_HARD_CAP,
                    branch: str | None = None, path: str | None = None,
                    exclude_generated: bool = True):
    """Return (per-commit stats, per-file totals).

    Per-commit: sha -> (added, deleted, files).
    Per-file: path -> (added, deleted, commits_touched).
    Capped for very large histories.
    """
    log_args = ["log", f"--max-count={cap}", "--numstat", "--format=%H"]
    if branch:
        log_args.append(branch)
    if path:
        log_args += ["--", path]
    out = _git(repo, log_args)
    stats: dict[str, tuple[int, int, int]] = {}
    files: dict[str, tuple[int, int, int]] = {}
    paths: dict[str, list[str]] = {}
    current: str | None = None
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if re.fullmatch(r"[0-9a-f]{40}", line):
            current = line
            if current in shas:
                stats.setdefault(current, (0, 0, 0))
                paths.setdefault(current, [])
            continue
        if current is None or current not in shas:
            continue
        parts = line.split("\t")
        if len(parts) >= 3:
            fname = parts[2]
            if " => " in fname:
                fname = fname.split(" => ")[-1].strip("{}")
            if exclude_generated and _is_generated(fname):
                continue
            a, d = parts[0], parts[1]
            added = int(a) if a.isdigit() else 0
            deleted = int(d) if d.isdigit() else 0
            pa, pd, pf = stats[current]
            stats[current] = (pa + added, pd + deleted, pf + 1)
            paths[current].append(fname)
            fa, fd, fc = files.get(fname, (0, 0, 0))
            files[fname] = (fa + added, fd + deleted, fc + 1)
    return stats, files, paths


def numstat_walk_cap(collected: list[Commit], kept: list[Commit],
                     hard_cap: int = NUMSTAT_HARD_CAP) -> int:
    """How deep the numstat walk must go to cover the commits being graded.

    `collected` is the list collect_commits returned, in walk order
    (newest first); `kept` is the filtered subset a review actually
    grades. collect_numstat only records entries for commits in its
    sha set, so a walk that reaches the deepest kept commit returns
    exactly the numbers the full walk returns: everything deeper, and
    everything outside the kept set, is skipped on read anyway. The
    cap never exceeds the historical hard cap, so a full-history
    review weighs exactly what it always weighed. A small slack
    covers records collect_commits could not parse, which still
    occupy slots in the walk.
    """
    if not kept:
        return hard_cap
    positions = {c.sha: i for i, c in enumerate(collected)}
    deepest = max(positions.get(c.sha, len(collected) - 1) for c in kept)
    return min(hard_cap, deepest + 1 + 16)


def collect_numstat_windowed(repo: str, collected: list[Commit],
                             kept: list[Commit], **kwargs):
    """collect_numstat with the walk capped at the graded window.

    Falls back to the full historical walk if the capped walk somehow
    missed a graded commit, so the numbers can never narrow by
    accident.
    """
    shas = {c.sha for c in kept}
    cap = numstat_walk_cap(collected, kept)
    stats, files, paths = collect_numstat(repo, shas, cap=cap, **kwargs)
    if cap < NUMSTAT_HARD_CAP and any(c.sha not in stats for c in kept):
        stats, files, paths = collect_numstat(repo, shas, **kwargs)
    return stats, files, paths


MARKER_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX|TEMPORARY|TEMP|WORKAROUND)\b[:\s]?(.*)", re.IGNORECASE)
TEMP_RE = re.compile(r"\b(temp|temporary|hack|workaround|for now|quick fix)\b", re.IGNORECASE)


def collect_markers(repo: str, cap: int = 300, blame_cap: int = 80) -> list[Marker]:
    out = _git(repo, ["grep", "-n", "-I", "-i", "-E",
                      r"TODO|FIXME|HACK|XXX|TEMPORARY|WORKAROUND",
                      "--", "."], check=False)
    markers: list[Marker] = []
    for line in out.splitlines():
        # path:line:content
        m = re.match(r"(.+?):(\d+):(.*)$", line)
        if not m:
            continue
        path, lno, content = m.group(1), int(m.group(2)), m.group(3).strip()
        km = MARKER_RE.search(content)
        if not km:
            continue
        kind = km.group(1).upper()
        if kind in ("TEMP",):
            kind = "TEMPORARY"
        markers.append(Marker(kind=kind, path=path, line=lno,
                              text=content[:140], born=None))
        if len(markers) >= cap:
            break
    # Age the oldest-looking markers first: blame a bounded sample. When the
    # repo carries a .git-blame-ignore-revs file, honor it, so mass-reformat
    # commits stop owning the lines they only swept through.
    ignore_revs = os.path.join(repo, ".git-blame-ignore-revs")
    blame_extra = (["--ignore-revs-file", ignore_revs]
                   if os.path.isfile(ignore_revs) else [])
    for mk in markers[:blame_cap]:
        bout = _git(repo, ["blame", "-L", f"{mk.line},{mk.line}", "--porcelain"]
                    + blame_extra + ["--", mk.path], check=False)
        dm = re.search(r"^author-time (\d+)$", bout, re.MULTILINE)
        if dm:
            mk.born = datetime.fromtimestamp(int(dm.group(1)), tz=timezone.utc).date()
    return markers


# --------------------------------------------------------------------------
# analysis
# --------------------------------------------------------------------------

VAGUE_WORDS = {
    "stuff", "wip", "fix", "fixes", "fixed", "fixing", "misc", "changes",
    "change", "update", "updates", "updated", "asdf", "tmp", "temp", "test",
    "testing", "work", "working", "more", "minor", "small", "quick", "oops",
    "ugh", "idk", "whatever", "things", "code", "commit", "save", "checkpoint",
    "progress", "done", "final", "finalfix", "realfix", "actualfix", "ok",
    "yes", "no", "a", "aa", "aaa", ".", "..", "...", "lol", "pls", "please",
}
FIX_RE = re.compile(r"^(fix|fixes|fixed|fixup|hotfix|bugfix)\b", re.IGNORECASE)
REVERT_RE = re.compile(r"^revert\b", re.IGNORECASE)
WIP_RE = re.compile(r"\bwip\b|work in progress", re.IGNORECASE)


def _is_vague(subject: str) -> bool:
    s = subject.strip().lower()
    if len(s) < 8:
        return True
    words = re.findall(r"[a-z0-9]+", s)
    if not words:
        return True
    meaningful = [w for w in words if w not in VAGUE_WORDS]
    return len(meaningful) == 0 or (len(words) <= 2 and len(meaningful) <= 1 and len(s) < 16)


def grade_letter(score: float) -> str:
    if score >= 88:
        return "A"
    if score >= 74:
        return "B"
    if score >= 58:
        return "C"
    if score >= 42:
        return "D"
    return "F"


@dataclass
class Category:
    name: str
    score: float
    evidence: list[str] = field(default_factory=list)
    praise: str = ""
    concern: str = ""

    @property
    def letter(self) -> str:
        return grade_letter(self.score)


@dataclass
class Review:
    repo_name: str
    author: str
    review_date: date
    span_start: date
    span_end: date
    total_commits: int
    categories: list[Category]
    highlights: dict[str, object]
    awards: list[tuple[str, str]] = field(default_factory=list)
    persona: str = "corporate"
    authorship: "Authorship | None" = None
    excluded_author_commits: int = 0
    excluded_path_commits: int = 0

    @property
    def overall_score(self) -> float:
        return sum(c.score for c in self.categories) / max(1, len(self.categories))

    @property
    def overall_letter(self) -> str:
        return grade_letter(self.overall_score)


VERDICTS = {
    "A": "Exceeds expectations. Management is as surprised as you are.",
    "B": "Meets and often exceeds expectations. Keep doing most of this.",
    "C": "Meets some expectations. There is a conversation to be had.",
    "D": "Partially meets expectations. This plan exists for a reason.",
    "F": "Does not yet meet expectations. The plan below is not optional.",
}

PERSONAS: dict[str, dict[str, object]] = {
    "corporate": {
        "label": "Corporate",
        "verdicts": VERDICTS,
        "plan_intro": "The following actions address the lowest-scoring areas. "
                      "Progress will be assessed by re-running this review, which is to say, "
                      "by the record itself.",
        "signoff": "By continuing to commit, the employee acknowledges receipt of this plan. "
                   "Appeals may be filed by improving the record.",
    },
    "brutal": {
        "label": "Startup CTO",
        "verdicts": {
            "A": "Fine. Genuinely fine. Do not let it go to your head.",
            "B": "Good. Not great. You know the difference, which is the good part.",
            "C": "This is the part where a nicer manager would lie to you.",
            "D": "I have seen interns. I have seen scripts. I have seen this before, from both.",
            "F": "We are not doing a feelings meeting. We are doing this plan.",
        },
        "plan_intro": "No workshops. No journaling. Fix these, in this order, starting today.",
        "signoff": "Acknowledged or not, the record keeps receipts. So do I.",
    },
    "supportive": {
        "label": "Supportive Lead",
        "verdicts": {
            "A": "Wonderful work. Truly. Let us make sure everyone sees it.",
            "B": "Strong, steady work with real bright spots. Proud of this trajectory.",
            "C": "There is a good developer in this record, and some habits worth untangling together.",
            "D": "A rough stretch is not a verdict on you. It is a map of where support goes first.",
            "F": "We start where we are, and where we are is: lots of room, and a plan that fits in 30 days.",
        },
        "plan_intro": "Small, kind, concrete steps, aimed at the areas with the most room to grow. "
                      "None of this requires becoming a different person.",
        "signoff": "Thank you for the work in this record, including the messy parts. Especially those.",
    },
    "passive": {
        "label": "Passive-Aggressive Middle Manager",
        "verdicts": {
            "A": "Great. So we CAN do it. Interesting. Noted for the other 51 weeks.",
            "B": "Lovely. Mostly. We will circle back on the rest, per my last several reviews.",
            "C": "Per my last email, and the one before that, and the one before that.",
            "D": "No rush. It is only the roadmap. And the release. And the team blocked on you.",
            "F": "Wow. Okay. Lots to discuss. I have cleared my calendar. And yours.",
        },
        "plan_intro": "Just a few tiny suggestions. Again. For the third time. With feeling.",
        "signoff": "No need to reply. Your commit history already did.",
    },
    "pirate": {
        "label": "Pirate Captain",
        "verdicts": {
            "A": "A legend's logbook. The crew tells stories about these commits in port.",
            "B": "Fine sailing. The charts be readable and the ship mostly dry.",
            "C": "Ye be takin' on water in places, but the hull holds. Bail and mend.",
            "D": "This logbook reads like a mutiny written in shorthand. We be talkin'.",
            "F": "Even the parrot stopped repeatin' yer commit messages. To the plank of improvement with ye.",
        },
        "plan_intro": "Here be the chart to better waters. Follow it fer thirty days, or feed the fishes yer excuses.",
        "signoff": "Signed in rum and salt water. The sea keeps the record, and so do I.",
    },
    "noir": {
        "label": "Noir Detective",
        "verdicts": {
            "A": "The record was clean. Too clean, I almost said. Then I read it twice. It held up.",
            "B": "A solid record in a city of flimsy ones. A few smudges on the glass, nothing more.",
            "C": "The commits told a story. Half of it was missing, and the other half was in a hurry.",
            "D": "I've seen this file before. Different name, same 2am timestamps, same one-word confessions.",
            "F": "The record didn't just have gaps. It had alibis, and none of them checked out.",
        },
        "plan_intro": "Thirty days. Four leads worth following. Work them in order and don't skip the boring ones; the boring ones are where the truth hides.",
        "signoff": "Case stays open until the record improves. It always improves, or it always closes. Your move.",
    },
}


def fetch_org_repos(user: str, limit: int = 10, include_forks: bool = False,
                    _opener=None) -> list[tuple[str, str]]:
    """Public repos for a GitHub user/org via the API: (name, clone_url),
    most recently pushed first, forks and archived repos skipped by default."""
    import urllib.error
    import urllib.request
    url = f"https://api.github.com/users/{user}/repos?per_page=100&sort=pushed&type=owner"
    req = urllib.request.Request(url, headers={"User-Agent": "on-a-pip",
                                                "Accept": "application/vnd.github+json"})
    opener = _opener or urllib.request.urlopen
    try:
        with opener(req) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise PipError(f"GitHub user '{user}' was not found")
        if e.code == 403:
            raise PipError("the GitHub API rate limit was reached. The org will still be there later.")
        raise PipError(f"the GitHub API returned {e.code} for user '{user}'")
    except (urllib.error.URLError, ValueError) as e:
        raise PipError(f"could not reach the GitHub API: {e}")
    repos: list[tuple[str, str]] = []
    for r in data if isinstance(data, list) else []:
        if r.get("fork") and not include_forks:
            continue
        if r.get("archived"):
            continue
        repos.append((str(r["name"]), str(r["clone_url"])))
        if len(repos) >= limit:
            break
    return repos


def _clone(url: str, dest: str, shallow: int | None = None) -> None:
    cmd = ["git", "clone", "--quiet"]
    if shallow:
        cmd += ["--depth", str(shallow)]
    cmd += [url, dest]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise PipError(f"clone failed for {url}")


def render_org(rows: list[tuple[str, Review]], user: str) -> str:
    lines = ["", f"  PIP ORG BOARD  -  github.com/{user}  ({len(rows)} repositories)",
             "  " + "-" * 62,
             f"  {'#':<3} {'Repository':<22} {'Top author':<22} {'Grade':<6} {'Score':<7} Commits"]
    for i, (name, r) in enumerate(rows, 1):
        lines.append(f"  {i:<3} {name[:21]:<22} {r.author[:21]:<22} {r.overall_letter:<6} "
                     f"{r.overall_score:<7.1f} {r.total_commits}")
    lines.append("  " + "-" * 62)
    mvp = rows[0][1]
    prolific = max(rows, key=lambda kv: kv[1].total_commits)[1]
    lines.append(f"  Org MVP: {mvp.author} ({mvp.overall_letter}, {mvp.overall_score:.0f}/100). "
                 f"Most prolific: {prolific.author} ({prolific.total_commits} commits on their top repo).")
    lines.append("")
    return "\n".join(lines)


def _run_org(args) -> int:
    persona = args.persona or "corporate"
    try:
        repos = fetch_org_repos(args.org, limit=args.org_limit,
                                include_forks=args.include_forks)
    except PipError as e:
        print(f"on-a-pip: {e}", file=sys.stderr)
        return 2
    if not repos:
        print(f"on-a-pip: no public repositories found for '{args.org}'", file=sys.stderr)
        return 2
    rows: list[tuple[str, Review]] = []
    tmp_root = tempfile.mkdtemp(prefix="on-a-pip-org-")
    try:
        for i, (name, url) in enumerate(repos, 1):
            print(f"on-a-pip: reviewing {name} ({i} of {len(repos)})...",
                  file=sys.stderr)
            dest = os.path.join(tmp_root, name)
            try:
                _clone(url, dest, shallow=args.shallow)
                commits = collect_commits(dest, args.max_commits)
                if not commits:
                    continue
                collected = commits
                commits, excl_a = filter_excluded_authors(
                    commits, split_flag_values(getattr(args, "exclude_author", None)))
                if not commits:
                    continue
                stats, file_totals, paths_by_sha = collect_numstat_windowed(
                    dest, collected, commits)
                for c in commits:
                    if c.sha in stats:
                        c.added, c.deleted, c.files = stats[c.sha]
                    c.paths = tuple(paths_by_sha.get(c.sha, ()))
                commits, excl_p = filter_excluded_paths(
                    commits, split_flag_values(getattr(args, "exclude_path", None)))
                if not commits:
                    continue
                if excl_p:
                    stats, file_totals, paths_by_sha = collect_numstat_windowed(
                        dest, collected, commits)
                    for c in commits:
                        if c.sha in stats:
                            c.added, c.deleted, c.files = stats[c.sha]
                        c.paths = tuple(paths_by_sha.get(c.sha, ()))
                markers = collect_markers(dest)
                review = analyze(dest, commits, markers, None, date.today(),
                                 file_totals=file_totals, persona=persona)
                review.excluded_author_commits = excl_a
                review.excluded_path_commits = excl_p
                rows.append((name, review))
            except PipError:
                continue
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    if not rows:
        print(f"on-a-pip: none of {args.org}'s repositories could be reviewed", file=sys.stderr)
        return 2
    rows.sort(key=lambda kv: -kv[1].overall_score)
    if args.json:
        print(json.dumps({"org": args.org,
                          "repos": [{"repo": name, **review_to_json(r)} for name, r in rows]},
                         indent=2, default=str))
    elif args.csv:
        print(boards_to_csv(rows, with_repo=True), end="")
    else:
        print(render_org(rows, args.org))
    return 0


def load_persona_file(path: str) -> str:
    """Load a custom persona pack (JSON) and register it in PERSONAS.

    Format: {"name": "pirate", "label": "Pirate Captain",
             "verdicts": {"A": "...", ...}, "plan_intro": "...", "signoff": "..."}
    Only "name" is required; anything missing falls back to Corporate wording.
    Returns the persona key to use."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError:
        raise PipError(f"persona file not found: {path}")
    except ValueError:
        raise PipError(f"persona file is not valid JSON: {path}")
    if not isinstance(data, dict) or not data.get("name"):
        raise PipError("persona file needs at least a \"name\" field")
    key = re.sub(r"[^a-z0-9-]+", "-", str(data["name"]).lower()).strip("-") or "custom"
    verdicts = dict(VERDICTS)
    provided = data.get("verdicts")
    if isinstance(provided, dict):
        for grade in ("A", "B", "C", "D", "F"):
            if isinstance(provided.get(grade), str) and provided[grade].strip():
                verdicts[grade] = provided[grade]
    base = PERSONAS["corporate"]
    PERSONAS[key] = {
        "label": str(data.get("label") or data["name"]),
        "verdicts": verdicts,
        "plan_intro": str(data.get("plan_intro") or base["plan_intro"]),
        "signoff": str(data.get("signoff") or base["signoff"]),
    }
    return key


def verdict_for(review: "Review") -> str:
    persona = PERSONAS.get(review.persona, PERSONAS["corporate"])
    return persona["verdicts"][review.overall_letter]  # type: ignore[index]


SWEAR_RE = re.compile(r"\b(damn|hell|shit|fuck|fucking|crap|wtf|bullshit)\b", re.IGNORECASE)


def scope_commits(commits: list[Commit], days: int | None) -> list[Commit]:
    """Keep only commits within `days` of the most recent commit (the anchor),
    so old repositories can be reviewed for a recent period."""
    if not days or not commits:
        return commits
    anchor = max(c.when for c in commits)
    cutoff = anchor - timedelta(days=days)
    return [c for c in commits if c.when >= cutoff]


def split_flag_values(values) -> list[str]:
    """Flatten a repeatable comma-friendly flag: each occurrence may carry
    several comma-separated values."""
    out: list[str] = []
    for v in values or []:
        out.extend(p.strip() for p in str(v).split(",") if p.strip())
    return out


def _author_is_excluded(c: Commit, patterns: list[str]) -> bool:
    name = (c.author or "").lower()
    email = (c.email or "").lower()
    return any(p.lower() in name or p.lower() in email for p in patterns)


def filter_excluded_authors(commits: list[Commit],
                            patterns: list[str]) -> tuple[list[Commit], int]:
    """Drop commits whose author name or email contains any pattern
    (case-insensitive, the same matching --author uses). Returns
    (kept, dropped_count)."""
    if not patterns:
        return commits, 0
    kept = [c for c in commits if not _author_is_excluded(c, patterns)]
    return kept, len(commits) - len(kept)


def _path_is_excluded(path: str, patterns: list[str]) -> bool:
    import fnmatch
    path = path.replace(os.sep, "/")
    for pat in patterns:
        p = pat.replace(os.sep, "/")
        if path == p or path.startswith(p.rstrip("/") + "/") \
                or fnmatch.fnmatch(path, p):
            return True
    return False


def filter_excluded_paths(commits: list[Commit],
                          patterns: list[str]) -> tuple[list[Commit], int]:
    """Drop commits that touched only excluded paths (a path prefix or a
    glob). A commit with no recorded paths, a merge for instance, is never
    dropped: the record does not show it living in the excluded area.
    Returns (kept, dropped_count)."""
    if not patterns:
        return commits, 0
    kept: list[Commit] = []
    dropped = 0
    for c in commits:
        if c.paths and all(_path_is_excluded(p, patterns) for p in c.paths):
            dropped += 1
        else:
            kept.append(c)
    return kept, dropped


def exclusion_note(review: "Review") -> str:
    """The one-line accounting of what --exclude-author / --exclude-path
    left out, or an empty string when nothing was excluded."""
    parts = []
    if review.excluded_author_commits:
        parts.append(f"{review.excluded_author_commits} commits excluded "
                     "by --exclude-author")
    if review.excluded_path_commits:
        parts.append(f"{review.excluded_path_commits} commits excluded "
                     "by --exclude-path")
    return "; ".join(parts)


def analyze(repo: str, commits_in: list[Commit], markers: list[Marker],
            author_filter: str | None, today: date,
            file_totals: dict[str, tuple[int, int, int]] | None = None,
            persona: str = "corporate", include_bots: bool = False,
            tz=None, author_key: str | None = None) -> Review:
    # Pick the employee: explicit filter, else the most prolific identity.
    # Identities group by email: one person under two names is one employee.
    if tz is not None:
        from dataclasses import replace as _replace
        commits_in = [_replace(c, when=c.when.astimezone(tz)) for c in commits_in]
    groups = _author_groups(commits_in, include_bots=include_bots)
    if author_key is not None:
        exact = [(a, cs) for a, cs, k in groups if k == author_key]
        if not exact:
            raise PipError("that author identity is no longer in the record")
        author, commits = exact[0]
        sel_key = author_key
    elif author_filter:
        f = author_filter.lower()
        matches = [(a, cs, k) for a, cs, k in groups
                   if f in a.lower() or any(f in (c.email or "").lower() for c in cs)]
        if not matches:
            raise PipError(f"no commits found for author matching '{author_filter}'")
        author, commits, sel_key = max(matches, key=lambda kv: len(kv[1]))
    else:
        author, commits, sel_key = max(groups, key=lambda kv: len(kv[1]))
    commits = sorted(commits, key=lambda c: c.when)
    total = len(commits)
    if total == 0:
        raise PipError("no commits to review")

    subjects = [c.subject for c in commits]
    vague = [s for s in subjects if _is_vague(s)]
    with_body = sum(1 for c in commits if len(c.body) >= 3)
    avg_len = sum(len(s) for s in subjects) / total
    night = [c for c in commits if c.when.hour >= 22 or c.when.hour < 5]
    friday_late = [c for c in commits if c.when.weekday() == 4 and c.when.hour >= 16]
    reverts = [c for c in commits if REVERT_RE.match(c.subject)]
    fixes = [c for c in commits if FIX_RE.match(c.subject)]
    wips = [c for c in commits if WIP_RE.search(c.subject)]
    active_days = sorted({c.when.date() for c in commits})
    span_days = max(1, (active_days[-1] - active_days[0]).days + 1)
    # longest streak / gap
    streak = longest = 1
    gap = longest_gap = 0
    for prev, cur in zip(active_days, active_days[1:]):
        d = (cur - prev).days
        if d == 1:
            streak += 1
        else:
            longest = max(longest, streak)
            streak = 1
            gap = d - 1
            longest_gap = max(longest_gap, gap)
    longest = max(longest, streak)

    # --- Communication -------------------------------------------------
    vague_ratio = len(vague) / total
    body_ratio = with_body / total
    comm_score = 100 - vague_ratio * 110 - (18 if avg_len < 14 else 0) + body_ratio * 10
    comm = Category("Communication", max(0.0, min(100.0, comm_score)))
    comm.evidence.append(
        f"{len(vague)} of {total} commit messages ({vague_ratio:.0%}) say almost nothing "
        f"(average message length: {avg_len:.0f} characters).")
    if vague:
        examples = ", ".join(f'"{v}"' for v in vague[:3])
        comm.evidence.append(f"Entered into the record: {examples}.")
    comm.evidence.append(f"{with_body} of {total} commits ({body_ratio:.0%}) include any explanation beyond the subject line.")
    comm.concern = "Commit messages are the only explanation future maintainers get."
    comm.praise = "When you write a real message, it tends to be a genuinely useful one."

    # --- Reliability ----------------------------------------------------
    night_ratio = len(night) / total
    revert_ratio = len(reverts) / total
    fix_ratio = len(fixes) / total
    rel_score = 100 - night_ratio * 45 - revert_ratio * 160 - fix_ratio * 35
    rel = Category("Reliability", max(0.0, min(100.0, rel_score)))
    rel.evidence.append(
        f"{len(night)} of {total} commits ({night_ratio:.0%}) were made between 10pm and 5am.")
    rel.evidence.append(
        f"{len(friday_late)} commits landed on a Friday at or after 4pm, the industry's most dangerous hour.")
    rel.evidence.append(
        f"{len(reverts)} commits are reverts ({revert_ratio:.0%}) and {len(fixes)} ({fix_ratio:.0%}) begin with the word 'fix'.")
    rel.concern = "Work shipped tired, or shipped twice, costs the team twice."
    rel.praise = "A low revert habit, where present, is the mark of someone who checks before they ship."

    # --- Follow-through ---------------------------------------------------
    todos = [m for m in markers if m.kind in ("TODO", "FIXME", "XXX")]
    aged = [m for m in todos if m.born is not None]
    oldest_todo_days = max(((today - m.born).days for m in aged), default=None)
    ft_score = 100 - min(45, len(todos) * 2.5)
    if oldest_todo_days is not None:
        ft_score -= min(35, oldest_todo_days / 365 * 12)
    ft = Category("Follow-through", max(0.0, min(100.0, ft_score)))
    ft.evidence.append(f"{len(todos)} TODO/FIXME notes are still open in the current code.")
    if oldest_todo_days is not None:
        yrs = oldest_todo_days / 365
        ft.evidence.append(
            f"The oldest surviving TODO has been waiting {oldest_todo_days} days ({yrs:.1f} years). It has seniority now.")
        oldest_mk = max(aged, key=lambda m: (today - m.born).days)
        ft.evidence.append(f"Senior TODO on file: {oldest_mk.path}:{oldest_mk.line} - \"{oldest_mk.text[:90]}\"")
    ft.concern = "A TODO is a promise. Old TODOs are promises in default."
    ft.praise = "Every TODO you do close is one the next person never has to meet."

    # --- Judgment ---------------------------------------------------------
    temps = [m for m in markers if m.kind in ("HACK", "TEMPORARY") or TEMP_RE.search(m.text)]
    aged_temps = [m for m in temps if m.born is not None]
    oldest_temp_days = max(((today - m.born).days for m in aged_temps), default=None)
    jud_score = 92 - min(40, len(temps) * 4) - len(wips) * 1.5
    if oldest_temp_days is not None:
        jud_score -= min(30, oldest_temp_days / 365 * 10)
    jud = Category("Judgment", max(0.0, min(100.0, jud_score)))
    jud.evidence.append(f"{len(temps)} spots in the code are labelled temporary, a hack, or a workaround.")
    if oldest_temp_days is not None:
        jud.evidence.append(
            f"The oldest 'temporary' measure has been in production {oldest_temp_days} days. It is not temporary. It is load-bearing.")
    jud.evidence.append(f"{len(wips)} commits were checked in openly marked as work in progress.")
    jud.concern = "Temporary is the most permanent word in software."
    jud.praise = "Labelling a hack as a hack is honesty many developers skip entirely."

    # --- Consistency --------------------------------------------------------
    activity_ratio = len(active_days) / span_days
    con_score = 45 + activity_ratio * 65 - min(25, longest_gap / 30)
    con = Category("Consistency", max(0.0, min(100.0, con_score)))
    con.evidence.append(
        f"Active on {len(active_days)} of {span_days} days in the review period ({activity_ratio:.0%}).")
    con.evidence.append(f"Longest streak: {longest} days. Longest disappearance: {longest_gap} days.")
    con.evidence.append(f"Average output on an active day: {total / max(1, len(active_days)):.1f} commits.")
    con.concern = "Bursts followed by silence are harder on a project than a steady pace."
    con.praise = "Showing up regularly is most of the job, and it is the part nobody can automate."

    # --- extra colour: weekends, merges, language, nemesis, biggest day ---
    weekend = [c for c in commits if c.when.weekday() >= 5]
    merges = [c for c in commits if c.subject.startswith("Merge ")]
    swears = [c for c in commits if SWEAR_RE.search(c.subject) or SWEAR_RE.search(c.body)]
    sorries = [c for c in commits if "sorry" in (c.subject + " " + c.body).lower()]
    total_added = sum(c.added for c in commits)
    total_deleted = sum(c.deleted for c in commits)
    biggest = max(commits, key=lambda c: c.added + c.deleted) if commits else None
    nemesis = None
    nemesis_churn = 0
    if file_totals:
        author_files = file_totals  # totals are repo-wide; the reviewed author dominates them in practice
        if author_files:
            nemesis, (na, nd, _nc) = max(author_files.items(), key=lambda kv: kv[1][0] + kv[1][1])
            nemesis_churn = na + nd

    # --- career stats -----------------------------------------------------
    from collections import Counter
    day_counts = Counter(c.when.date() for c in commits)
    busiest_day, busiest_count = (None, 0)
    if day_counts:
        busiest_day, busiest_count = max(day_counts.items(), key=lambda kv: kv[1])
    month_counts = Counter(c.when.strftime("%Y-%m") for c in commits)
    months_sorted = sorted(month_counts.items())
    # --- hall of fame: the novel, the haiku, the catchphrase --------------
    longest_subject = max(subjects, key=len) if subjects else ""
    shortest_subject = min(subjects, key=len) if subjects else ""
    STOPWORDS = {"with", "from", "this", "that", "when", "into", "over",
                 "after", "before", "will", "adds", "added", "using", "used"}
    word_counts = Counter(w for w in re.findall(r"[a-z]{4,}", " ".join(subjects).lower())
                          if w not in STOPWORDS)
    top_word, top_word_count = ("", 0)
    if word_counts:
        top_word, top_word_count = word_counts.most_common(1)[0]
    LANG_NAMES = {"py": "Python", "js": "JavaScript", "ts": "TypeScript", "tsx": "TypeScript",
                  "jsx": "JavaScript", "rs": "Rust", "go": "Go", "java": "Java", "c": "C",
                  "h": "C", "cpp": "C++", "rb": "Ruby", "php": "PHP", "html": "HTML",
                  "css": "CSS", "sh": "Shell", "md": "Markdown", "swift": "Swift",
                  "kt": "Kotlin", "lua": "Lua", "sql": "SQL", "yml": "YAML", "yaml": "YAML"}
    lang_churn: dict[str, int] = {}
    if file_totals:
        for path, (fa, fd, _fc) in file_totals.items():
            base = path.rsplit("/", 1)[-1]
            if "." not in base:
                continue
            ext = base.rsplit(".", 1)[-1].lower()
            name = LANG_NAMES.get(ext, ext)
            lang_churn[name] = lang_churn.get(name, 0) + fa + fd
    languages = sorted(lang_churn.items(), key=lambda kv: -kv[1])
    max_deleted_single = max((c.deleted for c in commits), default=0)
    # Phoenix: a 90+ day silence followed by 10+ commits within 30 days.
    phoenix = False
    for prev, cur in zip(active_days, active_days[1:]):
        if (cur - prev).days >= 90:
            comeback = [c for c in commits if cur <= c.when.date() <= cur + timedelta(days=30)]
            if len(comeback) >= 10:
                phoenix = True
                break

    highlights: dict[str, object] = {
        "night_commits": len(night), "friday_late": len(friday_late),
        "reverts": len(reverts), "fixes": len(fixes), "vague": len(vague),
        "todos": len(todos), "oldest_todo_days": oldest_todo_days,
        "temps": len(temps), "oldest_temp_days": oldest_temp_days,
        "active_days": len(active_days), "span_days": span_days,
        "longest_streak": longest, "longest_gap": longest_gap,
        "added": total_added, "deleted": total_deleted,
        "weekend_commits": len(weekend), "merges": len(merges),
        "swears": len(swears), "sorries": len(sorries),
        "nemesis_file": nemesis, "nemesis_churn": nemesis_churn,
        "biggest_commit_lines": (biggest.added + biggest.deleted) if biggest else 0,
        "biggest_commit_subject": biggest.subject if biggest else "",
        "busiest_day": busiest_day.isoformat() if busiest_day else None,
        "busiest_day_count": busiest_count,
        "months": [[m, n] for m, n in months_sorted],
        "languages": [[name, churn] for name, churn in languages[:6]],
        "max_deleted_single": max_deleted_single,
        "longest_subject": longest_subject,
        "shortest_subject": shortest_subject,
        "top_word": top_word, "top_word_count": top_word_count,
        "squash_ratio": (sum(1 for s in subjects if re.search(r"\(#\d+\)\s*$", s)) / total) if total else 0.0,
    }

    # --- awards: the part people actually post --------------------------
    awards: list[tuple[str, str]] = []
    if total >= 10 and night_ratio >= 0.25:
        awards.append(("Night Owl", f"{night_ratio:.0%} of all commits landed between 10pm and 5am. The codebase's second shift."))
    if len(friday_late) >= 3:
        awards.append(("Friday Gambler", f"{len(friday_late)} commits shipped on a Friday at or after 4pm. Courage, or something adjacent to it."))
    if total_deleted > total_added and total_deleted >= 500:
        awards.append(("Demolitionist", f"Deleted {total_deleted:,} lines against {total_added:,} added. The bravest key on the keyboard is Delete."))
    if total >= 20 and sum(c.files for c in commits) / total <= 1.5:
        awards.append(("Surgeon", "Small, precise commits, one concern at a time. Future archaeologists send their thanks."))
    if longest_gap >= 60:
        awards.append(("The Ghost", f"Vanished for {longest_gap} days once, then returned as if nothing happened. It had, in fact, happened."))
    if longest >= 7:
        awards.append(("Streak Keeper", f"{longest} active days in a row at the longest stretch. Showing up is a skill."))
    if body_ratio >= 0.5 and total >= 10:
        awards.append(("Open Book", f"{body_ratio:.0%} of commits carry a real explanation. Reviewers wept, briefly, with joy."))
    if avg_len < 12 and total >= 10:
        awards.append(("Strong Silent Type", f"Average commit message: {avg_len:.0f} characters. The code speaks. Nobody knows what it said."))
    if revert_ratio >= 0.05 and total >= 10:
        awards.append(("Chaos Agent", f"{revert_ratio:.0%} of commits undo earlier commits. A one-person arms race."))
    if oldest_todo_days is not None and oldest_todo_days >= 365:
        awards.append(("Fossil Keeper", f"A TODO has survived {oldest_todo_days} days in the code. It qualifies for the pension plan."))
    if len(swears) >= 3:
        awards.append(("Colourful Commentator", f"{len(swears)} commit messages contain profanity. Honest, if not exactly handbook language."))
    if len(weekend) / total >= 0.3 and total >= 10:
        awards.append(("Weekend Warrior", f"{len(weekend) / total:.0%} of commits landed on a Saturday or Sunday. The roadmap thanks you. The weekend does not."))
    if busiest_count >= 15:
        awards.append(("Marathon Day", f"{busiest_count} commits in a single day ({busiest_day}). Somewhere in there was a lunch break. Probably."))
    if max_deleted_single >= 1000:
        awards.append(("The Purge", f"One commit deleted {max_deleted_single:,} lines. Witnesses described the diff as 'mostly red'."))
    if len([1 for _n, ch in languages if ch >= 20]) >= 5:
        awards.append(("Polyglot", f"Meaningful churn in {len(languages)} languages. Jack of all trades, suspect in all of them."))
    if span_days >= 1095:
        awards.append(("Old Faithful", f"Commits spanning {span_days // 365} years on the same codebase. It has outlived three roadmaps and a rebrand."))
    if phoenix:
        awards.append(("Phoenix", "Vanished for a season, then came back swinging. The comeback commits outnumber the goodbye ones, because there were no goodbye ones."))
    # --- award wave 2 (v0.8) ---------------------------------------------
    merge_commits = [c for c in commits if c.parents >= 2 or c.subject.startswith("Merge ")]
    if total >= 8 and len(merge_commits) / total >= 0.25:
        awards.append(("Merge Goblin", f"{len(merge_commits)} of {total} commits are merges. Somewhere upstream, a rebase weeps quietly."))
    if len(groups) == 1 and total >= 20:
        awards.append(("Lone Wolf", f"Every one of the {total} commits is theirs. The team is a person. The person is the team."))
    avg_body = sum(len(c.body) for c in commits) / total if total else 0
    if total >= 5 and avg_body >= 200:
        awards.append(("Rubber Duck", f"Commit bodies average {avg_body:.0f} characters. The reasoning is all there. All of it. Every thought."))
    timelines: dict[str, list[datetime]] = {}
    for c in commits_in:
        for p in c.paths:
            timelines.setdefault(p, []).append(c.when)
    for v in timelines.values():
        v.sort()
    revived = 0
    for c in commits:
        for p in c.paths:
            dates = timelines.get(p, [])
            earlier = [d for d in dates if d < c.when]
            if earlier and (c.when - max(earlier)).days >= 365:
                revived += 1
                break
    if revived >= 1:
        awards.append(("The Archaeologist", f"Revived {revived} commit(s) touching files untouched for over a year. Brushed off the dust, read the ancient comments, understood nothing, proceeded anyway."))

    return Review(
        repo_name=os.path.basename(os.path.abspath(repo)) or repo,
        author=author, review_date=today,
        span_start=active_days[0], span_end=active_days[-1],
        total_commits=total,
        categories=[comm, rel, ft, jud, con],
        highlights=highlights,
        awards=awards,
        persona=persona,
        authorship=authorship_for(commits_in, sel_key,
                                  include_bots=include_bots),
    )


BOT_RE = re.compile(
    r"(\[bot\]|[-_]bot\b|dependabot|renovate\[?\]?|github-actions|pre-commit-ci|codecov|"
    r"bors\[?\]?|mergify|semantic-release|release-please|imgbot|allcontributors|"
    r"deepsource|sonarcloud|snyk)", re.IGNORECASE)
COAUTHOR_RE = re.compile(r"^Co-authored-by:\s*(.+?)\s*<([^>]+)>",
                         re.IGNORECASE | re.MULTILINE)


def _is_bot(name: str, email: str) -> bool:
    return bool(BOT_RE.search(name or "") or BOT_RE.search(email or ""))


def _author_groups(commits_in: list[Commit], include_bots: bool = False) -> list[tuple[str, list[Commit], str]]:
    """Group commits by identity: same email is the same person, whatever
    name they committed under. Co-authored-by trailers earn the co-author
    shared credit for the commit. Bot identities are excluded unless
    include_bots is set. Returns (display name, commits, identity key)
    where the key is the email when there is one, else the name."""
    groups: dict[str, list[Commit]] = {}
    names_by_key: dict[str, dict[str, int]] = {}

    def credit(key: str, display: str, c: Commit) -> None:
        groups.setdefault(key, []).append(c)
        names = names_by_key.setdefault(key, {})
        names[display] = names.get(display, 0) + 1

    for c in commits_in:
        key = (c.email or "").strip().lower() or f"name:{c.author.strip().lower()}"
        credit(key, c.author, c)
        for m in COAUTHOR_RE.finditer(c.body or ""):
            ca_key = m.group(2).strip().lower()
            if ca_key and ca_key != key:
                credit(ca_key, m.group(1).strip(), c)
    result: list[tuple[str, list[Commit], str]] = []
    for key, cs in groups.items():
        display = max(names_by_key[key].items(), key=lambda kv: kv[1])[0]
        if not include_bots and _is_bot(display, key):
            continue
        result.append((display, cs, key))
    return result


# --------------------------------------------------------------------------
# authorship check: how much of this history is the reviewed author's own?
# --------------------------------------------------------------------------
#
# The five graded categories only ever see the reviewed author's commits.
# That is the right way to grade a person, but it has a blind spot: review
# someone on a repository they barely touched - a fork they rebranded, say -
# and the grade describes a record written almost entirely by other people,
# without the report ever saying so. This check says so. It is descriptive
# only: it never feeds the scores.
#
# Method, from git log data alone (no network, no forge API):
# - Every commit counts once, under its git author. Co-authored-by trailers
#   earn no extra share here; the author of record is the author.
# - Identities cluster the way the rest of PIP clusters them: by email,
#   with git's mailmap already applied by collect_commits. On top of that,
#   clusters whose display names differ only in case, spacing, or
#   punctuation are merged, so one person committing as "Timothy Carambat"
#   and as "timothycarambat" is one author in this report. Two different
#   people who share a name and use different emails would merge too; git
#   alone cannot tell them apart either, and the report says "authors",
#   not "verified persons".
# - Bot identities are excluded unless the review itself includes them
#   (--include-bots), matching how the rest of the review treats bots.
# - Merge commits count like any other commit, credited to whoever made
#   the merge: integrating other people's work is work, and the check
#   measures who shows up in the record, not who typed every line.

AUTHORSHIP_MAX_SHARE = 0.10        # reviewed author wrote at most 10% ...
AUTHORSHIP_MIN_PREDATING = 0.50    # ... and at least half the history ...
AUTHORSHIP_MIN_HISTORY = 20        # ... in a history of at least 20 commits


@dataclass
class Authorship:
    history_commits: int            # commits in the reviewed history
    author_commits: int             # of those, authored by the reviewed author
    other_authors: int              # distinct other identities in the history
    top_others: list                # [(display name, commits)], biggest first, max 3
    history_start: date | None      # earliest commit in the history
    author_first: date | None       # reviewed author's first commit (None if they have none)
    inherited_before: int           # others' commits dated before the author's first
    mostly_inherited: bool          # the rebranded-fork pattern, per the rule below

    @property
    def author_share(self) -> float:
        return self.author_commits / self.history_commits if self.history_commits else 0.0

    @property
    def inherited(self) -> int:
        """Commits in the history that are not the reviewed author's."""
        return self.history_commits - self.author_commits


def _primary_key(c: Commit) -> str:
    """The identity key of a commit's author of record, same scheme as
    _author_groups: the email when there is one, else the name."""
    return (c.email or "").strip().lower() or f"name:{c.author.strip().lower()}"


def _normalized_name(name: str) -> str:
    """'Timothy Carambat' and 'timothycarambat' normalize to the same string."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _author_clusters(commits_in: list[Commit], include_bots: bool = False) -> list[dict]:
    """Cluster a history's commits by author identity. Each cluster:
    {keys: set of identity keys, names: Counter of display names,
     display: most-used name, commits: [Commit]}."""
    from collections import Counter
    by_key: dict[str, dict] = {}
    for c in commits_in:
        key = _primary_key(c)
        cl = by_key.setdefault(key, {"keys": {key}, "names": Counter(), "commits": []})
        cl["names"][c.author] += 1
        cl["commits"].append(c)
    clusters: list[dict] = []
    for key, cl in by_key.items():
        cl["display"] = cl["names"].most_common(1)[0][0]
        if not include_bots and _is_bot(cl["display"], key):
            continue
        clusters.append(cl)
    merged: dict[str, dict] = {}
    for cl in clusters:
        norm = _normalized_name(cl["display"]) or cl["display"].lower()
        if norm in merged:
            m = merged[norm]
            m["keys"] |= cl["keys"]
            m["names"] += cl["names"]
            m["commits"] += cl["commits"]
            m["display"] = m["names"].most_common(1)[0][0]
        else:
            merged[norm] = cl
    return list(merged.values())


def authorship_for(commits_in: list[Commit], author_key: str | None,
                   include_bots: bool = False) -> Authorship:
    """Authorship check for one reviewed author within a history.

    author_key is the identity key analyze() selected. An identity that
    exists only through Co-authored-by trailers has no cluster here - it
    holds no commits of record - and the check reports exactly that
    (zero commits, no first-commit date, no flag)."""
    clusters = _author_clusters(commits_in, include_bots=include_bots)
    history = sum(len(cl["commits"]) for cl in clusters)
    author_cl: dict | None = None
    if author_key:
        for cl in clusters:
            if author_key in cl["keys"]:
                author_cl = cl
                break
    own = author_cl["commits"] if author_cl else []
    others = [cl for cl in clusters if cl is not author_cl]
    top_others = sorted(((cl["display"], len(cl["commits"])) for cl in others),
                        key=lambda kv: -kv[1])[:3]
    all_dates = [c.when.date() for cl in clusters for c in cl["commits"]]
    history_start = min(all_dates) if all_dates else None
    author_first = min((c.when.date() for c in own), default=None)
    inherited_before = 0
    if author_first is not None:
        inherited_before = sum(1 for cl in others for c in cl["commits"]
                               if c.when.date() < author_first)
    share = len(own) / history if history else 0.0
    # The flag, stated plainly: the reviewed author wrote a small slice of
    # the history, and the bulk of the record was already there, written by
    # other people, before their first commit. That is the shape of a
    # rebranded fork. Anything else - a minor contributor to a living team
    # project, a late joiner who then did real work - does not trip it.
    mostly = (history >= AUTHORSHIP_MIN_HISTORY
              and author_first is not None
              and share <= AUTHORSHIP_MAX_SHARE
              and inherited_before >= AUTHORSHIP_MIN_PREDATING * history)
    return Authorship(
        history_commits=history,
        author_commits=len(own),
        other_authors=len(others),
        top_others=top_others,
        history_start=history_start,
        author_first=author_first,
        inherited_before=inherited_before,
        mostly_inherited=mostly,
    )


def leaderboard(repo: str, commits_in: list[Commit], markers: list[Marker],
                today: date, file_totals=None, persona: str = "corporate",
                min_commits: int = 5, top: int = 8,
                include_bots: bool = False, tz=None) -> list[Review]:
    """Review every author in the repo and rank them. The office feature."""
    ranked = sorted(((name, len(cs), key) for name, cs, key in
                     _author_groups(commits_in, include_bots=include_bots)),
                    key=lambda kv: -kv[1])
    reviews: list[Review] = []
    for name, count, key in ranked[:top]:
        if count < min_commits:
            continue
        # Target the exact identity by its group key, so two identities who
        # share a display name (one email-keyed, one name-keyed) never
        # collapse into duplicate rows.
        try:
            reviews.append(analyze(repo, commits_in, markers, None, today,
                                   file_totals=file_totals, persona=persona,
                                   include_bots=include_bots, tz=tz,
                                   author_key=key))
        except PipError:
            continue
    return sorted(reviews, key=lambda r: -r.overall_score)


# --------------------------------------------------------------------------
# the improvement plan (generated from the weakest categories)
# --------------------------------------------------------------------------

PLAN_ACTIONS: dict[str, list[str]] = {
    "Communication": [
        "Every commit message must complete the sentence: 'This change will...' If it cannot, the commit is not ready.",
        "The words 'stuff', 'wip', 'misc' and 'fix fix fix' are retired, effective immediately.",
        "Commits touching more than one file get a body. Two lines minimum. Future you is the audience.",
    ],
    "Reliability": [
        "No merges after 10pm without sleeping on it first. The code will keep. The bug you are about to write will too.",
        "Friday after 4pm is for reading code, not shipping it.",
        "Before any commit whose message starts with 'fix', write down what the first attempt missed.",
    ],
    "Follow-through": [
        "Pick the five oldest TODOs. Close them, convert them to tracked issues, or delete them and own the decision.",
        "New rule: a TODO without a date and a name is litter. Date and name, every time.",
        "One TODO closed per week, minimum, until the backlog is younger than you are.",
    ],
    "Judgment": [
        "Every 'temporary' fix gets an expiry date in the comment. When the date passes, it gets reviewed first, not last.",
        "Count the hacks monthly. The number going down is the goal; the number existing is not the shame.",
        "No new workaround merges without a note explaining what the real fix would take.",
    ],
    "Consistency": [
        "Small and daily beats heroic and monthly. Protect the streak, shorten the silences.",
        "End each session by leaving the next step written down, so returning is easy.",
        "If a gap is coming (holiday, life), say so in a commit. Silence reads worse than absence.",
    ],
}


def build_plan(review: Review) -> list[tuple[str, list[str]]]:
    weakest = sorted(review.categories, key=lambda c: c.score)[:3]
    return [(c.name, PLAN_ACTIONS[c.name]) for c in weakest]


# --------------------------------------------------------------------------
# renderers
# --------------------------------------------------------------------------

def render_terminal(review: Review, previous: dict | None = None) -> str:
    lines = []
    lines.append("")
    lines.append(f"  PERFORMANCE IMPROVEMENT PLAN  -  {review.author}")
    lines.append(f"  {review.repo_name}  |  {review.total_commits} commits reviewed  |  {review.span_start} to {review.span_end}")
    lines.append("  " + "-" * 62)
    for c in review.categories:
        bar = "#" * int(c.score / 5)
        lines.append(f"  {c.name:<16} {c.letter}   {c.score:5.1f}  {bar}")
    lines.append("  " + "-" * 62)
    lines.append(f"  OVERALL          {review.overall_letter}   {review.overall_score:5.1f}")
    lines.append(f"  {verdict_for(review)}")
    if previous and previous.get("overall_score") is not None:
        delta = review.overall_score - float(previous["overall_score"])
        if abs(delta) < 0.05:
            delta = 0.0
        when = previous.get("date", "previously")
        arrow = "up" if delta > 0.05 else ("down" if delta < -0.05 else "flat")
        lines.append(f"  Since your last review ({when}): {delta:+.1f} points, {arrow}. "
                     + ("The plan is working." if delta > 0.05 else
                        "The plan has notes." if delta < -0.05 else "Perfectly, suspiciously stable."))
    note = exclusion_note(review)
    if note:
        lines.append(f"  {note[0].upper() + note[1:]}.")
    a = review.authorship
    if a is not None and a.history_commits:
        lines.append("")
        lines.append("  AUTHORSHIP")
        lines.append(f"  {a.author_commits} of {a.history_commits} commits in this history "
                     f"({a.author_share:.0%}) are by {review.author}; "
                     f"{a.inherited} are by {a.other_authors} other "
                     f"{'author' if a.other_authors == 1 else 'authors'}.")
        if a.top_others:
            leaders = ", ".join(f"{name} ({n})" for name, n in a.top_others)
            lines.append(f"  Most of the rest: {leaders}.")
        if a.author_first is not None and a.history_start is not None:
            lines.append(f"  The history starts {a.history_start}; {review.author}'s first "
                         f"commit is {a.author_first}, and {a.inherited_before} commits "
                         f"predate it.")
        if a.mostly_inherited:
            lines.append("  Authorship: mostly inherited. The bulk of this record was "
                         "written by other people before the reviewed author arrived; "
                         "the grades above describe that record, not one person's work.")
    if review.awards:
        lines.append("")
        lines.append("  AWARDS")
        for title, reason in review.awards:
            lines.append(f"  * {title} - {reason}")
    months = review.highlights.get("months") or []
    if months:
        counts = [n for _m, n in months][-24:]
        blocks = " ▁▂▃▄▅▆▇█"
        top = max(counts) or 1
        spark = "".join(blocks[max(0, min(8, round(n / top * 8)))] for n in counts)
        lines.append("")
        lines.append(f"  Activity (monthly commits): {spark}")
        if review.highlights.get("busiest_day"):
            lines.append(f"  Busiest day: {review.highlights['busiest_day']} "
                         f"({review.highlights['busiest_day_count']} commits)")
    lines.append("")
    lines.append("  This review was generated locally from your own git history.")
    lines.append("  Nothing left this machine. Management has seen enough anyway.")
    lines.append("")
    return "\n".join(lines)


def render_markdown(review: Review) -> str:
    out = []
    out.append("# PERFORMANCE IMPROVEMENT PLAN")
    out.append("")
    out.append(f"**Employee:** {review.author}  ")
    out.append(f"**Project reviewed:** {review.repo_name}  ")
    out.append(f"**Review period:** {review.span_start.isoformat()} to {review.span_end.isoformat()}  ")
    out.append(f"**Commits examined:** {review.total_commits}  ")
    note = exclusion_note(review)
    if note:
        out.append(f"**Excluded:** {note[0].upper() + note[1:]}.  ")
    out.append(f"**Review date:** {review.review_date.isoformat()}  ")
    out.append("**Reviewer:** Management (PIP, running locally on the employee's own machine)")
    out.append("")
    out.append(f"## Overall assessment: {review.overall_letter} ({review.overall_score:.0f}/100)")
    out.append("")
    out.append(f"*{verdict_for(review)}*")
    out.append(f"*Review style: {PERSONAS.get(review.persona, PERSONAS['corporate'])['label']}*")
    out.append("")
    out.append("This review is based entirely on the employee's own git history, "
               "the work diary every programmer keeps without meaning to. "
               "All findings below are drawn from that record. No code left this machine "
               "in the preparation of this document; the evidence was already here.")
    a = review.authorship
    if a is not None and a.history_commits:
        out.append("")
        out.append("## Authorship")
        out.append("")
        out.append(f"- **Share of the record:** {a.author_commits} of {a.history_commits} "
                   f"commits in this history ({a.author_share:.0%}) are by {review.author}. "
                   f"The remaining {a.inherited} are by {a.other_authors} other "
                   f"{'author' if a.other_authors == 1 else 'authors'}.")
        if a.top_others:
            leaders = ", ".join(f"{name} ({n} commits)" for name, n in a.top_others)
            out.append(f"- **Most of the rest:** {leaders}.")
        if a.author_first is not None and a.history_start is not None:
            out.append(f"- **Arrival:** the history starts {a.history_start.isoformat()}; "
                       f"{review.author}'s first commit is {a.author_first.isoformat()}, "
                       f"and {a.inherited_before} commits predate it.")
        if a.mostly_inherited:
            out.append("- **Authorship: mostly inherited.** The bulk of this record was "
                       "written by other people before the reviewed author arrived. "
                       "The grades in this review describe that record, not one "
                       "person's work, and should be read that way.")
        else:
            out.append("- **Authorship: no concerns.** This record is substantially "
                       "the reviewed author's own work, as a review assumes.")
    for c in review.categories:
        out.append("")
        out.append(f"## {c.name}: {c.letter} ({c.score:.0f}/100)")
        out.append("")
        for e in c.evidence:
            out.append(f"- {e}")
        out.append("")
        out.append(f"**Management notes:** {c.concern} {c.praise}")
    h = review.highlights
    out.append("")
    out.append("## Additional findings")
    out.append("")
    if h.get("nemesis_file"):
        out.append(f"- **Nemesis file:** {h['nemesis_file']} - {int(h['nemesis_churn']):,} lines of churn across the review period. You two have history.")
    if h.get("biggest_commit_subject"):
        out.append(f"- **Largest single commit:** {int(h['biggest_commit_lines']):,} lines changed in \"{h['biggest_commit_subject']}\". A bold unit of work.")
    out.append(f"- **Weekend work:** {h['weekend_commits']} of {review.total_commits} commits landed on a Saturday or Sunday.")
    if h.get("busiest_day"):
        out.append(f"- **Busiest day:** {h['busiest_day']}, with {h['busiest_day_count']} commits.")
    if h.get("languages"):
        langs = ", ".join(f"{name} ({int(churn):,} lines of churn)" for name, churn in h["languages"][:4])
        out.append(f"- **Languages by churn:** {langs}.")
    if h.get("longest_subject"):
        out.append(f"- **Longest commit message:** \"{h['longest_subject']}\" ({len(str(h['longest_subject']))} characters. A novel.)")
    if h.get("shortest_subject"):
        out.append(f"- **Shortest commit message:** \"{h['shortest_subject']}\". A haiku, if you squint.")
    if h.get("top_word"):
        out.append(f"- **Catchphrase:** \"{h['top_word']}\", appearing {h['top_word_count']} times across your commit subjects.")
    if (h.get("squash_ratio") or 0) >= 0.4:
        out.append(f"- **Authorship note:** {h['squash_ratio']:.0%} of these commits look like squash merges (subjects ending in a PR number). Squash merges credit whoever pressed the merge button, not whoever wrote the code, so read this grade as the record of the button-presser.")
    out.append(f"- **Net lines:** {int(h['added']):,} added, {int(h['deleted']):,} deleted.")
    if int(h.get("swears", 0)) > 0:
        out.append(f"- **Language:** {h['swears']} commit messages contain profanity. The record reflects the journey.")
    if review.awards:
        out.append("")
        out.append("## Awards")
        out.append("")
        for title, reason in review.awards:
            out.append(f"- **{title}:** {reason}")
    out.append("")
    out.append("## 30-day improvement plan")
    out.append("")
    out.append(str(PERSONAS.get(review.persona, PERSONAS["corporate"])["plan_intro"]))
    for name, actions in build_plan(review):
        out.append("")
        out.append(f"### {name}")
        for i, a in enumerate(actions, 1):
            out.append(f"{i}. {a}")
    out.append("")
    out.append("## Sign-off")
    out.append("")
    out.append(str(PERSONAS.get(review.persona, PERSONAS["corporate"])["signoff"]))
    out.append("")
    out.append("Signed,  ")
    out.append("**Management**  ")
    out.append("*PIP - pip install on-a-pip*")
    out.append("")
    out.append(f"*{NOT_FOR_EMPLOYMENT}*")
    out.append("")
    return "\n".join(out)


GRADE_COLORS = {"A": "#1d9e62", "B": "#5da423", "C": "#d9a400", "D": "#e07b24", "F": "#d43a2f"}


def awards_html(review: Review) -> str:
    if not review.awards:
        return ""
    items = "".join(
        f'<div class="award"><b>{html.escape(t)}:</b> {html.escape(r)}</div>'
        for t, r in review.awards)
    return (f'<div style="margin-top:14px;border-top:2px solid #222;padding-top:10px">'
            f'<div style="font-weight:bold;letter-spacing:1px;font-size:13px">AWARDS</div>{items}</div>')


def render_svg(review: Review) -> str:
    """A self-contained SVG report card: embeds in READMEs, posts anywhere."""
    rows = ""
    y = 168
    for c in review.categories:
        color = GRADE_COLORS[c.letter]
        rows += (
            f'<text x="36" y="{y}" font-size="15" font-weight="bold" fill="#222">{html.escape(c.name)}</text>'
            f'<circle cx="212" cy="{y - 5}" r="12" fill="{color}"/>'
            f'<text x="212" y="{y}" font-size="13" font-weight="bold" fill="#fff" text-anchor="middle">{c.letter}</text>'
            f'<text x="238" y="{y}" font-size="12" fill="#555">{c.score:.0f}/100</text>\n'
        )
        y += 30
    awards = ""
    if review.awards:
        titles = ", ".join(t for t, _ in review.awards[:3])
        awards = (f'<text x="36" y="{y + 6}" font-size="12" fill="#333">'
                  f'Awards: {html.escape(titles)}</text>')
        y += 22
    bars = ""
    months = review.highlights.get("months") or []
    if months:
        recent = months[-24:]
        top_n = max(n for _m, n in recent) or 1
        bw = 608 / len(recent)
        parts = []
        for i, (_m, n) in enumerate(recent):
            bh = max(2.0, n / top_n * 34)
            parts.append(f'<rect x="{36 + i * bw + 1:.1f}" y="{y + 40 - bh:.1f}" '
                         f'width="{bw - 2:.1f}" height="{bh:.1f}" fill="#8a6d1d"/>')
        bars = (f'<text x="36" y="{y + 12}" font-size="11" fill="#777">Commits per month</text>'
                + "".join(parts))
        y += 48
    height = y + 34
    overall_color = GRADE_COLORS[review.overall_letter]
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="680" height="{height}" viewBox="0 0 680 {height}" role="img" aria-label="PIP report card for {html.escape(review.author)}">
  <rect x="3" y="3" width="674" height="{height - 6}" fill="#fffdf7" stroke="#222" stroke-width="3"/>
  <text x="36" y="48" font-family="Georgia, serif" font-size="21" letter-spacing="2" fill="#222">PERFORMANCE IMPROVEMENT PLAN</text>
  <text x="36" y="72" font-family="Georgia, serif" font-size="13" fill="#555">{html.escape(review.author)} | {html.escape(review.repo_name)} | {review.total_commits} commits | {review.span_start.isoformat()} to {review.span_end.isoformat()}</text>
  <rect x="36" y="88" width="76" height="60" rx="8" fill="{overall_color}"/>
  <text x="74" y="132" font-family="Georgia, serif" font-size="42" font-weight="bold" fill="#fff" text-anchor="middle">{review.overall_letter}</text>
  <text x="128" y="112" font-family="Georgia, serif" font-size="14" font-style="italic" fill="#333">{html.escape(verdict_for(review))}</text>
  <text x="128" y="134" font-family="Georgia, serif" font-size="12" fill="#777">Overall score: {review.overall_score:.0f}/100</text>
  <line x1="36" y1="160" x2="644" y2="160" stroke="#222" stroke-width="1"/>
{rows}{awards}{bars}
  <text x="340" y="{height - 14}" font-family="Georgia, serif" font-size="11" fill="#777" text-anchor="middle">Generated locally by PIP from the employee's own git history. pip install on-a-pip · Not for employment decisions.</text>
</svg>
"""


def render_wrapped(review: Review, year: int) -> str:
    import calendar as _cal
    months = review.highlights.get("months") or []
    busiest_month = ""
    if months:
        label, _n = max(months, key=lambda kv: kv[1])
        busiest_month = f"{_cal.month_name[int(label.split('-')[1])]} ({_n} commits)"
    award = review.awards[0][0] if review.awards else "None. A quiet year."
    lines = ["",
             f"  YOUR {year} IN COMMITS  -  {review.author}",
             f"  {review.repo_name}  |  the Wrapped edition",
             "  " + "=" * 62,
             f"  Commits:          {review.total_commits}",
             f"  Grade:            {review.overall_letter} ({review.overall_score:.0f}/100)",
             f"  Busiest month:    {busiest_month or 'n/a'}",
             f"  Busiest day:      {review.highlights.get('busiest_day')} "
             f"({review.highlights.get('busiest_day_count')} commits)",
             f"  Top award:        {award}",
             f"  Catchphrase:      \"{review.highlights.get('top_word') or 'n/a'}\"",
             f"  Lines:            {int(review.highlights.get('added', 0)):,} written, "
             f"{int(review.highlights.get('deleted', 0)):,} deleted",
             "  " + "=" * 62,
             f"  {verdict_for(review)}",
             "  Same time next year. Management will bring the spreadsheet.",
             ""]
    return "\n".join(lines)


def render_wrapped_svg(review: Review, year: int) -> str:
    import calendar as _cal
    months = review.highlights.get("months") or []
    busiest_month = "n/a"
    if months:
        label, _n = max(months, key=lambda kv: kv[1])
        busiest_month = _cal.month_name[int(label.split("-")[1])]
    award = review.awards[0][0] if review.awards else "None"
    color = GRADE_COLORS[review.overall_letter]
    bars = ""
    if months:
        recent = months[-12:]
        top_n = max(n for _m, n in recent) or 1
        bw = 608 / len(recent)
        parts = []
        for i, (_m, n) in enumerate(recent):
            bh = max(2.0, n / top_n * 60)
            parts.append(f'<rect x="{36 + i * bw + 1:.1f}" y="{330 - bh:.1f}" width="{bw - 2:.1f}" '
                         f'height="{bh:.1f}" fill="#e8b93c"/>')
        bars = "".join(parts)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="680" height="400" viewBox="0 0 680 400" role="img" aria-label="{year} in commits for {html.escape(review.author)}">
  <rect x="3" y="3" width="674" height="394" fill="#191919" stroke="#e8b93c" stroke-width="3"/>
  <text x="36" y="58" font-family="Georgia, serif" font-size="30" letter-spacing="3" fill="#e8b93c">YOUR {year} IN COMMITS</text>
  <text x="36" y="84" font-family="Georgia, serif" font-size="14" fill="#ccc">{html.escape(review.author)} | {html.escape(review.repo_name)}</text>
  <rect x="36" y="104" width="86" height="68" rx="8" fill="{color}"/>
  <text x="79" y="154" font-family="Georgia, serif" font-size="48" font-weight="bold" fill="#fff" text-anchor="middle">{review.overall_letter}</text>
  <text x="140" y="128" font-family="Georgia, serif" font-size="17" fill="#fff">{review.total_commits} commits</text>
  <text x="140" y="152" font-family="Georgia, serif" font-size="14" fill="#bbb">Busiest month: {busiest_month}</text>
  <text x="36" y="206" font-family="Georgia, serif" font-size="15" fill="#fff">Top award: {html.escape(award)}</text>
  <text x="36" y="232" font-family="Georgia, serif" font-size="15" fill="#fff">Catchphrase: "{html.escape(str(review.highlights.get('top_word') or 'n/a'))}"</text>
  <text x="36" y="258" font-family="Georgia, serif" font-size="13" font-style="italic" fill="#999">{html.escape(verdict_for(review))}</text>
{bars}
  <text x="340" y="386" font-family="Georgia, serif" font-size="11" fill="#888" text-anchor="middle">PIP Wrapped. Generated locally from git history. pip install on-a-pip</text>
</svg>
"""


def render_wrapped_posts(review: Review, year: int) -> str:
    """Ready-to-post text for a Wrapped card, in two lengths."""
    import calendar as _cal
    months = review.highlights.get("months") or []
    busiest = ""
    if months:
        label, n = max(months, key=lambda kv: kv[1])
        busiest = f"{_cal.month_name[int(label.split('-')[1])]} ({n} commits)"
    award = review.awards[0][0] if review.awards else "none"
    grade = f"{review.overall_letter} ({review.overall_score:.0f}/100)"
    short = (f"My {year} in commits: {review.total_commits} commits, grade {grade}, "
             f"top award {award}. My git history put me on a Performance "
             f"Improvement Plan. Get yours: pip install on-a-pip")
    standard = "\n".join([
        f"My {year} in commits, as graded by PIP:",
        f"Commits: {review.total_commits}   Grade: {grade}",
        f"Busiest month: {busiest or 'n/a'}   Top award: {award}",
        f"Catchphrase: \"{review.highlights.get('top_word') or 'n/a'}\"",
        "",
        "PIP reads your local git history and issues a formal performance",
        "review of the programmer. No AI, no uploads. Not for employment",
        "decisions: it grades a commit record, not a person.",
        "",
        "pip install on-a-pip",
        "https://github.com/littlestjames82-sys/pip-pip",
    ])
    return (f"SHORT (X / Bluesky, {len(short)} chars)\n{short}\n\n"
            f"STANDARD (LinkedIn / Facebook)\n{standard}\n")


def render_share_svg(review: Review) -> str:
    """The 1200x630 share card: the size social platforms actually render."""
    color = GRADE_COLORS[review.overall_letter]
    award = review.awards[0][0] if review.awards else "No awards. A quiet record."
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630" role="img" aria-label="PIP review for {html.escape(review.author)}">
  <rect x="4" y="4" width="1192" height="622" fill="#fdfcf8" stroke="#222" stroke-width="3"/>
  <text x="64" y="92" font-family="Georgia, serif" font-size="26" letter-spacing="4" fill="#555">PERFORMANCE IMPROVEMENT PLAN</text>
  <text x="64" y="140" font-family="Georgia, serif" font-size="19" fill="#777">{html.escape(review.author)} | {html.escape(review.repo_name)} | {review.total_commits} commits reviewed</text>
  <rect x="64" y="176" width="220" height="220" rx="14" fill="{color}"/>
  <text x="174" y="330" font-family="Georgia, serif" font-size="150" font-weight="bold" fill="#fff" text-anchor="middle">{review.overall_letter}</text>
  <text x="330" y="238" font-family="Georgia, serif" font-size="30" font-style="italic" fill="#222">{html.escape(verdict_for(review))}</text>
  <text x="330" y="292" font-family="Georgia, serif" font-size="24" fill="#444">Overall score: {review.overall_score:.0f}/100</text>
  <text x="330" y="340" font-family="Georgia, serif" font-size="24" fill="#444">Top award: {html.escape(award)}</text>
  <text x="330" y="388" font-family="Georgia, serif" font-size="24" fill="#444">Catchphrase: "{html.escape(str(review.highlights.get('top_word') or 'n/a'))}"</text>
  <line x1="64" y1="470" x2="1136" y2="470" stroke="#222" stroke-width="1"/>
  <text x="64" y="530" font-family="Georgia, serif" font-size="22" fill="#333">My git history put me on a PIP. Yours can too:</text>
  <text x="64" y="572" font-family="Menlo, monospace" font-size="26" fill="#111">pip install on-a-pip</text>
  <text x="1136" y="572" font-family="Georgia, serif" font-size="15" fill="#999" text-anchor="end">Not for employment decisions.</text>
</svg>
"""


# --------------------------------------------------------------------------
# the share card as PNG (standard library only, like everything here)
# --------------------------------------------------------------------------
#
# Social platforms render PNG, not SVG, so --share card.png rasterizes the
# same 1200x630 card with a small built-in rasterizer: glyph outlines are
# flattened polygons, drawn into a pixel buffer at 3x and box-downsampled
# for anti-aliasing, then encoded with zlib. The outlines were extracted
# from the DejaVu fonts (Bitstream Vera license, a public-domain style
# dedication) and are embedded below as a compressed blob: Serif for the
# card text, Serif Bold for the grade letter, Sans Mono for the install
# line. Characters outside the embedded set fall back to "?".

_SHARE_W, _SHARE_H, _SHARE_SS = 1200, 630, 3

_FONT_BLOB = (
    "c-rl~dB3e)b`|th%2H9J4y?Wbl~$xtKmofV0wI+~E2K;a5M%i4?ls1kYtCn%d#aM+g@hmV&%JA%z4!C1cJ_13-~aya{OGrT<"
    "5$1`=fC&+-~Zj8{OC7djgs2>!S}xZYd`+IpZxmo;Dhhs-+%fm|MK<!==t^GKYO))_)CBAYW*kSvsJ2n_QM~RxqtAzoZ2t_;C"
    "nwT>-EIk$7$C*U+ulo9_a_)D`lN_%jMOsY>#^X-qX0>@3r6O^w#h5@%LW+>*+q_Bk%k4kK%9D-#MCe2iXgnHulqbeeiltZkx"
    "|<**k5%J{hyzb}M*P?djRpcl=4egvI+u-w&&|Tk+My80|IaY%Wbn`PqJaiO)WRo^hP$=tq5(XZ!J`Fu4CTj4jVRd~mOoInPK"
    "LKf~bI9`p6BKIUofk#F07fU#|kdt!a&##;BzFRmPVc{TrHu6=}F>G7Mr@Asa@luP!(=3JAHs<rmkX}NJ2yWGxRuZQ8C>l_xe"
    "cJa?g-M5W{$Za3iYGe9?`+BzZcAQ#kpL3}3mRX){o8l<bJF|xM^u^^i{%3I;YYI1X>~k^~H{sP>xDjid*VM{q;jXSb<<|kef"
    "3KtP`#AUeKBg`F9Z&DP1NJ8Dem|Yp)?%`4AIgviFKNXmy!UlshJ!@oT&~TZ)b(1c%{6T0)n1+L{rb*IBo5~tlXLU;;r02PQC"
    ">$hYvWxyN6p&j7q36yZD(ghiYmspw7)o-*qMf9645!ky7=O92GQ;q!f-l?RXZ>3i&NaM_9z%wJ!?G%$<jGKGqHW9I~%^A_xU"
    "^b<~63X4E+0iJ!kVd`P`<xMJ$T1XQ=}#J@3?Wo+OCp8sx&?w{z=XH?4Dh&n(NFzNlq|74Cfh_}tOg7T!}d%rvlQJ9%$&nfF;"
    "jYgdfA@~BPxB$MuJOkp&CkIoc2vtrOIwYz%jP?|A#g3s2EqT61v4P3G`&$X-~K<V69?)X`*b9uK2$?LSeXuCc+hh&PxoL81)"
    "^E&67)HbI>KX|NmKR@4hR{dU|kG$?AK57nal7aq>4o~3*iz74GuZ{l@?>%E%_q@N3J_*Br9tp#4fxb5o(^hodKu>tDa4_@hj"
    "QF`J>VP`ER)U}Ob6xZO$x{39o5cy@C3DY9Hud*@?!n@ck3-nD+O7Hv@PWM=zpz13M9^@3BE0(Tkn*v)>n-QQn5%fpxp7&HCL"
    "eLaI)`Ldp8D4(XEAjFYX>(UdRno))ob|RKF0m~>%937#^I0ls4>G!@JUbGe`5pdhpE_*?_|Q<rry*Kb(;3PvshEtZs2Po53@"
    "lw;cw>I=po*;@}W|Vw_xGmlXB!$!%*>wt~Y;EH14?|jwFANZV?7R_VOCpIlje*{GowiG7{HbOI!VudJd|7QVxsIqd?K@qVDe"
    "R&SwK`R4?(y$D3Q22|lqo;x{(?d<f0R-CtuXhWF1nu-PR{<gosCXSh-19O8_*gT$%_c}&x8TpNzte}iYVKEsbdB73HI3Ta9b"
    "-8h6azc><zOTs5SN%IJ$uLDd<x=5r8X%MJ<s-&L0bIm_Vq?!25<_h6qYhvl<IRh(`_~V9?>x~4O-0py<7<dPFo0mH1@3?~ce"
    "mQdAq=--sJJ$2_xea=6KKrtDn=)j<qU{S);3qFmcz^PmcD~QbqUU&tEmgr<YY{Q5*YcJ-UR!wI5>nSc6{+h(F?unGb0SH!`?"
    "=nWq^ljhYmVyD0OwXg54b(lEGUK5^UB7ZsuQ=0BFGtJA!BT3UPW3`!BOi@GbNqPvzHX$4jJU^7UgS<a#JV}7lRaZnVse$+3L"
    "JPbhDTM{Nl?zhm!EGD6}a<;cd-X-#p@!PJTa}<fD+m9rnf3ah}2F6$p@Ago2weMYPVuxoi0xpxQ;8LCdu1=bCScR_DfY%j*%"
    "`mR{NqD=TCtIR_~;K}F=TfXtjpWT>WO(ujJb;}@giCkuxxQ}Qjig52UZK`r^3UddM|%<wFdPl9&7PMoe_aU!rfG-F<jmv(nL"
    "Tog(-SyDNP-fJ&nFYgw1_V!Y9*==_)ev-F!HX>IYnTgHiEf}03KN)Aaj@E`raUpoNdIOQ+YIm+z(|+UB@udSJPb9tb+@XER@"
    "Hy@}gY{@UP1{?~CF)HboV6+%3W2$qQuy9k+{z4L>(Q~V^}M_TZNs=iJFC+qi{t9nrI%(f95J$u$w^GdZHyfw9sflj9ay&S#3"
    "+DA|Ciy>P`s}$cx0KEASp8oxGy)m@n%jQ^mEKURuC+QUp$?uvoM9P&*xY-TT4h->;8ReRnGUfgh)#JtKa9_A;F7ZG$r35y^d"
    "VJgMCerdH_T+Q$8r4_2mbvQ7rETCsX8dLY5@yZx}(Q>eayh5_L6Ddub(gfTP!|=xbj1yG|m$Ur7@9AbuZj;A-N{A7b2RNFTB"
    ">E&P4dJByd}lf84ciTnAdzuM1ytYfyH?C23V?Dp_-bPv6?mU%~04`tMrL(kIK&u?u`HQl+k+U^?Q?=yVg)(p?F#T>(z885aC"
    "z=&*XFjm_%%)+*l9c^^cDd)OV=I7ynQOAx=hbUlF2kNJe8i=gU;3)f^%~9u_7yhoZjPL7=^FciOc!PMwd9!W`hGbU=gSE@$+"
    "r<6+ucFkD4ok8P-Jl(%&MQrs^#`9U8Gj%)X)sW!hsf#?=Sfv*^-{b0ck&Ss_1nXN^vDLK#rCcGAn<)7?-YMBNiA3X%CsqTM)"
    "(>AYY*`GaV7rDm)1veH<@S9nME4W-fx{wMvrgBcDkI)TlySlF1GbRd?&UaLqLZk|G~Gd<;Nrov-7?p$w#Iz4GZN*<yme}@vh"
    "t}0}0xN8hPv0+vikLnyN<w|B!tLibR%d+o4&}zH<k`!G6TS?qGn1!K&!Am1nz=@xs{W&GQXD^v`~^0-*Kg6M#KR7Z~b1SEig"
    "1n!ycrm8$7Y_Z2{P+B$6eK8N~#YWMFlv*GLMKE-VRWn4M4XkC0X=?*gRHTVQD$3OR2xa4!}H85$~rPRstJK)Ko>A&Ek)7KW;"
    "vzRiQmumX%gwRF9$T}2DMzM8no>p%k%2Z|5J>O}Rw|39h0=c1QQLM(_cWU?h$Ao_$lyhJA4KK=F{neG^k7KGjbEUdIg*m)LU"
    "6SM(l+q4ruirE(WFn?8I~8NZ+eZNIYh$Zn&{W4cnHnaEA2gH4_gxgc;<}&uT|^Fwi;K}NpT(3qj*clT6&IVsKDH=XbkA@&0$"
    "R$brQqh5B|FW&PNNJOEi3hTie`ep@4W8!bDH@+C`-}f8!88ZH@|pjzax677CzLMnlOD^M5gBmpDdU#^_$(p(_RWg_7}bQLGm"
    "%sKx)IwaCX?hGfdiMUV$4#Q^k*L4HC`pGrVf{I|wc&2FE4Fpg+v?pdI0j%3t27a@Y>9dJxWge{Y*-0CtnigUF7!z{r8;L5+T"
    "PB<QF7-tm{4{9nEvE%i+CUydbqWDGEqMG&>xPS;8KQe<?TmydGLMN9E-uHj~mh11l;rgfUMDG8U<G<#}wGLEH5)v^S?UcOfG"
    "BTKLDdgdB(UhTkSj}=yCr6c5bs$NvKhkSGW+15V2-c;T?vP$gOlE&T-;}grDaM~m}56(FwUtWia?!mu9Ti0Y3h=uGSi${WXt"
    "5s-Vl531^HBJXSt4{HV<wEX|YQv*9dmxpGdiK1gBHL~#wl7_mtJ7OBWZ|Vn!puE9JZAOFW0q+|tU>;h0iu`X28dC5IOXw^Rm"
    "jnJWFV|I^9oNlbiDQjcgs!;xOdGmTfn?gS_!m8TFdMFVDqHd;}lB!-Dj)U5J5Nxi;4iOS@JgQqi@KbxR0_vtBxgH_2vhnKd!"
    "lhr+2d(9~QEVeC2C|dwl|(PoKb7Ad;7Oi8N6dNy$!OP3NLP>*gV(?YCTA!)(HE_sGR_Zm(QC!(BYxy_>LlaVg3nlh!^zEL4`"
    "tIXb0|D-LB&i)>Y9Npk#h?NoC5fh|#e%E`o%0UNFk`MkD7=)Y#E0&S%H018iHvX6D8$UArR$tn-vxe-lv$n*Cmu^VzasnUWg"
    "gjZuVc=_bkUe~%jk9Z=l;21$o!iYJZ27`WRi!Al(?QtwRi-dr-BI<Rpg3DFE5^OV)$PVY@RVS@T+`zSH>`(_{1`YBH$Gh;xE"
    "NMwR(uE2!?;k0GY$CL=^6XWR6j|#kC|!{@51U+8%meQEqjN4j$wT{+JWRO9lI;B$o!ryu?Ss>%VL1024ly6C9G?@~W<#ux=8"
    "FjO8^QlUH8OTIgx7&fZyh~qhd1o-W)AbwvE}GrQ_B=3e)XzCjleErM<=AEa!*J*mvhT5k4PQ)OknZk$(cAsVm}SO7X_l6(<s"
    "X$2;nlS2osJuv@$50%<)I=>#GK0CYK^UsWOh^H)V(#;^fNLLd&p}gF`jwcY$ZH-D4`NeWYJKMHhAdri;3HbVhTUwLIXYY#3j"
    "7(2vw5dqhS2lC1O7Jq}bJjDB^CbHSaSZvHX)m7IQ^?c&U!t8#>(FS71047|ExB)2?vMGToViwlgucZn<K`=j}DCK(?@h{@4_"
    "Zpzz*;m9sMjx@D~+oG1jObY%!u86Rt7%eD^`I7nBC@8k{Y`>ji*Gb3MI_bQ`f7Wpq@9eG?52iXT9?0C($w}7@1_zU<2*N)q&"
    "+0~Sk!%c%mn!%BLmDY0HU@>@`Eohpy~});r`^UKr4|W;UsH^>-oN(-x12(h+T8>g`lkZ^4kMUSvfv}8&;`S<6dITt%v}eAFb"
    "^NTUz0n6#Dihl$y4toX}!UY@&O^DW!}-75{kf`72<Z5OniqI?CN1idni8ZP@tJFpWNiVYkPd)K38yU-Fm!0>P9|ZhB=yxJ!7"
    "umJD24Ncet4jcxXr+Mrw{@#KHq<W6r@}mE?9hI`O({2t7d)7IEI!;U4qe5bw#wgHetw4{lXj)S#0nt_q|>GdPC$s<41_&$^-"
    "tVE+|$J>tv~)tt15P@jk7o2A^7^NJ1Qw2RLmJSQu{K-!`tlc+6140?Ui!@{(YLa$g@Vhx?n*D5*>Oh>nX7g>C>2HT6N8Zs6`"
    "Jz0vR!vkatX~ng=mgpfQC4m|wUma~PWKj1gl6K6mStt2z-7*H5E)J5-<$!@m4799I9rG$P`Y3jclJOPK-gzO%w!R$OK8lpqZ"
    "6i3u%)Q4n(_LL1N$2yBB*~*^oyXQ`4Js{21{pLhNE~rLd#S(o!}axjIEeI|c8-~zU*UXAvVg5S9z-N*oH+IxKmK0Hr||uvje"
    "@Vv$k4iSxm;rDjz?}=40A;L*PYb3bCt+n{SjCiJsL}9B7bdnC|F_*@h&~1g{gm3Q71+uDrlg&`C$$^_{wJ^V+)@&-V})jDLh"
    "SfMVSK`MxOKi&DL@>u-JOvqTmg@UVq29^nDIk5AvyCX6wjnliRzF^<qvpvPnI8{d8S6^HL)buq8Pz7k5GDGcJXdzD~KHSCU;"
    "Fgx4qT!FvtlSRYH&u$x)iibpCQcI<W!X{hHEnTGl>fA;%#csluYPy{}tfaSX1!(KU)kL7SX8zhX?8h!KQoky52+z(s`xRA9%"
    "2vD5C45~GSTT*Kc_NYC8)+-JNoqFdG50o?@*v52BGQ()dXy~mp&AO8a^Iqm))sbvEiu=vvy6i1lR~`mgSar<0LPzM96xIA`n"
    ">@x2OAA9du1+5v16yt2G*#R=k<Hk2Q}u;_t4j-X4=)Mn{waj?5H6ZqAm|Qi4hYTd)KO=KpJiXQ*8GL%L0wLtLpi$c>LFI0yH"
    "@c0-fr;2Ec2d_mCHRvnnW%P50e>idB}MljD6Olz`S(=6vo>;M7lM(^FdtJa8FLp;;#>jIzADrpmjw$L1!R&48ai{d~Fg`cg-"
    "hP+EA<C<ZUJ?7&Ib}8+PFf{2dY}pi-q^ca_)zC0K+TYG1$MMzW~)aLEzJ^pSm;D8!>FHzVU-ETp_&KPGLJTwxfaxujtI(<M6"
    "dRYJg+*A^=``$F1~Vx3^<mF95nzHD)HY?X0I*g1jp)-b$Eyn)tng_7V>RPkHfOo^)ugs&1PX_?g3hSAa_BFt0)>XoBc77zq@"
    "E#LWxG&#mRu5@3ba8kTo@qZYWG)0V8R!K}`Sj=3yf1j9cQv~OcP-b_{GJ7oklp>Z8{v^%yh;j6TZbm3c1S&jy#q&b)lJZ(TN"
    "q`3MDniBelwqBWS8+NtHf5g&HiV?)&wu4wEjhT4;Zv0R7y`81$2+)>TW}xm<?iDa+{Yuhk3-5DES+K(?fQf96muW9;6C2Lec"
    "auBT(0~0j-4rGr>BtYLQn3xGg)T5KT`DccP-N$*A0-z&{ofGn@#J^WOk1&oaPii0wp&D&l%O-lY>Gh-aBf&;~BEMKrq$n+xW"
    "R-f8nbg`x6%Oz@?vI>1SB_5te@W(j&Tg?Q6Bu-x1`Z?~{^Aj$Sn^eGN<B?o#48T4Lr0+S0GE^dl_&3`;-b(*M_AXX&*a7+pK"
    "uaNOX<?Yb{I+n?S04zVxYzjKpy{J|W<fAi%S3Io7Kcv0-gJjqvu_W6=;R+p5*h@RM~-371MK40R{{@b5EG+P~Z9`k!lJ+4Vu"
    "DqF$=j@vwDC@juje1vqJ4St4mDqI1&v}t!MM7I<tTOe)9+-%)5WS4(`&@w(kj$pfgSB5OU?q(&+kOc`V{#GM%dwKB8rHOa!%"
    "4rA*L#5Hsv78CYd)R7qDHhpr*ZWLYVs<UrH1;L$VRFZ-VvXU(%T+;e@GB}<K(S<!S$T9xb|@exY9jjx9kRP4#$}l==G=a%Z?"
    "KjQ&vTf0-`s{lV$-qv-P_fsTb^wlsm>rhMaP|^uZ&4pY^76y0#RtD?OzrIs3j`|fG11hpdc$f9B$~gf{TX6QbaLkxzm_?Vh$"
    "uKW3pUP3>B5+(`L*Zl;N)K_fES}V1FqbeC3oIWg?T7cb?%^(=u-;TS@$_W<=gF;7V34b_o{;Gkwlo9;B07B{3Yi<kMp~bz(+"
    "BJZHX9ZQWuk_ocy%1=Wt9=SWe+^UceQ><RfEp)2(;OeyrRhFc^HW@Twdh=h;|jFm8RE7`w@5IWm3mEmcOoxGLzTp<`MbL{9s"
    "vTbBY)e@6mbP(FO^zL(Fn}R0i5ewT*Dm|+rrx9d1vpnEZP8odX^n|@UD`wq2t1TzXgoEi#>9fp`dTsP@0-7yc87uTsf_Rx3W"
    "0HdbQ=<1^0uR}D@3a8cAjolv7=%3CSZ2wHhZ@Z(KT^4=p%q?CKB#8+BI*r6H#<FUj?!w*VtlOY8~(^5V|{sy-_D?}b$B$)N0"
    "Ei6&_kw32jokB$gZ221(vl;ojq+M%yA!Cd(vo;>B@;XG~+|sYlfNPqgwa@Ka;5vvB_07$%SWZ&nx>-<{b1kdoy#ThevUWZ=N"
    "kMb3^q-#NVaY;QMR)V~$(F6+@j4CUGiRWY8Kdj~h&hP1hnJsibM;sHBUWy)Fg=VRRXk$!tzW@&uh`Zl(l_b&LR80Zwb<(kEG"
    "&>WwVmCyGeQ$eC}&(jbpBL5X`%VU?$vY0?p;Qx1%7@gX!@RKQ7{6H2mKbS?4(9c3>a>U<<b<w6#y(3awpu8Kfoj>U>k4`kS7"
    "U6mA;NM%1Q_)eA#1M8;bAs29vhJj`b+F6hmC_+kFGCZrW${&b3rQGL+Sd?_%t2?nl$hgZJVXSHS*)2ER=1{m|lRk7_!8=%vD"
    "nIgFHS(pu90f8^iktV$q}SkW6njwOy7;8Ngf02FA$%V(vX2>vBbcHk%|y|LNyqjR3Du#Kt}WPG_XWj&y3gXa+B^eAd6TeHDH"
    "9s1cxd~WO;G(Sab5Z$f;Xf&`I}+(vo<Z}`NDl%#!cBSrofvq8p-ixI~Yf?K&pl$y&9sbYVl8GR1<)Q`5Mn)Ms5Bc^FkuBZ1P"
    "ZIXj4{8<l-vK1{O@Ery&F&w6le-pm!t6(rvHcMrPF6TppadEkN?HYNJ*a;*4%0cQXaM{_B<cY<3q}^;wp8lE1rQaZJdt&k{p"
    "VnjaUX_+o%B8k$^cs>`SJ>V%oc&Y7$tc<N2(toH=e^xoEw`K3q4u0RiQ1_~!O$%s*nGk_{&NoYCKJt5Xt8iR7T-}YQCU0g2x"
    "XK?eomNmt7228=RgNl8ms}5u!ZEP8jbD)kJC?mOhjG|$1AiRH0qeh4}lZ1P|X0QXui#0_YGDV-}>1Y9V04c83tk?O*!)2Hfi"
    "zPK8+iz&lv^aJjPPbT~Y<WpQ8Jah^#CO!lz+ZikfumNrK>=PI$(rpfY|%MK&Z`7&GBD-%h!-tqMK!x~;zPk4p5MQUC;n3!G4"
    "u1G`=0$Lkqjr99JzoqEYB}&rCf7=SBPm2q4Wh2=^^_&Ny(=_Ulv^&enmLxYf%m%WC+XBCFqGv)h(p-?^!(Jn(5N7^R9EjM@S"
    "E1lAwIy>Lt?*c8Wb^QCTi*3+J6_DrJU%RHFz?y*88fG3@&L<VMm2s3e*;K7(I1GjKV3{(vO&Mg{y4GO8>KhWUv<A;CPQ>qog"
    "M8b{Z#xPqgRDEkyqRju4tNNeP~6+o@5{ySO$88MOXI-Lbw1W23}9AuIoz?ri7Q#vqQv}p*E?WUt0Ay+acNXESob~|{F{#v|8"
    "BVv0+b~?86aW1>u8ax_C^WDCk;jt<v+7O5-SfSd*rZ`er3KGyXeS0COC;aBcEyLrEpUFdX^7Rk*>i)w`Ge7r^<5ng+C-fyh$"
    "sQ5<9q|*O1zhH`xNO<uxzD}?4kEVqy3*hhQnq>9jK?-{V?*f37jG&9ufbNbLlo2l@gqrIxzQ^%!>f!-1eu8g?8!%7?u<SY=K"
    "t;?x9%RpXuhMh%!Y3fd)eYaclp$lM4^2S9n&$O%Y^o8$})T)&gs#!1kLlk*w%7WL<?=ZxrJL9I_5vE$6WB}d|uYS{#e$M|D7"
    "yr?VozKkPL!&_I}o~zLeGXjxQw>TVk)9T$#sP=gXy4BzEi1_UGmM?;m8YM*jn2%`ekZc#YAWfB^COe?+FG)W4uHIMYIYzA-H"
    "&J&|cqloZnv3RHElC~1QT5_~;8rv59=lc!x-QxGYWe1~LO<qM|eiKR-CYS3_-M;z-7jPDTBs?(Vkym<S%w#BsI&ojq;)cxkT"
    "&~ur&e%A_s&{IzfkL_^@Re$SbDJb=f$vB{U2^f?hcfcABO9U_O70`f;bscnC72NVAC)Rd>@tCm%8VEt`YIL6jw0gg9mc$~Ml"
    "70gXEKH***s)xZ(FC-a+IvQ$31~YczA+@qvgI=4MU_bRA`aDU=jz$%_Os4w@i!iRr#1c^P!-z69-Xh%I0MZDP+;ubN2mR{cN"
    "3Rq{nWE>w)MG}#>4*WosifWn)VeAD0Y4Zed4S``!jv|n-QNj?XRS;pYoi4zdHp12_yeo4`kiImp%~S`XPs>dg6Z{G&-w8+z("
    "oCKQe620(F2rSn>&wN6hwqXv>G<H=w(HSaJ^x#e#oCKE{WneaJT-5^!j~Rwx-*?njro9j=Aj^rKeZJ0{tc`QEXWs_&g9jpV#"
    "fxe$mj$cojE2KOf0__*+f9}=N!f-zixnOK*L_jo>0-r@&<1DdVt-3{*B-+n02HT`j4ed#KhIj8cWt@+-u+ub7C@!RdDK&ak;"
    "-$!CsjnGDYymySvH#K>om3{k1yU_o`BhYaCaWC&xAJ=;8RD+g;KOlBKPwIbs_)7Qu`6u<|ZQ`A|`8@*$R&yjp@e~%Wx1K$4?"
    ")IsteP$|l?8q;b@}qgr#s1VO7OHxT@^WJ$<W%j(gld5^1^g^}cS8H~3jdu4Lykx%IXO2<VO8^6`z~sF?-&~R<K`gDx5`k+nB"
    "RNWzR_zJF{^y)**E)R9Ozwu$mL=g%~U0Jv^1qZ+dgYsroa0T=c983S%+rgzFBk!gy_n#H1K6Jfg+Gpkc<VnKW6nj!dR1~73f"
    "dq#;OtP0-wlM#NSxt1|OHr!+<xL?MZ{EmUvCivZau9mk(D9!6dVUPl(fctz0`=xpuU2H6Mgox%wZ%%9VnZtKTPSb?^!;8{aL"
    "3p*UhAMk|Fu+ror`7KQWX!Z`zGJ!0@Xu$~?nUxDT_m-vGWKa_8%N@h_S#=avmQ~v;svEb;IqHx|_Y(L7QOY~A9%_G2!brWeC"
    "qXFas?Mm?#wZrDf0s}-{n-gN3r83dDW2=C%8x%=}3OOu#WmztNhLE6vuW@tH?ym5P{k;bRo9j&^og>|_61BO<^3)>2UD=VxO"
    "1V<MPQcZYgQYCf9gk+VEi0INm7=35>B7p<)OvI@UB7E~B#BMH33(ssXP4KM6lx6LNu|LuJm*U`dS?0^`<bGvb@O_!=$>rDFu"
    "oanygg$vEB#clNk&VkYhRMahy^``ekNN=e73JM+NptJeB#UIm_Ck~rw>s|ItDK^c+6^qQWxV<_F`P5gV_Ge4gaUF$^7szz?t"
    "&5_4{Si=NtO{2>SgB`u+TmgoGf$#o}I;=hj07xgfNF=#?3{Ru5$tj&%vJ@+N3tFN#ZVALb`znw2@<GL$j#$;yDFX7L8;Q_sA"
    "L@Ed(p!;Gbsr;VFR@sX8tXXnEi&M$<5Ke0jqF8lxdP)MUE3eGS?w1qcpS~?*j)Ga6zkSe9P;lIoCj-0HoCHmxGy(VfNx*((E"
    "F$i@fnm2?R?i)BMxIyHWD7On?T0^0)#ew`u21EP8h|FjEyEW=47Fqm-1~TI>BLFxvN-3LXsEGB+^vR@{T7u(T7&w`<)dFWKW"
    "%nCIz}%wjB?`6?kU1i^Ii%Xao`F_#<7ixtAU#p^%RLhz`o&OfvbPUUGtmRdqEgp@G+`$S;O4UgF~q=~CIAOQu^j`Jx9r0mKg"
    ";$_;%?eEDWOPSOT3@Cdvbgg{i4rcIE;XK0asM0zF|5^mXh@MA5NktR#v)zB>==EiH11Pln9nX_BB#&6=-^*28+dHwTn#96yk"
    "FcJ@&fL{;S@|2*D0vBg)MSHOwtWQ!@N11y?c@))kQ4OAY94WoLKx8na3$aHNd)vpdFF5n&=6NhD`Z$-Bqfkh<rhRUzdfn_a$"
    "q#DtEET`%z#_7Tg-L9~?;JFyO8%?yU#5s4uM6aWkBOzvUgtrHYmX%QWX?&I7;t&`z2_on8;Q`8ORJOp@5$``_6$OKDUUiHf3"
    "nW*PmP#bzymw@m(w@1+<?vlYHGn=6*4Ue%~f<Z|EQ*O18$v6okmv%rT)kK&8AbE;FhdY9g2#G}A{^hY9LTRhCdX0Uvv9fG6l"
    "`$&A>%Lg+A-acTGC6B3;1QH35F`=+j^%MfM1iOXYUM1-$VlI?f+vY+3L%|&n#4CekLrL^dNmb@;$4xkI21x^IY^_PbY6%}Gh"
    "Dp7Y13R-+59qKVm!=NV5==#oReak%FWlboO#&XCE-FSQ;u`Ks7N9*Bu4+>X#owsrFxlew8!>U-r9z^M_*{{$gNn?Tl-qI+W6"
    "GFuE<h9_4IJW0zW&_9s>s0zQ|xT!eRcyhvlxs6t0IAd%U&He!J3pN8f5|zjajo28Uk-6W~TLsSn9m%VFaR$;N=fGQ0qaP<vF"
    "`ZhIO-GE9ejKgcpD8j&dXQ5lhF#Y!Fkx5HG*y+Zwi?8D7CHCDx^mi&-j(x=|_=}|9w^sY~@ed=|qp>z&<tHTQ_nFhgxwry&N"
    "LkLpC=>dw&z);&o^;yhi5O{F8e+LWXb}<*w(Veri)V#;7;!%|}i5;!(yV3;w1o5o>FJH!n*B)%P*x1s7c<Tn?nLqVxS$o=_d"
    "e^lw!XmF5s)9VT09&9he3bOwF*AQ@?;U;3XTZ7suhHj_W4w3t*&r_?MXgSVT33!nAY{4~4Snu!Z5va><6*}JIKm8ZQ&n!z3^"
    "s;u5UW;F$u5?d)Z*%o_(1javy%4bo_$lrPS(SL#YOwy9tWhah=aCnt&tj3i>Q*It=$X_)0qNY1VGfRmX#HT^WHYf7T0*h#c%"
    "O414v{W0z`D~t)1UHm&~v9sb@n_z><E3=u5LitQ8U(+IuJ6pdD{rVB{KB!q$}=@V`HpUymhImz`8A9qAy)p*@UW&v=9Cd*^!"
    "1%6sS2b+Wv)X=a-g7JS$7-f<66`qaD28gDzYY9zwU5F-HzD7Jm}c3%IFXLMVHWw{Vr<ti|#gy=KETR%F6)dOGrqjP7GzR@fB"
    "Mo8T-y^`NLH%zb9x6U1<P3nhVRy~;`lz$=qO6*99p==sEA67@Q<@b(}77A&hgGZ~5??3tq03na}Y5)(^|4<F!Q6(TCFaFY(C"
    "3{M&byI2>9)ds~9ZgA)Orc}TkX0)#bmF7KWdF~vD|7UCyqWGV*?`!m2Bp2c3>H!w^a0cB1(7{Ir-|G(`Nv<DNn!890GZVz8%"
    "b}?=Xa7l{GWXJaGsk{Lw3EK(VfOdnTK(c^)>$upZ-td(@PBN0nl$17BpaN`@U35?bf}z71KpzPdvj^R%9h2&%S>zB^V=>Ad9"
    "MI)NK0=lShj4R<tL@h?~48pw2r;LbI`=YIDuhLKH`R>!kZ@Z)H{XYFCy+Ov$*3@e=#m@`7+Mz8Hk;Vf`N}0aVRBQRo)&yOhU"
    "uLtF&gBQvymgCuU|@xB@RFsoZZ$Rj#*E-&^>PC|%}0v>|^H^TDDW7C1;Bac|_&$clCCY^U$`EpS*Q0{391?X78O>IV=xfLP?"
    "8gRW^uk>crFju}hB#YQS5aa>EafYgFX$J&7)kngZj*-G0YpJG-BeV_6+$#?=c-2y-fC*miDLE&Gx8au`+&qWdK%9XTFb71NS"
    "l%hLMW(0*#Ez2i8Z$nc$Al{7*ru2+SiDW16e?+2oV<cS6XVve1a+otn5Z<i%Hc2_N}Sl!!z>NJH#3uOg3Yk{Z_LubJP(V&Wd"
    "`c-A@mi-cE_wB-5H#CMCT*1<@DEG6(QMR<%TcZU0Yw|xDl4Zf$uhZM!(>;h_ADVTvoX)7hxn@&|bU5sI&gGgQjgygOC7(^54"
    "~QC9@Z}k*j5gl0cB(g<K7zg0hYGkx1p}MO>410e=_0#`mY;hQY|~D8tH@#(R|!g7It-N(@t|m}y>=2Tn>h1e_Q_&sWEZB+9U"
    "=K?1o>e@B5U1unu7EF{)~+!Jq~jo_vFXYo=2w$`~L?7Bwm;IP%wz+_@IUfL~Z&YX8eAyf+@nGl9%Fl4zo@j`tMhnB%w+-U7C"
    "n3#I4+^AD-p$2uj72!~XX2~+euMJ8!cgN_RN@@Tuc6h!}(itS4%+wAt*Q3Ko04xk6GaS6>F6qsV1yP&}xGlvOY4J)`&-u33T"
    "$iS!9){50CN^CMgAb}VIbfSHYF_sUX}#6Zt2fUWbbn=cl1p1;?RcB_ylaNPH?DW3ebNE!l-pk6ZCPHtNPc9FXWwCl(a+#}90"
    "ByLcy%5-Nj)4rJBK{6zw#v;un-l43CVArbhTA)iIf5PSO{P^(UNhJlfxF|3RG4!+x5N(ZXgqi2Ods?XK~_;5*|ji137;j*uV"
    "gQJ7P!_CAc`o<t2s1#stPQmNOtCgzLaQIW{4gRsakYqr*yw17d~58Kvd-6!JV{N6b`v@a!2Az%#@I(C*72?T3MO)JwyV{%zn"
    "&d3oXJIWH|lthZ<+ixba$q0e=75Y8%E3qze~Fj7E7o9lL(4Ru|#oB;*JE83f^{`tD>`+e~cJV(3*&o`j1>b!{XGlIFoIO`q$"
    "a@_eHN_ymc7eQQcF|=mfMH3grVv4(Bk;QfIM(|4g=%Hui81IV1sElMzIktsIRvbzbX+hPbT*%oDAeaq^u-;ow#QAxv{)$?FP"
    "N!QL#w?vMkF*;+R<Z;9*9%QtLI)MCEzk{S60xlnaO3MueqXHrerqs^ZDj_yTsn5y)(mWG8QTK0oervDY^(e{Y^wye<*v%bs1"
    "G0;2!5Z*=b{2gDK)m$b`VfmB0AY|N};L@`JN!o7%Za&nqKjgC=%;}Pc-MJ@J$S>)Mn>K7vIrGS-&DVNc3ESk8!<b!9TX;v~H"
    "I-!=oc_F0aM%!q=BKj{A4u=<E9pe{bm`cI)|-$g%>XpEuB<A|+f@HG6H>I~U%aUyUZ0XyaY*4+}t7KCR?62`oB@>XI@?28pZ"
    "+ca$7T5)=1SaYIb%dw`UW6>Hc^^P658h?d=wl6RCMN1UwKQFsWx72DU!nx5@s$eFicIzUg)ww^ZIqj{6{^!3n@e}-6}WhJl7"
    "pejd|G4LYdf)f;Aee>!FMCeti20<_P6v`{uXkg5;N-H_!0p9K8zW>_K5JPt4fW;!^4#BWcTjW(4#2EmVKTHp4#Mu&#Av#j7H"
    "?oO@-3xKLDPI)!LWP3?p8lg5>=x<<lkKu&;E{|IR0sJ`iW{p4Nv;Bjg@;XuV6ZS5AlLwOYBf0kpVWFoO+Iws7iE1_8pY&9x)"
    "<}&+PswEL!me4CaCt+FXXg8vYci(dL{&i-s51Nj*Di$5Xb(Q#jz+Clg#}3lgvDFY)p^&DfITr=<TiDBUz6fRflT3dO>g|R15"
    "NwARt!9E-Jy5a>nooqhy5~R|vgLz>mMdV-R61(r;eKtk+W^4qA%w@(|OsgMW~fDr3j*O1w40YifkHc=~2h!WEJx%H1SIC_*+"
    "|x*;qP;QoCHVW`eyr++)X=OET+x`k1;F`{*g5F<rPML`-!h!qq;w31uPv<%p-t_Zono%?=k-$P<9vEO)<-0ttSJgfP+d7#Iw"
    "lwnl}ik#!i-PdB0Rlb+y1_J%2(f=$&Oi*3Dho6Xt)ExuH#Pq{^OafpO^;$kQ{YI4-<eIwkp$#(1FahIkT#UQ#K!$mUR`-ou`"
    "2Q;|d<_d<h+C?KXXLOg{0a+CuZ%7H4hug@T=?)C;ZSMeg@_S8(NeKklP&zHap89qy?R{u6&9YMe%*^Z`oce!Z9JM^FWZNK>%"
    "(!Qypcv#%p&Hu<Celq^>Ir8R=DX($juhhhV-GD-jHh~GJT+4O{>b22ZX7}vw8wg{eTQ`dyrXFZTzD{=;6IZ!i35V6&IO+R`^"
    "jZT#iOi$_kZ&k)JeMg1de^M*sIiU2j43?8`zVTr5wYE%HCVn?xwBi&ZGS0%vSraU<{X-n+s__S*ya>S5*KQY7cSzje~pQBqW"
    "0ytIVq-f%=&8oVXRmK35J$FptZ@yB10$H%X~No9YkALQp>b*CV|8Ml77M`kh{0o@=!A?fY759USUyp?0cLRRA7nZRtxf|+Xf"
    "NZi~7hc0+pa4tn1!xOu!IkaJ*P{cJHmkJt%xxtwD42zjp*b8<fh0ka6CXCeg&gh0}jp}GQ0B|Y%5FvCb)0j~KcP#_dZJzW9w"
    "cqn2^5xrfz?-N7_uEdPrs1-4o~y?-QHW{Vk({p(Gv{UB?A(K1-#a?%HMZ>3@3*!>e^4!XDu#mYyX8_$+g|jNdpP0vG-T%>xd"
    "2#4hZKnzCb_gb|3>`z>V-v2a!KEr<nlA*T-7!rPhLNpCtoSI+zPs#PF)3TFa%9fF6@=p-8=pI5L7BzN$?zw&b^Mjxc~g$PLB"
    "Vh${fFt;y+9A<(AW0!JaHMeoFDOGE$1KL5g2NiZ4Nm??H<1L5godiZ3q3_w?OK@xS$u0&1+Xn?s4>ZZ>t6DE1JNTtnhDDIxS"
    "z0pFk&q19MqdVBYx+2QXBW5xGpbv;)^0M9o=0WzIS7><JHR=@5{4E~yOXK-_l;O6Z2Ih7e7!;57pk*fN5WGL8Q7z%oDb9%uN"
    "tpha@nUm?}9G~2r)7_lItL*+sadD4ZX=T^_4Hx%_F7Ez?i<`C%eX>gUjjp5Ni>Ck}(1S>l0MBT?f)Ykdm~NX&iF4fDCy%FTR"
    "qz_C({kS5=N;Gfs^YS$+dlB({Nzi^?Kk5jei5+p#~83e^)XaR>HE>VOs}N3&MyMGe$Id{LwD<}0}?xeH0%4VtuGa-;GyF>>;"
    "LmdahF_xxzh8eo?eWogJ(zIg9Y```Gxb~7tVwK7@Y^d9WLFD32Iw4kNU0cGC3RW*mm^RC3hV0SEj3q?UV6mbXS%;ida=YlRM"
    "Q%od`p_UE-uD`=g}c>Saj35|2ll&-T9uRdG0*BUWh@{h&g)L&l952_L+Cm9ga9o8Nh44)h0<bic(I5J689FB4yqm(3ICO<|R"
    "D72B-_1KiJ{lM(=nL~-bw?7`!CdKp+rypYTl!h_J4I{MABtIGp)nhFE5`b53C4T9rG4o{a2wxcj&xhZPHYAv5zC_7B{;EN12"
    "2m=mjUXOWtuwx-w9W!GKt$zU}<>XU((dEQ<u#lk9$IYD!nCdAMtC^O8T)jQ&t>c2aZqfjO8m+QnOid3a_PxAz=eD2);BL?cy"
    "dC5T!3<Lw@-<ZWMJoF8LVQwYP^nGnsgqbM`O0vO1a_m2ouD32<aP^*<HT~B2t6;N1Opx9xQArUOM-$5j-T`~uj@piQ3O%dL;"
    "xV`Fizcs?|<<Cstrmjt!qD3$YUPZqhqd&G~PQF&!VzPH7NG3_QZDK@*<E+SuiYfC|<+&Rd=H#2lP=TvT|cwJK<BjVsTcY#JX"
    "s31M#i`^hY)99umP-aA&zvh$JWR%z{dD7u{pu#BzZ?bs{|W_iZ7XtrT9wWlLFxB$IENN-MWm`l`XzBSO@j_z-s>JM6}l_<r|"
    "Gi`OjCOOVF?Mo&bbzID9#m$!s{LETS4BGs_4#=tE5^$OTZpaQVsq;Och<cQ*@K|qUFbXWCelHPm;G$H+wJcqU&;QnY{))EgX"
    "Iu_fNyzC@gqw>6=9%`|I--q(ebtjUA_EcOe?!?qco|PwVx%@az22`fY)w9AN@!phfSf1I0hQpMCOqd9=`o%6o+iaBOt&Iuuc"
    ">K#p;z6Hp$cE{X4*mXPJeqguR(<Q}OYj$)WRi<lh|9h=ksdq<1#5~udsp<W{v+tVDP(JNZvX0$_1I$~Z5%FLTBTYFWKe@@%W"
    "s|gqglp#&%Ow1e0>);X_ti^(#1qka@V*B%W(U6Sw>sI`e@oKdv0$X`%?4Yf&gh|tA`)>0&uDR_463SLUKp08S+#F%lZf&<Pl"
    "xSN78!lS$)+O+>H=LG@6J)Mv#lxQRUDbTLuyqA_Pz-!m=f@Ke4s_Y)jM)jqCGre-@MotL)W%uHi04`q@)@>)3Y88n~#|l8gR"
    "(U*0_{<{UUjUjIQ{MV6;ltT+5R7O}`^0tu@y?S6>X!qH#>0KopSXvz`7EYU84Pb1c$I`HeOaJ<T<W<^FsCqIG_gop(E##bkK"
    "NqR#DWGsL%=<hyo$Nt}kw(!8<v|GN)H7GVG1CbS>J(a#s$E>&gg1&d8c-K&;a_#wS7ZsdB80({R$7aOw_aAb>10F5W{35_p_"
    "LSs|kyvL<EU$8;=5&Pq$uL?=OU3@E0C4VJDz~#*TvN{U`PvwlYs#wwfme=*fg-jl6@v8X<mCkPQ<$MC7&MeNE#pRETN?IRh~"
    "7P>+-k+2dmh^ghhW_K@ZYMUES@<`063N;rBIwPNN2#<W}kP=EBRa$z>hh~aW8>^!c-?b7uh?Dz^f+CVAUscBSQF)u*$M2QXD"
    "7at=HYJEc7fMu$v&%=BHj$UDvrohp!boV6>BT9YS!(tF#GUwr=L3!Sh0O%hf!5-7CP8+^94x>5yOr+P;2m)aG4DW~z35c>rC"
    "X60@Mp%K8oSlBE6$2Zg?0Z+%icr_FMoF9d14SGAER1yUcVkN;!1PWo{Rn^WBN#dy*0ewXQ^q;?nZqnO(iH$z^5xj$XOa$P6?"
    "-&fETjOgn$6f~B+kmfMjTj%jLbolT;_>wT-O4y*FtK7~`K6Vn#5=`8$`N|l=7&1x8a1AN10(jdwd(EW}j;`N~LA105xJcR><"
    "SS{*`dKz@CGhC9#jy9;*5jgPw{GgF;QKm4c#e)1p06Xv3oItz9R-6pd^)=<8KvO7P7vFc?vxE(8;fCgq!Goith<1AuW01dji"
    "Z97yU1jWN2eR7k8w<dD(0={2t*G6&1ID0K|`R<8g)VGd80d%$cAfs$u7|<bVS4^yf7nQHYlPufxE100ppI95G|K@A~Zlm6%H"
    "{GTM#UZPs5FPbVRoCEo;MlMKZq_iq`Ji#1=3Lu?vh&Yy_hgd%<kPb}&n^Becn-uq+>Dk!sG>RGvMzPn-~|Z#<HhLEN)ZI4SN"
    "VHjc|1_~<xQ_%~mIyb#xA8A>+r9QyXEhy4~<1ZKu|*hGWH1g!O~`Flj#W-%woFe5!f;g3#nZIPGOTV1uwH=Lac1I2vMD+9Dn"
    "K?swVW)ELBsO99F2;iBf(njFVwq7u}wkyjCBe!jsH9bjZZuw1NYFAy#aZR7|m`4rFA2uJMsUTO5<79M;6&617?J!ZU0R(w^w"
    "O2uioTM->EDV!}fjQqz5<t=Kru5765d@jvF>GZk0_8G$9Bvy0O*pYs#FduZc2Q;Yci1)r3fvGtA+NwuNA!IBT?Yo=AF9K2p3"
    "@bce4ek0a4c!3;N;@pmj`w`JZ8>!vL)sEC5q2Z7XlQBC9$nD03cs)o^OOlw@0y_w!Zo3i~{nH&L8UG>#I#ty<sUsE2JAX;^p"
    "t`_DyMfDk3ZtS9Vm|i&0=!=L@7)m^K7RPO5xJL9BSSM8V$raKhmCmnTe$v2GZKs9^ZcYTfKGrBc!7tV2YHQ;9{1S}a(_Vy#M"
    "1V^Kc2@t8TNus6VwZi^1J(S)%-P%~0Q&Dg|3YU#o{*vc;^VD9X|2U>YSf6f^?qT5WvRR<Pmtvsy9hi-b-qE;Rep0}XE9S#w?"
    "{{uJ|zw+hU{)s&pT-xe`8)^ICkR)k?1Lt`S?jh}@(6QRY0ZNcNs@OEThgCptDp<4M^P$1{XnbW$c|;7RK#PC{B?629XbY$Vd"
    "bUgwtiGr@rBFszq1=imMEsr*n3u=?k!214`%uy+(aR_Y9g#!8_&EB?<OSZY{*HJ&eIJ-!dd{7~Yr=m32kVc1`!{~|AOG@i{g"
    "?;pcYpGu-*g)MYd`+IpZq#quz&ec@nG#(JJAf$AFMem!Nc3Ug$6wLfHUNYGOJN8Z=G}_*SvLK0H+r_K!I$<*`C^TYpYCCS<k"
    "kQIT`xWVUm_*J8ye*#vrWgtn9Zc>0fzBbu|#^TWfFoN)Q}3wk5X{YB{uRwN^w8%|yG^%_=2SYsr;3=~nuKDe_iWl{n<)C`Jr"
    "kvGfHdE?MOjERqFSLOnk*+DZ**A*`!0wnZI8v1LOu%@<N918`wkZUD>!R;i~W{8doQh)J~?BnWf37}}7*RPGL;(c22c;C^Uu"
    "3jtqAXD7LF7+4gR*96<Y6=(rUxX_xI1!1L!2+yvW*6xu8h}W_hGX!l@lZkt6ajg*V<Tg*$+lW4xD*9e;oHZe=FOY0sH#FpwZ"
    "ny#X2aF&5q&VF3Yl~VajA7fy&t%zP$mp3ss0m?K*)&348`F-m1x!M76|_G+iB|W4RXwE6lb40gnsFg?=m}D&OPf4kPv<;&*_"
    "2zL0s-(lgbx~0Nv7#hb3N>=TBT(Ogcd@!0O~mXH{G-VM3~>*gt0I?>cCX2E~@6%bcd`WGejE{I>MP^Y@aETK>XEbHSY*yiWm"
    "q{s@Kszo<g}108mk^hBRwQ4!`DxsgGLhw%4#?DS)nDRQyeF$9*knw|?CPTtG;v)C5p%B{8ObRcV|ng@6OVq?26%q@?+ux305"
    "Xal_>wt7Xd&gzT}bR#F@Tdd+g(ky_R!reMMlOK0S6$DcUL%CG{bGhmR{U%MAJSI<hK5Ni1LDx;5!*M7ORB4~_L>Y~c3->5}Z"
    "i-=dMTH*%tMn%R6IHHKLR=i#f0}gB70ZU(HCFrJ>EeMXZY(>wLr<kyuNy^vHsQtj-RsRP+kOK!#s;%Bv$ZO4a%SO#Xm5Wg)l"
    "zjxoSTYunWv8cX<y-HY>BN2$CGJwuE>;Ech`2_75Ybbu@OPPhE$$uRZTf2ub~{G|3y)MLJC!M+762)ms6+yIhUjfRQ!dlOk5"
    "O36%me+3SoB5r9WrpNLIytZB0)TC+aH&+g+No#jX+Fhjl7hXjz7lIjOtVRlGuXY06+G-kUHc!*de3f6kF2`fc$2)!#Y8=O(t"
    "L!L$PEQKirlIIbHI9kzqgsC^2$-U2=Y6we1){ciDAvuNlF8bQX1+mtRq<%|pZQom1q|I8T552|nMxWAW`cTt4+~Iggz_^$an"
    "FB@;tuX+;3@_vqX;%_{sJdRB@BUwm|A)xxu5`|{@fY(G~Hs>5&o)<6HPpRP1~?~CLsEd9rqnOQ(I5biHRF=AUWy!cLRpYMDN"
    "4>~>=ZYTvcASgv`CPE7vI(Z2u7Url9&DK@V3_gw7FO-{r0}vH0h6AT$73vsDRLQjsYsYfX3Xw|2q!-1U>`Q+ci6qSrimd9jE"
    "eNl29JgC)b{*kaCkK&8&Ah>9F2zG`HTSzFtQ88aYTV2ukBDipWvK$tCilf0Q>sAmLalTuS>5F6IMaYcq7`I=2{9nx_z=84kJ"
    "X*(j*18FQl!ZsgTUk`Bt(hU9Hn?miaAs5ZvT+|5c<1ZOQ^pzR(0PnDH!m`RrCncezc{?kL_8*ecaM;tD<zEmT9=_g_r>ID)P"
    "djMizpZC6I3`BNLGSlx&sC4eNy>zj-uE?zc8=QIx{II1n$fX5FWn2r)}wNr+#~H&rwO+#N-K-;yEa<`cdoWW@M}GA45@KQvx"
    "l;y1p$jr57-kks((7??N#QbH%)_-Jog9$Bl;w!$*-uGq$_f=SAd&B}c5)DoWj=s1A?kH5|`MWr_d6(UbTevPA*sIb?BxGZB3"
    "eS@)RN9?3qV^0fZDkxHwE!n6Wz%Wq$9#vB;=l1APaxn}j9_^y6YqX73WlAie5IbE)Jj&yt)6zH7xgX0y&TM{`<hZkA#FoCW!"
    "1M$Hj4&yS&F>C$$Sl}-fhxBAxCqeGw3k;yK*bbYP<mMu6^{(v)o!A|RJIJ9VFCo6w?5DAv1JFiGQ}ly6w*$xK^Xx%E7g#A(1"
    "<N`U_{N|ySmwNU)L#%9quXzyOp`FB}D;CQ)equ{i<u%D}|Kwv&w&{Y-!OX7+#Df?XbMf0WJ`Wzo<@B7F5hPzJJOXNl1!)S!C"
    "}X)8EuS-<M>C=ajwf^NVdI($w}Hj|%H{71{GF-J-i!?%yX18@KCh)^iq-yvJR0y%*LSjR(ox8Yc|58bAK7dExt-FH?o2qQHJ"
    "^@$1|9!x_&__%3&y@A`Yrw9|5Q6hs7*-K~(u@Jj^>fvcEy3i&(Wzg{d3B*N}cIaIUaC#{6?ilztSY0{)vx7CafN3I%oTrMf7"
    "48`Z%Z%Zji7bkYvBT&3jPX;8A>28R(wn9kV$5=h?0Drexo$s&g&_Y@VJbzoIv*jx%Hky2xw%WcA-$<H%%CrQf%GW||Ntv05l"
    "%eBvqrY{;z)<e-b#;^D)(Qd%0mav&5^V-77H<q6q}_mh^|XBpOYEJT#~XSJ!YP+!*q_rrtn3|<b$j<uY&Q5!wSz^l`*L4nro"
    "Z$4zCsN29j|4k&lV~>t{ZLJsA^r=a;#94#q{A&_GJ?QKzDTcy#y48?j_iQ^7nBHtLHxJUe2`rUV`oHkk_p&YNP@h+o>0;9<*"
    "v1Ojo<fo`|EE&8xQ>U7S9C{N3mx0Gy{k$LJy~hjqH^QYIkmvgjgRe?ETE#mVw{&2zo2Ote?H#rhasob$>vE0j;fIvZWI_5Vg"
    "b-{XRiZX_~obY#>5%CS;enLKH*7v;*PZFojKn7MunN30wUSfy#4>PYR`bKl4IRT|5aGl!H#mO1M;zHn5p*{sA%*6ua&_^@^b"
    "Xp#L^Bb=prxpvkLmg^5Io`)CgZk}1fJwZUP=ch=Q!giXD1>`r;vm+@fxcW3zZ-|bf)t#~_7896aN=9W7+J3QJL^v3)s<dSge"
    "JPi~7N-FaoXx_~7J~osjowiqU<6l5Lql2fwmlxylx*1TsWg`m20|rqdt{N3a)i(<hZNt+4`;c$n8KAty70Xwe-R*BbH>>^fK"
    "@k()95Jgg6xTYW<RIxy^Bx8x>$~-oUcK<y!UP`i}q|+iMmLrl8kVqcfmhX5D<N%ZGDDU#E$3Fr7LeLM>APT5?DoKafXIjuj*"
    "j1^xa<$)R$uU$mtH28Rv$hmY;2#Hq*l&oyS_84$Mw}@c#oJG-9L"
)

_fonts_cache: dict | None = None


def _card_fonts() -> dict:
    global _fonts_cache
    if _fonts_cache is None:
        import base64
        import zlib
        raw = zlib.decompress(base64.b85decode("".join(_FONT_BLOB)))
        _fonts_cache = json.loads(raw.decode("utf-8"))
    return _fonts_cache


def _hex_rgb(text: str) -> tuple:
    text = text.lstrip("#")
    return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))


class _PngCanvas:
    """A supersampled RGB pixel buffer with polygon fills."""

    def __init__(self, w: int, h: int, bg: tuple):
        self.w, self.h = w * _SHARE_SS, h * _SHARE_SS
        self.buf = bytearray(bytes(bg) * (self.w * self.h))

    def fill_rect(self, x, y, w, h, rgb) -> None:
        x0, y0 = int(x * _SHARE_SS), int(y * _SHARE_SS)
        x1, y1 = int((x + w) * _SHARE_SS), int((y + h) * _SHARE_SS)
        row = bytes(rgb) * (x1 - x0)
        for yy in range(y0, y1):
            o = (yy * self.w + x0) * 3
            self.buf[o:o + len(row)] = row

    def fill_path(self, contours, rgb) -> None:
        """Even-odd scanline fill across a set of contours, so letter
        counters (the hole in an 'o') stay holes."""
        polys = [[(px * _SHARE_SS, py * _SHARE_SS) for px, py in pts]
                 for pts in contours if len(pts) >= 3]
        all_y = [p[1] for poly in polys for p in poly]
        if not all_y:
            return
        edges = []
        for poly in polys:
            for i in range(len(poly)):
                x1, y1 = poly[i]
                x2, y2 = poly[(i + 1) % len(poly)]
                if y1 != y2:
                    edges.append((y1, y2, x1, (x2 - x1) / (y2 - y1)))
        pix = bytes(rgb)
        for yy in range(int(min(all_y)), int(max(all_y))):
            yc = yy + 0.5
            xs = []
            for y1, y2, x1, slope in edges:
                if (y1 <= yc < y2) or (y2 <= yc < y1):
                    xs.append(x1 + (yc - y1) * slope)
            if len(xs) < 2:
                continue
            xs.sort()
            base = yy * self.w * 3
            for i in range(0, len(xs) - 1, 2):
                xa = max(0, int(xs[i] + 0.5))
                xb = min(self.w, int(xs[i + 1] + 0.5))
                if xb > xa:
                    o = base + xa * 3
                    self.buf[o:o + (xb - xa) * 3] = pix * (xb - xa)

    def downsample(self) -> bytes:
        w, h = self.w // _SHARE_SS, self.h // _SHARE_SS
        out = bytearray(w * h * 3)
        for y in range(h):
            rows = []
            for dy in range(_SHARE_SS):
                o = (y * _SHARE_SS + dy) * self.w * 3
                rows.append(self.buf[o:o + self.w * 3])
            orow = y * w * 3
            for x in range(w):
                base = x * _SHARE_SS * 3
                for ch in range(3):
                    t = 0
                    for r in rows:
                        for dx in range(_SHARE_SS):
                            t += r[base + dx * 3 + ch]
                    out[orow + x * 3 + ch] = t // (_SHARE_SS * _SHARE_SS)
        return bytes(out)


def _png_text_width(text: str, font: str, size: float, tracking: float = 0.0) -> float:
    g = _card_fonts()[font]
    s = size / g["upem"]
    total = sum((g["glyphs"].get(ch) or g["glyphs"]["?"])["adv"] * s for ch in text)
    return total + (tracking * (len(text) - 1) if text else 0.0)


def _png_draw_text(cv: _PngCanvas, x: float, y_base: float, text: str,
                   font: str, size: float, rgb, tracking: float = 0.0,
                   slant: float = 0.0) -> float:
    g = _card_fonts()[font]
    s = size / g["upem"]
    cursor = x
    for ch in text:
        gl = g["glyphs"].get(ch) or g["glyphs"].get("?")
        if gl is None:
            continue
        contours = []
        for contour in gl["c"]:
            pts = [(cursor + (fx + slant * fy) * s, y_base - fy * s)
                   for fx, fy in contour]
            if len(pts) >= 3:
                contours.append(pts)
        if contours:
            cv.fill_path(contours, rgb)
        cursor += gl["adv"] * s + tracking
    return cursor


def _rounded_rect_pts(x, y, w, h, r, seg=10):
    import math
    pts = []
    for cx, cy, a0 in ((x + w - r, y + r, -90), (x + w - r, y + h - r, 0),
                       (x + r, y + h - r, 90), (x + r, y + r, 180)):
        for i in range(seg + 1):
            a = math.radians(a0 + i * 90 / seg)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _png_encode(rgb: bytes, w: int, h: int) -> bytes:
    import struct
    import zlib
    raw = bytearray()
    stride = w * 3
    for y in range(h):
        raw.append(0)
        raw += rgb[y * stride:(y + 1) * stride]
    comp = zlib.compress(bytes(raw), 9)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", comp) + chunk(b"IEND", b""))


def render_share_png(review: Review) -> bytes:
    """The 1200x630 share card as PNG bytes: the render_share_svg layout,
    rasterized with the embedded DejaVu outlines."""
    color = _hex_rgb(GRADE_COLORS[review.overall_letter])
    award = review.awards[0][0] if review.awards else "No awards. A quiet record."
    bg = _hex_rgb("#fdfcf8")
    cv = _PngCanvas(_SHARE_W, _SHARE_H, bg)
    cv.fill_rect(4, 4, 1192, 622, _hex_rgb("#222222"))
    cv.fill_rect(7, 7, 1186, 616, bg)
    _png_draw_text(cv, 64, 92, "PERFORMANCE IMPROVEMENT PLAN", "serif", 26,
                   _hex_rgb("#555555"), tracking=4.0)
    sub = (f"{review.author} | {review.repo_name} | "
           f"{review.total_commits} commits reviewed")
    _png_draw_text(cv, 64, 140, sub, "serif", 19, _hex_rgb("#777777"))
    cv.fill_path([_rounded_rect_pts(64, 176, 220, 220, 14)], color)
    letter = review.overall_letter
    lw = _png_text_width(letter, "serif_bold", 150)
    _png_draw_text(cv, 174 - lw / 2, 330, letter, "serif_bold", 150,
                   (255, 255, 255))
    verdict = verdict_for(review)
    vsize = 30.0
    while vsize > 18 and _png_text_width(verdict, "serif", vsize) > 800:
        vsize -= 1.0
    _png_draw_text(cv, 330, 238, verdict, "serif", vsize,
                   _hex_rgb("#222222"), slant=0.18)
    _png_draw_text(cv, 330, 292, f"Overall score: {review.overall_score:.0f}/100",
                   "serif", 24, _hex_rgb("#444444"))
    _png_draw_text(cv, 330, 340, f"Top award: {award}", "serif", 24,
                   _hex_rgb("#444444"))
    catch = str(review.highlights.get("top_word") or "n/a")
    _png_draw_text(cv, 330, 388, f'Catchphrase: "{catch}"', "serif", 24,
                   _hex_rgb("#444444"))
    cv.fill_rect(64, 470, 1072, 1, _hex_rgb("#222222"))
    _png_draw_text(cv, 64, 530, "My git history put me on a PIP. Yours can too:",
                   "serif", 22, _hex_rgb("#333333"))
    _png_draw_text(cv, 64, 572, "pip install on-a-pip", "mono", 26,
                   _hex_rgb("#111111"))
    note = "Not for employment decisions."
    nw = _png_text_width(note, "serif", 15)
    _png_draw_text(cv, 1136 - nw, 572, note, "serif", 15, _hex_rgb("#999999"))
    return _png_encode(cv.downsample(), _SHARE_W, _SHARE_H)


def boards_to_csv(rows: list[tuple[str, Review]], with_repo: bool) -> str:
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow((["repo"] if with_repo else []) +
               ["author", "grade", "score", "commits", "top_award"])
    for name, r in rows:
        w.writerow((([name] if with_repo else []) +
                    [r.author, r.overall_letter, f"{r.overall_score:.1f}",
                     r.total_commits, r.awards[0][0] if r.awards else ""]))
    return buf.getvalue()


def render_badge(review: Review) -> str:
    """A small shields-style grade badge for a README."""
    color = GRADE_COLORS[review.overall_letter]
    value = f"{review.overall_letter} ({review.overall_score:.0f}/100)"
    label_w, value_w = 86, 12 + 8 * len(value)
    total = label_w + value_w
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="20" role="img" aria-label="PIP grade: {value}">
  <rect width="{label_w}" height="20" fill="#555"/>
  <rect x="{label_w}" width="{value_w}" height="20" fill="{color}"/>
  <text x="{label_w / 2}" y="14" font-family="Verdana, sans-serif" font-size="11" fill="#fff" text-anchor="middle">my PIP grade</text>
  <text x="{label_w + value_w / 2}" y="14" font-family="Verdana, sans-serif" font-size="11" fill="#fff" text-anchor="middle">{value}</text>
</svg>
"""


# Authorship badge bands, on the true share: (floor, hex, shields name).
_AUTHORSHIP_BANDS = (
    (0.90, "#4c1", "brightgreen"),
    (0.70, "#97ca00", "yellowgreen"),
    (0.40, "#dfb317", "yellow"),
    (0.10, "#fe7d37", "orange"),
)


def _authorship_percent(a: Authorship) -> int:
    """The author's share as a whole percent, rounded half up on the
    exact commit fraction: 189 of 200 is 94.5%, and it reads 95%,
    never the 94% that float truncation or banker's rounding gives."""
    if not a.history_commits:
        return 0
    exact = Decimal(a.author_commits) * 100 / Decimal(a.history_commits)
    return int(exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _authorship_badge_data(review: Review) -> tuple[str, str, str]:
    """(message, hex color, shields color name) for the authorship
    badge. One source of truth for the SVG, the endpoint JSON, and
    the --json output, so the three can never disagree."""
    a = review.authorship
    if a is None:
        return "no data", "#9f9f9f", "lightgrey"
    if a.mostly_inherited:
        return "mostly inherited", "#e05d44", "red"
    message = f"{_authorship_percent(a)}% self-authored"
    for floor, hex_color, name in _AUTHORSHIP_BANDS:
        if a.author_share >= floor:
            return message, hex_color, name
    return message, "#e05d44", "red"


def render_authorship_badge(review: Review) -> str:
    """A small shields-style authorship badge for a README: how much of
    this history the reviewed author actually wrote."""
    message, color, _name = _authorship_badge_data(review)
    label = "authorship"
    label_w, value_w = 12 + 8 * len(label), 12 + 8 * len(message)
    total = label_w + value_w
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="20" role="img" aria-label="Authorship: {message}">
  <rect width="{label_w}" height="20" fill="#555"/>
  <rect x="{label_w}" width="{value_w}" height="20" fill="{color}"/>
  <text x="{label_w / 2}" y="14" font-family="Verdana, sans-serif" font-size="11" fill="#fff" text-anchor="middle">authorship</text>
  <text x="{label_w + value_w / 2}" y="14" font-family="Verdana, sans-serif" font-size="11" fill="#fff" text-anchor="middle">{message}</text>
</svg>
"""


def authorship_badge_endpoint(review: Review) -> dict:
    """The shields.io endpoint object for the authorship badge, for
    anyone who would rather let shields.io render it."""
    message, _hex, name = _authorship_badge_data(review)
    return {"schemaVersion": 1, "label": "authorship",
            "message": message, "color": name}


def pair_stats(commits_in: list[Commit], top: int = 3) -> list[tuple[str, str, int]]:
    """Author pairs ranked by shared active days: who ships together."""
    days: dict[str, set] = {}
    for name, cs, _k in _author_groups(commits_in):
        days[name] = {c.when.date() for c in cs}
    pairs: list[tuple[str, str, int]] = []
    names = sorted(days)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            shared = len(days[a] & days[b])
            if shared:
                pairs.append((a, b, shared))
    return sorted(pairs, key=lambda p: (-p[2], p[0], p[1]))[:top]


def render_leaderboard(reviews: list[Review], repo_name: str,
                       pairs: list[tuple[str, str, int]] | None = None) -> str:
    lines = ["", f"  PIP LEADERBOARD  -  {repo_name}", "  " + "-" * 62,
             f"  {'#':<3} {'Employee':<26} {'Grade':<6} {'Score':<7} {'Commits':<8} Top award"]
    for i, r in enumerate(reviews, 1):
        award = r.awards[0][0] if r.awards else "-"
        lines.append(f"  {i:<3} {r.author[:25]:<26} {r.overall_letter:<6} {r.overall_score:<7.1f} {r.total_commits:<8} {award}")
    lines.append("  " + "-" * 62)
    lines.append("  Ranked by overall PIP score. Ties broken by whoever panics less.")
    if pairs:
        a, b, shared = pairs[0]
        lines.append(f"  Most in sync: {a} + {b}, {shared} shared active days. "
                     "Management calls this collaboration. The calendar calls it evidence.")
    lines.append("")
    return "\n".join(lines)


def _vs_winner(a_score: float, b_score: float, a: "Review", b: "Review") -> str:
    if abs(a_score - b_score) < 0.05:
        return "Tie"
    return a.author if a_score > b_score else b.author


def render_vs(a: Review, b: Review) -> str:
    lines = ["", f"  HEAD TO HEAD  -  {a.repo_name}", "  " + "-" * 62,
             f"  {'Category':<16} {a.author[:18]:<20} {b.author[:18]:<20} Winner"]
    for ca, cb in zip(a.categories, b.categories):
        lines.append(f"  {ca.name:<16} {ca.letter} {ca.score:<17.1f} {cb.letter} {cb.score:<17.1f} "
                     f"{_vs_winner(ca.score, cb.score, a, b)}")
    lines.append("  " + "-" * 62)
    lines.append(f"  {'OVERALL':<16} {a.overall_letter} {a.overall_score:<17.1f} "
                 f"{b.overall_letter} {b.overall_score:<17.1f} {_vs_winner(a.overall_score, b.overall_score, a, b)}")
    winner = a if a.overall_score >= b.overall_score else b
    loser = b if winner is a else a
    margin = abs(a.overall_score - b.overall_score)
    if margin < 0.05:
        lines.append("  Dead heat. Management suggests a rematch next quarter, or a coin.")
    elif margin < 8:
        lines.append(f"  {winner.author} takes it, narrowly. {loser.author} has been informed. "
                     "There will be a conversation.")
    else:
        lines.append(f"  {winner.author} wins decisively. {loser.author}'s improvement plan "
                     "has been extended to 60 days.")
    lines.append(f"  Awards: {a.author} {len(a.awards)} - {len(b.awards)} {b.author}")
    lines.append("")
    return "\n".join(lines)


def render_vs_markdown(a: Review, b: Review) -> str:
    out = [f"# Head to head: {a.author} vs {b.author}", "",
           f"Repository: {a.repo_name} · {a.review_date.isoformat()}", "",
           "| Category | " + f"{a.author} | {b.author} | Winner |",
           "| --- | --- | --- | --- |"]
    for ca, cb in zip(a.categories, b.categories):
        out.append(f"| {ca.name} | {ca.letter} ({ca.score:.0f}) | {cb.letter} ({cb.score:.0f}) | "
                   f"{_vs_winner(ca.score, cb.score, a, b)} |")
    out.append(f"| **Overall** | **{a.overall_letter} ({a.overall_score:.0f})** | "
               f"**{b.overall_letter} ({b.overall_score:.0f})** | "
               f"**{_vs_winner(a.overall_score, b.overall_score, a, b)}** |")
    out.append("")
    for r in (a, b):
        titles = ", ".join(t for t, _ in r.awards) or "none"
        out.append(f"- **{r.author}:** {r.total_commits} commits, awards: {titles}")
    out.append("")
    out.append("*Generated by PIP. pip install on-a-pip*")
    out.append("")
    out.append(f"*{NOT_FOR_EMPLOYMENT}*")
    out.append("")
    return "\n".join(out)


def scan_repos(root: str, persona: str = "corporate", today: date | None = None,
               max_commits: int = 5000, include_bots: bool = False,
               exclude_authors: list[str] | None = None,
               exclude_paths: list[str] | None = None) -> list[tuple[str, Review]]:
    """Review the top author of every git repo directly inside a folder."""
    today = today or date.today()
    results: list[tuple[str, Review]] = []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        inside = _git(path, ["rev-parse", "--is-inside-work-tree"], check=False).strip()
        if inside != "true":
            continue
        try:
            commits = collect_commits(path, max_commits)
            if not commits:
                continue
            collected = commits
            commits, excl_a = filter_excluded_authors(commits, exclude_authors or [])
            if not commits:
                continue
            stats, file_totals, paths_by_sha = collect_numstat_windowed(
                path, collected, commits)
            for c in commits:
                if c.sha in stats:
                    c.added, c.deleted, c.files = stats[c.sha]
                    c.paths = tuple(paths_by_sha.get(c.sha, ()))
            commits, excl_p = filter_excluded_paths(commits, exclude_paths or [])
            if not commits:
                continue
            if excl_p:
                stats, file_totals, paths_by_sha = collect_numstat_windowed(
                    path, collected, commits)
                for c in commits:
                    if c.sha in stats:
                        c.added, c.deleted, c.files = stats[c.sha]
                        c.paths = tuple(paths_by_sha.get(c.sha, ()))
            markers = collect_markers(path)
            review = analyze(path, commits, markers, None, today,
                             file_totals=file_totals, persona=persona,
                             include_bots=include_bots)
            review.excluded_author_commits = excl_a
            review.excluded_path_commits = excl_p
            results.append((name, review))
        except PipError:
            continue
    return sorted(results, key=lambda kv: -kv[1].overall_score)


def render_scan(results: list[tuple[str, Review]], root_name: str) -> str:
    lines = ["", f"  PIP SCAN  -  {root_name}  ({len(results)} repositories)", "  " + "-" * 62,
             f"  {'#':<3} {'Repository':<22} {'Top author':<22} {'Grade':<6} {'Score':<7} Commits"]
    for i, (name, r) in enumerate(results, 1):
        lines.append(f"  {i:<3} {name[:21]:<22} {r.author[:21]:<22} {r.overall_letter:<6} "
                     f"{r.overall_score:<7.1f} {r.total_commits}")
    lines.append("  " + "-" * 62)
    lines.append("  Every repo's most prolific author, ranked. Cross-team bragging rights apply.")
    lines.append("")
    return "\n".join(lines)


def render_html(review: Review) -> str:
    auth = ""
    a = review.authorship
    if a is not None and a.history_commits:
        flag = (" <strong>Authorship: mostly inherited.</strong>" if a.mostly_inherited else "")
        auth = (f'<div class="auth">Authorship: {a.author_commits} of {a.history_commits} '
                f'commits ({a.author_share:.0%}) are by {html.escape(review.author)}; '
                f'{a.inherited} are by {a.other_authors} other '
                f'{"author" if a.other_authors == 1 else "authors"}.{flag}</div>\n')
    rows = ""
    for c in review.categories:
        color = GRADE_COLORS[c.letter]
        rows += (
            f'<div class="row"><span class="cat">{html.escape(c.name)}</span>'
            f'<span class="grade" style="background:{color}">{c.letter}</span>'
            f'<span class="ev">{html.escape(c.evidence[0])}</span></div>\n'
        )
    overall_color = GRADE_COLORS[review.overall_letter]
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>PIP Report Card - {html.escape(review.author)}</title>
<style>
  body {{ font-family: Georgia, 'Times New Roman', serif; background:#f2efe9; margin:0; padding:32px 16px; }}
  .card {{ max-width:680px; margin:0 auto; background:#fffdf7; border:2px solid #222; padding:28px 32px; box-shadow:6px 6px 0 #222; }}
  h1 {{ font-size:22px; letter-spacing:2px; margin:0 0 4px; text-transform:uppercase; }}
  .sub {{ color:#555; font-size:13px; margin-bottom:18px; }}
  .overall {{ display:flex; align-items:center; gap:18px; border-top:2px solid #222; border-bottom:2px solid #222; padding:14px 0; margin-bottom:14px; }}
  .big {{ font-size:64px; font-weight:bold; color:#fff; width:96px; height:96px; display:flex; align-items:center; justify-content:center; background:{overall_color}; border-radius:8px; }}
  .verdict {{ font-style:italic; font-size:16px; }}
  .row {{ display:flex; align-items:flex-start; gap:12px; padding:9px 0; border-bottom:1px dotted #bbb; }}
  .cat {{ width:130px; font-weight:bold; font-size:14px; padding-top:3px; }}
  .grade {{ color:#fff; font-weight:bold; width:28px; height:28px; border-radius:50%; display:flex; align-items:center; justify-content:center; flex:none; }}
  .ev {{ font-size:13px; color:#333; }}
  .auth {{ font-size:13px; color:#333; border-bottom:1px dotted #bbb; padding:0 0 9px; margin-bottom:5px; }}
  .foot {{ margin-top:18px; font-size:12px; color:#777; text-align:center; }}
</style></head><body>
<div class="card">
  <h1>Performance Improvement Plan</h1>
  <div class="sub">Employee: {html.escape(review.author)} &nbsp;|&nbsp; Project: {html.escape(review.repo_name)} &nbsp;|&nbsp;
  {review.total_commits} commits reviewed &nbsp;|&nbsp; {review.span_start.isoformat()} to {review.span_end.isoformat()}</div>
  <div class="overall"><div class="big">{review.overall_letter}</div>
  <div class="verdict">"{html.escape(verdict_for(review))}"</div></div>
{auth}{rows}{awards_html(review)}
  <div class="foot">Generated locally by PIP from the employee's own git history. Nothing was uploaded. Not for employment decisions.<br>
  pip install on-a-pip</div>
</div></body></html>
"""


def review_to_json(review: Review) -> dict:
    badge_message, badge_hex, badge_name = _authorship_badge_data(review)
    data = {
        "tool": "on-a-pip", "version": __version__,
        "repo": review.repo_name, "author": review.author,
        "review_date": review.review_date.isoformat(),
        "period": [review.span_start.isoformat(), review.span_end.isoformat()],
        "total_commits": review.total_commits,
        "overall": {"letter": review.overall_letter, "score": round(review.overall_score, 1)},
        "categories": [
            {"name": c.name, "letter": c.letter, "score": round(c.score, 1), "evidence": c.evidence}
            for c in review.categories
        ],
        "awards": [{"title": t, "reason": r} for t, r in review.awards],
        "authorship": (None if review.authorship is None else {
            "history_commits": review.authorship.history_commits,
            "author_commits": review.authorship.author_commits,
            "author_share": round(review.authorship.author_share, 4),
            "other_authors": review.authorship.other_authors,
            "top_others": [{"name": n, "commits": c}
                           for n, c in review.authorship.top_others],
            "history_start": (review.authorship.history_start.isoformat()
                              if review.authorship.history_start else None),
            "author_first": (review.authorship.author_first.isoformat()
                             if review.authorship.author_first else None),
            "inherited_commits": review.authorship.inherited,
            "inherited_before_author": review.authorship.inherited_before,
            "mostly_inherited": review.authorship.mostly_inherited,
        }),
        "authorship_badge": (None if review.authorship is None else {
            "message": badge_message,
            "color": badge_hex,
            "color_name": badge_name,
            "mostly_inherited": review.authorship.mostly_inherited,
        }),
        "persona": review.persona,
        "highlights": {k: v for k, v in review.highlights.items()},
    }
    if review.excluded_author_commits:
        data["excluded_author_commits"] = review.excluded_author_commits
    if review.excluded_path_commits:
        data["excluded_path_commits"] = review.excluded_path_commits
    return data


REFERENCE_OPENERS = {
    "A": "It is a genuine pleasure to recommend {author}. In {total} commits on {repo} "
         "between {start} and {end}, they produced the kind of record managers frame. "
         "{best} was a particular strength. Hire them before someone else reads this file.",
    "B": "I am glad to recommend {author}. Across {total} commits on {repo}, the record is "
         "strong and steady, with {best} standing out. Any team would be better for having "
         "this history pointed at their problems.",
    "C": "I am writing in reference to {author}, who committed {total} times to {repo} "
         "between {start} and {end}. The record is mixed in the way real records are: "
         "{best} was solid, and the rest is documented in a formal improvement plan, "
         "which they have received. Growth is a trajectory, and theirs points up.",
    "D": "To whom it may concern: {author} was, verifiably, present for {total} commits "
         "on {repo}. Their strongest category was {best}. A full performance review is "
         "available and has been shared with the employee. We wish them well in their "
         "30-day plan, and we mean that in every sense it can be taken.",
    "F": "To whom it may concern: {author} committed to {repo} {total} times. "
         "Attendance, in the narrowest technical sense, occurred. Their best category "
         "was {best}, and this letter has been kept brief out of a shared interest "
         "in honesty. A formal improvement plan is in effect.",
}


README_START = "<!-- pip:start -->"
README_END = "<!-- pip:end -->"


def render_readme_section(review: Review, card_file: str = "pip-card.svg",
                          badge_file: str = "pip-badge.svg",
                          authorship_badge_file: str = "pip-authorship-badge.svg") -> str:
    award = review.awards[0][0] if review.awards else "None yet"
    return (
        f"{README_START}\n"
        f"## My PIP review\n\n"
        f"[![My PIP grade]({badge_file})](https://github.com/littlestjames82-sys/pip-pip)\n\n"
        f"[![Authorship]({authorship_badge_file})](https://github.com/littlestjames82-sys/pip-pip)\n\n"
        f"[![PIP report card]({card_file})](https://github.com/littlestjames82-sys/pip-pip)\n\n"
        f"**Grade: {review.overall_letter} ({review.overall_score:.0f}/100)** · "
        f"{review.total_commits} commits reviewed · Top award: {award} · "
        f"Reviewed {review.review_date.isoformat()}\n\n"
        f"*This section is maintained by [PIP](https://pypi.org/project/on-a-pip/) "
        f"(`on-a-pip --readme`). The record speaks for itself.*\n"
        f"{README_END}"
    )


def update_readme(repo: str, review: Review) -> tuple[str, str, str]:
    """Write the card and badges into the repo and insert or refresh the
    marked PIP section in its README. Returns (readme, card, badge) paths."""
    readme = os.path.join(repo, "README.md")
    if not os.path.isfile(readme):
        raise PipError("no README.md in this repository to write the review into")
    card = os.path.join(repo, "pip-card.svg")
    badge = os.path.join(repo, "pip-badge.svg")
    authorship_badge = os.path.join(repo, "pip-authorship-badge.svg")
    with open(card, "w", encoding="utf-8") as f:
        f.write(render_svg(review))
    with open(badge, "w", encoding="utf-8") as f:
        f.write(render_badge(review))
    with open(authorship_badge, "w", encoding="utf-8") as f:
        f.write(render_authorship_badge(review))
    section = render_readme_section(review)
    with open(readme, encoding="utf-8") as f:
        text = f.read()
    if README_START in text and README_END in text:
        head, rest = text.split(README_START, 1)
        _old, tail = rest.split(README_END, 1)
        text = head.rstrip() + "\n\n" + section + tail
    else:
        text = text.rstrip() + "\n\n" + section + "\n"
    with open(readme, "w", encoding="utf-8") as f:
        f.write(text)
    return readme, card, badge


def render_reference(review: Review) -> str:
    best = max(review.categories, key=lambda c: c.score)
    body = REFERENCE_OPENERS[review.overall_letter].format(
        author=review.author, total=review.total_commits, repo=review.repo_name,
        start=review.span_start.isoformat(), end=review.span_end.isoformat(),
        best=best.name)
    persona_label = PERSONAS.get(review.persona, PERSONAS["corporate"])["label"]  # type: ignore[attr-defined]
    return (
        f"# Letter of reference: {review.author}\n\n"
        f"{review.review_date.isoformat()}\n\n"
        f"{body}\n\n"
        f"Overall grade on the record: {review.overall_letter} ({review.overall_score:.0f}/100).\n\n"
        f"Signed,\nManagement ({persona_label})\n"
        f"*Generated by PIP from the employee's own git history. pip install on-a-pip*\n"
    )


# --------------------------------------------------------------------------
# progress tracking (local only, like everything else here)
# --------------------------------------------------------------------------

def _progress_path(repo: str) -> str:
    import hashlib
    key = hashlib.sha1(repo.encode()).hexdigest()[:12]
    base = os.path.join(os.path.expanduser("~"), ".config", "on-a-pip")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"{key}.json")


def load_previous(repo: str) -> dict | None:
    try:
        with open(_progress_path(repo), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_current(repo: str, review: Review) -> None:
    entry = {"date": review.review_date.isoformat(),
             "overall_score": round(review.overall_score, 1),
             "overall_letter": review.overall_letter,
             "author": review.author}
    existing = load_previous(repo) or {}
    hist = existing.get("history")
    if not isinstance(hist, list):
        hist = [{k: existing.get(k) for k in entry}] if existing.get("date") else []
    hist.append(entry)
    data = {**entry, "history": hist[-50:]}
    try:
        with open(_progress_path(repo), "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass


def load_history(repo: str) -> list[dict]:
    data = load_previous(repo)
    if not data:
        return []
    hist = data.get("history")
    if isinstance(hist, list):
        return hist
    if data.get("date"):
        return [{"date": data.get("date"), "overall_score": data.get("overall_score"),
                 "overall_letter": data.get("overall_letter"), "author": data.get("author")}]
    return []


def render_history(entries: list[dict], repo_name: str) -> str:
    lines = ["", f"  REVIEW HISTORY  -  {repo_name}", "  " + "-" * 62]
    for e in entries:
        score = float(e.get("overall_score") or 0)
        bar = "█" * max(1, round(score / 5))
        lines.append(f"  {e.get('date')}  {e.get('overall_letter')}  {score:5.1f}  {bar}")
    lines.append("  " + "-" * 62)
    if len(entries) >= 2:
        delta = float(entries[-1].get("overall_score") or 0) - float(entries[0].get("overall_score") or 0)
        if delta > 2:
            lines.append(f"  Trend: up {delta:.1f} points over {len(entries)} reviews. Management notes the trajectory, approvingly.")
        elif delta < -2:
            lines.append(f"  Trend: down {abs(delta):.1f} points over {len(entries)} reviews. Management notes the trajectory, with a folder.")
        else:
            lines.append(f"  Trend: flat over {len(entries)} reviews. Consistency, or a plateau wearing its clothes.")
    lines.append("")
    return "\n".join(lines)


DRILLS: dict[str, list[tuple[str, str]]] = {
    "Communication": [
        ("Every commit subject this week must complete the sentence 'This change will...' before you type it.", "Zero subjects under 10 characters."),
        ("Add a body to every commit explaining why, not what. The diff already says what.", "Body ratio above 80% for the week."),
        ("Ban the words stuff, things, wip, and misc from subjects. If it needs 'misc', it needs two commits.", "Vague-subject count: zero."),
        ("Write one commit message as if the reader is you, in six months, at 2am, during an outage.", "At least one message a stranger could act on."),
    ],
    "Reliability": [
        ("No commits after 4pm on Fridays. Write them, branch them, ship them Monday.", "Friday-late count: zero."),
        ("Before any fix, write down what the last change to that file was. Then fix.", "Revert count: zero."),
        ("Every commit after 1am gets a comment the next morning explaining itself.", "Night commits all accounted for."),
        ("One change per commit, one concern per branch. If the subject needs 'and', split it.", "Average files per commit trending down."),
    ],
    "Follow-through": [
        ("Pick the oldest TODO you own. Close it or delete it. One per day.", "Oldest TODO younger than last week."),
        ("Every 'temporary' fix gets a calendar date in the comment, and the date is this month.", "No undated temporary fixes."),
        ("End each day by finishing one thing instead of starting one thing.", "Work in progress: fewer than three branches."),
        ("Revisit last week's workaround and replace it with the real fix.", "One workaround retired."),
    ],
    "Judgment": [
        ("Before deleting more than 200 lines, write the reason in the commit body.", "Every big deletion explained."),
        ("If a commit needs the word 'hack', it needs a follow-up note in the same breath.", "Hacks with follow-ups: all of them."),
        ("Revert rehearsal: practice reverting your own last commit in a scratch branch.", "You can undo anything you ship, quickly."),
        ("Ask 'what breaks if this is wrong?' and put the answer in the message.", "Risk notes present on risky commits."),
    ],
    "Consistency": [
        ("Commit something small every working day. Streaks are built from boring days.", "Five active days this week."),
        ("Set a commit o'clock: same hour daily, ten minutes, tidy one thing.", "No gaps longer than three days."),
        ("Batch the chaos: one planned work block beats six panic commits.", "Commits spread across the week, not piled onto one day."),
        ("End the week by committing the thing you have been avoiding since Monday.", "The avoided thing: shipped."),
    ],
}


def coach_plan(review: Review) -> list[tuple[int, str, str, str]]:
    weakest = sorted(review.categories, key=lambda c: c.score)[:3]
    plan = []
    for week in range(1, 5):
        cat = weakest[(week - 1) % len(weakest)]
        drill, check = DRILLS[cat.name][week - 1]
        plan.append((week, cat.name, drill, check))
    return plan


def render_coach(review: Review) -> str:
    lines = ["",
             f"  DEVELOPMENT PLAN (COACHING MODE)  -  {review.author}",
             f"  {review.repo_name}  |  current grade {review.overall_letter} ({review.overall_score:.0f}/100)",
             "  " + "=" * 62,
             "  No verdict this time. Just the work. Four weeks, one drill a week,",
             "  each aimed at a category that needs it, each with a way to check.",
             ""]
    for week, cat, drill, check in coach_plan(review):
        lines.append(f"  Week {week}  [{cat}]")
        lines.append(f"    Drill: {drill}")
        lines.append(f"    Check: {check}")
        lines.append("")
    lines.append("  Re-run PIP in four weeks. The grade will have opinions about attendance.")
    lines.append("")
    return "\n".join(lines)


def render_coach_markdown(review: Review) -> str:
    out = [f"## Development plan (coaching mode) for {review.author}", ""]
    for week, cat, drill, check in coach_plan(review):
        out.append(f"- **Week {week} [{cat}]:** {drill} *Check: {check}*")
    out.append("")
    return "\n".join(out)


def coach_to_json(review: Review) -> dict:
    """The coaching plan as data, so --coach --json carries the plan
    itself and not only the review it was derived from."""
    return {
        "author": review.author, "repo": review.repo_name,
        "grade": review.overall_letter,
        "score": round(review.overall_score, 1),
        "weeks": [{"week": week, "category": cat, "drill": drill, "check": check}
                  for week, cat, drill, check in coach_plan(review)],
    }


def parse_tz(text: str):
    """Parse a --tz value: an IANA name (Europe/Berlin) or a fixed offset
    like UTC+05:30 / UTC-4. Returns a tzinfo; PipError with guidance if not."""
    from datetime import timezone as _tz, timedelta as _td
    m = re.fullmatch(r"UTC([+-])(\d{1,2})(?::?(\d{2}))?", text.strip(), re.IGNORECASE)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2)) + int(m.group(3) or 0) / 60
        return _tz(_td(hours=sign * hours))
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(text)
    except Exception:
        raise PipError(f"timezone '{text}' was not understood. Use an IANA name "
                       "like Europe/Berlin, or a fixed offset like UTC+05:30.")


NOT_FOR_EMPLOYMENT = ("Not for employment decisions. PIP grades a commit record, "
                      "not a person, and it reads best when the person reading it "
                      "is the person who wrote the commits.")


def load_repo_config(repo: str) -> dict:
    """Read .pip.toml defaults (persona, fail_below) from the repo root.
    Deliberately a tiny parser: two string keys, no dependency on tomllib
    (Python 3.11+) so 3.9 and 3.10 keep working."""
    cfg: dict[str, str] = {}
    try:
        with open(os.path.join(repo, ".pip.toml"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return cfg
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r'^(persona|fail_below)\s*=\s*"([^"]+)"', line)
        if m:
            cfg[m.group(1)] = m.group(2)
    return cfg


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="on-a-pip",
        description="PIP: a formal performance review of the programmer, "
                    "generated locally from their own git history.")
    ap.add_argument("repo", nargs="?", default=".",
                    help="a git repository path, a git URL, or a GitHub shorthand like psf/requests (default: current directory)")
    ap.add_argument("--shallow", type=int, metavar="N",
                    help="with a URL: clone only the last N commits (faster on huge repos; the review covers what was fetched)")
    ap.add_argument("--keep", action="store_true",
                    help="with a URL: keep the clone afterwards and print where it is")
    ap.add_argument("--author", help="review only commits by authors matching this text (default: most prolific author)")
    ap.add_argument("--exclude-author", action="append", metavar="TEXT",
                    help="leave commits by authors matching this text (name or email) out of the review entirely; repeat the flag or comma-separate for several")
    ap.add_argument("--exclude-path", action="append", metavar="PATH",
                    help="leave commits that touch only this path prefix or glob out of the review entirely; repeat the flag or comma-separate for several")
    ap.add_argument("--max-commits", type=int, default=10000, help="cap on commits examined (default 10000)")
    ap.add_argument("--days", type=int, help="review only the last N days of history (anchored at the most recent commit)")
    ap.add_argument("--since", metavar="YYYY-MM-DD", help="review only commits on or after this date")
    ap.add_argument("--until", metavar="YYYY-MM-DD", help="review only commits on or before this date")
    ap.add_argument("--reference", metavar="FILE", help="also write a letter of reference based on the grade")
    ap.add_argument("--readme", action="store_true",
                    help="write pip-card.svg and pip-badge.svg into the repo and add or refresh the PIP section in its README")
    ap.add_argument("--persona", choices=sorted(PERSONAS), default=None,
                    help="the reviewing manager's style (default: corporate)")
    ap.add_argument("--leaderboard", action="store_true",
                    help="review every author in the repo and rank them")
    ap.add_argument("--vs", nargs=2, metavar=("AUTHOR_A", "AUTHOR_B"),
                    help="head to head: review two authors in the repo and compare them")
    ap.add_argument("--scan", action="store_true",
                    help="treat the target as a folder of repositories and review the top author of each")
    ap.add_argument("--quarter", action="store_true",
                    help="quarterly ritual mode: review the last 90 days and compare with your last review")
    ap.add_argument("--year", type=int, metavar="YYYY",
                    help="Wrapped mode: review one calendar year and print the year-in-commits edition")
    ap.add_argument("--wrapped-kit", metavar="DIR",
                    help="write a share kit for the year (Wrapped card + ready-to-post text) into DIR; implies --year for the current year when none is given")
    ap.add_argument("--top", type=int, default=8, help="leaderboard size (default 8)")
    ap.add_argument("--outdir", metavar="DIR",
                    help="write every artifact (review, cards, badge, reference, JSON) into this directory")
    ap.add_argument("--persona-file", metavar="JSON",
                    help="load a custom persona pack from a JSON file (see personas/ in the repo)")
    ap.add_argument("--org", metavar="GITHUB_USER",
                    help="org mode: review the top author of a GitHub user's public repositories")
    ap.add_argument("--org-limit", type=int, default=10,
                    help="how many repositories --org reviews, most recently pushed first (default 10)")
    ap.add_argument("--include-forks", action="store_true",
                    help="with --org, include forked repositories")
    ap.add_argument("--history", action="store_true",
                    help="print this repo's grade history from your saved reviews, then exit")
    ap.add_argument("--coach", action="store_true",
                    help="coaching mode: a four-week drill plan for the weakest categories instead of a verdict")
    ap.add_argument("--blame", metavar="FILE",
                    help="review only the commits that touched this file")
    ap.add_argument("--fail-below", choices=["A", "B", "C", "D", "F"], metavar="GRADE",
                    help="exit with code 3 if the overall grade is worse than GRADE (a novelty CI gate; not an employment tool)")
    ap.add_argument("--goal", type=float, metavar="SCORE",
                    help="a target you set for yourself: print whether the overall score meets SCORE (0 to 100), and exit with code 3 while it is under it")
    ap.add_argument("--include-bots", action="store_true",
                    help="include bot authors (dependabot and friends) instead of excluding them by default")
    ap.add_argument("--tz", metavar="TZ",
                    help="grade in this timezone (IANA name like Europe/Berlin, or UTC+05:30) instead of each commit's own offset")
    ap.add_argument("--branch", metavar="NAME", help="review only this branch")
    ap.add_argument("--path", metavar="PATH", help="review only commits touching this path")
    ap.add_argument("--include-generated", action="store_true",
                    help="count lockfiles and minified files in churn (excluded by default)")
    ap.add_argument("--share", metavar="FILE",
                    help="also write the 1200x630 share card to this file (SVG, or PNG when the file name ends in .png)")
    ap.add_argument("--csv", action="store_true",
                    help="with --leaderboard, --scan, or --org, print CSV instead of the board")
    ap.add_argument("--md", metavar="FILE", help="write the full review as Markdown")
    ap.add_argument("--html", metavar="FILE", help="write the shareable report card as HTML")
    ap.add_argument("--svg", metavar="FILE", help="write the shareable report card as SVG (embeds in READMEs)")
    ap.add_argument("--badge", metavar="FILE", help="write a small grade badge as SVG")
    ap.add_argument("--authorship-badge", metavar="FILE", help="write a small authorship badge as SVG")
    ap.add_argument("--authorship-badge-json", metavar="FILE",
                    help="write the authorship badge as a shields.io endpoint JSON")
    ap.add_argument("--json", action="store_true", help="print the review as JSON instead of the summary")
    ap.add_argument("--version", action="version", version=f"on-a-pip {__version__}")
    args = ap.parse_args(argv)

    if args.persona_file:
        try:
            args.persona = load_persona_file(args.persona_file)
        except PipError as e:
            print(f"on-a-pip: {e}", file=sys.stderr)
            return 2
    if args.org:
        return _run_org(args)

    progress_key = args.repo
    repo_arg = args.repo
    clone_root = None
    if is_clone_target(args.repo):
        import atexit
        url = expand_clone_url(args.repo)
        try:
            repo_arg, clone_root = clone_repo(url, args.shallow)
        except PipError as e:
            print(f"on-a-pip: {e}", file=sys.stderr)
            return 2
        except FileNotFoundError:
            print("on-a-pip: git was not found on this machine", file=sys.stderr)
            return 2
        progress_key = url
        if args.keep:
            print(f"Clone kept at {repo_arg}", file=sys.stderr)
        else:
            atexit.register(shutil.rmtree, clone_root, ignore_errors=True)

    repo = os.path.abspath(repo_arg)
    if not is_clone_target(args.repo):
        progress_key = repo
    cfg = load_repo_config(repo) if os.path.isdir(repo) else {}
    if args.persona is None:
        args.persona = cfg.get("persona") if cfg.get("persona") in PERSONAS else "corporate"
    if args.fail_below is None and cfg.get("fail_below") in ("A", "B", "C", "D", "F"):
        args.fail_below = cfg["fail_below"]
    tzinfo_obj = None
    if args.tz:
        try:
            tzinfo_obj = parse_tz(args.tz)
        except PipError as e:
            print(f"on-a-pip: {e}", file=sys.stderr)
            return 2
    if args.history:
        entries = load_history(progress_key)
        if args.json:
            print(json.dumps({"repo": os.path.basename(repo) or repo,
                              "history": entries}, indent=2, default=str))
        elif not entries:
            print("No review history yet for this repository. Run a review first; history starts there.")
        else:
            print(render_history(entries, os.path.basename(repo) or repo))
        return 0
    if args.quarter and args.days is None and not (args.since or args.until):
        args.days = 90
    if args.wrapped_kit and not args.year:
        args.year = date.today().year
    if args.year and not (args.since or args.until):
        args.since = f"{args.year}-01-01"
        args.until = f"{args.year}-12-31"
    if args.scan:
        if not os.path.isdir(repo):
            print(f"on-a-pip: {args.repo} is not a directory to scan", file=sys.stderr)
            return 2
        results = scan_repos(repo, persona=args.persona, include_bots=args.include_bots,
                             exclude_authors=split_flag_values(args.exclude_author),
                             exclude_paths=split_flag_values(args.exclude_path))
        if not results:
            print("on-a-pip: no git repositories with commits found in that folder", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"scan": [{"repo": name, **review_to_json(r)} for name, r in results]},
                             indent=2, default=str))
        elif args.csv:
            print(boards_to_csv(results, with_repo=True), end="")
        else:
            print(render_scan(results, os.path.basename(repo) or repo))
        return 0
    try:
        inside = _git(repo, ["rev-parse", "--is-inside-work-tree"], check=False).strip()
        if inside != "true":
            raise PipError(f"{args.repo} is not a git repository")
        commits = collect_commits(repo, args.max_commits,
                                  branch=args.branch, path=args.path)
        if not commits:
            raise PipError("this repository has no commits yet. Management cannot review potential.")
        collected = commits
        commits = scope_commits(commits, args.days)
        if args.since or args.until:
            try:
                lo = date.fromisoformat(args.since) if args.since else date.min
                hi = date.fromisoformat(args.until) if args.until else date.max
            except ValueError:
                raise PipError("--since and --until take dates like 2026-01-31")
            commits = [c for c in commits if lo <= c.when.date() <= hi]
        if not commits:
            raise PipError("no commits in the requested period. Management cannot review a rumor.")
        exclude_authors = split_flag_values(args.exclude_author)
        exclude_paths = split_flag_values(args.exclude_path)
        commits, excl_author_n = filter_excluded_authors(commits, exclude_authors)
        if not commits:
            raise PipError("no commits left once the excluded authors are removed. "
                           "Management cannot review an empty chair.")
        if len(commits) >= 2000:
            print(f"on-a-pip: {len(commits):,} commits in the record; weighing the "
                  "evidence (line counts can take a moment on large histories)...",
                  file=sys.stderr)
        stats, file_totals, paths_by_sha = collect_numstat_windowed(
            repo, collected, commits, branch=args.branch, path=args.path,
            exclude_generated=not args.include_generated)
        for c in commits:
            if c.sha in stats:
                c.added, c.deleted, c.files = stats[c.sha]
                c.paths = tuple(paths_by_sha.get(c.sha, ()))
        if args.blame:
            target = args.blame.replace(os.sep, "/")
            commits = [c for c in commits
                       if any(p == target or p.endswith("/" + target) for p in c.paths)]
            if not commits:
                raise PipError(f"no commits touched '{args.blame}' in this repository's history.")
        commits, excl_path_n = filter_excluded_paths(commits, exclude_paths)
        if not commits:
            raise PipError("no commits left once the excluded paths are removed. "
                           "Management cannot review an empty chair.")
        if excl_path_n:
            # Refresh the file totals so the excluded churn leaves the
            # record entirely, not just the commit list.
            stats, file_totals, paths_by_sha = collect_numstat_windowed(
                repo, collected, commits, branch=args.branch, path=args.path,
                exclude_generated=not args.include_generated)
            for c in commits:
                if c.sha in stats:
                    c.added, c.deleted, c.files = stats[c.sha]
                    c.paths = tuple(paths_by_sha.get(c.sha, ()))
        markers = collect_markers(repo)
        if args.vs:
            first = analyze(repo, commits, markers, args.vs[0], date.today(),
                            file_totals=file_totals, persona=args.persona,
                            include_bots=args.include_bots, tz=tzinfo_obj)
            second = analyze(repo, commits, markers, args.vs[1], date.today(),
                             file_totals=file_totals, persona=args.persona,
                             include_bots=args.include_bots, tz=tzinfo_obj)
            for r in (first, second):
                r.excluded_author_commits = excl_author_n
                r.excluded_path_commits = excl_path_n
            if args.json:
                print(json.dumps({"versus": [review_to_json(first), review_to_json(second)]},
                                 indent=2, default=str))
            else:
                print(render_vs(first, second))
            if args.md:
                with open(args.md, "w", encoding="utf-8") as f:
                    f.write(render_vs_markdown(first, second))
                print(f"Head to head written to {args.md}")
            return 0
        if args.leaderboard:
            board = leaderboard(repo, commits, markers, date.today(),
                                file_totals=file_totals, persona=args.persona, top=args.top,
                                include_bots=args.include_bots, tz=tzinfo_obj)
            if not board:
                raise PipError("no author has enough commits to rank yet")
            for r in board:
                r.excluded_author_commits = excl_author_n
                r.excluded_path_commits = excl_path_n
            repo_name = os.path.basename(repo) or repo
            pairs = pair_stats(commits)
            if args.json:
                print(json.dumps({"leaderboard": [review_to_json(r) for r in board],
                                  "pairs": [{"authors": [a, b], "shared_days": n}
                                            for a, b, n in pairs]},
                                 indent=2, default=str))
            elif args.csv:
                print(boards_to_csv([(r.repo_name, r) for r in board], with_repo=False), end="")
            else:
                print(render_leaderboard(board, repo_name, pairs=pairs))
            return 0
        review = analyze(repo, commits, markers, args.author, date.today(),
                         file_totals=file_totals, persona=args.persona,
                         include_bots=args.include_bots, tz=tzinfo_obj)
        review.excluded_author_commits = excl_author_n
        review.excluded_path_commits = excl_path_n
        if args.blame:
            review.repo_name = f"{review.repo_name} :: {args.blame}"
    except PipError as e:
        print(f"on-a-pip: {e}", file=sys.stderr)
        return 2
    except FileNotFoundError:
        print("on-a-pip: git was not found on this machine", file=sys.stderr)
        return 2

    previous = None if args.blame else load_previous(progress_key)
    if args.author:
        print("Note: you are reviewing someone else's record. PIP is a joke best "
              "told by the person themselves; share it with them, not about them.",
              file=sys.stderr)
    goal_info = None
    goal_line = None
    if args.goal is not None:
        score = review.overall_score
        met = score >= args.goal
        goal_info = {"target": args.goal, "score": round(score, 1),
                     "met": met,
                     "short_by": round(max(args.goal - score, 0.0), 1)}
        if met:
            goal_line = f"Goal met: {score:.1f} >= {args.goal:g}"
        else:
            goal_line = (f"Goal missed: {score:.1f} vs goal {args.goal:g}, "
                         f"{args.goal - score:.1f} short")
    if args.coach and args.json:
        payload = {"coach": coach_to_json(review),
                   "review": review_to_json(review)}
        if goal_info is not None:
            payload["goal"] = goal_info
        print(json.dumps(payload, indent=2, default=str))
    elif args.json:
        payload = review_to_json(review)
        if goal_info is not None:
            payload["goal"] = goal_info
        print(json.dumps(payload, indent=2, default=str))
    elif args.coach:
        print(render_coach(review))
    elif args.year:
        print(render_wrapped(review, args.year))
    else:
        print(render_terminal(review, previous=previous))
    if goal_line is not None and not args.json:
        print(goal_line)
    if not args.blame:
        save_current(progress_key, review)
    if args.md:
        with open(args.md, "w", encoding="utf-8") as f:
            content = render_markdown(review)
            if args.coach:
                content += "\n" + render_coach_markdown(review)
            f.write(content)
        print(f"Full review written to {args.md}")
    if args.html:
        with open(args.html, "w", encoding="utf-8") as f:
            f.write(render_html(review))
        print(f"Report card written to {args.html}")
    if args.svg:
        with open(args.svg, "w", encoding="utf-8") as f:
            f.write(render_wrapped_svg(review, args.year) if args.year else render_svg(review))
        print(f"SVG report card written to {args.svg}")
    if args.share:
        if args.share.lower().endswith(".png"):
            with open(args.share, "wb") as f:
                f.write(render_share_png(review))
        else:
            with open(args.share, "w", encoding="utf-8") as f:
                f.write(render_share_svg(review))
        print(f"Share card (1200x630) written to {args.share}")
        print(f"Post text: My git history just put me on a Performance Improvement Plan. "
              f"Grade: {review.overall_letter} ({review.overall_score:.0f}/100). "
              f"Get yours: pip install on-a-pip")
    if args.wrapped_kit:
        os.makedirs(args.wrapped_kit, exist_ok=True)
        card_path = os.path.join(args.wrapped_kit, f"wrapped-{args.year}.svg")
        with open(card_path, "w", encoding="utf-8") as f:
            f.write(render_wrapped_svg(review, args.year))
        posts_path = os.path.join(args.wrapped_kit, "post.txt")
        with open(posts_path, "w", encoding="utf-8") as f:
            f.write(render_wrapped_posts(review, args.year))
        print(f"Wrapped kit written to {args.wrapped_kit} ({card_path}, {posts_path})")
    if args.outdir:
        os.makedirs(args.outdir, exist_ok=True)
        artifacts = {
            "review.md": render_markdown(review),
            "report-card.html": render_html(review),
            "report-card.svg": render_wrapped_svg(review, args.year) if args.year else render_svg(review),
            "badge.svg": render_badge(review),
            "reference.md": render_reference(review),
            "review.json": json.dumps(review_to_json(review), indent=2, default=str),
        }
        for fname, content in artifacts.items():
            with open(os.path.join(args.outdir, fname), "w", encoding="utf-8") as f:
                f.write(content)
        print(f"All artifacts written to {args.outdir}")
    if args.badge:
        with open(args.badge, "w", encoding="utf-8") as f:
            f.write(render_badge(review))
        print(f"Badge written to {args.badge}")
    if args.authorship_badge:
        with open(args.authorship_badge, "w", encoding="utf-8") as f:
            f.write(render_authorship_badge(review))
        print(f"Authorship badge written to {args.authorship_badge}")
    if args.authorship_badge_json:
        with open(args.authorship_badge_json, "w", encoding="utf-8") as f:
            json.dump(authorship_badge_endpoint(review), f, indent=2)
            f.write("\n")
        print(f"Authorship badge endpoint JSON written to {args.authorship_badge_json}")
    if args.reference:
        with open(args.reference, "w", encoding="utf-8") as f:
            f.write(render_reference(review))
        print(f"Reference letter written to {args.reference}")
    if args.readme:
        try:
            readme_path, card_path, badge_path = update_readme(repo, review)
        except PipError as e:
            print(f"on-a-pip: {e}", file=sys.stderr)
            return 2
        print(f"README review section updated in {readme_path}")
        print(f"Card and badge written to {card_path} and {badge_path}")
        if clone_root and not args.keep:
            print("Note: that was a temporary clone, so the README changes went with it. "
                  "Re-run with --keep, or run --readme inside your own checkout.", file=sys.stderr)
    if review.total_commits < 10:
        print("Note: fewer than 10 commits reviewed. Management is extrapolating, "
              "the way management does.", file=sys.stderr)
    if args.fail_below:
        rank = {"A": 5, "B": 4, "C": 3, "D": 2, "F": 1}
        if rank[review.overall_letter] < rank[args.fail_below]:
            print(f"on-a-pip: grade {review.overall_letter} is below the required "
                  f"{args.fail_below}. The gate has spoken.", file=sys.stderr)
            return 3
    if args.goal is not None and review.overall_score < args.goal:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
