"""The Add / Edit test case forms: each metric asks for the fields it needs."""
import pytest
from deepeval.test_case import LLMTestCase

from backend import metrics_catalog as mc
from backend.dashboard import runner
from backend.datasets import goldens as store
from tests.test_app import _create_target, app_module, client  # noqa: F401 - fixtures
from tests.test_assessment_questions import StubJudge


def fields(client, key):
    return {f["name"]: f["required"] for f in client.get(f"/api/metrics/{key}/cases").json()["fields"]}


@pytest.mark.parametrize("spec", mc.ALL_SPECS, ids=[s.key for s in mc.ALL_SPECS])
def test_a_case_with_only_the_required_fields_is_saved_and_listed(client, spec):
    target = _create_target(client, config={"theme": "forms"})["id"]
    url = f"/api/metrics/{spec.key}/cases"
    body = {"target_id": target}
    for field in client.get(f"{url}?target_id={target}").json()["fields"]:
        if field["required"]:
            many = field["name"] in ("context", "expected_tools", "user_turns")
            body[field["name"]] = ["some value"] if many else "some value"
    added = client.post(url, json=body)
    assert added.status_code == 200, added.text
    after = client.get(f"{url}?target_id={target}").json()["cases"]
    assert added.json()["id"] in {c["id"] for c in after}
    for name in body:
        if name != "target_id":
            missing = client.post(url, json={k: v for k, v in body.items() if k != name})
            assert missing.status_code == 400, f"{name} is marked required but not enforced"


def test_expected_answer_is_needed_only_where_it_is_compared(client):
    assert fields(client, "prompt_alignment")["expected_answer"] is False
    assert fields(client, "correctness")["expected_answer"] is True
    target = _create_target(client, config={"theme": "blank"})["id"]
    row = client.post("/api/metrics/prompt_alignment/cases", json={"target_id": target, "question": "q"}).json()
    ids = {key: [g["id"] for g in mc.get_spec(key).cases(theme="blank")] for key in ("prompt_alignment", "correctness")}
    assert row["id"] in ids["prompt_alignment"] and row["id"] not in ids["correctness"]


def test_prompt_instructions_are_saved_edited_kept_and_removed(client):
    target = _create_target(client, config={"theme": "rules"})["id"]
    url = "/api/metrics/prompt_alignment/cases"
    body = {"target_id": target, "question": "q", "prompt_instructions": [" Be brief. ", "", "Be brief."]}
    row = client.post(url, json=body).json()
    assert row["prompt_instructions"] == ["Be brief."]
    plain = {"target_id": target, "question": "q2"}
    other = client.put(f"/api/metrics/answer_relevancy/cases/{row['id']}", json=plain).json()
    assert other["prompt_instructions"] == ["Be brief."] and other["question"] == "q2"
    for rules in (["New."], []):
        edited = client.put(f"{url}/{row['id']}", json=plain | {"prompt_instructions": rules}).json()
        assert edited["prompt_instructions"] == rules


@pytest.mark.parametrize("async_mode", [False, True])
def test_a_cases_own_instructions_replace_the_chatbots_for_that_case_only(async_mode):
    spec = mc.get_spec("prompt_alignment")
    metric = spec.build_metric(StubJudge(), instructions=["Chatbot rule"])
    metric.async_mode = async_mode
    golden = {"id": "g", "question": "q", "expected_answer": "", "context": []}
    metric.measure(spec.build_case({**golden, "prompt_instructions": ["Own rule"]}, "reply"), _show_indicator=False)
    assert metric.prompt_instructions == ["Own rule"]
    for case in (spec.build_case(golden, "reply"), LLMTestCase(input="q", actual_output="a")):
        metric.measure(case, _show_indicator=False)
        assert metric.prompt_instructions == ["Chatbot rule"]


def test_the_row_records_a_cases_own_instructions():
    spec = mc.get_spec("prompt_alignment")
    own = {"prompt_instructions": ["Own rule"]}
    assert runner._instructions_used(spec, own) == own
    assert runner._instructions_used(spec, {}) == {}
    assert runner._instructions_used(mc.get_spec("answer_relevancy"), own) == {}


def test_scenario_and_context_are_saved_and_kept_by_other_forms(client):
    target = _create_target(client, config={"theme": "talks"})["id"]
    body = {"target_id": target, "user_turns": ["Hi"], "scenario": "Says hi", "context": ["We ship."]}
    row = client.post("/api/metrics/turn_faithfulness/cases", json=body).json()
    assert row["scenario"] == "Says hi" and row["context"] == ["We ship."]
    kept = client.put(f"/api/metrics/turn_relevancy/cases/{row['id']}",
                      json={"target_id": target, "user_turns": ["Hello"], "context": []}).json()
    assert kept["scenario"] == "Says hi" and kept["context"] == ["We ship."] and kept["turns"] == ["Hello"]


def test_an_expected_answer_other_metrics_use_cannot_be_blanked(client):
    row = store.add_golden("keep", "q", "e")
    reply = client.put(f"/api/metrics/prompt_alignment/cases/{row['id']}", json={"question": "q"})
    assert reply.status_code == 400 and "expected answer" in reply.json()["detail"]


def test_the_form_says_whether_a_reload_undoes_the_case(client):
    for theme, resets in (("own_theme", False), ("general_support", True)):
        target = _create_target(client, config={"theme": theme})["id"]
        assert client.get(f"/api/metrics/prompt_alignment/cases?target_id={target}").json()["resets"] is resets
