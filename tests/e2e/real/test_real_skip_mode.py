"""真 e2e skip-mode 行为验证。

确保 skip-mode 框架本身在没 key 时正确 ``pytest.skip``(exit code 0),
而不是 fail。

- 单元层面:``SkipIfNoEnv`` 工厂在 env 缺失时抛 ``Skipped`` 异常
- 集成层面:``pytest -m real`` 在无 env 时全部 SKIPPED,exit code 0
"""

from __future__ import annotations

import pytest

from .conftest import SkipIfNoEnv

pytestmark = pytest.mark.real


def test_skip_mode_no_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """没设 env 时,``SkipIfNoEnv().has(...)`` 返回 False。

    ``has`` 是纯探测版,不抛 skip。配套的 ``__call__`` 才会抛 skip。
    """
    # 显式清空所有可能的 env(防止本地开发机意外设过)
    for key in ("FOO", "BAR", "BAZ"):
        monkeypatch.delenv(key, raising=False)

    assert SkipIfNoEnv.has("FOO") is False
    assert SkipIfNoEnv.has("FOO", "BAR") is False
    # 部分存在:仍然 False
    monkeypatch.setenv("FOO", "x")
    assert SkipIfNoEnv.has("FOO", "BAR") is False
    # 空字符串:也算缺失
    monkeypatch.setenv("BAR", "   ")
    assert SkipIfNoEnv.has("FOO", "BAR") is False
    # 全部非空:True
    monkeypatch.setenv("BAR", "y")
    assert SkipIfNoEnv.has("FOO", "BAR") is True


def test_skip_mode_raises_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """没设 env 时,``SkipIfNoEnv()(...)`` 抛 ``Skipped`` 异常。

    这是 pytest 内部识别为"跳过"而非"失败"的依据。
    """
    for key in ("FOO",):
        monkeypatch.delenv(key, raising=False)

    factory = SkipIfNoEnv()
    with pytest.raises(pytest.skip.Exception):  # type: ignore[attr-defined]
        factory("FOO")
    # 全部都缺时,错误信息应包含变量名
    with pytest.raises(pytest.skip.Exception) as exc_info:  # type: ignore[attr-defined]
        factory("FOO", "BAR")
    assert "FOO" in str(exc_info.value)
    assert "BAR" in str(exc_info.value)


def test_skip_mode_passes_when_env_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """env 配齐时,``SkipIfNoEnv()(...)`` 不抛任何异常,test 继续跑。"""
    monkeypatch.setenv("FOO", "x")
    monkeypatch.setenv("BAR", "y")
    factory = SkipIfNoEnv()
    # 不应抛 Skip
    factory("FOO", "BAR")
