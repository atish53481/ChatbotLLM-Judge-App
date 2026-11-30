"""Summarization's assessment questions (https://deepeval.com/docs/metrics-summarization)
and the constructor parameters the hover card lists. Offline, no judge tokens."""
import inspect
import json

import pytest
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase

from backend import metric_params
from backend import metrics_catalog as mc
from backend.datasets import assessment_questions as aq
from backend.datasets import custom_metrics
from backend.datasets import goldens as store
from backend.judges import judge as judge_module
from tests.test_app import app_module, client  # noqa: F401 - fixtures

SOURCE = "Returns are accepted within 30 days of delivery. " * 6


class StubJudge(DeepEvalBaseLLM):
    """Answers DeepEval's summarization schemas; questions name the source they came from."""

    def __init__(self):
        self.question_calls = 0
        super().__init__("stub")

    def load_model(self):
        return self

    def get_model_name(self):
        return "stub"

    async def a_generate(self, prompt, schema=None):
        return self.generate(prompt, schema)

    def generate(self, prompt, schema=None):
        fields = schema.model_fields
        if "questions" in fields:
            self.question_calls += 1
        answers = {"questions": ["About ALPHA?" if "ALPHA" in prompt else "About BETA?"], "answers": ["yes"],
                   "truths": ["t"], "claims": ["c"], "verdicts": [{"verdict": "yes", "reason": "r"}], "reason": "r"}
        return schema(**{name: answers[name] for name in fields})


class JsonJudge:
    """Replies with questions for every numbered source in the prompt."""

    def __init__(self, questions=("Is the window 30 days?",)):
        self.questions, self.prompts = list(questions), []

    def generate(self, prompt, *args, **kwargs):
        self.prompts.append(prompt)
        count = prompt.count("### Source ")
        return json.dumps({"sources": [{"source": i + 1, "questions": self.questions} for i in range(count)]}), 0.0


def case(text, questions=None):
    golden = {"id": "g", "question": "q", "expected_answer": "e", "context": [text]}
    if questions:
        golden["assessment_questions"] = questions
    return mc.get_spec("summarization").build_case(golden, text + " summary")


@pytest.mark.parametrize("async_mode", [False, True])
def test_questions_never_leak_into_the_next_case(async_mode):
    metric = mc.get_spec("summarization").build_metric(StubJudge())
    metric.async_mode = async_mode
    metric.measure(case("ALPHA"), _show_indicator=False)
    assert metric.assessment_questions == ["About ALPHA?"]
    metric.measure(case("BETA"), _show_indicator=False)
    assert metric.assessment_questions == ["About BETA?"]


def test_golden_questions_are_used_instead_of_generated_ones():
    judge = StubJudge()
    metric = mc.get_spec("summarization").build_metric(judge)
    metric.measure(case("ALPHA", ["Is it mine?"]), _show_indicator=False)
    assert metric.assessment_questions == ["Is it mine?"] and judge.question_calls == 0
    metric.measure(case("BETA"), _show_indicator=False)
    assert metric.assessment_questions == ["About BETA?"] and judge.question_calls == 1


def test_scoring_one_case_twice_keeps_its_generated_questions():
    judge = StubJudge()
    metric = mc.get_spec("summarization").build_metric(judge)
    same = case("ALPHA")
    metric.measure(same, _show_indicator=False)
    metric.measure(same, _show_indicator=False)
    assert judge.question_calls == 1


def test_fill_writes_ai_questions_only_where_there_are_none():
    mine = store.add_golden("t_aq", "q1", "e1", [SOURCE], extra={
        "assessment_questions": ["Mine?"], "assessment_questions_source": "user"})
    bare = store.add_golden("t_aq", "q2", "e2", [SOURCE])
    short = store.add_golden("t_aq", "q3", "e3", ["Too short."])
    judge = JsonJudge()
    assert aq.fill(judge, "t_aq") == 1
    rows = {g["id"]: g for g in store.load_goldens(theme="t_aq")}
    assert rows[mine["id"]]["assessment_questions"] == ["Mine?"]
    assert rows[bare["id"]]["assessment_questions"] == ["Is the window 30 days?"]
    assert rows[bare["id"]]["assessment_questions_source"] == "ai"
    assert "assessment_questions" not in rows[short["id"]]
    assert len(judge.prompts) == 1 and aq.fill(judge, "t_aq") == 0 and len(judge.prompts) == 1


def test_fill_batches_several_goldens_into_one_judge_call():
    for i in range(3):
        store.add_golden("t_aq_batch", f"q{i}", "e", [f"{i} {SOURCE}"])
    judge = JsonJudge()
    assert aq.fill(judge, "t_aq_batch") == 3 and len(judge.prompts) == 1


def test_clean_drops_blanks_duplicates_and_caps():
    assert aq.clean([" A? ", "A?", "", "B?"]) == ["A?", "B?"]
    assert len(aq.clean([f"Q{i}?" for i in range(50)])) == aq.MAX_QUESTIONS


def golden_body(**extra):
    return {"theme": "t_api", "question": "q", "expected_answer": "e", "context": [SOURCE], **extra}


def test_user_questions_are_saved_kept_and_removed(client):
    row = client.post("/api/goldens", json=golden_body(assessment_questions=["Mine?", " "])).json()
    assert row["assessment_questions"] == ["Mine?"] and row["assessment_questions_source"] == "user"
    kept = client.put(f"/api/goldens/{row['id']}", json=golden_body()).json()
    assert kept["assessment_questions"] == ["Mine?"]
    gone = client.put(f"/api/goldens/{row['id']}", json=golden_body(assessment_questions=[])).json()
    assert "assessment_questions" not in gone and "assessment_questions_source" not in gone


def test_editing_ai_questions_makes_them_the_users(client):
    row = store.add_golden("t_api", "q", "e", [SOURCE])
    aq.fill(JsonJudge(), "t_api")
    ai = ["Is the window 30 days?"]
    same = client.put(f"/api/goldens/{row['id']}", json=golden_body(assessment_questions=ai)).json()
    assert same["assessment_questions_source"] == "ai"
    edited = client.put(f"/api/goldens/{row['id']}", json=golden_body(assessment_questions=ai + ["More?"])).json()
    assert edited["assessment_questions_source"] == "user"


@pytest.mark.parametrize("sent", [None, ["Is the window 30 days?"]])
def test_new_context_drops_stale_ai_questions_but_not_the_users(client, sent):
    row = store.add_golden("t_api", "q", "e", [SOURCE])
    aq.fill(JsonJudge(), "t_api")
    body = golden_body(context=["Something else. " * 20], **({"assessment_questions": sent} if sent else {}))
    assert "assessment_questions" not in client.put(f"/api/goldens/{row['id']}", json=body).json()
    mine = store.add_golden("t_api", "q", "e", [SOURCE], extra={
        "assessment_questions": ["Mine?"], "assessment_questions_source": "user"})
    assert client.put(f"/api/goldens/{mine['id']}", json=body | {"assessment_questions": ["Mine?"]}
                      ).json()["assessment_questions"] == ["Mine?"]


def test_summarization_cases_take_questions(client):
    url = "/api/metrics/summarization/cases"
    body = {"question": "q", "expected_answer": "e", "context": [SOURCE], "assessment_questions": ["Mine?"]}
    added = client.post(url, json=body).json()
    assert added["assessment_questions"] == ["Mine?"] and added["assessment_questions_source"] == "user"
    listed = {c["id"]: c for c in client.get(url).json()["cases"]}
    assert listed[added["id"]]["assessment_questions"] == ["Mine?"]
    edited = client.put(f"{url}/{added['id']}", json=body | {"assessment_questions": ["Other?"]}).json()
    assert edited["assessment_questions"] == ["Other?"]
    # Another metric's edit form has no such field: the questions stay.
    other = {k: v for k, v in body.items() if k != "assessment_questions"}
    assert client.put(f"/api/metrics/faithfulness/cases/{added['id']}", json=other
                      ).json()["assessment_questions"] == ["Other?"]


def test_suggest_returns_questions_without_saving(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "build_judge", lambda **_kw: JsonJudge(["One?", "Two?"]))
    reply = client.post("/api/assessment-questions/suggest", json={"context": [SOURCE]})
    assert reply.status_code == 200 and reply.json() == {"questions": ["One?", "Two?"]}
    assert client.post("/api/assessment-questions/suggest", json={"context": [" "]}).status_code == 400


def test_generated_documents_get_ai_questions(app_module, monkeypatch, tmp_path):
    def generate(path, theme, source, judge, document_id=None, **_kw):
        store.add_golden(theme, "q", "e", [SOURCE], source="synthesized")
        return 1

    statuses = []
    monkeypatch.setattr(app_module, "generate_goldens_from_document", generate)
    monkeypatch.setattr(app_module.storage, "set_document_status",
                        lambda _conn, _id, status, *a, **k: statuses.append(status))
    app_module._generate_for_document(1, tmp_path / "d.txt", "t_doc", "d.txt", JsonJudge())
    assert store.load_goldens(theme="t_doc")[0]["assessment_questions_source"] == "ai"
    # A judge that fails here must not lose the goldens it already made.
    class Broken:
        def generate(self, *a, **k):
            raise RuntimeError("down")
    app_module._generate_for_document(2, tmp_path / "e.txt", "t_doc2", "e.txt", Broken())
    assert statuses == ["ready", "ready"] and len(store.load_goldens(theme="t_doc2")) == 1


# --- hover card parameters ------------------------------------------------------
def test_summarization_lists_the_parameters_it_needs(client):
    row = next(m for m in client.get("/api/metrics").json() if m["key"] == "summarization")
    params = {p["name"]: p for p in row["parameters"]}
    assert row["scores_on"] == ["input", "actual_output"]
    assert params["threshold"]["state"] == params["model"]["state"] == "need"
    assert "0.6" in params["threshold"]["note"]
    assert params["assessment_questions"]["state"] == "opt" and params["n"]["state"] == "opt"


def test_red_team_metrics_list_red_team_and_deepteam_parameters():
    spec = next(s for s in mc.ALL_SPECS if s.deepteam_metric)
    red = {p["name"]: p["state"] for p in metric_params.red_team_parameters(spec)}
    assert red["model_callback"] == "need" and red["framework"] == "opt"
    assert {p["name"] for p in metric_params.deepteam_parameters(spec)} >= {"evaluation_model", "purpose", "types"}
    assert metric_params.red_team_parameters(mc.get_spec("summarization")) == []


@pytest.mark.parametrize("spec", mc.ALL_SPECS, ids=[s.key for s in mc.ALL_SPECS])
def test_parameters_match_the_real_metric_class(monkeypatch, spec):
    monkeypatch.setenv("JUDGE_API_KEY", "fake-key")
    extra = {"denied_tools": "x"} if spec.key == "tool_permission" else {}
    cls = type(spec.build_metric(judge_module.build_judge(), 0.5, **extra))
    cls = next(c for c in cls.__mro__ if not c.__module__.startswith("backend.")) if spec.key in (
        "summarization", "ragas", "prompt_alignment") else cls
    real = {n: p for n, p in inspect.signature(cls.__init__).parameters.items()
            if n not in ("self", "args", "kwargs")}
    listed = {p["name"]: p["state"] for p in metric_params.parameters(spec)}
    assert set(listed) <= set(real), "listed but not accepted by the class"
    required = {n for n, p in real.items() if p.default is p.empty} - metric_params.INTERNAL
    assert required <= {n for n, state in listed.items() if state == "need"}
    assert ("model" in real) == ("model" in listed)
    public = {n for n in real if not n.startswith("_")} - metric_params.INTERNAL
    assert public <= set(listed), "accepted by the class but missing from the hover card"


@pytest.mark.parametrize("turns, class_name", [("single", "GEval"), ("multi", "ConversationalGEval")])
def test_own_geval_metrics_list_every_parameter(turns, class_name):
    import deepeval.metrics
    spec = mc.custom_spec({"key": "custom_x", **custom_metrics.clean({"name": "X", "criteria": "Polite?", "turns": turns})})
    public = {n for n in inspect.signature(getattr(deepeval.metrics, class_name).__init__).parameters
              if not n.startswith("_")} - {"self"}
    assert {p["name"] for p in metric_params.parameters(spec)} == public


def test_own_dag_metrics_list_every_parameter():
    from types import SimpleNamespace
    from deepeval.metrics import DAGMetric
    spec = SimpleNamespace(key="custom_dag", criteria="Decision tree: Polite?", threshold=0.5, group="custom")
    public = {n for n in inspect.signature(DAGMetric.__init__).parameters if not n.startswith("_")} - {"self"}
    assert {p["name"] for p in metric_params.parameters(spec)} == public


def test_parameters_the_app_does_not_offer_are_marked_as_defaults(client):
    row = next(m for m in client.get("/api/metrics").json() if m["key"] == "summarization")
    states = {p["name"]: p["state"] for p in row["parameters"]}
    assert {n for n, s in states.items() if s == "fixed"} == {
        "eval_mode", "system_one_model", "verbose_mode", "flaky", "evaluation_template"}
