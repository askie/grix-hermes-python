"""shared runtime（新版 hermes 的 session authority）下的续投时机。

会话忙时投递的消息会进网关的持久 FIFO，FIFO 轮次不触发收口钩子，
EventQueue 的 running 槽无人释放，后续消息卡到 run_timeout。锁住：
1. 会话仍被占用时不投递，释放后才投递；
2. 收口方不等待续投（否则与占着会话的 on_processing_complete 互等）；
3. 等待期间被取消的事件不再投递。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_sync_deliver_on_complete import (  # noqa: E402
    STATUS_RESPONDED,
    _item,
    _make_adapter,
)


class _Runner:
    session_authority = object()

    async def handle(self, event):
        return None


def _shared_adapter():
    adapter = _make_adapter()
    adapter._message_handler = _Runner().handle
    adapter._session_task_is_stale = lambda key: False
    adapter._active_sessions["sk:s1"] = asyncio.Event()
    return adapter


async def _finish_first_turn(adapter):
    adapter._event_queue.submit(_item("e1"))
    adapter._event_queue.submit(_item("e2"))
    await asyncio.wait_for(
        adapter._complete_event_if_needed("e1", status=STATUS_RESPONDED), timeout=1
    )


def test_followup_waits_until_session_is_released():
    async def run():
        adapter = _shared_adapter()
        await _finish_first_turn(adapter)
        await asyncio.sleep(0.12)
        assert adapter._deliver_started == []
        assert adapter._event_queue.is_running("e2")
        adapter._active_sessions.clear()
        await asyncio.sleep(0.12)
        assert adapter._deliver_started == ["e2"]
        assert not adapter._event_queue.is_running("e2")

    asyncio.run(run())


def test_event_cancelled_while_waiting_is_not_delivered():
    async def run():
        adapter = _shared_adapter()
        await _finish_first_turn(adapter)
        adapter._event_queue.complete("e2")
        adapter._active_sessions.clear()
        await asyncio.sleep(0.12)
        assert adapter._deliver_started == []

    asyncio.run(run())


def test_legacy_gateway_keeps_synchronous_delivery():
    adapter = SimpleNamespace(_message_handler=lambda event: None)
    from grix_hermes.adapter import GrixAdapter

    assert GrixAdapter._uses_shared_runtime(adapter) is False

