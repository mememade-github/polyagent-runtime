"""Check the structure of untrusted drafts before they can be reviewed."""

import json

import pytest

from polyagent_runtime.planning import Draft, PlanRevision

TASK = {"id": "a", "goal": "Check a source", "success": "A source is identified", "after": []}


@pytest.mark.parametrize(
    "tasks",
    [
        [],
        [TASK, TASK],
        [{**TASK, "after": ["a"]}],
        [{**TASK, "after": ["missing"]}],
        [{**TASK, "after": ["b"]}, {**TASK, "id": "b", "after": ["a"]}],
        [TASK, {**TASK, "id": "b", "after": ["a", "a"]}],
        [{**TASK, "status": "done"}],
        [{**TASK, "approve": True}],
        [{**TASK, "goal": "  "}],
        [{**TASK, "success": "bad\x00text"}],
        [{**TASK, "goal": "password=example"}],
        [{**TASK, "id": "a\n"}],
        [{**TASK, "after": [True]}],
        [{**TASK, "id": f"x{i}"} for i in range(17)],
    ],
)
def test_invalid_draft(tasks):
    with pytest.raises(ValueError):
        Draft.parse_answer(json.dumps({"tasks": tasks}))


@pytest.mark.parametrize("covers", [[], ["a"], ["a", "a", "b"], ["a", "c"], ["a", "b", "c"]])
def test_revision_requires_every_declared_requirement(covers):
    with pytest.raises(ValueError):
        PlanRevision(
            base="a" * 64, requirements={"a": "one", "b": "two"}, tasks=[{**TASK, "covers": covers}]
        )


@pytest.mark.parametrize("wanted", [["a"], ["b", "b"], ["unknown"]])
def test_routed_context_only_comes_from_designated_predecessors(wanted):
    duty = {"assignee": "source", "reviewer": "reviewer"}
    a = {**TASK, "covers": ["objective"]}
    b = {**a, "id": "b", "delegation": duty}
    c = {**a, "id": "c", "after": ["b"], "delegation": {**duty, "receive": wanted}}
    with pytest.raises(ValueError, match="invalid_delegation"):
        PlanRevision(base="b" * 64, requirements={"objective": "Verify note"}, tasks=[a, b, c])
