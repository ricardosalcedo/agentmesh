"""Skill input is checked against the skill's declared fields, and failures carry a stable code."""

import pytest

from agentmesh import skills


@pytest.mark.parametrize(
    ("schema", "fields"),
    [
        ({"text": "string"}, {"text": ("string", True)}),
        ({"style": "string (optional)"}, {"style": ("string", False)}),
        ({"path": "a folder on this machine"}, {"path": (None, True)}),  # a description, not a type
        ({"n": {"type": "integer"}}, {}),  # shorthand with a dict value: can't be read, so not enforced
        (
            {"type": "object", "properties": {"n": {"type": "integer"}, "tag": {}}, "required": ["n"]},
            {"n": ("integer", True), "tag": (None, False)},
        ),
        ({}, {}),
    ],
)
def test_input_fields_reads_shorthand_and_json_schema(schema, fields):
    assert skills.input_fields(schema) == fields


@pytest.mark.parametrize(
    ("payload", "problems"),
    [
        ({"text": "hi", "count": 2, "ratio": 1, "flag": False}, []),  # an integer is a number
        ({"text": "hi", "count": 2, "flag": True, "extra": [1]}, []),  # undeclared fields are allowed
        ({"count": 2}, ["missing field `text`"]),
        ({"text": 5, "count": "2"}, ["`text` must be string, got integer", "`count` must be integer, got string"]),
        ({"text": "hi", "count": True}, ["`count` must be integer, got boolean"]),  # True is not 1 here
        ({"text": None, "count": 1.5}, ["`text` must be string, got null", "`count` must be integer, got number"]),
    ],
)
def test_check_input(payload, problems):
    schema = {"text": "string", "count": "integer", "ratio": "number (optional)", "flag": "boolean (optional)"}
    assert skills.check_input(schema, payload) == problems


def test_check_input_never_quotes_values():
    problems = skills.check_input({"text": "string"}, {"text": {"secret": "hunter2"}})
    assert "hunter2" not in " ".join(problems)


def test_built_in_skills_accept_what_the_cli_sends():
    cli_payload = {"text": "hello", "prompt": "hello"}  # `agentmesh ask <skill> "hello"`
    for sid in ("echo", "text.stats", "llm.summarize", "llm.ask", "agent.ask"):
        assert skills.check_input(skills.REGISTRY[sid].input_schema, cli_payload) == [], sid


def test_skill_error_codes_are_checked():
    assert skills.error_code(skills.SkillError("not_found", "no such file")) == "not_found"
    assert skills.error_code(KeyError("x")) == skills.SKILL_FAILED
    for bad in ("", "Not_Found", "has space", "x" * 41, "9lives"):
        with pytest.raises(ValueError, match="lower_snake_case"):
            skills.SkillError(bad, "message")


@pytest.mark.parametrize(
    ("task", "code"),
    [
        ({"status": "failed", "error_code": "bad_input"}, "bad_input"),
        ({"status": "failed"}, "skill_failed"),  # a peer older than error codes
        ({"status": "cancelled"}, "cancelled"),
        ({"status": "failed", "error_code": "\x1b[31mred"}, "skill_failed"),  # peers can send anything
        ({"status": "failed", "error_code": 3}, "skill_failed"),
        ({"status": "completed"}, None),
        ({"status": "running"}, None),
    ],
)
def test_task_error_code(task, code):
    assert skills.task_error_code(task) == code
