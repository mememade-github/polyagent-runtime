"""Check the structure of untrusted drafts before they can be reviewed."""

import json

import pytest

from polyagent_runtime.planning import Draft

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
