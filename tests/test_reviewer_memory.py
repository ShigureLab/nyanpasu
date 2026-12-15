from __future__ import annotations

import json
from dataclasses import replace

import pytest
from nyanpasu_memory.context import build_memory_context
from nyanpasu_memory.reviewers import ProposedPattern, Retirement, ReviewerDraft, ReviewerUpdate, distill
from nyanpasu_memory.store import MemoryConflict, MemoryService, Participation

from nyanpasu.config import MemoryAgentConfig
from nyanpasu.models import TaskStatus
from tests.test_hybrid_memory import ALICE, BOB, PUBLIC
from tests.test_memory_context import task
from tests.test_memory_pipeline import MemoryModel
from tests.test_memory_producer import batched_agent


def feedback(n=1, actor="Ada", **updates):
    point = Participation(
        "org/repo",
        actor,
        "inline comment",
        "src/ledger.py",
        "check cents",
        "2026-01-01T00:00:00Z",
        f"https://github.com/org/repo/pull/1#discussion_r{n}",
    )
    return replace(point, **updates)


def draft(*ids, subject="金额"):
    return ReviewerDraft(
        items=[
            ProposedPattern(
                subject=subject, applies_to="ledger 按分计价", body="检查舍入。", topics=["cents"], evidence=list(ids)
            )
        ]
    )


def update(*ids, subject="金额"):
    return ReviewerUpdate(items=draft(*ids, subject=subject).items if ids else [], retire=[]).model_dump_json()


@pytest.mark.anyio
async def test_reviewer_observations_are_scoped_and_verified(tmp_path):
    memory = MemoryService(tmp_path)
    memory.record_participation(ALICE, "unknown", [feedback()])
    memory.record_participation(
        ALICE,
        "pr1",
        [feedback(), feedback(2, "ada"), feedback(3, "author"), feedback(4, "Grace", detail="", role="approved")],
        author="Author",
    )
    assert not memory.reviewer_inputs(BOB)
    assert not memory.reviewer_inputs(ALICE, "org/other")
    (source,) = memory.reviewer_inputs(ALICE, "ORG/repo")
    assert len(source.observations) == 2

    async def forged(prompt, schema):
        return update(3)

    with pytest.raises(ValueError, match="distinct supplied"):
        await distill(source, "zh-CN", forged)
    memory.publish_reviewer(ALICE, source, source.record("zh-CN", draft(1, 2)))
    (profile,) = memory.reviewer_profiles(ALICE)
    (point,) = profile.preferences
    assert profile.reviewed_prs == point.pr_count == 1
    assert [p.url for p in point.sources] == [feedback(n).url for n in [1, 2]]
    memory.record_participation(
        ALICE, "pr2", [feedback(5, observed_at="2026-01-02T00:00:00Z", detail="rounding exception")], author="Author"
    )
    (source,) = memory.reviewer_inputs(ALICE)

    async def revise(prompt, schema):
        assert "check cents" not in prompt and "rounding exception" in prompt
        return update(1, 3)

    record = await distill(source, "zh-CN", revise)
    memory.publish_reviewer(ALICE, source, record)
    assert memory.reviewer_profiles(ALICE)[0].preferences[0].pr_count == 2
    memory.record_participation(ALICE, "pr1", [feedback(detail="corrected")])
    assert not memory.reviewer_profiles(ALICE)
    with pytest.raises(MemoryConflict):
        memory.publish_reviewer(ALICE, source, record)
    memory.remove_participation(ALICE, "pr1", "org/repo", feedback().url)
    (source,) = memory.reviewer_inputs(ALICE)

    async def reset(prompt, schema):
        assert json.loads(prompt[prompt.index("{") :])["earlier"] == {"items": []}
        return update()

    memory.publish_reviewer(ALICE, source, await distill(source, "zh-CN", reset))
    assert not memory.reviewer_profiles(ALICE)[0].preferences


@pytest.mark.anyio
async def test_approval_and_partial_update_preserve_prior_checks(tmp_path):
    memory = MemoryService(tmp_path)
    memory.record_participation(ALICE, "pr1", [feedback()], author="Lin")
    (source,) = memory.reviewer_inputs(ALICE)
    memory.publish_reviewer(ALICE, source, source.record("zh-CN", draft(1)))
    (original,) = memory.reviewer_profiles(ALICE)[0].preferences
    memory.record_participation(ALICE, "pr2", [feedback(2, role="approved", detail="LGTMeow")], author="Lin")
    (source,) = memory.reviewer_inputs(ALICE)

    async def approve(prompt, schema):
        assert schema == ReviewerUpdate.model_json_schema()
        return update()

    memory.publish_reviewer(ALICE, source, await distill(source, "zh-CN", approve))
    (profile,) = memory.reviewer_profiles(ALICE)
    assert profile.reviewed_prs == 2
    assert profile.preferences == [original]

    memory.record_participation(ALICE, "pr3", [feedback(3, detail="check currency")], author="Lin")
    (source,) = memory.reviewer_inputs(ALICE)

    async def add(prompt, schema):
        assert [r["id"] for r in json.loads(prompt[prompt.index("{") :])["reviews"]] == [3]
        return update(3, subject="币种")

    memory.publish_reviewer(ALICE, source, await distill(source, "zh-CN", add))
    first, added = memory.reviewer_profiles(ALICE)[0].preferences
    assert first == original
    assert added.subject == "币种" and added.sources[0].url == feedback(3).url


@pytest.mark.anyio
async def test_rebuild_keeps_earlier_batches_and_requires_new_evidence_to_retire(tmp_path):
    memory = MemoryService(tmp_path)
    memory.record_participation(ALICE, "pr1", [feedback(detail="a" * 60000), feedback(2)], author="Lin")
    (source,) = memory.reviewer_inputs(ALICE)
    calls = []

    async def generate(prompt, schema):
        material = json.loads(prompt[prompt.index("{") :])
        calls.append([r["id"] for r in material["reviews"]])
        if len(calls) == 1:
            return update(1)
        assert material["earlier"] == draft(1).model_dump()
        if len(calls) == 2:
            return ReviewerUpdate(items=[], retire=[Retirement(subject="金额", evidence=1)]).model_dump_json()
        return update()

    record = await distill(source, "zh-CN", generate)
    assert calls == [[1], [2], [2]]
    assert record.draft == draft(1)


def test_reviewer_replacement_at_capacity_is_explicit():
    earlier = ReviewerDraft(items=[draft(n, subject=str(n)).items[0] for n in range(1, 13)])
    change = ReviewerUpdate(items=draft(13).items, retire=[])
    assert change.apply(earlier, {13}) == earlier
    change.retire.append(Retirement(subject="1", evidence=13))
    result = change.apply(earlier, {13})
    assert result.items == [*earlier.items[1:], *change.items]
    assert ReviewerUpdate(items=[], retire=change.retire).apply(earlier, {13}).items == earlier.items[1:]
    with pytest.raises(ValueError, match="retire"):
        change.apply(result, {13})
    with pytest.raises(ValueError, match="new feedback"):
        ReviewerUpdate(items=draft(1).items, retire=[]).apply(earlier, {13})


@pytest.mark.anyio
async def test_profile_sweep_runs_without_root_review_and_is_idempotent(tmp_path):
    model = MemoryModel()
    model.responses[1] = update(1)
    agent = batched_agent(tmp_path, model, language="zh-CN")
    try:
        agent.memory.record_participation(PUBLIC, "github:org/repo#1", [feedback()], author="Lin")
        (job,) = await agent.sweep_memory()
        assert job.kind == "memory_reviewer"
        run = await agent.wait_for_memory(job.task_id)
        assert run.status is TaskStatus.COMPLETED, run
        assert model.events[0][1]["reviews"][0]["comment"] == "check cents"
        assert agent.memory.reviewer_profiles(PUBLIC)[0].actor == "Ada"
        assert await agent.sweep_memory() == []
    finally:
        await agent.shutdown()


def test_requested_recall_is_topical_scoped_and_fair(tmp_path):
    memory = MemoryService(tmp_path)
    for n, actor in enumerate(["Ada", "Bob", "Carol"], 1):
        memory.record_participation(PUBLIC, "pr1", [feedback(n, actor)], author="Lin")
    memory.record_participation(PUBLIC, "pr2", [feedback(4, "Carol")], author="Lin")
    for source in memory.reviewer_inputs(PUBLIC):
        proposal = draft(*range(1, len(source.observations) + 1))
        if source.actor == "Ada":
            proposal.items.append(proposal.items[0].model_copy(update={"subject": "精度"}))
        memory.publish_reviewer(PUBLIC, source, source.record("zh-CN", proposal))
    profiles = memory.reviewer_profiles(PUBLIC)

    def recall(*names, repo="org/repo", query="cents", kind="github_reviewer.review", **options):
        scope = {"reviewer_scope": {"repository": repo, "requested": names}}
        request = task(query, kind, **scope, inputs=scope)
        return build_memory_context(request, [], MemoryAgentConfig(**options), profiles)

    assert [e.reason for e in recall().selected] == ["reviewer:Carol"]
    hit = recall("ADA", "Bob")
    assert [e.reason for e in hit.selected] == [
        "requested_reviewer:Ada",
        "requested_reviewer:Bob",
        "requested_reviewer:Ada",
    ]
    assert '"prior_prs":1' in hit.prompt and "check cents" not in hit.prompt
    assert not recall("Ada", repo="other/repo").prompt
    assert not recall("Ada", query="ui").prompt
    assert not recall("Ada", query="ledger\nother/cents_total.py\nwith_cents").prompt
    assert recall("Ada", query="src/ledger.py").prompt
    assert recall("Ada", query="CENTS").prompt
    assert not recall("Ada", read=("project",)).prompt
    assert not recall("Ada", kind="github_reviewer.codenip-rule").prompt
    assert not recall("Lin").prompt
    assert recall("Ada", kind="github_reviewer.codenip").selected
    assert recall("Ada", max_tokens=25).bytes <= 75
    profiles[:] = [
        p.model_copy(
            update={
                "preferences": [
                    check.model_copy(update={"body": "完整细节" * 18, "applies_to": "计价单位" * 9})
                    for check in p.preferences
                ]
            }
        )
        for p in profiles
    ]
    crowded = recall("Ada", "Bob", "Carol")
    assert [e.reason for e in crowded.selected] == [
        "requested_reviewer:Ada",
        "requested_reviewer:Bob",
        "requested_reviewer:Carol",
    ]
    assert "完整细节" not in crowded.prompt and crowded.prompt.count('"when"') == 3
    assert all(word in crowded.prompt for word in ["金额", "计价单位"])
    assert "完整细节" in recall("Ada").prompt
    compact = recall("Ada", "Bob", "Carol", kind="github_reviewer.codenip", max_tokens=300)
    assert len(compact.selected) == 3 and '"when"' not in compact.prompt and compact.bytes <= 900
    profiles.append(
        profiles[0].model_copy(
            update={"actor": "Dev", "preferences": [profiles[0].preferences[0].model_copy(update={"id": "dev"})]}
        )
    )
    assert len(recall("Ada", "Bob", "Carol", "Dev").selected) == 4
    profiles[:] = [p.model_copy(update={"domain": "other"}) for p in profiles]
    assert not recall("Ada").prompt
