"""真 e2e:Telegram 通知渠道实跑 — sendMessage 真实推送一次。

跑法
----

无 key 跳:

.. code-block:: bash

    $ uv run pytest -m real tests/e2e/real/test_real_telegram.py
    1 skipped

有 key 真跑:

.. code-block:: bash

    $ export TELEGRAM_BOT_TOKEN=123:ABC
    $ export TELEGRAM_CHAT_ID=1001
    $ uv run pytest -m real tests/e2e/real/test_real_telegram.py -v
    tests/e2e/real/test_real_telegram.py::test_real_telegram_send PASSED

依赖
----
- ``TELEGRAM_BOT_TOKEN`` — @BotFather 创建(https://t.me/BotFather)
- ``TELEGRAM_CHAT_ID`` — 个人 / 群组 / 频道 ID,支持英文逗号分隔
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from cineradar.notifiers.telegram import TelegramNotifier

if TYPE_CHECKING:
    from tests.e2e.real.conftest import SkipIfNoEnv

pytestmark = pytest.mark.real


def test_real_telegram_send(skip_if_no_env: SkipIfNoEnv) -> None:
    """用配置的 bot + chat 发送一次真测试消息。

    通过 Notifier 的 :meth:`test_send` 走 ``_format_test_message`` 路径,
    不需要构造 Content 对象。
    """
    skip_if_no_env("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")

    notifier = TelegramNotifier()
    try:
        ok = asyncio.run(notifier.test_send())
    finally:
        asyncio.run(notifier.aclose())

    assert ok is True, (
        "Telegram test_send 返回 False — 检查 bot_token / chat_id 是否正确,或 bot 是否被踢出群组"
    )


def test_real_telegram_rate_limit(skip_if_no_env: SkipIfNoEnv) -> None:
    """连发 N 条消息,验速率限制器在阈值内不触发 429。

    默认限速 25 msg/秒(留 5 msg/秒余量给 Telegram 30/秒硬上限)。
    本 test 跑 30 条连续消息(略超 25),限速器会阻塞多余请求,最终
    不应触发 HTTP 429。
    """
    skip_if_no_env("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")

    notifier = TelegramNotifier()
    # 把限速器调成最快(只为加速 test),不影响业务默认
    notifier._rate_limiter = TelegramNotifier._rate_limiter
    notifier._rate_limiter._timestamps.clear()

    try:
        # 30 条连发,理论上 ~1.2s 完成(30 / 25)
        async def _run() -> bool:
            results: list[bool] = []
            for _ in range(30):
                results.append(await notifier.test_send())
            return all(results)

        all_ok = asyncio.run(_run())
    finally:
        asyncio.run(notifier.aclose())

    assert all_ok is True, "连发 30 条 Telegram 消息失败 — 检查是否触发了 429,或 chat 限制"
