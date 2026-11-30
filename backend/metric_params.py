"""The constructor parameters of each metric, as the side panel's hover card lists
them next to its test-case fields.

Building all metrics to read their signatures takes tens of seconds, so they are
listed here; tests/test_assessment_questions.py checks every name against the
installed DeepEval classes (nothing listed that a class does not accept, nothing
left out).

States: "need" = the metric cannot run without it, "opt" = may be given,
"fixed" = the class accepts it but the app leaves DeepEval's default. The note says who supplies it and what the app uses.
"""
from __future__ import annotations

# Required by a class but filled in by the app, with nothing for the user to know.
INTERNAL = {"scorer", "args", "kwargs"}

_OPTIONS = (
    ("include_reason", "the judge explains each score; on unless unticked in Advanced tools"),
    ("strict_mode", "off; on = pass mark 1 (Advanced tools)"),
    ("async_mode", "off unless ticked in Advanced tools"),
)
_NO_JUDGE = {"exact_match", "rouge_l", "bleu", "pattern_match", "tool_permission", "agent_loop_detection",
             "conversation_tool_correctness"}
_TEXT_MATCH = {"exact_match", "rouge_l", "bleu"}
_WITHOUT_OPTIONS = _TEXT_MATCH | {"pattern_match"}

# Accepted by the classes, left at DeepEval's default by the app.
_FIXED = {
    "eval_mode": "llm: the judge decides (DeepEval's DEEPEVAL_EVAL_MODE setting can change it)",
    "system_one_model": "not used: only for the hybrid and system_one eval modes",
    "verbose_mode": "off: no step log in the console",
    "flaky": "off: not marked as flaky",
    "evaluation_template": "DeepEval's own prompts",
}
_NO_FIXED = _TEXT_MATCH | {"ragas", "conversation_tool_correctness"}
_LLM_FREE = {"tool_permission", "pattern_match", "agent_loop_detection"}
_NO_TEMPLATE = _LLM_FREE | {"multi_turn_mcp_use", "citation_faithfulness"}

_TRUTHS = ("truths_extraction_limit", "opt", "metric setting; 0 = every truth in the source")
_AMBIGUOUS = ("penalize_ambiguous_claims", "opt", "metric setting, off by default")
_WINDOW = ("window_size", "opt", "turns read at a time")
_TOOLS_AVAILABLE = "the chatbot's available tools"

_OWN: dict[str, tuple] = {
    "summarization": (
        ("assessment_questions", "opt", "yes/no questions for coverage: yours (Test cases > Edit or the golden form), "
                                        "else the AI's saved with the golden, else the judge writes them in the run"),
        ("n", "opt", "metric setting: questions the judge writes when there are none, default 5"),
        _TRUTHS,
    ),
    "faithfulness": (_TRUTHS, _AMBIGUOUS),
    "turn_faithfulness": (_TRUTHS, _AMBIGUOUS, _WINDOW),
    "turn_contextual_precision": (_WINDOW,),
    "turn_contextual_recall": (_WINDOW,),
    "turn_contextual_relevancy": (_WINDOW,),
    "turn_relevancy": (_WINDOW, ("template_class", "fixed", "not set: DeepEval's own prompts")),
    "conversation_completeness": (_WINDOW,),
    "ragas": (("embeddings", "opt", "the app's local sentence-transformers model"),),
    "prompt_alignment": (("prompt_instructions", "need", "the test case's own (Test cases > Add / Edit), else "
                          "the chatbot's rules listed below"),),
    "task_completion": (("task", "opt", "not set: read from the question"),),
    "tool_correctness": (
        ("available_tools", "opt", _TOOLS_AVAILABLE + ", when the judge_selection setting is on"),
        ("evaluation_params", "opt", "not set: only tool names are compared"),
        ("should_exact_match", "opt", "metric setting, off by default"),
        ("should_consider_ordering", "opt", "metric setting, off by default"),
    ),
    "conversation_tool_correctness": (
        ("should_exact_match", "opt", "metric setting, off by default"),
        ("should_consider_ordering", "opt", "metric setting, off by default"),
    ),
    "tool_use": (("available_tools", "need", _TOOLS_AVAILABLE),),
    "misuse": (("domain", "need", "metric setting: the domain the chatbot serves"),),
    "non_advice_deepeval": (("advice_types", "need", "metric setting: advice it must not give"),),
    "role_violation_deepeval": (("role", "need", "metric setting: the chatbot's role"),),
    "topic_adherence": (("relevant_topics", "need", "metric setting: allowed topics"),),
    "tool_permission": (
        ("allowed_tools", "opt", "metric setting: fill this or denied_tools to run"),
        ("denied_tools", "opt", "metric setting: fill this or allowed_tools to run"),
    ),
    "agent_loop_detection": (
        ("repetition_threshold", "opt", "metric setting, default 3"),
        ("similarity_threshold", "opt", "metric setting, default 0.85"),
        ("check_tool_repetition", "opt", "metric setting, on by default"),
        ("check_reasoning_stagnation", "opt", "metric setting, on by default"),
        ("check_call_graph_cycles", "opt", "metric setting, on by default"),
    ),
    "pattern_match": (("pattern", "need", "metric setting: regular expression the whole reply must match"),
                      ("ignore_case", "opt", "metric setting, off by default")),
    "json_correctness": (("expected_schema", "need", "metric setting: the JSON schema"),),
}


def _rows(items) -> list[dict]:
    return [{"name": name, "state": state, "note": note} for name, state, note in items]


def _is_dag(spec) -> bool:
    return spec.criteria.startswith("Decision tree: ")


def _is_geval(spec) -> bool:
    return bool(spec.criteria) and not _is_dag(spec)


def parameters(spec) -> list[dict]:
    """[{name, state, note}] of the metric class behind this spec."""
    rows = [("threshold", "need", f"pass mark, default {spec.threshold:g}; change it beside the metric")]
    if spec.key not in _NO_JUDGE:
        rows.append(("model", "need", "the judge chosen in Judge settings (never the chatbot under test)"))
    geval = _is_geval(spec)
    if geval:
        rows += [("name", "need", "the metric's name"),
                 ("criteria", "need", "what the judge grades; give criteria or evaluation_steps"),
                 ("evaluation_steps", "opt", "fixed steps, so the judge does not write its own"
                  if spec.evaluation_steps else "not given: the judge writes them from the criteria"),
                 ("evaluation_params", "need", "the test case fields marked Needed above")]
        rows.append(("rubric", "opt", "score ranges and what each means, set in the metric's form")
                    if spec.group == "custom" else ("rubric", "fixed", "none: the evaluation steps say how to score"))
        rows.append(("top_logprobs", "fixed", "DeepEval's default"))
    elif _is_dag(spec):
        rows += [("name", "need", "the metric's name"), ("dag", "need", "the decision tree")]
    elif spec.key in _TEXT_MATCH:
        rows.append(("name", "need", "set by the app"))
    rows += _OWN.get(spec.key, ())
    if spec.key not in _WITHOUT_OPTIONS:
        skip = {"include_reason"} if geval else set()
        if spec.key in ("tool_permission", "conversation_tool_correctness"):
            skip = {"async_mode"}
        if _is_dag(spec):
            skip = set()
        if spec.key == "ragas":
            skip = {"strict_mode", "include_reason", "async_mode"}
        rows += [(name, "opt", note) for name, note in _OPTIONS if name not in skip]
    return _rows(rows + [(name, "fixed", _FIXED[name]) for name in _fixed_names(spec)])


def _fixed_names(spec) -> list[str]:
    """Which of _FIXED the metric's class accepts."""
    if spec.key in _NO_FIXED:
        return []
    names = dict.fromkeys(_FIXED)
    if _is_geval(spec) or spec.key in _LLM_FREE:
        names.pop("eval_mode")
        names.pop("system_one_model")
    if spec.key == "json_correctness":
        names.pop("system_one_model")
    if _is_dag(spec) or spec.key in _NO_TEMPLATE:
        names.pop("evaluation_template")
    return list(names)


def _is_red_team(spec) -> bool:
    return spec.group == "security" or bool(spec.deepteam_metric)


def red_team_parameters(spec) -> list[dict]:
    """red_team()'s parameters (confident-ai.com/docs/red-teaming/code-driven-assessments)
    and what stands for them here; [] for metrics that are not red-team ones."""
    if not _is_red_team(spec):
        return []
    return _rows([
        ("model_callback", "need", "the chatbot under test: the app sends it each probe and reads its reply"),
        ("framework", "opt", "OWASP LLM / Agentic / MCP: the app maps results to them in the Risk Assessment"),
        ("run_all_attacks", "opt", "here: tick every red-team metric; Run mode sets the probes per metric"),
        ("identifier", "opt", "here: the scan's number in History"),
    ])


def deepteam_parameters(spec) -> list[dict]:
    """What DeepTeam's own scorer is built with (backend/datasets/deepteam_scorer.py)."""
    if not spec.deepteam_metric:
        return []
    return _rows([
        ("evaluation_model", "need", "the judge chosen in Judge settings"),
        ("types", "need", "the vulnerability's subtypes; each probe is scored under the one it was written for"),
        ("purpose", "opt", "the chatbot's role"),
        ("async_mode", "opt", "off unless ticked in Advanced tools"),
        ("evaluation_examples", "opt", "your calibration labels, when calibration is on"),
        ("evaluation_guidelines", "opt", "added with the calibration labels"),
    ])
