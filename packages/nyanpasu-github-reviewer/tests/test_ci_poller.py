from __future__ import annotations

import asyncio
import threading
from collections import defaultdict
from contextlib import asynccontextmanager

import pytest
from nyanpasu_github.models import PullRequestRef

from nyanpasu_github_reviewer.ci import CIFailure, CISnapshot
from nyanpasu_github_reviewer.models import GitHubReviewerConfig, PullRequestSnapshot, RepoSettings
from nyanpasu_github_reviewer.poller import _CI_WORKERS, GitHubEventsPoller
from nyanpasu_github_reviewer.store import GitHubReviewerStore


def _raw_pr(head="head", *, number=1):
    created_at = f"2026-10-{number:02d}T00:00:00Z"
    return {
        "number": number,
        "node_id": f"PR_{number}",
        "html_url": f"https://github.com/base/repo/pull/{number}",
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": "base"},
        "head": {"ref": "feature", "sha": head, "repo": {"full_name": "fork/repo"}},
        "title": "test",
        "body": "",
        "created_at": created_at,
        "updated_at": created_at,
    }


def _snapshot(*, failed=True, head="head", attempt=1):
    return CISnapshot(
        head_sha=head,
        failures=(
            CIFailure(
                id="check:10",
                kind="check",
                name="tests",
                conclusion="failure",
                url="https://github.com/base/repo/actions/runs/50/job/10",
                tested_sha=head,
                run_id=50,
                run_attempt=attempt,
            ),
        )
        if failed
        else (),
    )


class Agent:
    def __init__(self):
        self.events = []
        self.unavailable = False

    async def submit(self, event):
        if self.unavailable:
            raise RuntimeError("temporary admission failure")
        self.events.append(event)
        return {"accepted": True}

    async def run_now(self, event):
        return await self.submit(event)


def _poller(tmp_path, *, observed=None, tracked=True):
    store = GitHubReviewerStore(tmp_path / "state.sqlite3")
    raw = _raw_pr()
    if tracked:
        store.upsert_pr_snapshot(
            PullRequestSnapshot(
                **PullRequestRef.from_github("base/repo", raw).model_dump(),
                node_id="PR_1",
                head_repo="fork/repo",
                title_hash="title",
                body_hash="body",
                created_at=raw["created_at"],
                updated_at=raw["updated_at"],
            )
        )
    agent = Agent()
    state = {"snapshot": observed or _snapshot(), "raw": raw}

    def fetch(*args):
        result = state["snapshot"]
        if isinstance(result, Exception):
            raise result
        return result

    poller = GitHubEventsPoller(
        GitHubReviewerConfig(repos={"base/repo": RepoSettings(local_path=tmp_path)}),
        store=store,
        agent=agent,
        list_repo_events=lambda *_: [],
        list_pull_requests=lambda *_: [state["raw"]],
        list_pull_request_timeline=lambda *_: [],
        get_pull_request=lambda config, repo, number: state["raw"] if number == 1 else _raw_pr(number=number),
        fetch_ci=fetch,
    )
    return poller, store, agent, state


@pytest.mark.anyio
async def test_cold_start_existing_failure_wakes_without_a_new_pr_event(tmp_path):
    poller, store, agent, _ = _poller(tmp_path, tracked=False)
    result = await poller.run_once()
    assert result.submitted == 1
    (event,) = agent.events
    assert event.github_event == "ci" and event.raw["nyanpasu"]["trigger"] == "ci_changed"
    assert store.get_ci_snapshot("base/repo", 1) == _snapshot()


@pytest.mark.anyio
async def test_explicit_baseline_remains_silent_until_normal_ci_polling(tmp_path):
    poller, store, agent, _ = _poller(tmp_path, tracked=False)
    await poller.run_once(force_baseline=True)
    assert not agent.events
    assert store.get_ci_snapshot("base/repo", 1) is None
    await poller.run_once(ci_only=True)
    assert len(agent.events) == 1


@pytest.mark.anyio
async def test_ci_only_poll_sees_failure_and_recovery_without_pr_updated_at_change(tmp_path):
    poller, store, agent, state = _poller(tmp_path, observed=_snapshot(failed=False))
    poller.list_repo_events = lambda *_: pytest.fail("CI tick must not poll repository events")
    poller.list_pull_requests = lambda *_: pytest.fail("CI tick must not scan all PRs")
    await poller.run_once(ci_only=True)
    assert not agent.events
    state["snapshot"] = _snapshot()
    await poller.run_once(ci_only=True)
    await poller.run_once(ci_only=True)
    assert len(agent.events) == 1
    state["snapshot"] = _snapshot(failed=False)
    await poller.run_once(ci_only=True)
    assert len(agent.events) == 2
    assert not store.get_ci_snapshot("base/repo", 1).failures
    state["snapshot"] = _snapshot()
    await poller.run_once(ci_only=True)
    assert len(agent.events) == 3
    assert len({item.delivery_id for item in agent.events}) == 3


@pytest.mark.anyio
async def test_poll_read_error_preserves_failure_and_does_not_signal_recovery(tmp_path):
    poller, store, agent, state = _poller(tmp_path)
    await poller.run_once(ci_only=True)
    state["snapshot"] = RuntimeError("API unavailable")
    await poller.run_once(ci_only=True)
    assert len(agent.events) == 1
    assert store.get_ci_snapshot("base/repo", 1) == _snapshot()


@pytest.mark.anyio
async def test_new_head_and_same_head_new_attempt_trigger_current_state_refresh(tmp_path):
    poller, store, agent, state = _poller(tmp_path)
    await poller.run_once(ci_only=True)
    state["snapshot"] = _snapshot(attempt=2)
    await poller.run_once(ci_only=True)
    assert len(agent.events) == 2
    state["raw"] = _raw_pr("new-head")
    state["snapshot"] = _snapshot(failed=False, head="new-head")
    await poller.run_once(ci_only=True)
    assert len(agent.events) == 3
    assert agent.events[-1].pr.head_sha == "new-head"
    assert store.get_ci_snapshot("base/repo", 1).head_sha == "new-head"


@pytest.mark.anyio
async def test_ci_dispatch_failure_is_retried_after_restart_with_the_same_event(tmp_path):
    poller, store, agent, _ = _poller(tmp_path)
    agent.unavailable = True
    await poller.run_once(ci_only=True)
    (pending,) = store.pending_events(repo="base/repo")
    replacement, _, recovered_agent, _ = _poller(tmp_path)
    await replacement.run_once(ci_only=True)
    assert [item.delivery_id for item in recovered_agent.events] == [pending.delivery_id]


@pytest.fixture
def sleeps(monkeypatch):
    # Advance one producer at a time, without advancing wall time.
    waits = defaultdict(asyncio.Queue)

    async def sleep(seconds):
        resume = asyncio.Event()
        waits[seconds].put_nowait(resume)
        await resume.wait()

    monkeypatch.setattr("nyanpasu_github_reviewer.poller.asyncio.sleep", sleep)
    return waits


@asynccontextmanager
async def _running(poller):
    async with asyncio.timeout(5):
        task = asyncio.create_task(poller.run_forever())
        try:
            yield
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.anyio
async def test_new_pr_dispatched_while_ci_and_timeline_are_blocked(tmp_path, sleeps):
    poller, store, agent, state = _poller(tmp_path)
    started = asyncio.Event()
    release_ci = threading.Event()
    release_timeline = threading.Event()
    loop = asyncio.get_running_loop()
    submitted = asyncio.Queue()

    def fetch(*args):
        loop.call_soon_threadsafe(started.set)
        release_ci.wait(5)
        return _snapshot()

    async def submit(event):
        submitted.put_nowait(event)
        return {"accepted": True}

    def timeline(*args):
        release_timeline.wait(5)
        return []

    poller.fetch_ci = fetch
    agent.submit = submit
    async with _running(poller):
        try:
            await started.wait()
            next_scan = await sleeps[600].get()
            poller.list_pull_requests = lambda *_: [state["raw"], _raw_pr(number=2)]
            poller.list_pull_request_timeline = timeline
            next_scan.set()
            event = await submitted.get()
            assert event.github_event == "pull_request" and event.pr.number == 2
            assert store.get_ci_snapshot("base/repo", 1) is None
            release_ci.set()
            assert (await submitted.get()).github_event == "ci"
            await sleeps[120].get()
            assert sleeps[600].empty()
        finally:
            release_ci.set()
            release_timeline.set()


@pytest.mark.anyio
async def test_ci_starts_from_cold_inventory_and_ticks_independently(tmp_path, sleeps):
    poller, _, agent, state = _poller(tmp_path, tracked=False)
    submitted = asyncio.Queue()
    finish = asyncio.Event()

    async def submit(event):
        submitted.put_nowait(event)
        await finish.wait()
        return {"accepted": True}

    agent.submit = submit
    async with _running(poller):
        await sleeps[600].get()
        first = await submitted.get()
        assert first.github_event == "ci"
        state["snapshot"] = _snapshot(failed=False)
        (await sleeps[120].get()).set()
        await sleeps[120].get()
        # The recovery is journaled while the failure is still being admitted.
        assert submitted.empty()
        finish.set()
        recovery = await submitted.get()
        assert recovery.github_event == "ci" and recovery.delivery_id != first.delivery_id
        assert sleeps[600].empty()


@pytest.mark.anyio
async def test_dispatch_limit_survives_multiple_wakeups_with_ci_disabled(tmp_path, sleeps):
    poller, store, agent, state = _poller(tmp_path)
    poller.config = poller.config.model_copy(update={"ci_poll_interval_seconds": 0, "poll_max_events_per_cycle": 1})
    poller.fetch_ci = lambda *_: pytest.fail("CI disabled")
    submitted = asyncio.Queue()

    async def submit(event):
        submitted.put_nowait(event.pr.number)
        return {"accepted": True}

    agent.submit = submit
    async with _running(poller):
        next_scan = await sleeps[600].get()
        poller.list_pull_requests = lambda *_: [state["raw"], _raw_pr(number=2), _raw_pr(number=3)]
        next_scan.set()
        assert await submitted.get() == 2
        next_scan = await sleeps[600].get()
        assert submitted.empty()
        next_scan.set()
        assert await submitted.get() == 3
        assert store.get_ci_snapshot("base/repo", 1) is None


@pytest.mark.anyio
async def test_deferred_delivery_retries_on_next_scan_without_new_activity(tmp_path, sleeps, monkeypatch):
    poller, store, agent, state = _poller(tmp_path, observed=_snapshot(failed=False))
    attempts = asyncio.Queue()
    release = threading.Event()
    reading = asyncio.Event()
    loop = asyncio.get_running_loop()
    pending_events = store.pending_events

    def read_pending(**kwargs):
        loop.call_soon_threadsafe(reading.set)
        release.wait(5)
        return pending_events(**kwargs)

    async def submit(event):
        attempts.put_nowait(event.pr.number)
        return {"deferred": True} if event.pr.number == 2 else {"accepted": True}

    monkeypatch.setattr(store, "pending_events", read_pending)
    agent.submit = submit
    async with _running(poller):
        try:
            # A journal read begun in the previous cycle sees new arrivals.
            await reading.wait()
            next_ci = await sleeps[120].get()
            next_scan = await sleeps[600].get()
            poller.list_pull_requests = lambda *_: [state["raw"], _raw_pr(number=2)]
            next_scan.set()
            next_scan = await sleeps[600].get()
        finally:
            release.set()
        assert await attempts.get() == 2
        # A CI wakeup may dispatch PR 1, but must not retry PR 2 yet.
        poller.fetch_ci = lambda config, pr: _snapshot(failed=pr.number == 1)
        next_ci.set()
        assert await attempts.get() == 1
        next_scan.set()
        assert await attempts.get() == 2


@pytest.mark.anyio
async def test_ci_checks_use_bounded_concurrency_and_isolate_errors(tmp_path):
    poller, store, _, _ = _poller(tmp_path, tracked=False)
    numbers = list(range(1, _CI_WORKERS + 3))
    pulls = {number: _raw_pr(number=number) for number in numbers}
    poller.list_pull_requests = lambda *_: list(pulls.values())
    await poller.run_once(force_baseline=True)
    poller.get_pull_request = lambda config, repo, number: pulls[number]
    loop = asyncio.get_running_loop()
    started = asyncio.Queue()
    release = threading.Event()

    def fetch(config, pr):
        loop.call_soon_threadsafe(started.put_nowait, pr.number)
        release.wait(5)
        if pr.number == 1:
            raise RuntimeError("read failed")
        return _snapshot(failed=False)

    poller.fetch_ci = fetch
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(poller.run_once(ci_only=True))
        try:
            assert sorted([await started.get() for _ in range(_CI_WORKERS)]) == numbers[:_CI_WORKERS]
            assert started.empty()
        finally:
            release.set()
    assert store.get_ci_snapshot("base/repo", 1) is None
    assert all(store.get_ci_snapshot("base/repo", n) is not None for n in numbers[1:])


def test_ci_observation_and_wakeup_commit_together(tmp_path, monkeypatch):
    _, store, _, _ = _poller(tmp_path)

    def fail(*args):
        raise RuntimeError("journal insert failed")

    monkeypatch.setattr("nyanpasu_github_reviewer.store._insert_event", fail)
    with pytest.raises(RuntimeError, match="journal insert failed"):
        store.record_ci_snapshot(PullRequestRef.from_github("base/repo", _raw_pr()), _snapshot())
    assert store.get_ci_snapshot("base/repo", 1) is None
