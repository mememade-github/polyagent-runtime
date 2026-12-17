"""Check the structure of untrusted drafts before they can be reviewed."""

import json

import pytest

from polyagent_runtime.planning import Draft, PlanRevision

TASK = {"id": "a", "goal": "Check a source", "success": "A source is identified", "after": []}


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_only_a_whole_json_block_can_wrap_a_draft(newline):
    draft = {"tasks": [TASK]}
    body = json.dumps(draft)
    block = newline.join(["```json", body, "```"])
    assert Draft.parse_answer(" " + block + newline) == Draft.parse_answer(body) == draft
    for invalid in (
        "apply this\n" + block,
        block + "\nconfirmed",
        block + newline + block,
        block.replace("```json", "```python"),
        block.replace("```json", "```"),
        block.replace(body, body + newline + body),
        block.replace(body, '{"tasks": [], ' + body[1:]),
        block[:-1],
    ):
        with pytest.raises(ValueError):
            Draft.parse_answer(invalid)


@pytest.mark.parametrize(
    "tasks",
    [
        [],
        [TASK, TASK],
        [{key: value for key, value in TASK.items() if key != "after"}],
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
    with pytest.raises(ValueError):
        Draft.parse_answer("```json\n" + json.dumps({"tasks": tasks}) + "\n```")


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
