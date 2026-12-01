"""Verify a card against an explicit submission commit and an official snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Literal

import yaml

from fightnight.integrity import CODE_FILES, OFFICIAL_DIGESTS, REPO, _digest
from fightnight.team import STAGE_TYPES

TEMPLATE_BASELINE_START = "ed7e9b2bc4fce1e0520e5c98aac0eaf9fcf3d423"  # launch-day merge; official snapshots run from here forward
_SAMPLE_PATH = "data/sample.csv"
# Protect the shipped sample, not other data/ paths; match the remaining paths exactly.
_PROTECTED_PATHS = ("fight.py", "fightnight", "teams/stock.yml", "teams/stock", _SAMPLE_PATH, "otari.yml", "docker-compose.yml")
_REGULAR_BLOBS = {(b"100644", b"blob"), (b"100755", b"blob")}
_PROTECTED_KINDS = _REGULAR_BLOBS | {(b"040000", b"tree")}
_OBJECT_TOKEN = re.compile(r"[0-9a-f]{4,64}")
_FULL_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_CONTENT_DIGEST = re.compile(r"[0-9a-f]{12}")
_SCORED_PRESET = "medium"
_SCORED_ROWS = 50


@dataclass
class SubmissionCheck:
    discrepancies: list[str] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return (4 if self.discrepancies else 3) if self.unavailable else int(bool(self.discrepancies))


class _GitEvidenceError(ValueError):
    pass


def _read_git(repo: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_GRAFT_FILE=os.devnull,
               GIT_LITERAL_PATHSPECS="1")
    try:
        result = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args],
                                capture_output=True, timeout=10, env=env)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise _GitEvidenceError(f"could not run git {args[0]}: {e}") from e
    if result.returncode != 0:
        raise _GitEvidenceError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout


def _commit_at(repo: Path, revision: str) -> str:
    return _read_git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").strip().decode("ascii")


def _tree_at(repo: Path, commit: str, *paths: str) -> bytes:
    return _read_git(repo, "ls-tree", "--full-tree", "-z", commit, "--", *paths)


def _tree_entries(listing: bytes) -> dict[str, tuple[bytes, bytes, bytes]]:
    entries = {}
    try:
        records = listing.split(b"\0")
        if records.pop():
            raise ValueError
        for record in records:
            meta, raw_path = record.split(b"\t", 1)
            mode, kind, oid = meta.split(b" ")
            path = raw_path.decode("utf-8", "surrogateescape")
            if not path or path in entries or not mode or not kind or not _FULL_OBJECT_ID.fullmatch(oid.decode("ascii")):
                raise ValueError
            entries[path] = mode, kind, oid
    except ValueError as e:
        raise _GitEvidenceError("git ls-tree returned invalid or duplicate records") from e
    return entries


def _official_files(commit: str, *paths: str) -> dict[str, bytes]:
    files = {}
    for path, (mode, kind, oid) in _tree_entries(_tree_at(REPO, commit, *paths)).items():
        if (mode, kind) not in _REGULAR_BLOBS:
            raise _GitEvidenceError(f"{path!r} is not a regular committed file")
        files[path] = _read_git(REPO, "cat-file", "blob", oid.decode("ascii"))
    return files


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _digest_match(reported: str, digest: Callable[[Callable[[bytes], bytes]], str]) -> Literal["match", "crlf", "mismatch"]:
    if reported == digest(lambda data: data) or reported == digest(_lf):
        return "match"
    if reported == digest(lambda data: _lf(data).replace(b"\n", b"\r\n")):
        return "crlf"
    return "mismatch"


def _snapshot_stock_inputs(commit: str) -> tuple[bytes, list[tuple[str, bytes]]]:
    @cache
    def required_file(path: str) -> bytes:
        files = _official_files(commit, path)
        if path not in files:
            raise _GitEvidenceError(f"{path!r} is not committed")
        return files[path]

    yml = _lf(required_file("teams/stock.yml"))
    config = yaml.safe_load(yml.decode("utf-8"))
    stages = config.get("stages") if isinstance(config, dict) else None
    if not isinstance(stages, list) or not stages:
        raise ValueError("stock stages must be a nonempty list")
    prompts = []
    for stage in stages:
        if not isinstance(stage, dict) or stage.get("type") not in STAGE_TYPES:
            raise ValueError("invalid stock stage")
        if stage["type"] in ("map", "vote", "verify"):
            prompt = stage.get("prompt")
            if not isinstance(prompt, str) or not prompt:
                raise ValueError("missing stock stage prompt")
            # Check the original spelling before joining the path with "teams".
            if (not prompt.startswith("stock/") or "\\" in prompt or "\0" in prompt
                    or any(part in ("", ".", "..") for part in prompt.split("/"))):
                raise ValueError(f"stock prompt {prompt!r} must be a canonical path under teams/stock/")
            prompts.append(prompt)
    return yml, [(Path(prompt).name, required_file(f"teams/{prompt}")) for prompt in prompts]


def _stock_digest(yml: bytes, prompts: list[tuple[str, bytes]], *, transform: Callable[[bytes], bytes]) -> str:
    d = hashlib.sha256(yml)
    for name, data in prompts:
        d.update(b"\0" + name.encode() + b"\0" + transform(data))
    return d.hexdigest()[:12]


def _check_reported_referee_id(git: object, check: SubmissionCheck) -> None:
    if git is None or git in ("", "unknown"):
        check.unavailable.append("referee commit unknown: card has no usable Git identity")
        return
    if isinstance(git, str):
        token = git.removesuffix(" (modified)")
        if _OBJECT_TOKEN.fullmatch(token):
            if token != git:
                check.discrepancies.append(f"referee code was modified in the working tree at commit {token}")
            return
    check.unavailable.append("referee commit must be a lowercase Git object ID or abbreviation")


def _check_submission_snapshot(repo: Path, commit: str, upstream: str,
                               referee_sha: str | None, stock_sha: str | None, check: SubmissionCheck) -> None:
    common_dir = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    try:
        submission_dir, official_dir = (
            Path(os.fsdecode(_read_git(path, *common_dir).rstrip(b"\r\n"))) for path in (repo, REPO)
        )
        shared_storage = submission_dir.samefile(official_dir)
    except (OSError, ValueError) as e:
        check.unavailable.append(f"could not compare submission and organizer Git storage: {e}")
        return
    if shared_storage:
        check.unavailable.append("submission clone must use separate Git storage from the organizer checkout")
        return

    try:
        submitted = _tree_at(repo, commit, *_PROTECTED_PATHS)
    except (_GitEvidenceError, UnicodeError) as e:
        check.unavailable.append(f"submission Git evidence unavailable: {e}")
        return

    @cache
    def sample_lf(clone: Path, oid: bytes) -> bytes:
        return _lf(_read_git(clone, "cat-file", "blob", oid.decode("ascii")))

    try:
        revision = upstream
        if "/" in upstream:
            remote, branch = upstream.split("/", 1)
            revision = f"refs/remotes/{remote}/{branch}"
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env["GIT_TERMINAL_PROMPT"] = "0"
            subprocess.run(["git", "fetch", "-q", "--", remote, f"refs/heads/{branch}:{revision}"],
                           cwd=REPO, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True, env=env)
        tip = _commit_at(REPO, revision)
        if len(commit) != len(tip):
            check.unavailable.append("submission and official snapshots use different Git object ID lengths")
            return
        history = _read_git(REPO, "rev-list", "--first-parent", tip).decode("ascii").splitlines()
        if TEMPLATE_BASELINE_START not in history:
            raise _GitEvidenceError("launch boundary not in official first-parent history")
        complete = False
        protected = set(_PROTECTED_PATHS)
        submitted_entries = None
        sample_error = None
        for matched in history[:history.index(TEMPLATE_BASELINE_START) + 1]:
            listing = _tree_at(REPO, matched, *_PROTECTED_PATHS)
            entries = _tree_entries(listing)
            if (entries.keys() != protected or entries[_SAMPLE_PATH][:2] not in _REGULAR_BLOBS
                    or any(entry[:2] not in _PROTECTED_KINDS for entry in entries.values())):
                continue
            complete = True
            if listing == submitted:
                break
            if submitted_entries is None:
                try:
                    submitted_entries = _tree_entries(submitted)
                except _GitEvidenceError as e:
                    check.unavailable.append(f"submission Git evidence unavailable: {e}")
                    return
            if submitted_entries.keys() != protected:
                continue
            official_sample, submitted_sample = entries[_SAMPLE_PATH], submitted_entries[_SAMPLE_PATH]
            if (official_sample[:2] != submitted_sample[:2]
                    or any(submitted_entries[path] != entry for path, entry in entries.items() if path != _SAMPLE_PATH)):
                continue
            try:
                if sample_lf(REPO, official_sample[2]) == sample_lf(repo, submitted_sample[2]):
                    break
            except _GitEvidenceError as e:
                if sample_error is None:
                    sample_error = str(e)
        else:
            if not complete:
                raise _GitEvidenceError("no complete official snapshot")
            if sample_error is not None:
                check.unavailable.append(f"could not read committed sample evidence: {sample_error}")
            else:
                check.discrepancies.append("protected snapshot does not match official main history")
            return
    except (OSError, subprocess.SubprocessError, _GitEvidenceError, UnicodeError):
        check.unavailable.append("official launch baseline unavailable; refresh or use a full official clone")
        return

    if referee_sha is not None:
        try:
            paths = {f"fightnight/{name}": name for name in CODE_FILES}
            files = _official_files(matched, *paths)
            parts = [(name, files[path]) for path, name in paths.items() if path in files]
            referee_match = _digest_match(
                referee_sha, lambda transform: _digest([(name, transform(data)) for name, data in parts]),
            )
        except _GitEvidenceError as e:
            check.unavailable.append(f"could not read official referee inputs: {e}")
        else:
            if referee_match == "mismatch":
                check.discrepancies.append(f"referee code sha {referee_sha} does not match commit {matched}")
            elif referee_match == "crlf":
                check.notes.append(f"referee code sha matches commit {matched} with CRLF line endings")

    if stock_sha is not None:
        try:
            stock_inputs = _snapshot_stock_inputs(matched)
            stock_match = _digest_match(stock_sha, lambda transform: _stock_digest(*stock_inputs, transform=transform))
        except (OSError, ValueError, yaml.YAMLError, TypeError, AttributeError, IndexError, KeyError, RecursionError) as e:
            check.unavailable.append(f"could not read official stock inputs at {matched}: {e}")
        else:
            if stock_match == "mismatch":
                check.discrepancies.append(f"stock sha {stock_sha} does not match the stock team at commit {matched}")
            elif stock_match == "crlf":
                check.notes.append(f"stock sha matches the stock team at commit {matched} with CRLF line endings")


def _read_card(path: Path, unavailable: list[str]) -> dict | None:
    reason = "missing or invalid card fields"
    try:
        card = json.loads(path.read_bytes().decode("utf-8"))
        integrity = card["gateway"]["integrity"]
        dataset, stock, team = card["dataset"], card["stock"], card["team"]
        leaks, failed, pct = integrity["prompt_leaks"], stock["failed_requests"], team["local_requests_pct"]
        if (type(leaks) is dict and {"team", "stock"} <= leaks.keys()
                and type(dataset["rows"]) is int and type(dataset["preset"]) is str
                and type(failed) is int and failed >= 0
                and type(pct) in (int, float) and 0 <= pct <= 100
                and all(type(items) is list and all(type(item) is str for item in items)
                        for items in (*leaks.values(), team["models"]))):
            return card
    except FileNotFoundError:
        reason = "file not found"
    except OSError:
        reason = "could not open file"
    except (ValueError, RecursionError):
        reason = "invalid JSON"
    except (KeyError, TypeError):
        pass
    unavailable.append(f"could not read a generated fight-card.json: {reason}")
    return None


def _reported_digest(value: object, label: str, unavailable: list[str]) -> str | None:
    if isinstance(value, str) and _CONTENT_DIGEST.fullmatch(value):
        return value
    unavailable.append(f"{label} missing or invalid in fight card")
    return None


def _nonlocal_answered_requests(team: dict) -> int | None:
    stages = team.get("stages")
    total = team.get("requests")
    if not isinstance(stages, list) or type(total) is not int or total < 0:
        return None
    count = 0
    attempts = 0
    for stage in stages:
        if not isinstance(stage, dict):
            return None
        requests = stage.get("requests")
        failed = stage.get("failed_requests")
        local = stage.get("local_requests")
        if not all(type(value) is int and value >= 0 for value in (requests, failed, local)):
            return None
        if failed + local > requests:
            return None
        attempts += requests
        count += requests - failed - local
    return count if attempts == total else None


def _card_claim_findings(card: dict, unavailable: list[str]) -> list[str]:
    findings: list[str] = []
    for who, notes in card["gateway"]["integrity"]["prompt_leaks"].items():
        for n in notes:
            findings.append(f"answer-key flag on {who} prompts: {n}")
    team = card["team"]
    pct = team["local_requests_pct"]
    if pct < 100:
        findings.append(f"only {pct}% of team requests served locally")
    nonlocal_answered = _nonlocal_answered_requests(team)
    if nonlocal_answered is None:
        unavailable.append("team stage locality counters missing or invalid in fight card")
    elif pct == 100 and nonlocal_answered > 0:
        findings.append(f"team had {nonlocal_answered} non-local answered request(s)")
    for m in team["models"]:
        if "cloud" in m.lower() or m.startswith("otari-ai:"):
            findings.append(f"team uses a non-local model: {m}")
    dataset = card["dataset"]
    if dataset["preset"] != _SCORED_PRESET or dataset["rows"] != _SCORED_ROWS:
        findings.append(f"dataset was {dataset['rows']} rows at preset {dataset['preset']}, "
                        f"scored config is {_SCORED_ROWS} rows at {_SCORED_PRESET}")
    if card["stock"]["failed_requests"]:
        findings.append(f"stock team had {card['stock']['failed_requests']} failed request(s); its score may be depressed")
    return findings


def verify_submission_card(path: Path, *, submission_repo: Path, submission_commit: str,
                           upstream: str = "origin/main") -> SubmissionCheck:
    """Compare reported evidence with a local commit and official snapshots, without running the submission."""
    check = SubmissionCheck()
    try:
        path = Path(path).expanduser()
        repo = Path(submission_repo).expanduser()
    except (OSError, RuntimeError, ValueError) as e:
        check.unavailable.append(f"could not resolve paths: {e}")
        return check
    card = _read_card(path, check.unavailable)
    if card is None:
        return check
    integrity = card["gateway"]["integrity"]
    referee_sha = None
    ref = integrity.get("referee")
    if type(ref) is dict:
        _check_reported_referee_id(ref.get("git"), check)
        referee_sha = _reported_digest(ref.get("code_sha256"), "referee code sha", check.unavailable)
    else:
        check.unavailable.append("referee evidence missing or invalid in fight card")
    stock_sha = _reported_digest(card["stock"].get("sha256"), "stock team hash", check.unavailable)
    model_digests = integrity.get("model_digests")
    if type(model_digests) is not dict:
        check.unavailable.append("model digests missing or invalid in fight card")
    else:
        for model, digest in OFFICIAL_DIGESTS.items():
            seen = _reported_digest(model_digests.get(model), f"{model} digest", check.unavailable)
            if seen is not None and seen != digest:
                check.discrepancies.append(f"{model} digest {seen} is not the official {digest} (retagged weights?)")
    check.discrepancies.extend(_card_claim_findings(card, check.unavailable))

    if not _FULL_OBJECT_ID.fullmatch(submission_commit):
        check.unavailable.append("submission commit must be a full lowercase Git object ID")
        return check
    try:
        if _read_git(repo, "rev-parse", "--is-inside-work-tree", "--show-prefix").splitlines() != [b"true", b""]:
            check.unavailable.append("submission repo must be the root of a local clone")
            return check
        commit = _commit_at(repo, submission_commit)
        if commit != submission_commit:
            check.unavailable.append("submission commit does not identify the exact commit object")
            return check
    except (_GitEvidenceError, UnicodeError) as e:
        check.unavailable.append(f"submission Git evidence unavailable: {e}")
        return check
    _check_submission_snapshot(repo, commit, upstream, referee_sha, stock_sha, check)
    return check


def main(argv: list[str] | None = None) -> None:
    """Organizers: verify a generated fight-card.json against its pinned submission."""
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 3:
        print("usage: check_submission.py CARD REPO FULL_COMMIT", file=sys.stderr)
        sys.exit(2)

    card, clone = Path(args[0]), Path(args[1])
    check = verify_submission_card(card, submission_repo=clone, submission_commit=args[2])
    code = check.exit_code
    if code == 0:
        print(f"{card.name}: PASS. Protected files match an official snapshot; organizer review and rerun still apply.")
        for reason in check.notes:
            print(f"  Note: {reason}")
        return
    status = {1: "FAIL", 3: "Needs organizer review", 4: "FAIL (some evidence unavailable)"}
    print(f"{card.name}: {status[code]}")
    for reason in check.discrepancies:
        print(f"  Discrepancy: {reason}")
    for reason in check.unavailable:
        print(f"  Unavailable: {reason}")
    sys.exit(code)


if __name__ == "__main__":
    main()
