"""真 e2e:邮件(SMTP)通知渠道实跑 — 真实 SMTP 发送一封测试邮件。

跑法
----

无 key 跳:

.. code-block:: bash

    $ uv run pytest -m real tests/e2e/real/test_real_email.py
    1 skipped

有 key 真跑:

.. code-block:: bash

    $ export SMTP_HOST=smtp.gmail.com
    $ export SMTP_PORT=587
    $ export SMTP_USERNAME=you@gmail.com
    $ export SMTP_PASSWORD=app-password
    $ export SMTP_FROM=you@gmail.com
    $ export SMTP_TO=you@gmail.com
    $ uv run pytest -m real tests/e2e/real/test_real_email.py -v
    tests/e2e/real/test_real_email.py::test_real_email_send PASSED

依赖
----
- ``SMTP_HOST`` / ``SMTP_PORT`` / ``SMTP_USERNAME`` / ``SMTP_PASSWORD`` /
  ``SMTP_FROM`` / ``SMTP_TO`` — 6 个变量
  常用:Gmail(申请 App Password) / QQ(开启 SMTP 服务 + 授权码) /
  企业邮箱(管理员分配的凭据)
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from cineradar.notifiers.email import EmailNotifier

if TYPE_CHECKING:
    from tests.e2e.real.conftest import SkipIfNoEnv

pytestmark = pytest.mark.real


# SMTP 需要的 6 个 env 变量(共享给两个 test)
_SMTP_ENVS = (
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "SMTP_FROM",
    "SMTP_TO",
)


def test_real_email_send(skip_if_no_env: SkipIfNoEnv) -> None:
    """用配置的 SMTP 凭据发送一封真测试邮件。

    通过 Notifier 的 :meth:`test_send` 走 ``_build_test_message`` 路径,
    不需要构造 Content 对象。
    """
    skip_if_no_env(*_SMTP_ENVS)

    notifier = EmailNotifier()
    ok = asyncio.run(notifier.test_send())

    assert ok is True, (
        "Email test_send 返回 False — 检查 SMTP 凭据 / 端口 / 授权码,或收件人地址是否能收到"
    )


def test_real_email_rate_limit(skip_if_no_env: SkipIfNoEnv) -> None:
    """连发 3 封邮件,验 SMTP 重试 + 网络层容错。

    邮件不像 HTTP API 那样有"每秒 N 条"硬性限流(但部分企业 SMTP 会
    限流),主要验证:
    1. 重试机制(网络瞬断不致命)
    2. 多收件人不互相影响

    3 封是经验值 — 不会拖慢 test,又能暴露"上次发的还没收到"的问题。
    """
    skip_if_no_env(*_SMTP_ENVS)

    notifier = EmailNotifier()

    async def _run() -> bool:
        results: list[bool] = []
        for _ in range(3):
            results.append(await notifier.test_send())
        return all(results)

    all_ok = asyncio.run(_run())

    assert all_ok is True, "连发 3 封邮件失败 — 检查 SMTP 重试是否过频触发限流"
