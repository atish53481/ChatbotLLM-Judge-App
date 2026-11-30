"""Features of DeepEval's docs the app had left out (Deepevaldoc.md). Offline."""
import pytest
from deepeval.metrics import ConversationalDAGMetric

from backend import metric_params
from backend import metrics_catalog as mc
from backend.datasets import custom_metrics as store
from backend.judges import judge as judge_module
from tests.test_app import _create_target, app_module, client  # noqa: F401 - fixtures


@pytest.fixture
def judge(monkeypatch):
    monkeypatch.setenv("JUDGE_API_KEY", "fake-key")
    return judge_module.build_judge()


def build(judge, key, settings=None, config=None):
    spec = mc.get_spec(key)
    return spec.build_metric(judge, spec.threshold, **mc.metric_options(spec, settings, config or {}))


# --- Conversation Tool Correctness ------------------------------------------------
def conversation(judge, expected, replies, settings=None):
    """replies: the tool names each assistant reply called."""
    turns = []
    for names in replies:
        turns += [{"role": "user", "content": "q"},
                  {"role": "assistant", "content": "a", "tools_called": [{"name": n} for n in names]}]
    spec = mc.get_spec("conversation_tool_correctness")
    metric = build(judge, spec.key, settings)
    metric.measure(spec.build_case({"name": "s", "expected_tools": expected}, turns), _show_indicator=False)
    return metric


def test_conversation_tool_correctness_scores_the_docs_example(judge):
    metric = conversation(judge, ["search_flights", "book_flight@2"], [["search_flights"], []])
    assert metric.score == 0.5 and "book_flight" in metric.reason


def test_unpinned_tools_may_be_called_on_any_reply(judge):
    assert conversation(judge, ["a", "b"], [["b"], ["a"]]).score == 1


def test_a_pinned_tool_called_on_another_reply_does_not_count(judge):
    assert conversation(judge, ["a@2"], [["a"], []]).score == 0


def test_a_pinned_reply_that_never_came_scores_zero(judge):
    assert conversation(judge, ["a@5"], [["a"]]).score == 0


def test_conversation_tools_order_and_exact_match_options(judge):
    assert conversation(judge, ["a", "b"], [["b"], ["a"]], {"should_consider_ordering": True}).score < 1
    assert conversation(judge, ["a"], [["a"], ["b"]]).score == 1
    assert conversation(judge, ["a"], [["a"], ["b"]], {"should_exact_match": True}).score == 0


def test_conversation_tool_correctness_needs_expected_tools():
    spec = mc.get_spec("conversation_tool_correctness")
    tools = {"tools_path": True}
    assert spec.applies({"tools_path": False}, [{"expected_tools": ["a"]}])
    assert "expected tools" in spec.applies(tools, [{"name": "s"}])
    assert spec.applies(tools, [{"expected_tools": ["a"]}]) is None
    assert spec.skip_before({"name": "s"}, tools) and not spec.skip_before({"expected_tools": ["a"]}, tools)


def test_scenarios_keep_expected_tools(client):
    body = {"theme": "t", "name": "n", "user_turns": ["hi"], "expected_tools": ["a", " ", "b@2"]}
    row = client.post("/api/conversations", json=body).json()
    assert row["expected_tools"] == ["a", "b@2"]
    without = {k: v for k, v in body.items() if k != "expected_tools"}
    url = f"/api/conversations/{row['id']}"
    assert client.put(url, json=without).json()["expected_tools"] == ["a", "b@2"]
    assert "expected_tools" not in client.put(url, json=body | {"expected_tools": []}).json()


def test_scenario_cases_take_expected_tools(client):
    target = _create_target(client)["id"]
    url = "/api/metrics/conversation_tool_correctness/cases"
    body = {"target_id": target, "name": "n", "user_turns": ["hi"], "expected_tools": ["a"]}
    added = client.post(url, json=body).json()
    assert added["expected_tools"] == ["a"]
    edited = client.put(f"{url}/{added['id']}", json=body | {"expected_tools": ["b@1"]}).json()
    assert edited["expected_tools"] == ["b@1"]
    # Another conversation metric's form has no such field: the tools stay.
    other = client.put(f"/api/metrics/turn_relevancy/cases/{added['id']}", json=body | {"expected_tools": []}).json()
    assert other["expected_tools"] == ["b@1"]


# --- Citation Faithfulness ---------------------------------------------------------
def test_citation_faithfulness_is_deepevals_and_opt_in(judge):
    spec = mc.get_spec("citation_faithfulness")
    metric = build(judge, spec.key)
    assert type(metric).__name__ == "CitationFaithfulnessMetric" and metric.threshold == 1.0
    assert set(spec.scores_on) == {"input", "actual_output", "retrieval_context"}
    assert spec.opt_in and spec.needs_own_sources


# --- settings ----------------------------------------------------------------------
@pytest.mark.parametrize("strict, expected", [(False, 1.0), (True, 0.0)])
def test_exact_match_strict_option(judge, strict, expected):
    metric = build(judge, "exact_match", {"strict": strict})
    case = mc.get_spec("exact_match").build_case({"id": "g", "question": "q", "expected_answer": "The Answer."}, "answer")
    assert metric.measure(case) == expected


def test_exact_match_strict_still_passes_identical_text(judge):
    case = mc.get_spec("exact_match").build_case({"id": "g", "question": "q", "expected_answer": "Yes."}, "Yes.")
    assert build(judge, "exact_match", {"strict": True}).measure(case) == 1.0


def test_tool_correctness_options(judge):
    metric = build(judge, "tool_correctness")
    assert (metric.should_exact_match, metric.should_consider_ordering, metric.available_tools) == (False, False, None)
    tools = {"available_tools": [{"name": "lookup", "description": "d"}]}
    assert build(judge, "tool_correctness", None, tools).available_tools is None  # off unless ticked
    on = {"should_exact_match": True, "should_consider_ordering": True, "judge_selection": True}
    metric = build(judge, "tool_correctness", on, tools)
    assert metric.should_exact_match and metric.should_consider_ordering
    assert [t.name for t in metric.available_tools] == ["lookup"]


def test_tool_use_reads_the_saved_tool_list(judge):
    """Discovery saves tools as {name, description}; they used to become the dict's text."""
    tools = {"available_tools": [{"name": "lookup", "description": "Find an order"}]}
    metric = build(judge, "tool_use", None, tools)
    assert [(t.name, t.description) for t in metric.available_tools] == [("lookup", "Find an order")]


@pytest.mark.parametrize("key", ["faithfulness", "turn_faithfulness"])
def test_faithfulness_options(judge, key):
    metric = build(judge, key)
    assert metric.truths_extraction_limit is None and metric.penalize_ambiguous_claims is False
    metric = build(judge, key, {"truths_extraction_limit": 7, "penalize_ambiguous_claims": True})
    assert metric.truths_extraction_limit == 7 and metric.penalize_ambiguous_claims is True


def test_summarization_options(judge):
    metric = build(judge, "summarization")
    assert metric.n == 5 and metric.truths_extraction_limit is None
    metric = build(judge, "summarization", {"n": 8, "truths_extraction_limit": 3})
    assert metric.n == 8 and metric.truths_extraction_limit == 3


def test_agent_loop_options(judge):
    metric = build(judge, "agent_loop_detection")
    assert (metric.repetition_threshold, metric.similarity_threshold) == (3, 0.85)
    metric = build(judge, "agent_loop_detection", {
        "repetition_threshold": 5, "similarity_threshold": 0.5, "check_call_graph_cycles": False})
    assert (metric.repetition_threshold, metric.similarity_threshold) == (5, 0.5)
    assert metric.check_call_graph_cycles is False and metric.check_tool_repetition is True


@pytest.mark.parametrize("value, expected", [("0.4", 0.4), (9, 1.0), ("x", 0.85), (None, 0.85), (float("nan"), 0.85)])
def test_float_settings_are_clamped(value, expected):
    schema = {"type": "float", "default": 0.85, "min": 0.0, "max": 1.0}
    assert mc._clamp_setting(schema, value) == expected


# --- JSON Correctness: nested schemas ------------------------------------------------
SCHEMA = ('{"type": "object", "required": ["order"], "properties": {"order": {"type": "object", "required": ["id"],'
          ' "properties": {"id": {"type": "integer"}, "status": {"enum": ["open", "closed"]}}},'
          ' "items": {"type": "array", "items": {"type": "string"}}}}')


@pytest.mark.parametrize("reply, valid", [
    ('{"order": {"id": 1, "status": "open"}, "items": ["a"]}', True),
    ('{"order": {"id": 1}}', True),
    ('{"order": {"status": "open"}}', False),
    ('{"order": {"id": "x"}}', False),
    ('{"order": {"id": 1, "status": "lost"}}', False),
    ('{"order": {"id": 1}, "items": [{"a": 1}]}', False),
])
def test_json_schema_is_checked_at_every_level(reply, valid):
    model = mc._schema_model(SCHEMA)
    if valid:
        model.model_validate_json(reply)
    else:
        with pytest.raises(ValueError):
            model.model_validate_json(reply)


def test_an_empty_schema_accepts_any_object():
    mc._schema_model("").model_validate_json('{"a": 1}')


# --- G-Eval rubric -------------------------------------------------------------------
RUBRIC = [{"score_range": [0, 4], "expected_outcome": "Wrong"}, {"score_range": [5, 10], "expected_outcome": "Right"}]
GEVAL = {"name": "R", "kind": "geval", "criteria": "Is it right?", "params": ["input", "actual_output"]}


@pytest.mark.parametrize("extra", [{}, {"turns": "multi", "params": ["content", "role"]}])
def test_custom_geval_rubric_reaches_deepeval(judge, extra):
    row = store.add_metric({**GEVAL, **extra, "rubric": RUBRIC})
    metric = mc.get_spec(row["key"]).build_metric(judge)
    assert [r.score_range for r in metric.rubric] == [(0, 4), (5, 10)]


def test_a_metric_without_a_rubric_is_unchanged(judge):
    row = store.add_metric(dict(GEVAL))
    assert "rubric" not in row and mc.get_spec(row["key"]).build_metric(judge).rubric is None


@pytest.mark.parametrize("bad", [
    [{"score_range": [0, 11], "expected_outcome": "x"}],
    [{"score_range": [4, 1], "expected_outcome": "x"}],
    [{"score_range": [0, 5], "expected_outcome": "x"}, {"score_range": [5, 9], "expected_outcome": "y"}],
    [{"score_range": [0, 5], "expected_outcome": " "}],
    [{"score_range": [0], "expected_outcome": "x"}],
])
def test_bad_rubrics_are_refused(client, bad):
    assert client.post("/api/custom-metrics", json={**GEVAL, "rubric": bad}).status_code == 400


def test_an_edit_without_a_rubric_field_keeps_it(client):
    row = client.post("/api/custom-metrics", json={**GEVAL, "rubric": RUBRIC}).json()
    url = f"/api/custom-metrics/{row['id']}"
    assert client.put(url, json=GEVAL).json()["rubric"] == row["rubric"]
    assert "rubric" not in client.put(url, json={**GEVAL, "rubric": []}).json()


# --- Conversational DAG ---------------------------------------------------------------
def dag(**verdict):
    return {"nodes": {
        "root": {"type": "BinaryJudgementNode", "criteria": "Did the assistant solve it?",
                 "evaluation_params": ["content", "role"], "children": ["yes", "no"]},
        "yes": {"type": "VerdictNode", "verdict": True, "score": 10},
        "no": {"type": "VerdictNode", "verdict": False, "score": 0, **verdict}}}


def test_conversational_dag_runs_on_the_scenarios(judge):
    row = store.add_metric({"name": "D", "kind": "dag", "turns": "multi", "dag": dag()})
    spec = mc.get_spec(row["key"])
    assert spec.kind == "conversation" and spec.dataset_name == "conversations" and "turns" in spec.scores_on
    assert isinstance(spec.build_metric(judge), ConversationalDAGMetric)
    assert spec.title == "D (Conversational DAG)" and spec.ui_category == "custom"
    assert {p["name"] for p in metric_params.parameters(spec)} >= {"name", "dag"}


def test_dag_that_names_a_model_or_a_class_is_refused_wherever_it_hides():
    for key in ("child", "then"):
        for inner in ({"type": "metric", "metric_class": "X"}, {"type": "geval", "model": "gpt"}):
            with pytest.raises(ValueError, match="not"):
                store.check_dag_safety(dag(**{key: inner}))


# --- hover card -------------------------------------------------------------------------
def test_pattern_match_lists_ignore_case_as_a_setting():
    rows = {p["name"]: p["note"] for p in metric_params.parameters(mc.get_spec("pattern_match"))}
    assert "metric setting" in rows["ignore_case"]
