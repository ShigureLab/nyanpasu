from __future__ import annotations

import json
from dataclasses import replace

import pytest
from nyanpasu_memory.context import MEMORY_CONTEXT_MAX_BYTES, build_memory_context
from nyanpasu_memory.store import KnowledgeBatch, MemoryAccess

from nyanpasu.config import MemoryAgentConfig
from nyanpasu.models import AgentTask, TaskAction
from tests.test_memory import point


def task(query="routing", kind="review", **metadata):
    return AgentTask(
        task_id="request",
        action=TaskAction.RUN,
        context_key="active",
        kind=kind,
        prompt=query,
        memory=MemoryAccess(("public", "private"), "private"),
        metadata=metadata,
    )


def batch(identity, *items, domain="public", generation=1, stale=False):
    return KnowledgeBatch(
        identity + str(generation), domain, identity, generation, items, {identity: "v1"}, "rev", "2026-01-02", stale
    )


def read(items, request=None, **profile):
    return build_memory_context(request or task(), items, MemoryAgentConfig(**profile))


def blocks(result):
    return json.loads(result.prompt[result.prompt.index("[") :])


@pytest.mark.parametrize("unavailable", ["unauthorized", "stale", "empty", "other_generation", "other_role"])
def test_only_current_authorized_knowledge_affects_scores_or_transcript(unavailable):
    items = [batch("rare", point("lkey routing"))] + [batch(str(i), point(f"routing {i}")) for i in range(5)]
    req = task("routing worker lkey", memory_related_contexts=["secret"])
    expected = read(items, req)
    assert blocks(expected)[0]["body"] == "lkey routing"
    for i in range(12):
        key = f"secret{i}" if i else "secret"
        items.append(
            batch(
                key,
                point(f"lkey {i}", audience="router" if unavailable == "other_role" else "project"),
                stale=unavailable == "stale",
                domain="hidden" if unavailable == "unauthorized" else "public",
            )
        )
        if unavailable in {"other_generation", "empty"}:
            items.append(batch(key, generation=2, stale=unavailable == "other_generation"))
    assert read(items, req) == expected


def test_repeated_conclusions_share_evidence_but_unrelated_contexts_do_not_fill_space():
    items = [
        batch("prev", point("routing case")),
        batch("active", point("local fact")),
        batch("hint", point("related fact")),
        batch("duplicate", point("routing case"), domain="private"),
        batch("irrelevant", point("unrelated")),
    ]
    request = task(memory_related_contexts=["hint"])
    result = read(items, request)
    assert [entry.reason for entry in result.selected] == ["current_context", "related_context", "topic:routing"]
    assert set(blocks(result)[2]["read"]) == {"prev", "duplicate"}
    assert [entry.reason for entry in result.skipped] == ["duplicate"]
    assert read(list(reversed(items)), request) == result


def test_focus_only_reranks_matches_and_does_not_grant_access():
    items = [
        batch(
            "shared",
            point("routing review"),
            point("routing tests", subject="routing2"),
            point("tests", subject="unrelated"),
            point("routing private", audience="router"),
        )
    ]
    review = read(items, focus="tests")
    assert [b["body"] for b in blocks(review)] == ["routing tests", "routing review"]
    router = read(items, task(kind="router"), read=("self",))
    assert [b["body"] for b in blocks(router)] == ["routing private"]
    assert read(items, task("other"), focus="routing").prompt == ""
    assert read(items, read=()).prompt == read(items, max_tokens=0).prompt == ""
    assert read(items, task().model_copy(update={"memory": MemoryAccess()})).prompt == ""


@pytest.mark.parametrize(
    "query,expected",
    [
        ("jq", "替身"),
        ("测试替身", "替身"),
        ("ray-job.sh", "脚本"),
        ("scale down", "扩容"),
        ("扩容超时", "扩容"),
        ("lora", "适配器"),
        ("feat: docs src/test.py", None),
    ],
)
def test_multilingual_recall_uses_symbols_topics_paths_subject_and_body(query, expected):
    items = [
        batch("a", point("替身", topics=["测试替身", "mock"], symbols=["jq"])),
        batch("b", point("脚本", paths=["scripts/ray-job.sh"])),
        batch("c", point("扩容超时", symbols=["scale_down"])),
        batch("d", point("适配器", subject="LoRA")),
    ]
    result = read(items, task("routing", memory_query=query))
    if expected is None:
        assert not result.prompt
    else:
        assert len(result.selected) == 1 and expected in blocks(result)[0]["body"]


def test_budget_counts_the_rendered_wrapper_and_skips_oversize_without_cutting_conditions():
    items = [batch("active", point("缓存检查🙂" * 64)), batch("a", point('routing "quoted"\\end'))]
    result = read(items, max_tokens=100)
    assert [entry.reason for entry in result.skipped] == ["budget"]
    assert blocks(result) == [{"body": 'routing "quoted"\\end', "read": ["a"]}]
    assert result.bytes == len(result.prompt.encode()) <= 300
    many = read([batch(str(i), point(f"routing {i} " + "汉" * 100)) for i in range(80)], max_tokens=8192)
    assert many.selected and many.skipped and many.bytes <= MEMORY_CONTEXT_MAX_BYTES


def test_query_does_not_match_shared_context_key_or_prompt_boilerplate():
    request = task("dashboard", memory_query="Review Relax #999 LoRA").model_copy(
        update={"context_key": "github:Relax#999"}
    )
    data = [batch("other", point("dashboard Relax")), batch("match", point("LoRA"))]
    assert [b["body"] for b in blocks(read(data, request))] == ["LoRA"]


def test_source_correction_does_not_renumber_unaffected_points():
    base = batch("source", point("a"), point("b", subject="another"))
    edited = replace(base, points=(point("c"), base.points[1]))
    before, after = list(base.entries()), list(edited.entries())
    assert before[0].id == after[0].id and before[0].revision != after[0].revision
    assert before[1] == after[1]
