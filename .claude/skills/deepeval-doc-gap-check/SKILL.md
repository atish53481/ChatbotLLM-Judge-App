---
name: deepeval-doc-gap-check
description: Compares DeepEval or DeepTeam documentation with what the LLM Judge app really implements, reports what is the same, missing or different, and closes the gaps the user picks. Use this whenever the user points at DeepEval / DeepTeam / Confident AI docs (a URL, Deepevaldoc.md, DeepTeamofficaldocreq.md, pasted pages) and asks if the app follows it, matches it, "are we implementing the same", "what is missing", which parameters a metric takes or needs, or whether a setting such as include_reason or assessment_questions is set; also after a DeepEval upgrade, or when asked to "fix the gap" from an earlier check.
---

# DeepEval doc gap check

Answer one question truthfully: does the app do what the docs say? The user acts
on the answer, so a wrong "yes" hides a scoring bug and a wrong "missing" makes
them build something that exists. Check against the installed package and
running code, not memory: DeepEval changes every few weeks.

## 1. Compare

A docs file can be 20,000 lines. Extract, don't read it through:

```bat
.venv\Scripts\python .claude\skills\deepeval-doc-gap-check\scripts\compare_docs.py Deepevaldoc.md
```

Add `--formulas` for the equations. Output per metric page: `ok`, `CHECK` (a
documented argument or parameter the app does not cover), `ELSEWHERE` (offered
another way, e.g. as a custom metric) or `NO METRIC`, and whether the installed
DeepEval can import the class. For URLs, fetch the pages
first and say which ones failed or did not state what was asked.

The script sees names only. Read by hand, in the docs and the code:

- every `CHECK`, `ELSEWHERE` and `NO METRIC`, and the pages listed as not metric pages
- pages whose metric is the app's own code instead of DeepEval's class
  (`backend/text_match.py`, `backend/conversation_tools.py`, RAGAS in
  `backend/judges/ragas_adapter.py`): these are where behaviour drifts
- "How Is It Calculated" against what reaches the metric: `build_metric` and
  `build_case` in `backend/metrics_catalog.py`, options in `metric_options`
- features around metrics: G-Eval rubric, DAG, tracing, CI export
  (`backend/export_suite.py`), flaky, eval modes

For DeepTeam, compare with `backend/datasets/deepteam_scorer.py`,
`deepteam_sync.py` and `backend/redteam/engine.py`.

## 2. Prove anything surprising

Run it before reporting it. A parameter that is set may not arrive, and one
that is not set may be generated somewhere else. Build the metric with a stub
judge, score two different cases with the same instance (the runner reuses one
instance per thread), and look at the result. That is how the Summarization
questions leaking between cases was found. Two traps:

- A folder in `site-packages` is not proof a class exists. Import it.
- Saved data differs from test data: chatbots' `available_tools` are dicts,
  while a test had passed strings.

Do not import `backend.dashboard.app` for a quick look: it opens the real
`judge.db` and resets the security probes. Import `metrics_catalog` instead.
To run the app, copy `backend` and `ChatbotExtension` to the scratchpad and use
another port with its own `JUDGE_DB_PATH`. Live judge calls spend the user's
tokens, so ask first.

## 3. Report

If the user said "if yes, then no change", a check changes no code. Start with
yes or no, then:

```markdown
## Same as doc        one short paragraph
## Missing            table: doc feature | in the app now
## Works differently  numbered: doc says X, app does Y, and the effect on scores
## Worth closing      3-5 items, plus what to skip and why
```

Say how it was checked and that pages were compared, not read word for word.
Some differences are deliberate, so name the reason instead of calling them
bugs: `async_mode` off (the app has its own threads and call cap), thresholds
by environment, the chatbot's own sources only for `retrieval_context`, DAGs
that may not name a model or a metric class (they would run code or another
model).

## 4. Close the gaps the user picks

Write the failing test first. Keep defaults scoring as they do today, because
users compare runs over time; add options as `MetricSpec.settings` (they appear
under Advanced tools, Metric settings) and list every change that can still
move a score.

Not every gap can close. Say so instead of building a lookalike: trajectories
need spans that a chatbot called over HTTP does not expose, hybrid and
system_one need a Jev model, and Python metric classes or templates would run
arbitrary code.

A new or changed metric touches all of these; missing one is the usual failure:

| What | Where |
|---|---|
| Spec, builder, case, settings | `backend/metrics_catalog.py` (and its list, e.g. `EXTRA_DEEPEVAL_SPECS`) |
| Card copy, advice | `_CARD_COPY` there; `backend/metric_advice.py` |
| Hover card parameters | `backend/metric_params.py`; a test compares them with the real class |
| Data the user enters | golden / scenario store, Pydantic model in `backend/dashboard/app.py`, side panel form, Test cases add and edit |
| Pinned counts | `tests/test_metrics_catalog.py`, `tests/test_app.py` |
| Docs and counts | `CLAUDE.md`, `docs/WORKFLOW.md`, `docs/workflow.html` (see "Keeping the docs current" in `CLAUDE.md`) |

- A subclass of a DeepEval metric keeps DeepEval's class name: prompt templates
  are looked up by it.
- An edit form without a field must keep the saved value (`None` = keep, `[]` =
  remove), or editing in one place wipes data entered in another.
- Side panel scripts share one global scope. A duplicate `const` breaks the
  whole page, so run `node --check` and open the page.

## 5. Verify

```bat
.venv\Scripts\python -m pytest -q -n 4
node --test tests/js/*.test.js
```

Compare failures with the same tests on a clean export (`git archive HEAD` into
the scratchpad) and report both counts. Compare the individual JS tests too:
`test_report_js.py` is one pytest result for all of them and hides new
failures. If failures appear in files you did not touch, check for another
session editing the repo before blaming the change. A test that pins an old
count or rule may be updated only when the change was intended; say which.

Tell the user to restart the backend and hard-refresh, and what was not tested
live. Commit only when asked.
