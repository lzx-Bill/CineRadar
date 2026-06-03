"""CineRadar e2e-mock-notifiers:对每个 notifier 调 test_send() 验证代码路径,
*不* 真发请求。

任务背景
--------
本次 e2e 跑在 env 全空的机器上,所有数据源/通知渠道 key 都 not set。
脚本目的:对每个 notifier *实际调用* ``test_send()`` 验证代码路径可执行,
但通过 **monkey-patch 底层 transport(httpx / aiosmtplib)** 让网络调用变 no-op,
*绝不* 真发请求。

行为
----
1. 触发所有 notifier 模块导入(走 ``cineradar.notifiers`` 的 ``__init__``)。
2. 对每个 notifier:
   a. 设置 *假* 凭据(``TEST_*`` 前缀,只为了过 constructor)
   b. 尝试 ``NotifClass()`` 构造(只读 env)
   c. monkey-patch httpx / aiosmtplib 让 ``test_send()`` 内的网络调用全部
      返回 mock 成功(或不报错)
   d. 实际 *调用* ``await instance.test_send()`` — 验证:
      - constructor 不抛
      - test_send 路径完整跑通
      - 返回 ``True``(因为我们的 mock transport 总是成功)
   e. 报告 pass / fail
3. 退出码:0 = 所有 notifier 跑完 test_send(代码路径验证通过)
            1 = 脚本自身异常

注意
----
- 假凭据是 ``TEST_`` 前缀(无副作用),不用真值
- httpx / aiosmtplib 的 patch 严格只在这脚本的 asyncio.run() 内有效
- console notifier 没有 test_send(无外部传输),用 ``send()`` 替代验证路径
- *不* 写 .env / 不动业务代码

跑法
----
$env:PYTHONPATH = "E:\\AI\\CineRadar\\src"
$env:E2E_PROBE_LOG = "<path-to-log>"  # 可选,UTF-8 transcript
& "E:\\AI\\CineRadar\\.venv\\Scripts\\python.exe" \\
    E:\\AI\\CineRadar\\scripts\\e2e-mock-notifiers.py
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

THIS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = THIS_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


# ============================================================
# Module-level dual sink (stdout + optional UTF-8 log file)
# ============================================================

_log_fh = None  # set in main() if E2E_PROBE_LOG is set


def _emit(s: str = "") -> None:
    print(s)
    if _log_fh is not None:
        with contextlib.suppress(Exception):
            _log_fh.write(s + "\n")


# ============================================================
# Helpers
# ============================================================


def _redact(value: str | None, keep: int = 4) -> str:
    """脱敏:只留前 N 个字符,后面用 ``***`` 替代。空值/None → ``<empty>``。"""
    if value is None or value == "":
        return "<empty>"
    if len(value) <= keep:
        return "***"
    return value[:keep] + "***(" + str(len(value)) + " chars)"


@dataclass
class ProbeResult:
    name: str
    component: str  # "notifier" | "source"
    status: str  # "pass" | "missing-keys" | "fail" | "ready" | "error"
    detail: str
    config_view: dict[str, Any]


def _print_section(title: str) -> None:
    _emit()
    _emit("=" * 72)
    _emit(f" {title}")
    _emit("=" * 72)


def _print_result(r: ProbeResult) -> None:
    badge = {
        "pass": "[PASS   ]",
        "ready": "[PASS   ]",
        "missing-keys": "[NO-KEY ]",
        "fail": "[FAIL   ]",
        "error": "[ERROR  ]",
    }.get(r.status, "[?]")
    _emit(f"{badge} {r.component:8s} {r.name:14s} {r.detail}")
    if r.config_view:
        for k, v in r.config_view.items():
            _emit(f"           - {k:18s} = {v}")


# ============================================================
# Fake env injection (TEST_* 前缀,跟真凭据隔开)
# ============================================================


# 这些值是 *假* 的(只为了让 constructor 通过),不会被 patch 后的
# transport 真发出去。TEST_TELEGRAM_BOT_TOKEN 显然不是合法 token,
# 但我们 patch 了 httpx,so 永远到不了 Telegram 服务器。
_FAKE_ENV: dict[str, str] = {
    # Telegram
    "TELEGRAM_BOT_TOKEN": "TEST_TG_TOKEN_NOT_REAL",
    "TELEGRAM_CHAT_ID": "123456789",
    # Feishu
    "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/TEST_HOOK_NOT_REAL",
    "FEISHU_WEBHOOK_SECRET": "TEST_FEISHU_SECRET",
    # SMTP
    "SMTP_HOST": "smtp.test.invalid",
    "SMTP_PORT": "587",
    "SMTP_USERNAME": "test_user",
    "SMTP_PASSWORD": "test_password",
    "SMTP_FROM": "test_from@test.invalid",
    "SMTP_TO": "test_to@test.invalid",
}


def _inject_fake_env() -> None:
    for k, v in _FAKE_ENV.items():
        os.environ[k] = v


def _restore_env(saved: dict[str, str | None]) -> None:
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


# ============================================================
# Transport patches — 把 httpx / aiosmtplib 的"发送"动作全 mock 掉
# ============================================================


def _patch_httpx_for_test_send() -> list[Any]:
    """patch httpx.AsyncClient.post / .get,让它返回 mock 200/ok 响应。

    Telegram + Feishu 都用 httpx,一个 patch 覆盖两个。
    """
    # 模拟一个 httpx.Response,带 .status_code / .headers / .text / .json()
    def _make_response(payload: dict[str, Any], status: int = 200) -> MagicMock:
        resp = MagicMock()
        resp.status_code = status
        resp.headers = {}
        resp.text = '{"ok": true}'  # Telegram 风格
        resp.json.return_value = payload
        resp.request = MagicMock()
        return resp

    # Telegram 期望 {"ok": true, "result": {...}}
    telegram_payload = {"ok": True, "result": {"message_id": 0, "date": 0, "chat": {"id": 0}, "text": "mocked"}}
    # Feishu 期望 {"StatusCode": 0, "msg": "success"}
    feishu_payload = {"StatusCode": 0, "msg": "success", "data": {}}

    async def _mock_post(self, url, *args, **kwargs):  # noqa: ANN001, ANN001
        # 根据 URL 特征决定返回 Telegram 还是 Feishu payload
        if "api.telegram.org" in url:
            return _make_response(telegram_payload)
        if "feishu.cn" in url or "larksuite.com" in url:
            return _make_response(feishu_payload)
        return _make_response(feishu_payload)

    patcher = patch("httpx.AsyncClient.post", new=_mock_post)
    patcher.start()
    return [patcher]


def _patch_aiosmtplib_for_test_send() -> list[Any]:
    """patch aiosmtplib.SMTP 整个 context manager + send_message,让它 no-op。"""
    smtp_mock = MagicMock()
    smtp_mock.__aenter__ = AsyncMock(return_value=smtp_mock)
    smtp_mock.__aexit__ = AsyncMock(return_value=None)
    smtp_mock.send_message = AsyncMock(return_value=None)
    smtp_mock.login = AsyncMock(return_value=None)
    smtp_mock.connect = AsyncMock(return_value=None)
    smtp_mock.starttls = AsyncMock(return_value=None)

    smtp_class_mock = MagicMock(return_value=smtp_mock)
    # aiosmtplib.SMTP 是 *class*,实例化时 cls(...) → smtp_class_mock(...)
    smtp_class_patcher = patch("aiosmtplib.SMTP", new=smtp_class_mock)
    smtp_class_patcher.start()
    return [smtp_class_patcher]


# ============================================================
# Notifier test_send() 验证
# ============================================================


async def _run_test_send(notifier_name: str, instance: Any) -> tuple[str, str]:
    """实际调 test_send()(或 console 的 send 替代),返回 (status, detail)。"""
    if notifier_name == "console":
        # ConsoleNotifier 没有 test_send(无外部依赖),用 send() 验证
        # 构造一个 fake Content,然后调 send()
        from cineradar.db_models import Content
        fake_content = Content(
            id=999, source="test", external_id="test", type="movie",
            title="(mock) Test Content", original_title="(mock) Test",
            year=2025, overview="This is a mocked Content for console dry-run.",
            vote_average=9.9, release_date="2025-12-31",
        )
        ok = await instance.send(fake_content)
        return ("pass" if ok else "fail", "console send() with fake Content (no test_send method)")
    if notifier_name == "telegram":
        ok = await instance.test_send()
        return ("pass" if ok else "fail", "telegram test_send() with patched httpx")
    if notifier_name == "feishu":
        ok = await instance.test_send()
        return ("pass" if ok else "fail", "feishu test_send() with patched httpx")
    if notifier_name == "email":
        ok = await instance.test_send()
        return ("pass" if ok else "fail", "email test_send() with patched aiosmtplib")
    return ("error", f"unknown notifier in test_send loop: {notifier_name}")


def probe_notifiers_test_send() -> list[ProbeResult]:
    """对每个 notifier *实际调* test_send(),patch 掉网络层。"""
    # 触发 import(等价 CLI 的 import 链)
    from cineradar.notifiers import (  # noqa: F401
        console as _console,
    )
    from cineradar.notifiers.base import get_notifier, list_notifiers

    out: list[ProbeResult] = []
    for name in list_notifiers():
        try:
            cls = get_notifier(name)
        except Exception as e:  # noqa: BLE001
            out.append(ProbeResult(
                name=name, component="notifier",
                status="error", detail=f"lookup failed: {e}",
                config_view={},
            ))
            continue

        # 注入假 env(只用 TEST_ 前缀的假值)
        saved: dict[str, str | None] = {}
        for k in _FAKE_ENV:
            saved[k] = os.environ.get(k)
        _inject_fake_env()

        try:
            try:
                instance = cls()
            except Exception as e:  # noqa: BLE001
                out.append(ProbeResult(
                    name=name, component="notifier",
                    status="missing-keys",
                    detail=f"constructor raised: {str(e).splitlines()[0][:200]}",
                    config_view={},
                ))
                continue
            # 构造成功 — 记下 config 视图
            view: dict[str, Any] = {}
            if name == "telegram":
                view["bot_token"] = _redact(getattr(instance, "bot_token", None))
                view["chat_ids"] = getattr(instance, "chat_ids", [])
                view["parse_mode"] = getattr(instance, "parse_mode", None)
            elif name == "feishu":
                urls = getattr(instance, "webhook_urls", []) or []
                view["webhook_urls"] = [_redact(u, keep=24) for u in urls]
                view["secret"] = _redact(getattr(instance, "secret", None))
            elif name == "email":
                view["host"] = getattr(instance, "host", None)
                view["port"] = getattr(instance, "port", None)
                view["from_addr"] = getattr(instance, "from_addr", None)
                view["to_addrs"] = getattr(instance, "to_addrs", [])
            elif name == "console":
                view["stdout_encoding"] = "utf-8 (best-effort)"
                view["external_deps"] = "<none>"

            # 装上 transport patch,然后实际调 test_send()
            patchers: list[Any] = []
            try:
                if name in ("telegram", "feishu"):
                    patchers.extend(_patch_httpx_for_test_send())
                elif name == "email":
                    patchers.extend(_patch_aiosmtplib_for_test_send())
                # console 不需要 patch(纯本地 print)

                status, detail = asyncio.run(_run_test_send(name, instance))
            finally:
                for p in patchers:
                    p.stop()

            out.append(ProbeResult(
                name=name, component="notifier",
                status=status, detail=detail,
                config_view=view,
            ))
        finally:
            _restore_env(saved)

    return out


# ============================================================
# Notifier constructor dry-run (在无任何 env 状态下的行为)
# ============================================================


def probe_notifier_constructors_no_env() -> list[ProbeResult]:
    """不注入假 env,直接看 constructor 在 env-empty 下的行为。

    这是 *真* "missing-keys" 检查 — 跟 ``probe_notifiers_test_send`` 互为补充:
    后者证明"代码路径可跑",前者证明"无 key 时确实会抛 NotifierError"。
    """
    from cineradar.notifiers import (  # noqa: F401
        console as _console,
    )
    from cineradar.notifiers.base import get_notifier, list_notifiers

    out: list[ProbeResult] = []
    for name in list_notifiers():
        # 确保 env 里 *没* 跟该 notifier 相关的真凭据
        keys_to_check = {
            "telegram": ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"],
            "feishu": ["FEISHU_WEBHOOK_URL"],
            "email": ["SMTP_HOST", "SMTP_FROM", "SMTP_TO"],
            "console": [],
        }.get(name, [])
        env_actually_set = [
            k for k in keys_to_check
            if os.environ.get(k) and not os.environ.get(k, "").startswith("TEST_")
        ]
        if env_actually_set:
            out.append(ProbeResult(
                name=name, component="notifier",
                status="ready",
                detail=f"real env keys present: {env_actually_set}",
                config_view={},
            ))
            continue

        try:
            cls = get_notifier(name)
            cls()  # 期望抛 NotifierError(无 key)
            # 如果没抛 — 说明这个 notifier 不需要 key(只有 console)
            out.append(ProbeResult(
                name=name, component="notifier",
                status="ready",
                detail="constructor ok (no env required)",
                config_view={},
            ))
        except Exception as e:  # noqa: BLE001
            out.append(ProbeResult(
                name=name, component="notifier",
                status="missing-keys",
                detail=f"constructor raised (no env): {str(e).splitlines()[0][:200]}",
                config_view={},
            ))
    return out


# ============================================================
# Source dry-run (跟之前一样,from_env 构造探活)
# ============================================================


def probe_sources() -> list[ProbeResult]:
    """对每个数据源做 ``from_env()`` 构造 dry-run。

    AniList / RSS 不需要 key;TMDB / TVDB / Trakt 缺 key → SourceError;
    *_fixture 类用本地 JSON,期望构造成功。
    """
    from cineradar import pipeline as _pipeline  # noqa: F401
    from cineradar.sources import (  # noqa: F401
        anilist as _a,
    )
    from cineradar.sources.base import list_sources

    out: list[ProbeResult] = []
    for name in list_sources():
        try:
            if name == "tmdb":
                from cineradar.sources.tmdb import TMDBMovieSource
                inst = TMDBMovieSource.from_env()
            elif name == "tvdb":
                from cineradar.sources.tvdb import TVDBShowSource
                inst = TVDBShowSource.from_env()
            elif name == "anilist":
                from cineradar.sources.anilist import AniListAnimeSource
                inst = AniListAnimeSource.from_env()
            elif name == "trakt":
                from cineradar.sources.trakt import TraktSource
                inst = TraktSource.from_env()
            elif name == "rss":
                from cineradar.sources.rss import RSSSource
                inst = RSSSource()
            elif name.endswith("_fixture"):
                from cineradar.sources.base import get_source
                cls = get_source(name)
                inst = cls()
            else:
                out.append(ProbeResult(
                    name=name, component="source", status="error",
                    detail="unknown source in probe script",
                    config_view={},
                ))
                continue
        except Exception as e:  # noqa: BLE001
            out.append(ProbeResult(
                name=name, component="source", status="missing-keys",
                detail=str(e).splitlines()[0][:200],
                config_view={},
            ))
            continue
        view: dict[str, Any] = {"class": type(inst).__name__}
        if name == "tmdb":
            client = getattr(inst, "client", None)
            view["has_bearer"] = bool(getattr(client, "bearer_token", None))
            view["has_api_key"] = bool(getattr(client, "api_key", None))
            view["note"] = "anon fetches disabled (key/bearer required)"
        elif name == "tvdb":
            view["api_key_present"] = bool(os.environ.get("TVDB_API_KEY"))
            view["pin_present"] = bool(os.environ.get("TVDB_PIN"))
            view["note"] = "needs Patron subscription"
        elif name == "anilist":
            view["token_present"] = bool(os.environ.get("ANILIST_TOKEN"))
            view["note"] = "anon-OK (30 req/min) — would actually hit graphql.anilist.co"
        elif name == "trakt":
            view["client_id_present"] = bool(os.environ.get("TRAKT_CLIENT_ID"))
            view["client_secret_present"] = bool(os.environ.get("TRAKT_CLIENT_SECRET"))
            view["note"] = "OAuth2 client-credentials — would actually hit api.trakt.tv"
        elif name == "rss":
            view["feeds_configured"] = 0
            view["note"] = "no feeds in config → 0 fetch (silent no-op)"
        elif name.endswith("_fixture"):
            view["mode"] = "mock (local JSON fixture)"
            view["note"] = "no env required, returns canned data"
        out.append(ProbeResult(
            name=name, component="source",
            status="ready", detail="config loaded",
            config_view=view,
        ))
    return out


# ============================================================
# Main
# ============================================================


def main() -> int:
    global _log_fh
    log_path = os.environ.get("E2E_PROBE_LOG")

    if log_path is not None:
        _log_fh = open(log_path, "w", encoding="utf-8")  # noqa: SIM115  长生命周期 handle,with 会立即关
    try:
        return _main_body(log_path)
    finally:
        if _log_fh is not None:
            _log_fh.close()


def _main_body(log_path: str | None) -> int:
    _emit("CineRadar env dry-run probe (v2 — actually calls test_send)")
    _emit(f"  python     = {sys.executable}")
    _emit(f"  cwd        = {os.getcwd()}")

    # 当前真 env 状态
    related_prefixes = (
        "TMDB_", "TVDB_", "ANILIST_", "TRAKT_", "BANGUMI_",
        "TELEGRAM_", "FEISHU_", "DISCORD_", "SMTP_",
    )
    real_cine_keys = sorted(
        k for k in os.environ
        if any(k.startswith(p) for p in related_prefixes)
        and not k.startswith("TEST_")  # 排除脚本自己注入的假值
        and os.environ.get(k)
    )
    _emit(f"  real-cine-env-keys = {real_cine_keys if real_cine_keys else '<none>'}")

    # ---- Notifier constructor(无 env)----
    noresults = probe_notifier_constructors_no_env()
    _print_section("Notifier constructor dry-run (env-empty, 只读 env)")
    for r in noresults:
        _print_result(r)

    # ---- Notifier test_send(注入 TEST_ 假 env + patch transport)----
    tsresults = probe_notifiers_test_send()
    _print_section("Notifier test_send() (注入 TEST_ 假 env + 拦截网络层)")
    for r in tsresults:
        _print_result(r)

    # ---- Source from_env()----
    sresults = probe_sources()
    _print_section("Source dry-run (from_env() 构造,不发请求)")
    for r in sresults:
        _print_result(r)

    # ---- Summary ----
    _print_section("Summary")
    ts_pass = sum(1 for r in tsresults if r.status == "pass")
    _emit(f"  notifier test_send() : {ts_pass} pass / {len(tsresults) - ts_pass} fail ({len(tsresults)} total)")
    s_ok = sum(1 for r in sresults if r.status == "ready")
    s_no = sum(1 for r in sresults if r.status == "missing-keys")
    _emit(f"  sources              : {s_ok} ready / {s_no} missing-keys / {len(sresults)} total")
    _emit()
    _emit("  test_send() — 注入假凭据 + 拦截 httpx/aiosmtplib,网络请求不会发出。")
    _emit("  console 没有 test_send(无外部传输),用 send() 替代验证打印路径。")
    _emit("  AniList 是唯一可匿名真跑的 source,其他 4 source 走 fixture。")

    if log_path is not None:
        _emit(f"\n[log] UTF-8 transcript written to: {log_path}")

    # 退出码:全部 notifier test_send pass → 0
    if ts_pass == len(tsresults) and len(tsresults) > 0:
        return 0
    return 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        rc = 1
    sys.exit(rc)
