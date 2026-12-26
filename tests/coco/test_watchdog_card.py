import asyncio
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter

from coco import telegram_memory
from coco.handlers import run_watchdog as watch
from coco.handlers import status_polling as polling
from coco.handlers import watchdog_card as cards


class Telegram:
    def __init__(self):
        self.messages = {}
        self.events = []
        self.sequence = 20

    async def send_message(self, **kwargs):
        self.sequence += 1
        self.events.append(("send", self.sequence))
        self.messages[self.sequence] = kwargs
        return SimpleNamespace(message_id=self.sequence)

    async def edit_message_text(self, *, message_id, text, **kwargs):
        if message_id not in self.messages:
            raise BadRequest("Message to edit not found")
        self.events.append(("edit", message_id))
        self.messages[message_id]["text"] = text

    async def delete_message(self, *, message_id, **kwargs):
        self.events.append(("delete", message_id))
        del self.messages[message_id]
        return True


@pytest.fixture
def run(monkeypatch, tmp_path):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setenv("COCO_WATCHDOG_CARD", "1")
    monkeypatch.setattr(watch, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    monkeypatch.setattr(watch, "_RUN_RETRY_STATE_FILE", tmp_path / "retries.json")
    monkeypatch.setattr(telegram_memory, "_latest_ids", OrderedDict())
    watch.reset_run_watchdog_for_tests()
    monkeypatch.setattr(polling, "get_interactive_window", lambda *_: None)
    manager = polling.session_manager
    monkeypatch.setattr(manager, "resolve_chat_id", lambda *_, chat_id: chat_id)
    monkeypatch.setattr(manager, "get_display_name", lambda _: "video_cut")
    monkeypatch.setattr(manager, "get_window_codex_thread_id", lambda _: "thread")
    monkeypatch.setattr(manager, "get_window_codex_active_turn_id", lambda _: "running")
    monkeypatch.setattr(manager, "send_topic_text_to_window", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(polling, "_probe_window_codex_transport_health", AsyncMock(return_value=True))
    topic = {"user_id": 12, "thread_id": 77, "chat_id": -100, "window_id": "win"}
    watch.note_run_started(**topic, expect_response=True, pending_text="private question")
    yield Telegram(), clock, topic
    watch.reset_run_watchdog_for_tests()


async def tick(run, elapsed):
    bot, clock, topic = run
    clock.now = 100 + elapsed
    await polling._emit_due_run_watchdog_checks(bot, **topic)


async def flush():
    if cards._finalizers:
        await asyncio.gather(*cards._finalizers)


async def test_single_card_and_independent_clocks(run):
    bot, clock, topic = run
    await tick(run, 29)
    assert not bot.messages
    await tick(run, 30)
    assert bot.messages[21]["disable_notification"]
    assert bot.messages[21]["message_thread_id"] == 77
    assert "private question" not in bot.messages[21]["text"]
    await tick(run, 60)
    await tick(run, 90)
    assert polling._probe_window_codex_transport_health.await_count == 2
    assert bot.events == [("send", 21), ("edit", 21), ("edit", 21)]
    clock.now = 235
    watch.note_run_activity(**topic)
    await tick(run, 165)
    text = bot.messages[21]["text"]
    assert "共计使用时长：00:02:45" in text
    assert "本次等待时长：00:00:30" in text
    assert "第 3 次检查" in text
    assert len(bot.messages) == 1
    polling.session_manager.send_topic_text_to_window.assert_not_awaited()


async def test_only_newer_messages_in_same_topic_move_card(run):
    bot, _, _ = run
    await tick(run, 30)
    telegram_memory.observe_message(-200, 77, 95)
    telegram_memory.observe_message(-100, 78, 96)
    await tick(run, 60)
    assert bot.events[-1] == ("edit", 21)
    telegram_memory.log_outgoing_send(
        text="new output", chat_id=-100, thread_id=77, message_id=22, source="test"
    )
    bot.sequence = 22
    await tick(run, 180)
    assert bot.events[-2:] == [("delete", 21), ("send", 23)]
    assert list(bot.messages) == [23]
    assert "00:03:00" in bot.messages[23]["text"]


async def test_delete_denied_edits_existing_card(run, monkeypatch):
    bot, _, _ = run
    await tick(run, 30)
    telegram_memory.observe_message(-100, 77, 22)
    monkeypatch.setattr(bot, "delete_message", AsyncMock(side_effect=BadRequest("Cannot delete")))
    await tick(run, 60)
    assert bot.events == [("send", 21), ("edit", 21)]


async def test_deleted_card_replaced_but_transient_errors_never_duplicate(run, monkeypatch):
    bot, _, _ = run
    await tick(run, 30)
    bot.messages.clear()
    await tick(run, 60)
    assert list(bot.messages) == [22]
    monkeypatch.setattr(bot, "edit_message_text", AsyncMock(side_effect=NetworkError("timeout")))
    with pytest.raises(NetworkError):
        await tick(run, 180)
    assert list(bot.messages) == [22]


@pytest.mark.parametrize("reason,expected", [
    ("turn_completed:completed", "已完成"),
    ("turn_completed:interrupted", "已停止"),
    ("turn_completed:failed", "任务失败"),
    ("final_assistant_text", "已完成"),
])
async def test_finish_in_place_with_total_duration(run, reason, expected):
    bot, _, topic = run
    await tick(run, 30)
    watch.note_run_activity(**topic, now=151)
    watch.note_run_completed(user_id=12, thread_id=77, chat_id=-100, reason=reason, now=3761)
    await flush()
    assert bot.events == [("send", 21), ("edit", 21)]
    assert expected in bot.messages[21]["text"]
    assert "01:01:01" in bot.messages[21]["text"]
    assert "等待" not in bot.messages[21]["text"]


async def test_completion_during_send_cannot_leave_live_card(run, monkeypatch):
    bot, _, _ = run
    send = bot.send_message

    async def racing_send(**kwargs):
        watch.note_run_completed(user_id=12, thread_id=77, chat_id=-100, reason="turn_completed:completed")
        return await send(**kwargs)

    monkeypatch.setattr(bot, "send_message", racing_send)
    await tick(run, 30)
    await flush()
    assert "已完成" in bot.messages[21]["text"]


async def test_old_probe_cannot_publish_after_replacement(run, monkeypatch):
    bot, _, topic = run

    async def replace(**kwargs):
        watch.note_run_started(**topic, expect_response=True, pending_text="new job")
        return True

    monkeypatch.setattr(polling, "_probe_window_codex_transport_health", replace)
    await tick(run, 30)
    assert not bot.events
    assert watch.get_immediate_auto_retry_candidate(**topic).resend_text == "new job"


async def test_rate_limited_completion_retries_only_the_edit(run, monkeypatch):
    bot, _, _ = run
    await tick(run, 30)
    edit = AsyncMock(side_effect=[RetryAfter(0), True])
    monkeypatch.setattr(bot, "edit_message_text", edit)
    watch.note_run_completed(user_id=12, thread_id=77, chat_id=-100, reason="turn_completed:completed")
    await flush()
    assert edit.await_count == 2
    assert edit.await_args_list[0] == edit.await_args_list[1]
    assert bot.events == [("send", 21)]
    polling.session_manager.send_topic_text_to_window.assert_not_awaited()


async def test_repeated_progress_never_builds_a_stack(run):
    bot, clock, topic = run
    for index in range(70):
        clock.now = 100 + index * 45
        watch.note_run_activity(**topic)
        bot.sequence += 1
        telegram_memory.observe_message(-100, 77, bot.sequence)
        await tick(run, index * 45 + 30)
        assert len(bot.messages) == 1
    text = bot.messages[bot.sequence]["text"]
    assert "第 70 次检查" in text
    assert "共计使用时长：00:52:15" in text
    assert "本次等待时长：00:00:30" in text
    assert sum(event == "delete" for event, _ in bot.events) == 69


async def test_fast_run_creates_no_card(run):
    bot, _, _ = run
    await tick(run, 15)
    watch.note_run_completed(user_id=12, thread_id=77, chat_id=-100, reason="turn_completed:completed")
    await flush()
    assert not bot.events


async def test_health_failure_then_interrupt_keeps_one_card(run):
    bot, _, topic = run
    polling._probe_window_codex_transport_health.side_effect = [RuntimeError("probe"), False]
    await tick(run, 30)
    assert "健康检查未通过" in bot.messages[21]["text"]
    await tick(run, 60)
    await flush()
    assert "任务中断" in bot.messages[21]["text"]
    assert list(bot.messages) == [21]
    assert watch.get_immediate_auto_retry_candidate(**topic) is None


async def test_shared_user_chat_isolation_and_stop(run):
    bot, _, topic = run
    other = {**topic, "chat_id": -200}
    watch.note_run_started(**other, expect_response=True, pending_text="second")
    await tick(run, 30)
    await polling._emit_due_run_watchdog_checks(bot, **other)
    assert watch.clear_run_watch_state(**topic, reason="stopped")
    await flush()
    assert "已停止" in bot.messages[21]["text"]
    assert "正在工作" in bot.messages[22]["text"]
    assert bot.messages[22]["chat_id"] == -200
    watch.clear_run_watch_state(**other)
    await flush()
    assert list(bot.messages) == [21]
