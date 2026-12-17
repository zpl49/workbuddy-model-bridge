"""End-to-end self check: CLI -> credentials -> model source -> real call."""
import os
import shutil

from .cli import RateLimitError, call_codebuddy, ensure_node_in_path
from .config import CLI_BIN
from .credentials import load_api_key, mask_key
from .models import product_config_path, upstream_models


def _result(checks: list[dict]) -> dict:
    if any(c["status"] == "error" for c in checks):
        overall, summary = "error", "未就绪"
    elif any(c["status"] == "warn" for c in checks):
        overall, summary = "warn", "可用，有警告"
    else:
        overall, summary = "ok", "就绪"
    return {"overall": overall, "summary": summary, "checks": checks}


async def run_diagnose(models: list[dict]) -> dict:
    checks: list[dict] = []

    def add(status: str, name: str, detail: str) -> None:
        checks.append({"status": status, "name": name, "detail": detail})

    cli_ok = os.path.exists(CLI_BIN)
    add("ok" if cli_ok else "error", "CLI", CLI_BIN if cli_ok else "CLI not found")

    probe_env = ensure_node_in_path(dict(os.environ))
    node = shutil.which("node", path=probe_env.get("PATH", ""))
    add("ok" if node else "error", "Node", node or "node not in PATH")

    key, source = load_api_key()
    if not key:
        add("error", "API Key", "未配置")
        return _result(checks)
    add("ok", "API Key", f"{mask_key(key)} · {source}")

    upstream = upstream_models()
    if upstream:
        src = "product.json" if product_config_path() else "other"
        add("ok", "模型源", f"{len(upstream)} 个模型 · {src}")
    else:
        add("error", "模型源", "product.json 不可读")

    if not models:
        add("error", "当前模型", "未配置暴露模型")
        return _result(checks)

    current = models[0]
    real_model = current.get("real_model") or None
    add("ok", "当前模型", f"{current['id']} · CLI --model: {real_model or '默认'}")

    try:
        text, usage, meta = await call_codebuddy(
            prompt="只回复两个字：正常", model=real_model, effort="low",
            timeout=90, retries=0,
        )
        if text and meta.get("subtype", "success") == "success":
            add("ok", f"调用 {current['id']}",
                f"{usage['output_tokens']} tokens · {meta.get('duration_ms', 0)}ms · {text.strip()[:20]}")
        else:
            add("error", f"调用 {current['id']}", f"异常结果: {meta}")
    except Exception as exc:
        msg = str(exc)
        if isinstance(exc, RateLimitError) or "429" in msg or "频率限制" in msg:
            msg = f"限流 429 · 可换其他模型 · {msg[:140]}"
        add("error", f"调用 {current['id']}", msg[:300])

    return _result(checks)
