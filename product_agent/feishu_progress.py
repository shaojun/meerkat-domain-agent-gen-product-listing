"""Keep one progress card per Feishu turn, with a short history of completed steps."""

import asyncio
import logging
import time

from .feishu_client import FeishuError

LOGGER = logging.getLogger(__name__)
MIN_UPDATE_SECONDS = 3
HEARTBEAT_SECONDS = 30
MAX_STEPS = 12


class FeishuProgress:
    def __init__(self, client, target):
        self.client, self.target = client, target
        self.started = time.monotonic()
        self.steps = []
        self.outcome = None
        self.changed = asyncio.Event()
        self.finished = asyncio.Event()
        self.task = asyncio.create_task(self.publish())

    def update(self, step, description):
        if self.steps and self.steps[-1][0] == step:
            if self.steps[-1][1] == description:
                return
            self.steps[-1] = (step, description)
        else:
            self.steps.append((step, description))
            del self.steps[:-MAX_STEPS]
        self.changed.set()

    async def finish(self, title, *, failed=False):
        self.outcome = (title, failed)
        self.finished.set()
        self.changed.set()
        await self.task

    def card(self):
        elapsed = int(time.monotonic() - self.started)
        title, failed = self.outcome or ("正在处理", False)
        rows = []
        for index, (_, description) in enumerate(self.steps):
            icon = "✓"
            if index == len(self.steps) - 1:
                icon = "✕" if failed else "✓" if self.outcome else "⏳"
            rows.append(f"{icon} {description}")
        rows.append(f"已用时 {elapsed // 60} 分 {elapsed % 60} 秒")
        return {
            "schema": "2.0",
            "config": {"update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": f"处理进度 · {title}"}},
            "body": {"elements": [{"tag": "markdown", "content": "\n".join(rows)}]},
        }

    async def publish(self):
        message = None
        last_update = 0.0
        try:
            while True:
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=HEARTBEAT_SECONDS)
                except TimeoutError:
                    pass
                delay = last_update + MIN_UPDATE_SECONDS - time.monotonic()
                if delay > 0 and self.outcome is None:
                    try:
                        await asyncio.wait_for(self.finished.wait(), timeout=delay)
                    except TimeoutError:
                        pass
                self.changed.clear()
                finished = self.outcome is not None
                card = self.card()
                if message is None:
                    message = await asyncio.to_thread(
                        self.client.send, *self.target, "interactive", card
                    )
                else:
                    try:
                        await asyncio.to_thread(self.client.edit_card, message, card)
                    except FeishuError as error:
                        LOGGER.warning("Feishu progress card update unavailable (%s)", error)
                if finished:
                    return
                last_update = time.monotonic()
        except Exception as error:
            code = str(error) if isinstance(error, FeishuError) else type(error).__name__
            LOGGER.warning("Feishu progress card unavailable (%s)", code)
