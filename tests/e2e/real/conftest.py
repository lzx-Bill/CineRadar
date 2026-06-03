"""CineRadar 真 e2e 测试共享 fixture(skip-mode 框架)。

设计目标
--------

1. **Skip-mode 框架** — 没有真实 API key / SMTP 配置时,所有真 e2e test
   都自动 ``pytest.skip()``;配上 key 后,同一份代码自动变成真 e2e 验证。
2. **零配置可跑** — 在没设任何 env 的开发机上,``pytest`` 默认会跳过
   这 4 个文件中的 test,exit code 0(不会因为没配 key 而 fail)。
3. **复用现有 fixture** — 直接 re-export ``tests/conftest.py`` 的
   ``in_memory_db``,不重复实现。

使用方式
--------

每个真 e2e test 用 ``skip_if_no_env`` 工厂 fixture 声明依赖:

.. code-block:: python

    def test_real_trakt(skip_if_no_env) -> None:
        skip_if_no_env("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET")
        # ... 真 API 调用 ...

如果对应 env 全部存在,fixture 静默通过;否则 ``pytest.skip(reason=...)``。
"""

from __future__ import annotations

import os

import pytest

# 复用父级 conftest 的 in_memory_db fixture(目录级 conftest 自动可见,
# 但这里显式 re-import,便于跨目录调用的可读性)。
# 注意:在 pytest 收集阶段,``tests/conftest.py`` 的 fixture 会被该子目录
# 下的所有 test 自动发现,不需要这里再次定义。我们这里只定义 skip-mode
# 相关 fixture,避免重复定义 in_memory_db 触发 fixture 覆盖警告。
__all__ = ["skip_if_no_env"]


@pytest.fixture
def skip_if_no_env() -> SkipIfNoEnv:
    """返回 :class:`SkipIfNoEnv` 工厂对象,test 通过它探测 env。

    返回值本身在 ``__call__`` 里实现 skip 逻辑,所以可以像函数一样调用。
    """
    return SkipIfNoEnv()


class SkipIfNoEnv:
    """``skip_if_no_env`` fixture 返回的工厂对象。

    设计原因:工厂比单一 fixture 更灵活,可以在一个 test 内多次调用
    不同的 env 组合(比如 Trakt 需要 2 个 key,SMTP 需要 5 个 key)。

    Examples
    --------
    >>> def test_x(skip_if_no_env):  # type: ignore[no-untyped-def]
    ...     skip_if_no_env("FOO")
    ...     # 若 FOO 存在则继续,否则 pytest.skip
    """

    def __call__(self, *names: str) -> None:
        """探测 ``os.environ`` 包含全部 ``names``;否则 pytest.skip。

        任意一个 env 缺失或为空字符串时,跳过后续代码。
        """
        missing: list[str] = [n for n in names if not os.environ.get(n, "").strip()]
        if missing:
            pytest.skip(
                f"skip real e2e: missing env {missing!r}"
                f"(设上即可激活真 e2e;详见 docs/operations/real-e2e.md)"
            )
        # 探测通过,test 继续执行(无返回值,这是普通方法不是 generator)

    @staticmethod
    def has(*names: str) -> bool:
        """不引发 skip,纯探测:全部 env 都存在且非空时返回 True。

        适合条件分支:test 内部根据是否有 key 走不同路径(例如跑真实
        API,或跑本地 mock)。
        """
        return all(os.environ.get(n, "").strip() for n in names)
