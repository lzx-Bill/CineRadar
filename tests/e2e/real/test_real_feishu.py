"""真 e2e:飞书(Lark)通知渠道实跑 — 自定义机器人 Webhook 真实推送一次。

跑法
----

无 key 跳:

.. code-block:: bash

    $ uv run pytest -m real tests/e2e/real/test_real_feishu.py
    1 skipped

有 key 真跑:

.. code-block:: bash

    $ export FEISHU_WEBHOOK_URL=https://open.feishu.cn/hook/xxxxxxxx
    $ uv run pytest -m real tests/e2e/real/test_real_feishu.py -v
    tests/e2e/real/test_real_feishu.py::test_real_feishu_send PASSED

依赖
----
- ``FEISHU_WEBHOOK_URL`` — 飞书群机器人 Webhook 完整 URL
  申请:群设置 → 群机器人 → 添加机器人 → 自定义机器人
- (可选)``FEISHU_WEBHOOK_SECRET`` — 启用签名校验时设置
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from cineradar.notifiers.feishu import FeishuNotifier

if TYPE_CHECKING:
    from tests.e2e.real.conftest import SkipIfNoEnv

pytestmark = pytest.mark.real


def test_real_feishu_send(skip_if_no_env: SkipIfNoEnv) -> None:
    """用配置的 webhook 发送一次真测试卡片。

    通过 Notifier 的 :meth:`test_send` 走 ``_format_test_message`` 路径,
    不需要构造 Content 对象。
    """
    skip_if_no_env("FEISHU_WEBHOOK_URL")

    notifier = FeishuNotifier()
    try:
        ok = asyncio.run(notifier.test_send())
    finally:
        asyncio.run(notifier.aclose())

    assert ok is True, (
        "飞书 test_send 返回 False — 检查 webhook URL 是否有效,或机器人是否被移除出群"
    )


def test_real_feishu_rate_limit(skip_if_no_env: SkipIfNoEnv) -> None:
    """连发 6 条卡片,验飞书 5 req/秒 限流(Telegram 类似的滑动窗口)。"""
    skip_if_no_env("FEISHU_WEBHOOK_URL")

    notifier = FeishuNotifier()
    # 清空限速器时间戳,确保本 test 不受其他 test 干扰
    notifier._rate_limiter._timestamps.clear()

    try:

        async def _run() -> bool:
            results: list[bool] = []
            for _ in range(6):
                results.append(await notifier.test_send())
            return all(results)

        all_ok = asyncio.run(_run())
    finally:
        asyncio.run(notifier.aclose())

    assert all_ok is True, (
        "连发 6 条飞书卡片失败 — 飞书官方 5 req/秒限流,检查是否因 429 / 业务错误码失败"
    )
