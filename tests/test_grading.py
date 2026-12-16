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


def test_unittest_requires_a_reviewed_fixture_and_distinct_names(review):
    _, case, _ = review
    spec = {
        **case,
        "argv": ["python", "-m", "unittest", "test_add"],
        "fixtures": {"test_add.py": "import unittest"},
        "expected_tests": ["test_add.Addition.test_ok"],
    }
    files = {"x": "input", "test_add.py": "submission"}
    bad = [
        {"fixtures": {}},
        {"include": ["test_add.py"]},
        {"argv": ["python", "-m", "unittest", "other"]},
        {"expected_tests": spec["expected_tests"] * 2},
        {"expected_tests": []},
        {"expected_tests": ["another.Suite.test_ok"]},
        {"argv": case["argv"]},
    ]
    raw = json.dumps([{**spec, **change} for change in bad] + [spec]).encode()
    tasks = grading._collect(raw, files, {})
    assert all(row["verdict"] == "collection_error" for row, *_ in tasks[:-1])
    row, selected, argv, _, digest = tasks[-1]
    assert row["verdict"] == "pending"
    assert selected == {"x": "input"}
    assert argv[:5] == ["python", "-I", "-S", "-B", "-c"]
    assert argv[-2] == spec["fixtures"]["test_add.py"]
    assert json.loads(argv[-1]) == spec["expected_tests"]
    changed = {**spec, "expected_tests": ["test_add.Addition.test_more"]}
    other = grading._collect(json.dumps([changed]).encode(), files, {})[0]
    assert other[-1] != digest and other[0]["approval"] != row["approval"]


def test_unittest_skips_are_not_verified_by_matching_stdout():
    import os

    from polyagent_runtime.executor import Executor

    image = os.environ.get("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("Requires the standard KVM job image")
    executor = Executor(image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    source = """import unittest
from calc import add
class Addition(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(add(2, 3), 5)
        print("sum", add(2, 3))
"""
    second = """    @unittest.skip("deferred")
    def test_negative(self):
        self.assertEqual(add(-2, 1), -1)
"""
    one = ["test_add.Addition.test_ok"]
    both = [*one, "test_add.Addition.test_negative"]
    files = {"calc.py": "def add(a,b): return a+b", "unittest.py": "raise ImportError()"}
    for module, names, verdict in (
        (source, one, "passed"),
        (source + second, both, "skipped"),
        (source + second, None, "unverified_tests"),
        (source, both, "test_mismatch"),
        ("import unittest", one, "empty_suite"),
        ("import missing_fixture", one, "collection_error"),
        (source.replace("3), 5", "3), 6"), one, "test_failure"),
    ):
        case = {
            "include": list(files) if names else ["calc.py"],
            "fixtures": {"test_add.py": module},
            "argv": ["python", "-m", "unittest", "test_add"],
            "expected_tests": names,
            "expected_stdout": "sum 5\n",
        }
        (task,) = grading._collect(json.dumps([case]).encode(), files, {})
        row, tree, argv, expected, digest = task
        assert row["verdict"] == "pending"
        result = executor.run(tree, argv)
        assert grading._judge(result, expected, image, digest) == verdict
