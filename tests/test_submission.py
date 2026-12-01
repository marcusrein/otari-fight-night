import io
import json
import os
import subprocess
import zipfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

import check_submission as submission
from fightnight import integrity
from fightnight.card import build
from fightnight.cli import main
from fightnight.grade import Grade
from fightnight.pipeline import StageStats
from fightnight.referee import FightResult, TeamResult
from fightnight.team import load_team


_SOURCE = Path(__file__).resolve().parents[1]
_SAMPLE_PATH = "data/sample.csv"
_PROTECTED = ("fight.py", "fightnight", "teams/stock.yml", "teams/stock",
              _SAMPLE_PATH, "otari.yml", "docker-compose.yml")
_TRACKING = "refs/remotes/origin/main"
_MISMATCH = "protected snapshot does not match official main history"
_LOCALITY_UNAVAILABLE = "team stage locality counters missing or invalid in fight card"


@pytest.fixture(scope="module", autouse=True)
def _isolated_git_environment():
    with pytest.MonkeyPatch.context() as patch:
        for key in tuple(os.environ):
            if key.startswith("GIT_"):
                patch.delenv(key)
        patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        patch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        yield


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fight Night Test", "-c", "user.email=test@example.invalid",
         "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", "-c", f"core.excludesFile={os.devnull}", *args],
        capture_output=True, check=True, timeout=10,
    ).stdout


def _sha(repo, ref="HEAD"):
    return _git(repo, "rev-parse", "--verify", ref).decode("ascii").strip()


def _commit(repo, message):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _write_sample_with_alternate_line_endings(repo: Path) -> bytes:
    original = _git(repo, "show", f"HEAD:{_SAMPLE_PATH}")
    lf = original.replace(b"\r\n", b"\n")
    alternate = lf if lf != original else lf.replace(b"\n", b"\r\n")
    assert alternate != original, "sample fixture must contain a line ending"
    (repo / _SAMPLE_PATH).write_bytes(alternate)
    return alternate


def _archive(src, ref, repo):
    archive = _git(src, "archive", "--format=zip", ref, "--", *_PROTECTED)
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        files.extractall(repo)
    _git(repo, "init", "-b", "main")


@pytest.fixture(scope="module")
def official(tmp_path_factory):
    repo = tmp_path_factory.mktemp("official")
    _archive(_SOURCE, "HEAD", repo)
    gateway, referee, stock = (repo / p for p in ("otari.yml", "fightnight/grade.py", "teams/stock/check.md"))
    original = gateway.read_bytes()
    gateway.write_bytes(original + b"\n# prelaunch gateway\n")
    _commit(repo, "prelaunch")
    _git(repo, "tag", "prelaunch")
    gateway.write_bytes(original)
    referee.write_bytes(referee.read_bytes() + b"\n# launch referee\n")
    _commit(repo, "launch")
    _git(repo, "tag", "launch")
    _git(repo, "switch", "-c", "side")
    gateway.write_bytes(original + b"\n# side-only gateway\n")
    _commit(repo, "side")
    _git(repo, "switch", "main")
    referee.write_bytes(referee.read_bytes() + b"\n# newer referee\n")
    stock.write_bytes(stock.read_bytes() + b"\nNew stock prompt.\n")
    _commit(repo, "new referee and stock")
    _git(repo, "tag", "newer")
    stock.write_bytes(stock.read_bytes() + b"\nStock-only update.\n")
    _commit(repo, "stock-only update")
    _git(repo, "merge", "-s", "ours", "--no-ff", "side", "-m", "merge side history only")
    _git(repo, "remote", "add", "origin", str(repo))
    _git(repo, "config", "--local", "protocol.file.allow", "always")
    return repo


@pytest.fixture
def trusted(official, monkeypatch):
    monkeypatch.setattr(integrity, "REPO", official)
    monkeypatch.setattr(submission, "REPO", official)
    monkeypatch.setattr(submission, "TEMPLATE_BASELINE_START", _sha(official, "launch"))
    return official


@pytest.fixture
def template(tmp_path, trusted):
    def create(ref="launch"):
        repo = tmp_path / "template"
        _archive(trusted, ref, repo)
        _commit(repo, "independent template root")
        return repo

    return create


@pytest.fixture
def checker(tmp_path, trusted, monkeypatch):
    repo = tmp_path / "checker"
    _git(tmp_path, "clone", str(trusted), str(repo))
    _git(repo, "config", "--local", "protocol.file.allow", "always")
    _git(repo, "update-ref", _TRACKING, _sha(trusted, "launch"))
    monkeypatch.setattr(submission, "REPO", repo)
    return repo


def _claims(repo):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(integrity, "REPO", repo)
        patch.setattr(integrity, "HERE", repo / "fightnight")
        referee = integrity.referee_fingerprint()
    return {
        "dataset": {"preset": "medium", "rows": 50},
        "stock": {"sha256": load_team(repo / "teams/stock.yml").sha256, "failed_requests": 0},
        "team": {
            "local_requests_pct": 100,
            "requests": 10,
            "models": ["qwen2.5:3b"],
            "stages": [{"requests": 10, "failed_requests": 0, "local_requests": 10}],
        },
        "gateway": {"integrity": {"referee": referee, "model_digests": {"qwen2.5:3b": "357c53fb659c"},
                                  "prompt_leaks": {"team": [], "stock": []}}},
    }


def _card(tmp_path, claims):
    path = tmp_path / "fight-card.json"
    path.write_text(json.dumps(claims), encoding="utf-8")
    return path


def _check(card, repo, code, *reasons, pin=None, upstream="HEAD"):
    check = submission.verify_submission_card(
        card, submission_repo=repo, submission_commit=_sha(repo) if pin is None else pin, upstream=upstream,
    )
    assert check.exit_code == code, check
    actual = check.discrepancies + check.unavailable
    assert len(actual) == len(reasons) and all(reason in line for reason, line in zip(reasons, actual)), actual


def _cli(code, command: Callable[[list[str]], None], *args):
    with pytest.raises(SystemExit) as error:
        command(list(map(str, args)))
    assert error.value.code == code


@pytest.mark.parametrize("fork", [False, True])
def test_screen_and_explicit_check(tmp_path, trusted, template, monkeypatch, capsys, fork):
    if fork:
        repo = tmp_path / "fork"
        _git(tmp_path, "clone", str(trusted), str(repo))
        _git(repo, "switch", "--detach", "launch")
    else:
        repo = template()
    card = _card(tmp_path, _claims(repo))
    if fork:
        monkeypatch.chdir(tmp_path)
        main(["check-card"])
        assert "Referee commit is on main" in capsys.readouterr().out
    else:
        _cli(2, main, "check-card", card)
        assert "not on origin/main" in capsys.readouterr().out
    submission.main([str(card), str(repo), _sha(repo)])
    assert "PASS. Protected files match an official snapshot" in capsys.readouterr().out


def test_pinned_check_accepts_windows_hashes_without_rewriting_the_card(tmp_path, trusted, capsys):
    repo = tmp_path / "fork"
    _git(tmp_path, "-c", "core.autocrlf=true", "clone", "--config", "core.autocrlf=true",
         "--branch", "launch", str(trusted), str(repo))
    for path in ("fightnight/grade.py", "teams/stock/check.md"):
        assert b"\r\n" in (repo / path).read_bytes()
    pin = _sha(repo)
    claims = _claims(repo)
    referee = claims["gateway"]["integrity"]["referee"]
    card = _card(tmp_path, claims)

    original = card.read_bytes()
    _cli(2, main, "check-card", card)
    token = referee["git"]
    assert capsys.readouterr().out.splitlines() == [
        "fight-card.json: FAIL",
        f"  - referee code sha {referee['code_sha256']} does not match commit {token}",
        f"  - stock sha {claims['stock']['sha256']} does not match the stock team at commit {token}",
    ]

    submission.main([str(card), str(repo), pin])
    pinned = capsys.readouterr().out.splitlines()
    assert pinned == [
        "fight-card.json: PASS. Protected files match an official snapshot; organizer review and rerun still apply.",
        f"  Note: referee code sha matches commit {pin} with CRLF line endings",
        f"  Note: stock sha matches the stock team at commit {pin} with CRLF line endings",
    ]
    assert card.read_bytes() == original

    claims["team"]["local_requests_pct"] = 90
    claims["team"]["stages"][0]["local_requests"] = 9
    _cli(1, submission.main, _card(tmp_path, claims), repo, pin)
    assert capsys.readouterr().out.splitlines() == [
        "fight-card.json: FAIL",
        "  Discrepancy: only 90% of team requests served locally",
    ]


def test_pinned_check_accepts_as_committed_and_lf_hashes_for_mixed_snapshot(tmp_path, checker):
    lf_claims = _claims(checker)
    for rel in ("fightnight/grade.py", "teams/stock.yml", "teams/stock/check.md"):
        path = checker / rel
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    _commit(checker, "official mixed line endings")

    repo = tmp_path / "mixed-template"
    _archive(checker, "HEAD", repo)
    _commit(repo, "independent mixed template root")
    claims = _claims(repo)
    _check(_card(tmp_path, claims), repo, 0)

    referee = claims["gateway"]["integrity"]["referee"]
    lf_referee = lf_claims["gateway"]["integrity"]["referee"]
    assert referee["code_sha256"] != lf_referee["code_sha256"]
    assert claims["stock"]["sha256"] != lf_claims["stock"]["sha256"]
    referee["code_sha256"] = lf_referee["code_sha256"]
    claims["stock"]["sha256"] = lf_claims["stock"]["sha256"]
    _check(_card(tmp_path, claims), repo, 0, upstream="HEAD")


@pytest.mark.parametrize("extra", [[], ["pin", "extra"]])
def test_wrong_arity(capsys, extra):
    _cli(2, submission.main, "card", "clone", *extra)
    assert capsys.readouterr().err == "usage: check_submission.py CARD REPO FULL_COMMIT\n"


def test_stock_only_update_refreshes_official_ref(tmp_path, trusted, checker, capsys):
    repo = tmp_path / "fork"
    _git(tmp_path, "clone", str(trusted), str(repo))
    claims = _claims(repo)
    good_stock = claims["stock"]["sha256"]
    referee_token = claims["gateway"]["integrity"]["referee"]["git"]
    _cli(2, main, "check-card", _card(tmp_path, claims))
    assert capsys.readouterr().out.splitlines()[1:] == [
        f"  - stock sha {good_stock} does not match the stock team at commit {referee_token}",
    ]

    _git(checker, "switch", "--detach", "newer")
    claims["stock"]["sha256"] = load_team(checker / "teams/stock.yml").sha256
    _check(_card(tmp_path, claims), repo, 1, f"does not match the stock team at commit {_sha(trusted)}",
           upstream="origin/main")
    assert _sha(checker, _TRACKING) == _sha(trusted)
    claims["stock"]["sha256"] = good_stock
    submission.main([str(_card(tmp_path, claims)), str(repo), _sha(repo)])
    assert capsys.readouterr().out.startswith("fight-card.json: PASS. Protected files match an official snapshot")


def test_pinned_check_ignores_extra_data(tmp_path, template):
    repo = template()
    card = _card(tmp_path, _claims(repo))
    (repo / "data/extra.txt").write_text("extra committed fixture data\n", encoding="utf-8")
    _commit(repo, "add extra data file")
    _check(card, repo, 0)


def test_pinned_check_accepts_sample_line_endings(tmp_path, template):
    repo = template()
    card = _card(tmp_path, _claims(repo))

    alternate = _write_sample_with_alternate_line_endings(repo)
    _commit(repo, "change sample line endings")
    assert _git(repo, "show", f"HEAD:{_SAMPLE_PATH}") == alternate
    _check(card, repo, 0)

    assert alternate.startswith(b"id,")
    (repo / _SAMPLE_PATH).write_bytes(alternate.replace(b"id,", b"different_id,", 1))
    _commit(repo, "change sample header")
    _check(card, repo, 1, _MISMATCH)


@pytest.mark.parametrize("kind", ["prelaunch", "side", "mixed", "missing", "mode", "crlf", "sample-mode"])
def test_protected_snapshot_must_match_one_eligible_tree(tmp_path, trusted, template, kind):
    ref = {"prelaunch": "prelaunch", "side": "side", "mixed": "newer"}.get(kind, "launch")
    repo = template(ref)
    card = _card(tmp_path, _claims(repo))
    if kind == "mixed":
        prompt = "teams/stock/check.md"
        (repo / prompt).write_bytes(_git(trusted, "show", f"launch:{prompt}"))
        _commit(repo, "mix new referee and old stock")
    elif kind in ("missing", "mode"):
        args = ("rm", "fight.py") if kind == "missing" else ("update-index", "--chmod=+x", "fight.py")
        _git(repo, *args)
        _git(repo, "commit", "-m", kind)
    elif kind == "crlf":
        runner = repo / "fight.py"
        runner.write_bytes(runner.read_bytes().replace(b"\n", b"\r\n"))
        _commit(repo, "unofficial CRLF change to a protected path")
    elif kind == "sample-mode":
        alternate = _write_sample_with_alternate_line_endings(repo)
        _git(repo, "add", "--", _SAMPLE_PATH)
        _git(repo, "update-index", "--chmod=+x", "--", _SAMPLE_PATH)
        _git(repo, "commit", "-m", "change sample line endings and mode")
        assert _git(repo, "show", f"HEAD:{_SAMPLE_PATH}") == alternate
    _check(card, repo, 1, _MISMATCH)


@pytest.mark.parametrize(("stages", "reason"), [
    ("[", "while parsing"), ("[{type: invalid}]", "invalid stock stage"),
    ("[{type: map, prompt: stock/../outside.md}]", "must be a canonical path"),
    ("[{type: map, prompt: stock/missing.md}]", "'teams/stock/missing.md' is not committed"),
])
def test_unusable_official_stock(tmp_path, template, checker, stages, reason):
    repo = template()
    card = _card(tmp_path, _claims(repo))
    _git(checker, "switch", "--detach", "launch")
    for checkout in (repo, checker):
        (checkout / "teams/stock.yml").write_text(f"stages: {stages}", encoding="utf-8")
        _commit(checkout, "invalid stock")
    _check(card, repo, 3, reason)


def test_pin_ignores_later_edits_and_accepts_shallow_clone(tmp_path, template):
    repo = template()
    pin, card = _sha(repo), _card(tmp_path, _claims(repo))
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--depth=1", repo.as_uri(), str(shallow))
    assert _git(shallow, "rev-parse", "--is-shallow-repository").strip() == b"true"
    (repo / "fight.py").write_bytes(b"# committed protected edit\n")
    _commit(repo, "later protected edit")
    (repo / "otari.yml").write_bytes(b"# uncommitted protected edit\n")
    _check(card, repo, 0, pin=pin)
    _check(card, repo, 1, _MISMATCH)
    _check(card, shallow, 0, pin=pin)


def test_pin_must_name_exact_commit_at_clone_root(tmp_path, template):
    repo = template()
    commit, card = _sha(repo), _card(tmp_path, _claims(repo))
    _git(repo, "tag", "-a", "annotated", "-m", "tag the revision")
    for pin in ("HEAD", commit[:7]):
        _check(card, repo, 3, "submission commit must be a full lowercase Git object ID", pin=pin)
    _check(card, repo, 3, "does not identify the exact commit object", pin=_sha(repo, "annotated"))
    _check(card, repo, 3, "submission Git evidence unavailable: git rev-parse failed", pin="0" * 40)
    _check(card, repo / "fightnight", 3, "submission repo must be the root of a local clone", pin=commit)


@pytest.mark.parametrize("failure", ["launch", "fetch", "shared"])
def test_unavailable_snapshot_evidence(tmp_path, trusted, template, checker, monkeypatch, capsys, failure):
    repo = template()
    card = _card(tmp_path, _claims(repo))
    if failure == "shared":
        linked, launch = tmp_path / "linked", _sha(trusted, "launch")
        _git(checker, "worktree", "add", "--detach", str(linked), launch)
        _cli(3, submission.main, card, linked, launch)
        assert "submission clone must use separate Git storage" in capsys.readouterr().out
        assert _sha(checker, _TRACKING) == launch
        return
    if failure == "fetch":
        _git(checker, "remote", "set-url", "origin", str(tmp_path / "unavailable.git"))
    else:
        monkeypatch.setattr(submission, "TEMPLATE_BASELINE_START", _sha(trusted, "side"))
    _check(card, repo, 3, "official launch baseline unavailable", upstream="origin/main")


@pytest.mark.parametrize("pin", ["HEAD", None])
def test_independent_claims_with_and_without_git(tmp_path, template, capsys, pin):
    repo = template()
    claims = _claims(repo)
    claims["gateway"]["integrity"]["prompt_leaks"]["team"] = ["answer key in prompt"]
    claims["team"].update(local_requests_pct=90, models=["remote-CLOUD", "otari-ai:remote"])
    claims["team"]["stages"][0]["local_requests"] = 9
    claims["dataset"] = {"rows": 20, "preset": "easy"}
    claims["stock"]["failed_requests"] = 2
    _cli(4 if pin else 1, submission.main, _card(tmp_path, claims), repo, pin or _sha(repo))
    findings = [f"  Discrepancy: {reason}" for reason in (
        "answer-key flag on team prompts: answer key in prompt", "only 90% of team requests served locally",
        "team uses a non-local model: remote-CLOUD", "team uses a non-local model: otari-ai:remote",
        "dataset was 20 rows at preset easy, scored config is 50 rows at medium",
        "stock team had 2 failed request(s); its score may be depressed",
    )]
    if pin:
        findings.append("  Unavailable: submission commit must be a full lowercase Git object ID")
    assert capsys.readouterr().out.splitlines()[1:] == findings


@pytest.mark.parametrize(("section", "field", "value", "code", "reason"), [
    ("model_digests", "qwen2.5:3b", "000000000000", 1, "is not the official 357c53fb659c"),
    ("model_digests", "qwen2.5:3b", None, 3, "digest missing or invalid"),
    ("model_digests", "qwen2.5:3b", "unknown", 3, "digest missing or invalid"),
    ("model_digests", "qwen2.5:3b", "ABCDEFABCDEF", 3, "digest missing or invalid"),
    ("referee", "code_sha256", "000000000000", 1, "referee code sha 000000000000 does not match commit"),
    ("referee", "git", "0" * 64, 0, None),
    ("referee", "git", "deadbeef (modified)", 1, "referee code was modified in the working tree at commit deadbeef"),
    ("referee", "git", "oops (modified)", 3, "referee commit must be a lowercase Git object ID or abbreviation"),
])
def test_reported_referee_and_model_evidence(tmp_path, template, section, field, value, code, reason):
    repo = template()
    claims = _claims(repo)
    fields = claims["gateway"]["integrity"][section]
    if value is None:
        del fields[field]
    else:
        fields[field] = value
    _check(_card(tmp_path, claims), repo, code, *((reason,) if reason else ()))


@pytest.mark.parametrize(("section", "reason"), [
    ("referee", "referee evidence missing or invalid in fight card"),
    ("model_digests", "model digests missing or invalid in fight card"),
])
@pytest.mark.parametrize("pct", [100, 90])
def test_malformed_digest_section_does_not_hide_locality(tmp_path, template, capsys, section, reason, pct):
    repo = template()
    claims = _claims(repo)
    claims["gateway"]["integrity"][section] = None
    claims["team"]["local_requests_pct"] = pct
    claims["team"]["stages"][0]["local_requests"] = pct // 10
    _cli(3 if pct == 100 else 4, submission.main, _card(tmp_path, claims), repo, _sha(repo))
    if pct == 100:
        expected = ["fight-card.json: Needs organizer review"]
    else:
        expected = [
            "fight-card.json: FAIL (some evidence unavailable)",
            "  Discrepancy: only 90% of team requests served locally",
        ]
    assert capsys.readouterr().out.splitlines() == [*expected, f"  Unavailable: {reason}"]


def test_exact_locality_uses_answered_requests(tmp_path, template):
    repo = template()
    gateway = _claims(repo)["gateway"]
    stock = TeamResult(team=load_team(repo / "teams/stock.yml"), grade=Grade(repair_pct=0.0),
                       stages=[], seconds=0, requests=0, local_share=1.0, weights_gb=0, usage={})

    def make_card(failed_requests, local_share):
        stages = [
            StageStats("clean", "qwen2.5:3b", requests=2499, local_requests=2499),
            StageStats("check", "qwen2.5:3b", requests=1, failed_requests=failed_requests),
        ]
        team = replace(stock, stages=stages, requests=2500, local_share=local_share)
        result = FightResult(seed=1, preset="medium", rows=50, messy_rows=50, dataset_sha="fixture",
                             stock=stock, team=team)
        return build(result, specs={}, gateway=gateway)

    answered = make_card(failed_requests=0, local_share=2499 / 2500)
    assert answered["team"]["local_requests_pct"] == 100.0
    _check(_card(tmp_path, answered), repo, 1, "team had 1 non-local answered request(s)")

    answered["team"]["stages"].pop()
    _check(_card(tmp_path, answered), repo, 3, _LOCALITY_UNAVAILABLE)

    timed_out = make_card(failed_requests=1, local_share=1.0)
    _check(_card(tmp_path, timed_out), repo, 0)


def test_invalid_locality_evidence_is_unavailable(tmp_path, template):
    repo = template()
    claims = _claims(repo)
    team = claims["team"]
    del team["stages"]
    _check(_card(tmp_path, claims), repo, 3, _LOCALITY_UNAVAILABLE)

    team.update(requests=1, stages=[{"requests": 1, "failed_requests": 1, "local_requests": 1}])
    _check(_card(tmp_path, claims), repo, 3, _LOCALITY_UNAVAILABLE)

    team["stages"][0]["failed_requests"] = 0
    del team["requests"]
    _check(_card(tmp_path, claims), repo, 3, _LOCALITY_UNAVAILABLE)

    team["requests"] = True
    _check(_card(tmp_path, claims), repo, 3, _LOCALITY_UNAVAILABLE)

    team.update(requests=0, stages=[])
    _check(_card(tmp_path, claims), repo, 0)

    claims = _claims(repo)
    claims["team"].update(local_requests_pct=90, requests=11)
    claims["team"]["stages"][0]["local_requests"] = 9
    _check(_card(tmp_path, claims), repo, 4, "only 90% of team requests served locally", _LOCALITY_UNAVAILABLE)


@pytest.mark.parametrize("pct", [10**400, True, float("nan")])
def test_malformed_locality_is_reported_before_git(tmp_path, trusted, pct):
    claims = _claims(trusted)
    claims["team"]["local_requests_pct"] = pct
    _check(_card(tmp_path, claims), tmp_path / "absent", 3,
           "could not read a generated fight-card.json: missing or invalid card fields", pin="0" * 40)


@pytest.mark.parametrize(("data", "reason"), [
    (None, "file not found"), (b"# Markdown card", "invalid JSON"), (b"\xff", "invalid JSON"),
    (b'{"gateway":{},"dataset":{"rows":50,"preset":"medium"},'
     b'"stock":{"failed_requests":0},"team":{"models":[],"local_requests_pct":100}}', "missing or invalid card fields"),
])
def test_invalid_card_is_reported_before_git(tmp_path, data, reason):
    path = tmp_path / "fight-card.json"
    if data is not None:
        path.write_bytes(data)
    _check(path, tmp_path / "absent", 3, f"could not read a generated fight-card.json: {reason}", pin="0" * 40)
