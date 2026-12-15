"""Keep failures in the verifier's population without dispatching unapproved jobs."""

import json
from types import SimpleNamespace

import pytest

from polyagent_runtime import grading
from polyagent_runtime.executor import ExecutionError


@pytest.fixture
def review(tmp_path, monkeypatch):
    image = "sha256:" + "f" * 64
    args = SimpleNamespace(
        run_id="id", port=8787, suite=tmp_path / "cases", report=tmp_path / "record", approve=[]
    )
    target = {
        "run_id": "id",
        "version": 1,
        "files": {"x": "input", "judge": "fake"},
        "image": image,
    }
    monkeypatch.setattr(grading, "_resolve", lambda *a: dict(target))
    case = {
        "include": ["x"],
        "fixtures": {"judge": "controlled"},
        "argv": ["check", "private-arg"],
        "expected_stdout": "unknown-value",
    }

    class Broken:
        def __init__(self):
            self.image = image
            self.calls = 0

        def run(self, files, argv, *, before_start):
            assert files == {"x": "input", "judge": "controlled"} and argv == case["argv"]
            self.calls += 1
            before_start("guest", "daemon")
            raise ExecutionError("unavailable")

    return args, case, Broken()


def test_grader_keeps_cases_after_verifier_failure(review, capsys):
    args, case, executor = review
    suite = [
        {**case, "skip": True},
        {**case, "include": ["gone"]},
        {**case, "argv": []},
        case,
        case,
    ]
    args.suite.write_text(json.dumps(suite))
    assert grading.grade(args, "token", executor) == 2
    plan = json.loads(capsys.readouterr().out)
    assert not args.report.exists() and not executor.calls
    grants = [c["approval"] for c in plan["cases"] if "approval" in c]
    assert len(grants) == 2 and grants[0] != grants[1]
    args.approve = grants[:1]
    with pytest.raises(ValueError, match="Approval mismatch"):
        grading.grade(args, "token", executor)
    assert not args.report.exists() and not executor.calls
    args.approve = grants
    assert grading.grade(args, "token", executor) == 1
    records = args.report.read_text()
    assert "unknown-value" not in records and "private-arg" not in records
    summary = json.loads(records.splitlines()[-1])
    assert summary["total"] == 5 and summary["passed"] == 0 and executor.calls == 1
    assert [row["verdict"] for row in summary["cases"]] == [
        "skipped",
        "missing_input",
        "collection_error",
        "verifier_error",
        "pending",
    ]


@pytest.mark.parametrize(
    "data,event",
    [
        ("[]", "empty_suite"),
        ("invalid", "collection_error"),
        ('[{"argv":[],"argv":[]}]', "collection_error"),
    ],
)
def test_no_suite_can_pass_without_collecting_an_observation(review, capsys, data, event):
    args, _, executor = review
    args.suite.write_text(data)
    assert grading.grade(args, "token", executor) == 2
    assert json.loads(capsys.readouterr().out)["event"] == event
    assert not args.report.exists() and not executor.calls


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"code": 77}, "skipped"),
        ({"status": "timeout"}, "timeout"),
        ({"status": "launch_error"}, "launch_error"),
        ({"status": "passed"}, "verifier_error"),
        ({"image": "other"}, "verifier_error"),
        ({"input_sha256": "other"}, "verifier_error"),
        ({"stdout": ""}, "empty_output"),
        ({"stdout": "Tests Passed"}, "wrong_output"),
        ({}, "passed"),
    ],
)
def test_grade_does_not_trust_the_programs_own_score(review, changes, expected):
    _, case, executor = review
    requirement = grading.Case.model_validate(case).requirement()
    receipt = {
        "status": "exited",
        "code": 0,
        "stdout": "unknown-value",
        "stdout_truncated": False,
        "stderr_truncated": False,
        "image": executor.image,
        "input_sha256": "input",
    }
    assert grading._judge({**receipt, **changes}, requirement, executor.image, "input") == expected
