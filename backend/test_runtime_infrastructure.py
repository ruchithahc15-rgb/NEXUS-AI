import asyncio
import time

from backend.agents.agent_orchestrator import AgentRunResult
from backend.agents.job_manager import AgentJobManager
from backend.cache import TTLCache


def test_ttl_cache_expires_and_invalidates():
    cache = TTLCache[str](ttl_seconds=0.01, max_entries=2)
    cache.set("key", "value")
    assert cache.get("key") == "value"
    time.sleep(0.02)
    assert cache.get("key") is None
    cache.set("key", "value")
    cache.delete("key")
    assert cache.get("key") is None


def test_background_job_completes_and_expires(monkeypatch):
    async def fake_runner(question, memory=None):
        return AgentRunResult("completed", "business_intelligence", "evidence")

    async def run():
        monkeypatch.setattr("backend.agents.job_manager.run_agent_orchestrator", fake_runner)
        manager = AgentJobManager(max_concurrency=1)
        manager._jobs.ttl_seconds = 60
        job_id = await manager.submit("What was revenue?")
        for _ in range(20):
            current = manager.get(job_id)
            if current and current.status == "completed":
                break
            await asyncio.sleep(0)
        assert manager.get(job_id).result["message"] == "evidence"
        await manager.shutdown()
        assert not manager._tasks

    asyncio.run(run())


def test_background_job_cancellation_is_recorded_and_shutdown_cleans_tasks(monkeypatch):
    started = asyncio.Event()

    async def slow_runner(question, memory=None):
        started.set()
        await asyncio.sleep(60)

    async def run():
        monkeypatch.setattr("backend.agents.job_manager.run_agent_orchestrator", slow_runner)
        manager = AgentJobManager(max_concurrency=1)
        job_id = await manager.submit("What was revenue?")
        await started.wait()
        assert await manager.cancel(job_id) is True
        for _ in range(20):
            if manager.get(job_id) and manager.get(job_id).status == "cancelled":
                break
            await asyncio.sleep(0)
        assert manager.get(job_id).status == "cancelled"
        await manager.shutdown()
        assert not manager._tasks

    asyncio.run(run())


def test_background_jobs_respect_concurrency_bound(monkeypatch):
    active = 0
    peak = 0

    async def fake_runner(question, memory=None):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return AgentRunResult("completed", "business_intelligence", "evidence")

    async def run():
        monkeypatch.setattr("backend.agents.job_manager.run_agent_orchestrator", fake_runner)
        manager = AgentJobManager(max_concurrency=1)
        job_ids = [await manager.submit("What was revenue?") for _ in range(3)]
        for _ in range(100):
            if all(manager.get(job_id) and manager.get(job_id).status == "completed" for job_id in job_ids):
                break
            await asyncio.sleep(0.005)
        assert peak == 1
        await manager.shutdown()

    asyncio.run(run())
