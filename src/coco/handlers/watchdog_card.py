"""A single Telegram status message for one pending Codex run."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from telegram import Bot
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from ..telegram_memory import has_newer_message, log_outgoing_edit, log_outgoing_send

logger = logging.getLogger(__name__)
_finalizers: set[asyncio.Task] = set()


def duration(seconds: float) -> str:
    minutes, seconds_part = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}"


def headline(reason: str, attempt: bool, success: bool, count: int, limit: int) -> str:
    if attempt:
        result = "🔄 已重新提交" if success else "⚠️ 重试失败"
        return f"{result}（{count}/{limit}）"
    return {
        "active_turn": "🟢 Codex 正在工作",
        "health_probe_failed": "⚠️ 健康检查未通过，任务保留，未重发",
        "transport_recycled": "⚠️ 连接已重置，任务中断，请重新发送",
        "transport_uncertain": "⚠️ 连接中断，未重复提交，请重新发送",
        "retry_cap": "⚠️ 已达到重试上限",
        "payload_too_large": "⏳ 等待回复，消息过长未重发",
        "already_sent": "⏳ 已重试，等待回复",
    }.get(reason, "⏳ 等待 Codex 回复")


@dataclass
class RunCard:
    started: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    message_id: int | None = None
    bot: Bot | None = None
    chat_id: int = 0
    thread_id: int | None = None
    name: str = ""
    checks: int = 0
    closed: bool = False
    title: str = ""
    last_drawn: float = 0

    async def _delete(self) -> bool:
        if self.bot is None or self.message_id is None:
            return True
        try:
            await self.bot.delete_message(chat_id=self.chat_id, message_id=self.message_id)
        except (BadRequest, Forbidden) as exc:
            if "message to delete not found" not in str(exc).lower():
                return False
        self.message_id = None
        return True

    async def _edit(self, text: str) -> bool:
        if self.bot is None or self.message_id is None:
            return False
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id, message_id=self.message_id, text=text,
                parse_mode=None, disable_web_page_preview=True,
            )
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return True
            if "message to edit not found" not in str(exc).lower():
                raise
            self.message_id = None
            return False
        log_outgoing_edit(
            text=text, chat_id=self.chat_id, thread_id=self.thread_id,
            message_id=self.message_id, source="watchdog.card",
        )
        return True

    def _render(self, total: float, waiting: float) -> str:
        return (
            f"{self.title} · {self.name}\n"
            f"⏱ 共计使用时长：{duration(total)}\n"
            f"⏳ 本次等待时长：{duration(waiting)}  ·  第 {self.checks} 次检查"
        )

    async def refresh(self, now: float, waiting: float) -> None:
        if self.closed or not self.message_id or now - self.last_drawn < 30:
            return
        async with self.lock:
            if not self.closed and self.message_id and now - self.last_drawn >= 30:
                self.last_drawn = now
                await self._edit(self._render(now - self.started, waiting))

    async def update(
        self, bot: Bot, chat_id: int, thread_id: int | None, display: str,
        *, title: str, total: float, waiting: float, terminal: bool,
    ) -> bool:
        async with self.lock:
            if self.closed:
                return False
            if self.bot is not None and (chat_id, thread_id) != (self.chat_id, self.thread_id):
                return False
            self.bot, self.chat_id, self.thread_id = bot, chat_id, thread_id
            self.name = " ".join(display.split())[:72]
            self.checks += 1
            self.title = title
            self.last_drawn = self.started + total
            text = self._render(total, waiting)
            if self.message_id and has_newer_message(chat_id, thread_id, self.message_id):
                await self._delete()
            if await self._edit(text):
                return True
            if self.closed:
                return False
            sent = await bot.send_message(
                chat_id=chat_id, text=text, parse_mode=None,
                message_thread_id=thread_id if thread_id != 1 else None,
                disable_notification=not terminal, disable_web_page_preview=True,
            )
            self.message_id = sent.message_id
            log_outgoing_send(
                text=text, chat_id=chat_id, thread_id=thread_id,
                message_id=self.message_id, source="watchdog.card",
            )
            return True

    def close(self, reason: str, now: float) -> None:
        if self.closed:
            return
        self.closed = True
        if self.bot is None or reason == "terminal_notice":
            return
        task = asyncio.create_task(self._finalize(reason, now))
        _finalizers.add(task)
        task.add_done_callback(_finalizers.discard)

    async def _finalize(self, reason: str, now: float) -> None:
        async with self.lock:
            status = reason.removeprefix("turn_completed:")
            if status in {"interrupted", "cancelled", "canceled", "stopped"}:
                title = "⏹ 任务已停止"
            elif status == "failed":
                title = "❌ 任务失败"
            elif status in {"completed", "final_assistant_text"}:
                title = "✅ 任务已完成"
            else:
                title = "🏁 任务已结束"
            for attempt in range(2):
                try:
                    if reason == "discard":
                        await self._delete()
                    else:
                        await self._edit(
                            f"{title} · {self.name}\n⏱ 共计使用时长：{duration(now - self.started)}"
                        )
                    return
                except RetryAfter as exc:
                    wait = exc.retry_after
                    if not attempt:
                        await asyncio.sleep(wait.total_seconds() if isinstance(wait, timedelta) else wait)
                except TelegramError as exc:
                    logger.warning("Watchdog final update failed: %s", type(exc).__name__)
                    return
