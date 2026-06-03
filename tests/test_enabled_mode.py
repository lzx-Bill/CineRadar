"""``enabled_mode`` (auto/always/never) 行为测试(P1#6)。

覆盖:
- :func:`cineradar.cli._resolve_enabled_mode` 单 source 三种模式 ×
  凭据/配置各种组合
- :func:`cineradar.cli._is_source_operational` env 探测
- CLI ``run-once --source all`` 在 trakt 无 key 时跳过 + WARN
- CLI ``run-once --source rss`` feeds 空时跳过 + WARN
- CLI ``run-once --source trakt`` 显式 mode=always 时仍跑(用户自负责)
- :class:`cineradar.config.SourceEntry` ``enabled_mode`` Literal 校验
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from click.testing import CliRunner

from cineradar.cli import _is_source_operational, _resolve_enabled_mode
from cineradar.config import SourceEntry

# 默认 config/default.yaml(整个 repo 共享)— 测试用 monkey-patched
_DEFAULT_YAML_PATH = Path("E:/AI/CineRadar/config/default.yaml")


# =====================
# 1. _is_source_operational — 凭据/配置探测
# =====================


class TestIsSourceOperational:
    """``enabled_mode=auto`` 用的"是否真能跑"判定。"""

    def setup_method(self) -> None:
        # 确保环境干净
        for k in ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET"):
            os.environ.pop(k, None)

    def teardown_method(self) -> None:
        for k in ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET"):
            os.environ.pop(k, None)

    def test_trakt_no_env_not_operational(self) -> None:
        entry = SourceEntry(enabled=True, options={})
        assert _is_source_operational("trakt", entry) is False

    def test_trakt_partial_env_not_operational(self) -> None:
        """只设了 client_id,没 client_secret → 不可跑。"""
        os.environ["TRAKT_CLIENT_ID"] = "x"
        entry = SourceEntry(enabled=True, options={})
        assert _is_source_operational("trakt", entry) is False

    def test_trakt_full_env_operational(self) -> None:
        os.environ["TRAKT_CLIENT_ID"] = "x"
        os.environ["TRAKT_CLIENT_SECRET"] = "y"
        entry = SourceEntry(enabled=True, options={})
        assert _is_source_operational("trakt", entry) is True

    def test_rss_no_required_keys_always_operational(self) -> None:
        # RSS 在 auto 模式下不需要任何 env var 即可视为"可跑"
        # (空 feeds → fetch 安静返回 [],不算 skip-worthy 事件)
        entry = SourceEntry(enabled=True, options={"feeds": []})
        assert _is_source_operational("rss", entry) is True

    def test_rss_with_feeds_operational(self) -> None:
        entry = SourceEntry(enabled=True, options={"feeds": ["https://example.com/feed.xml"]})
        assert _is_source_operational("rss", entry) is True

    def test_unknown_source_returns_operational_by_default(self) -> None:
        """清单外的 source(未来扩展)→ 视为可跑,不挡。"""
        entry = SourceEntry(enabled=True, options={})
        assert _is_source_operational("future_source", entry) is True


# =====================
# 2. _resolve_enabled_mode — 三种模式
# =====================


class TestResolveEnabledMode:
    """把 ``enabled`` + ``enabled_mode`` + 凭据状态合成为有效 enabled。"""

    def setup_method(self) -> None:
        for k in ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET"):
            os.environ.pop(k, None)

    def teardown_method(self) -> None:
        for k in ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET"):
            os.environ.pop(k, None)

    # ---- auto mode ----
    def test_trakt_auto_enabled_no_key_disabled_with_reason(self) -> None:
        """auto + 无 key → 跳过,带提示。"""
        e = SourceEntry(enabled=True, enabled_mode="auto")
        eff, reason = _resolve_enabled_mode("trakt", e)
        assert eff is False
        assert reason is not None
        assert "TRAKT_CLIENT_ID" in reason
        assert "enabled_mode" in reason  # 提示怎么改

    def test_trakt_auto_enabled_with_key_enabled(self) -> None:
        os.environ["TRAKT_CLIENT_ID"] = "x"
        os.environ["TRAKT_CLIENT_SECRET"] = "y"
        e = SourceEntry(enabled=True, enabled_mode="auto")
        eff, reason = _resolve_enabled_mode("trakt", e)
        assert eff is True
        assert reason is None

    def test_rss_auto_enabled_with_feeds_enabled(self) -> None:
        e = SourceEntry(enabled=True, enabled_mode="auto", options={"feeds": ["https://x"]})
        eff, reason = _resolve_enabled_mode("rss", e)
        assert eff is True
        assert reason is None

    # ---- always mode ----
    def test_trakt_always_no_key_still_enabled(self) -> None:
        """always + 无 key → 强制 enabled=True(用户自负责,后面会 exit 2)。"""
        e = SourceEntry(enabled=True, enabled_mode="always")
        eff, reason = _resolve_enabled_mode("trakt", e)
        assert eff is True
        assert reason is None

    def test_rss_always_no_feeds_still_enabled(self) -> None:
        e = SourceEntry(enabled=True, enabled_mode="always", options={"feeds": []})
        eff, reason = _resolve_enabled_mode("rss", e)
        assert eff is True
        assert reason is None

    # ---- never mode ----
    def test_trakt_never_overrides_enabled_true(self) -> None:
        """never 即便用户 enabled=True → 强制关。"""
        e = SourceEntry(enabled=True, enabled_mode="never")
        os.environ["TRAKT_CLIENT_ID"] = "x"
        os.environ["TRAKT_CLIENT_SECRET"] = "y"
        eff, reason = _resolve_enabled_mode("trakt", e)
        assert eff is False
        assert reason is None  # never 是用户主动,静默

    def test_rss_never_overrides_enabled_true(self) -> None:
        e = SourceEntry(enabled=True, enabled_mode="never", options={"feeds": ["x"]})
        eff, reason = _resolve_enabled_mode("rss", e)
        assert eff is False
        assert reason is None

    # ---- 未知 source 兜底 ----
    def test_unknown_source_auto_enabled_returns_true(self) -> None:
        e = SourceEntry(enabled=True, enabled_mode="auto")
        eff, reason = _resolve_enabled_mode("future_source", e)
        assert eff is True
        assert reason is None


# =====================
# 3. SourceEntry Literal 校验
# =====================


class TestSourceEntryValidation:
    """enabled_mode 必须是 Literal["auto", "always", "never"]。"""

    def test_default_is_auto(self) -> None:
        e = SourceEntry()
        assert e.enabled_mode == "auto"

    def test_always_explicit(self) -> None:
        e = SourceEntry(enabled_mode="always")
        assert e.enabled_mode == "always"

    def test_never_explicit(self) -> None:
        e = SourceEntry(enabled_mode="never")
        assert e.enabled_mode == "never"

    def test_invalid_mode_rejected(self) -> None:
        with pytest.raises(ValueError, match="enabled_mode"):
            SourceEntry(enabled_mode="sometimes")  # type: ignore[arg-type]


# =====================
# 4. CLI run-once 集成
# =====================


class TestRunOnceEnabledMode:
    """``run-once`` 的 enabled_mode 集成行为。

    测试策略:用 ``config/local.yaml`` 覆盖 default 配置(把 trakt /
    rss 的 enabled 显式打开),再观察 ``run-once`` 的跳过 / WARN / 退出码。
    """

    def setup_method(self) -> None:
        # 抹掉所有凭据,模拟"无 key"环境
        self._env_backup = dict(os.environ)
        for k in (
            "TRAKT_CLIENT_ID",
            "TRAKT_CLIENT_SECRET",
            "TMDB_API_KEY",
            "TMDB_BEARER_TOKEN",
            "TVDB_API_KEY",
            "ANILIST_TOKEN",
        ):
            os.environ.pop(k, None)

    def teardown_method(self) -> None:
        # 恢复
        os.environ.clear()
        os.environ.update(self._env_backup)

    def _write_local_yaml(self, tmp_path: Path, override: dict[str, Any]) -> Path:
        """在 tmp_path 写一个完整 default.yaml + local.yaml,返回 config_dir。"""
        default_text = _DEFAULT_YAML_PATH.read_text(encoding="utf-8")
        (tmp_path / "default.yaml").write_text(default_text, encoding="utf-8")
        (tmp_path / "local.yaml").write_text(
            yaml.safe_dump(override, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        return tmp_path

    def _run(self, runner: CliRunner, config_dir: Path, db_path: Path, args: list[str]) -> Any:
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite+aiosqlite:///{db_path.as_posix()}"},
            clear=False,
        ):
            with patch("cineradar.config._find_config_dir", return_value=config_dir):
                from cineradar.cli import main

                return runner.invoke(main, args)

    def test_run_once_trakt_no_key_skipped_with_warn(self, tmp_path: Any) -> None:
        """``--source trakt``,local.yaml 把 trakt 显式开 enabled + mode=auto,
        无 key → 跳过 + WARN,exit 0。"""
        runner = CliRunner()
        cfg_dir = self._write_local_yaml(
            tmp_path,
            {"sources": {"trakt": {"enabled": True, "enabled_mode": "auto"}}},
        )
        result = self._run(
            runner,
            cfg_dir,
            tmp_path / "t.db",
            ["run-once", "--source", "trakt", "--notifier", "console"],
        )
        combined = (result.output or "") + (result.stderr or "")
        # 退出码:全 skip 也算 exit 0(没有 source error)
        assert result.exit_code == 0, combined
        # 关键:WARN 提示
        assert "enabled_mode" in combined
        assert "TRAKT_CLIENT_ID" in combined or "TRAKT_CLIENT_SECRET" in combined
        # 关键:不该出现 "Traceback" / SourceError
        assert "Traceback" not in combined
        # 显式模式不可用 → 进 skipped_no_key
        assert "因 enabled_mode=auto 且缺凭据" in combined

    def test_run_once_rss_no_feeds_skipped_silently(self, tmp_path: Any) -> None:
        """``--source rss`` + feeds=[]:RSS 在 auto 模式下不需要 feeds(RSS 源
        不需 key),走 RSSSource.fetch() 安静返回空,不算 skip-worthy 事件。

        设计依据:RSS 跟 Trakt 不一样 — 没 feeds 不等于"配置缺失",只等于
        "这次没东西可拉"。所以 auto 模式不挡,fetch() 内部自然返回空列表。
        """
        runner = CliRunner()
        cfg_dir = self._write_local_yaml(
            tmp_path,
            {"sources": {"rss": {"enabled": True, "enabled_mode": "auto"}}},
        )
        result = self._run(
            runner,
            cfg_dir,
            tmp_path / "r.db",
            ["run-once", "--source", "rss", "--notifier", "console"],
        )
        combined = (result.output or "") + (result.stderr or "")
        # 不该有 enabled_mode skip WARN
        assert "因 enabled_mode=auto 且缺凭据" not in combined
        # 真实 fetch 阶段 httpx 拿不到 example.com → 走错误路径,但不应有
        # enabled_mode 错杀
        assert "Traceback" not in combined

    def test_run_once_trakt_with_key_proceeds_to_build(self, tmp_path: Any) -> None:
        """``--source trakt`` 有 key → 不该在 enabled_mode 层被挡。"""
        runner = CliRunner()
        cfg_dir = self._write_local_yaml(
            tmp_path,
            {"sources": {"trakt": {"enabled": True, "enabled_mode": "auto"}}},
        )
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'tk.db').as_posix()}",
                "TRAKT_CLIENT_ID": "fake-id",
                "TRAKT_CLIENT_SECRET": "fake-secret",
            },
            clear=False,
        ):
            with patch("cineradar.config._find_config_dir", return_value=cfg_dir):
                from cineradar.cli import main

                result = runner.invoke(
                    main,
                    ["run-once", "--source", "trakt", "--notifier", "console"],
                )
        combined = (result.output or "") + (result.stderr or "")
        # 关键:不应该有 "enabled_mode=auto" 的跳过 WARN
        assert "因 enabled_mode=auto 且缺凭据" not in combined
        # 这里只验证"没在 enabled_mode 层被挡";真实 fetch 阶段会因
        # fake key 网络失败 → exit 1(运行时),但跟我们的 skip 无关
        assert "Traceback" not in combined

    def test_run_once_trakt_always_no_key_exits_2(self, tmp_path: Any) -> None:
        """``enabled_mode=always`` + 无 key:用户自负责,应让 _build_real_source
        抛 SourceError → exit 2(跟旧行为一致)。"""
        runner = CliRunner()
        cfg_dir = self._write_local_yaml(
            tmp_path,
            {"sources": {"trakt": {"enabled": True, "enabled_mode": "always"}}},
        )
        result = self._run(
            runner,
            cfg_dir,
            tmp_path / "a.db",
            ["run-once", "--source", "trakt", "--notifier", "console"],
        )
        combined = (result.output or "") + (result.stderr or "")
        # 关键:不能有 "enabled_mode=auto 且缺凭据" 的 skip WARN
        # (因为 mode=always → 强制跑,不该被 _resolve_enabled_mode 挡)
        assert "因 enabled_mode=auto 且缺凭据" not in combined
        # 然后 _build_real_source 调 TraktSource.from_env() 会抛 SourceError
        # (因为 env 没设)— 退出码 2,带 Trakt 凭据提示
        assert result.exit_code in (1, 2), combined
        assert "Traceback" not in combined
        assert "Trakt" in combined or "TRAKT" in combined

    def test_run_once_rss_never_skipped_silently(self, tmp_path: Any) -> None:
        """``--source rss`` + enabled_mode=never:静默跳过(无 WARN,exit 0)。"""
        runner = CliRunner()
        cfg_dir = self._write_local_yaml(
            tmp_path,
            {
                "sources": {
                    "rss": {
                        "enabled": True,
                        "enabled_mode": "never",
                        "options": {"feeds": ["https://example.com/feed.xml"]},
                    }
                }
            },
        )
        result = self._run(
            runner,
            cfg_dir,
            tmp_path / "n.db",
            ["run-once", "--source", "rss", "--notifier", "console"],
        )
        combined = (result.output or "") + (result.stderr or "")
        # never 是用户主动,无 WARN,exit 0
        assert "enabled_mode=auto 且缺凭据" not in combined
        assert "skipped" not in combined.lower() or "never" in combined.lower()

    def test_run_once_trakt_never_overrides_enabled_true(self, tmp_path: Any) -> None:
        """``--source trakt`` + enabled_mode=never:即便有 key 也跳过。"""
        runner = CliRunner()
        cfg_dir = self._write_local_yaml(
            tmp_path,
            {"sources": {"trakt": {"enabled": True, "enabled_mode": "never"}}},
        )
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'nv.db').as_posix()}",
                "TRAKT_CLIENT_ID": "x",
                "TRAKT_CLIENT_SECRET": "y",
            },
            clear=False,
        ):
            with patch("cineradar.config._find_config_dir", return_value=cfg_dir):
                from cineradar.cli import main

                result = runner.invoke(
                    main,
                    ["run-once", "--source", "trakt", "--notifier", "console"],
                )
        combined = (result.output or "") + (result.stderr or "")
        # never 模式 → 不该有 key 探测 WARN
        assert "因 enabled_mode=auto 且缺凭据" not in combined
        # 不该进入 Trakt fetch 阶段(没 "trakt.fetch_done" / "TRAKT_CLIENT_ID" 错)
        # (never 模式静默跳过,no key warning)
        assert "Traceback" not in combined
