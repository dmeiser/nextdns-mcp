"""Generation-race, warm fast-path, and cancellation tests for ``clients.py`` (ADR 0004 §5)."""

import asyncio
import random
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import pytest

from nextdns_mcp.clients import LazyAsyncClientOwner


class _FakeClient:
    def __init__(self, slow_close: float = 0.0) -> None:
        self.is_closed = False
        self.close_calls = 0
        self._slow_close = slow_close

    async def aclose(self) -> None:
        if self._slow_close:
            await asyncio.sleep(self._slow_close)
        self.close_calls += 1
        self.is_closed = True


async def test_get_async_warm_fast_path_creates_no_tasks_and_takes_no_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_FakeClient] = []

    def factory(_cfg: Any) -> _FakeClient:
        c = _FakeClient()
        made.append(c)
        return c

    owner = LazyAsyncClientOwner(factory)
    warm = await owner.get_async()

    def forbidden_task(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm get_async created a task")

    def forbidden_acquire(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm get_async acquired the build lock")

    with monkeypatch.context() as m:
        m.setattr("asyncio.create_task", forbidden_task)
        m.setattr(owner._build_lock, "acquire", forbidden_acquire)
        for _ in range(200):
            assert await owner.get_async() is warm

    assert made == [warm]
    await owner.aclose()
    assert warm.is_closed


async def test_queued_build_for_retiring_generation_never_calls_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_FakeClient] = []

    def factory(_cfg: Any) -> _FakeClient:
        c = _FakeClient()
        made.append(c)
        return c

    owner = LazyAsyncClientOwner(factory)
    await owner._build_lock.acquire()
    getter = asyncio.create_task(owner.get_async())
    try:
        await asyncio.sleep(0)
        closer = asyncio.create_task(owner.aclose())
        await asyncio.sleep(0)
        owner._build_lock.release()
        fresh = await getter
        await closer
    finally:
        if owner._build_lock.locked():
            owner._build_lock.release()

    assert len(made) == 1
    assert fresh is made[0] and not fresh.is_closed
    await owner.aclose()
    assert fresh.is_closed


async def test_cancelled_queued_build_done_callback_clears_tracking(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = LazyAsyncClientOwner(lambda _cfg: _FakeClient())
    await owner._build_lock.acquire()
    getter = asyncio.create_task(owner.get_async())
    try:
        await asyncio.sleep(0)
        pending = list(owner._pending_builds)
        assert len(pending) == 1
        pending[0].cancel()
        owner._build_lock.release()
        with pytest.raises(asyncio.CancelledError):
            await getter
        for _ in range(5):
            await asyncio.sleep(0)
    finally:
        if owner._build_lock.locked():
            owner._build_lock.release()

    assert owner._pending_builds == set()
    assert owner._build_generations == {}
    await owner.aclose()


async def test_cancelled_aclose_still_closes_client_and_serves_fresh_client() -> None:
    made: list[_FakeClient] = []

    def factory(_cfg: Any) -> _FakeClient:
        c = _FakeClient(slow_close=0.02)
        made.append(c)
        return c

    async def run() -> None:
        owner = LazyAsyncClientOwner(factory)
        first = await owner.get_async()

        close_task = asyncio.create_task(owner.aclose())
        await asyncio.sleep(0.002)
        close_task.cancel()
        await asyncio.sleep(0)
        close_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await close_task

        assert first.is_closed and first.close_calls == 1
        assert owner._client is None

        second = await owner.get_async()
        assert second is not first and not second.is_closed
        await owner.aclose()
        assert second.is_closed and second.close_calls == 1

    await run()


async def test_cancelled_aclose_during_cold_build_leaks_no_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_FakeClient] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def controlled_to_thread(func: Callable[..., _FakeClient], *args: Any) -> _FakeClient:
        if not started.is_set():
            started.set()
            await release.wait()
        return func(*args)

    def factory(_cfg: Any) -> _FakeClient:
        c = _FakeClient()
        made.append(c)
        return c

    monkeypatch.setattr("nextdns_mcp.clients.asyncio.to_thread", controlled_to_thread)
    owner = LazyAsyncClientOwner(factory)
    getter = asyncio.create_task(owner.get_async())
    await started.wait()

    close_task = asyncio.create_task(owner.aclose())
    await asyncio.sleep(0)
    close_task.cancel()
    await asyncio.sleep(0)
    close_task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await close_task

    current = await getter
    assert current not in made or current is made[-1]
    await owner.aclose()
    assert made and all(c.is_closed for c in made)
    for c in made:
        assert c.close_calls == 1, "a client was closed more than once or never owned"


async def _random_race_round(seed: int) -> tuple[list[_FakeClient], list[_FakeClient]]:
    rng = random.Random(seed)
    created: list[_FakeClient] = []
    received_closed: list[_FakeClient] = []

    def factory(_cfg: Any) -> _FakeClient:
        c = _FakeClient(slow_close=0.0002 if rng.random() < 0.3 else 0.0)
        created.append(c)
        return c

    async def closer_body(owner: LazyAsyncClientOwner[_FakeClient]) -> None:
        await asyncio.sleep(rng.uniform(0, 0.0015))
        await owner.aclose()

    async def getter_body(owner: LazyAsyncClientOwner[_FakeClient]) -> None:
        for _ in range(rng.randint(1, 5)):
            client = await owner.get_async()
            if client.is_closed:
                received_closed.append(client)
            await asyncio.sleep(0)

    owner = LazyAsyncClientOwner(factory)
    tasks: list[asyncio.Task[Any]] = [asyncio.create_task(getter_body(owner)) for _ in range(16)]
    tasks.extend(asyncio.create_task(closer_body(owner)) for _ in range(rng.randint(1, 4)))
    rng.shuffle(tasks)
    for task in tasks:
        if rng.random() < 0.12:
            await asyncio.sleep(rng.uniform(0, 0.0004))
            task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            assert isinstance(result, asyncio.CancelledError), result
    await owner.aclose()
    post_close = await owner.get_async()
    assert not post_close.is_closed
    await owner.aclose()
    assert owner._client is None
    return created, received_closed


async def test_randomized_get_async_vs_aclose_and_caller_cancellation_races_leak_nothing() -> None:
    for seed in range(20):
        created, received_closed = await _random_race_round(seed)
        assert created, f"seed {seed} never built a client"
        assert all(c.is_closed for c in created), f"seed {seed} leaked an unclosed client"
        assert all(c.close_calls == 1 for c in created), f"seed {seed} double-closed a client"
        assert not received_closed, f"seed {seed} handed out a closing client"


async def test_retiring_build_close_failure_is_suppressed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FlakyCloseClient(_FakeClient):
        async def aclose(self) -> None:
            if not self.is_closed:
                self.is_closed = True
                raise RuntimeError("close blew up")

    made: list[_FakeClient] = []

    def factory(_cfg: Any) -> _FakeClient:
        c: _FakeClient = _FlakyCloseClient() if not made else _FakeClient()
        made.append(c)
        return c

    started = asyncio.Event()
    release = asyncio.Event()

    async def controlled_to_thread(func: Callable[..., _FakeClient], *args: Any) -> _FakeClient:
        if not started.is_set():
            started.set()
            await release.wait()
        return func(*args)

    monkeypatch.setattr("nextdns_mcp.clients.asyncio.to_thread", controlled_to_thread)
    owner = LazyAsyncClientOwner(factory)
    getter = asyncio.create_task(owner.get_async())
    await started.wait()
    closer = asyncio.create_task(owner.aclose())
    await asyncio.sleep(0)
    release.set()

    fresh = await getter
    await closer
    assert made[0].is_closed and fresh is not made[0] and not fresh.is_closed
    await owner.aclose()


async def test_aclose_propagates_client_close_failure() -> None:
    class _BadClose(_FakeClient):
        async def aclose(self) -> None:
            raise RuntimeError("injected close failure")

    owner: LazyAsyncClientOwner[_FakeClient] = LazyAsyncClientOwner(lambda _cfg: _BadClose(), client=_BadClose())
    with pytest.raises(RuntimeError, match="injected close failure"):
        await owner.aclose()
    assert owner._client is None


async def test_await_uninterruptibly_branches() -> None:
    from nextdns_mcp.utils import await_uninterruptibly

    done_task = asyncio.create_task(asyncio.sleep(0))
    await done_task
    assert await await_uninterruptibly(done_task) is False

    finished = asyncio.Event()

    async def slow_worker() -> str:
        await asyncio.sleep(0.03)
        finished.set()
        return "ok"

    inner = asyncio.create_task(slow_worker())
    waiter = asyncio.create_task(await_uninterruptibly(inner))
    await asyncio.sleep(0.002)
    waiter.cancel()
    await asyncio.sleep(0)
    with suppress(asyncio.CancelledError):
        waiter.cancel()
    assert await waiter is True
    assert finished.is_set()

    async def failing() -> None:
        raise RuntimeError("task failed inside await_uninterruptibly")

    bad = asyncio.create_task(failing())
    assert await await_uninterruptibly(bad) is False
    assert isinstance(bad.exception(), RuntimeError)

    cancelled_inner = asyncio.create_task(asyncio.sleep(10))
    waiter2 = asyncio.create_task(await_uninterruptibly(cancelled_inner))
    await asyncio.sleep(0)
    cancelled_inner.cancel()
    assert await waiter2 is False
    assert cancelled_inner.cancelled()
