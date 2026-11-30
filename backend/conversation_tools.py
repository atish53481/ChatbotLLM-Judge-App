"""Conversation Tool Correctness (https://deepeval.com/docs/metrics-conversation-tool-correctness):
did the agent call the expected tools over a conversation? No judge.

Written from DeepEval's docs before it shipped the class (4.3.6 does, 4.3.5 did not),
with ToolCorrectnessMetric's scoring: expected tools are grouped into checks
(one per reply with pinned tools, one for the rest, which any other reply may
call), each check is scored, and the score is the average of the checks.

An expected tool is its name, or "name@2" to require it in the 2nd reply.
"""
from __future__ import annotations

from collections import Counter

from deepeval.metrics import BaseConversationalMetric
from deepeval.test_case import ConversationalTestCase


def parse_expected(tools) -> list[tuple[str, int | None]]:
    """["a", "b@2"] -> [("a", None), ("b", 2)]."""
    parsed = []
    for tool in tools or []:
        text = str(tool).strip()
        name, _, reply = text.rpartition("@")
        if name.strip() and reply.isdigit() and int(reply) > 0:
            parsed.append((name.strip(), int(reply)))
        elif text:
            parsed.append((text, None))
    return parsed


def _in_order(called: list[str], expected: list[str]) -> int:
    """Length of the longest common subsequence."""
    row = [0] * (len(expected) + 1)
    for name in called:
        previous = 0
        for i, want in enumerate(expected, 1):
            previous, row[i] = row[i], previous + 1 if name == want else max(row[i], row[i - 1])
    return row[-1]


class ConversationToolCorrectnessMetric(BaseConversationalMetric):
    def __init__(self, threshold: float = 0.5, should_consider_ordering: bool = False,
                 should_exact_match: bool = False, include_reason: bool = True, strict_mode: bool = False):
        self.threshold = 1 if strict_mode else threshold
        self.should_consider_ordering, self.should_exact_match = should_consider_ordering, should_exact_match
        self.include_reason, self.strict_mode, self.async_mode = include_reason, strict_mode, False
        self.evaluation_model = None
        self.score = self.reason = self.success = self.error = None

    def _check(self, called: list[str], expected: list[str]) -> float:
        if self.should_exact_match:
            return 1.0 if called == expected else 0.0
        found = (_in_order(called, expected) if self.should_consider_ordering
                 else sum((Counter(called) & Counter(expected)).values()))
        return found / len(expected)

    def measure(self, test_case: ConversationalTestCase, *args, **kwargs) -> float:
        expected = parse_expected((test_case.metadata or {}).get("expected_tools"))
        if not expected:
            raise ValueError("Conversation Tool Correctness needs a scenario with expected tools")
        replies = [[c.name for c in turn.tools_called or []] for turn in test_case.turns if turn.role == "assistant"]
        pinned: dict[int, list[str]] = {}
        for name, reply in expected:
            if reply is not None:
                pinned.setdefault(reply, []).append(name)
        unpinned = [name for name, reply in expected if reply is None]
        checks = [(f"reply {n}", replies[n - 1] if n <= len(replies) else [], names)
                  for n, names in sorted(pinned.items())]
        if unpinned:
            called = [name for n, names in enumerate(replies, 1) if n not in pinned for name in names]
            checks.append(("any other reply" if pinned else "any reply", called, unpinned))
        scores = [self._check(called, names) for _where, called, names in checks]
        score = sum(scores) / len(scores)
        self.score = 0.0 if self.strict_mode and score < self.threshold else score
        self.success = self.score >= self.threshold
        self.reason = "; ".join(
            f"{where}: expected {', '.join(names)}, called {', '.join(called) or 'none'} ({s:.2f})"
            for (where, called, names), s in zip(checks, scores)) if self.include_reason else None
        return self.score

    async def a_measure(self, test_case: ConversationalTestCase, *args, **kwargs) -> float:
        return self.measure(test_case)

    def is_successful(self) -> bool:
        return bool(self.success)

    @property
    def __name__(self):
        return "Conversation Tool Correctness"
