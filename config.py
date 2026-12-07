"""配置：全部来自环境变量，集中在这里解析和校验。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit


class ConfigError(Exception):
    """配置不合法。消息直接给用户看，要写清楚改哪一项。"""


@dataclass(frozen=True)
class LlmConfig:
    base_url: str  # 形如 https://host/v1，请求发往 <base_url>/chat/completions
    api_key: str
    model: str
    timeout: float = 30.0


@dataclass(frozen=True)
class Config:
    token: str                 # NapCat 上报用的令牌
    groups: frozenset[str]     # 群白名单
    host: str
    port: int
    db: str
    web_token: str             # 网页/日历用的令牌；空则自动生成并存进库
    window_minutes: int        # 摘要窗口：最早一条待处理消息等够这么久再批量处理
    poll_seconds: int          # 调度线程多久看一次
    llm: LlmConfig | None      # None 表示只用规则
    qq_enabled: bool = True   # 可显式关闭 QQ，只使用其他来源


def _int(env: Mapping[str, str], key: str, default: int, minimum: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{key} 必须是整数，当前是 {raw!r}。") from None
    if value < minimum:
        raise ConfigError(f"{key} 不能小于 {minimum}，当前是 {value}。")
    return value


def _llm(env: Mapping[str, str]) -> LlmConfig | None:
    names = ("BASE_URL", "API_KEY", "MODEL")
    base, key, model = (env.get(f"NOTICEHUB_LLM_{n}", "").strip() for n in names)
    if not (base or key or model):
        return None
    if not (base and key and model):
        raise ConfigError(
            "大模型要同时设置 NOTICEHUB_LLM_BASE_URL、NOTICEHUB_LLM_API_KEY、NOTICEHUB_LLM_MODEL，"
            "现在只设置了其中一部分。不想用大模型就把三项都删掉。"
        )
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(f"NOTICEHUB_LLM_BASE_URL 要是 http(s):// 开头的完整地址，当前是 {base!r}。")
    return LlmConfig(base.rstrip("/"), key, model, float(_int(env, "NOTICEHUB_LLM_TIMEOUT", 30, 5)))


def from_env(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    qq_enabled = env.get('NOTICEHUB_QQ_ENABLED', '1').strip()
    if qq_enabled not in ('0', '1'):
        raise ConfigError('NOTICEHUB_QQ_ENABLED 只能为 0 或 1。')
    return Config(
        token=env.get("NOTICEHUB_TOKEN", "").strip(),
        groups=frozenset(g.strip() for g in env.get("NOTICEHUB_GROUPS", "").split(",") if g.strip()),
        host=env.get("NOTICEHUB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=_int(env, "NOTICEHUB_PORT", 9765, 1),
        db=env.get("NOTICEHUB_DB", "data/noticehub.sqlite3").strip() or "data/noticehub.sqlite3",
        web_token=env.get("NOTICEHUB_WEB_TOKEN", "").strip(),
        window_minutes=_int(env, "NOTICEHUB_WINDOW_MINUTES", 10, 1),
        poll_seconds=_int(env, "NOTICEHUB_POLL_SECONDS", 20, 1),
        llm=_llm(env),
        qq_enabled=qq_enabled == '1',
    )


def resolve_llm(saved: Mapping[str, Any] | None, env_cfg: LlmConfig | None) -> LlmConfig | None:
    """网页保存过的设置优先；从没在网页保存过才用环境变量。saved.enabled=False 表示明确关掉大模型。

    网页里密钥留空时库里存的是空串，这时沿用环境变量里的密钥，密钥不会被复制进数据库。
    """
    if saved is None:
        return env_cfg
    if not saved.get("enabled"):
        return None
    key = str(saved.get("api_key") or "") or (env_cfg.api_key if env_cfg else "")
    return LlmConfig(str(saved["base_url"]), key, str(saved["model"]), float(saved.get("timeout") or 30))


def llm_from_store(store: Any, env_llm: LlmConfig | None) -> LlmConfig | None:
    """每个窗口判定前调用：网页保存过就用网页的，否则用环境变量的。改完设置下一轮就生效，不用重启。"""
    return resolve_llm(store.get_llm_settings(), env_llm)


def check_llm_settings(form: Mapping[str, Any], saved_key: str, env_key: str = "") -> dict[str, Any]:
    """网页提交的大模型设置 → 待保存的字典。不合法抛 ConfigError，文案直接给用户看。

    api_key 留空时保存的是 saved_key（库里已有的网页密钥，可能是空串），不写入环境变量里的密钥；
    只有 saved_key 和 env_key 都没有时才报错。关闭时不校验地址、模型和密钥，方便以后再开。
    """
    enabled = form.get("enabled") is True
    base = str(form.get("base_url") or "").strip().rstrip("/")
    model = str(form.get("model") or "").strip()
    key = str(form.get("api_key") or "").strip() or saved_key
    try:
        timeout = int(form.get("timeout") or 30)
    except (TypeError, ValueError):
        raise ConfigError("超时秒数必须是整数。") from None
    if not 5 <= timeout <= 300:
        raise ConfigError("超时秒数要在 5 到 300 之间。")
    if enabled:
        parts = urlsplit(base)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ConfigError("接口地址要是 http(s):// 开头的完整地址，例如 https://host/v1。")
        if not model:
            raise ConfigError("请填写模型名。")
        if not (key or env_key):
            raise ConfigError("请填写 API Key。")
    return {"enabled": enabled, "base_url": base, "model": model, "timeout": timeout, "api_key": key}


def require_run(cfg: Config) -> None:
    """`run` 的启动条件：没有令牌或白名单就拒绝启动，不降级成「收所有群」。"""
    if cfg.qq_enabled and not cfg.token:
        raise ConfigError("缺少 NOTICEHUB_TOKEN：接收端不设令牌不启动。")
    if cfg.qq_enabled and not cfg.groups:
        raise ConfigError("缺少 NOTICEHUB_GROUPS：群白名单为空时不收任何群，请填群号（逗号分隔）。")
    if cfg.qq_enabled and cfg.web_token and cfg.web_token == cfg.token:
        raise ConfigError("NOTICEHUB_WEB_TOKEN 不能和 NOTICEHUB_TOKEN 相同：网页/日历地址会带着它，不该是上报令牌。")
