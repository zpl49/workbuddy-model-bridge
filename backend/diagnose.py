"""End-to-end self check: credentials -> model source -> real upstream call."""
import asyncio

from . import translate, upstream
from .credentials import load_api_key, mask_key
from .models import upstream_catalogue


def _result(checks: list[dict]) -> dict:
    if any(c["status"] == "error" for c in checks):
        overall, summary = "error", "未就绪"
    elif any(c["status"] == "warn" for c in checks):
        overall, summary = "warn", "可用，有警告"
    else:
        overall, summary = "ok", "就绪"
    return {"overall": overall, "summary": summary, "checks": checks}


def _probe(model: str, timeout: int = 60) -> tuple[dict, dict, float]:
    payload = {
        "model": model, "stream": True,
        "messages": [{"role": "user", "content": "只回复两个字：正常"}],
        "reasoning_effort": "low", "max_tokens": 256,
    }
    stream = upstream.open_stream(payload, timeout=timeout)
    agg = translate.aggregate_chat(stream)
    usage, credit, _ = translate.usage_from_upstream(agg.get("usage_raw"))
    return agg, usage, credit


async def run_diagnose(models: list[dict]) -> dict:
    checks: list[dict] = []

    def add(status: str, name: str, detail: str) -> None:
        checks.append({"status": status, "name": name, "detail": detail})

    key, source = load_api_key()
    if not key:
        add("error", "API Key", "未配置")
        return _result(checks)
    add("ok", "API Key", f"{mask_key(key)} · {source}")

    cat = upstream_catalogue()
    catalogue = cat["models"]
    if catalogue:
        src = {"account": "WorkBuddy 账号", "account-cache": "账号缓存",
               "product.json": "product.json 回退"}.get(cat["source"], cat["source"])
        add("ok", "模型源", f"{len(catalogue)} 个模型 · {src}")
    else:
        add("warn", "模型源", "模型目录不可用（不影响手动配置的模型）")

    if not models:
        add("error", "当前模型", "未配置暴露模型")
        return _result(checks)

    current = models[0]
    real_model = current.get("real_model") or current.get("id")
    add("ok", "当前模型", f"{current['id']} → {real_model}")

    try:
        agg, usage, credit = await asyncio.to_thread(_probe, real_model)
        text = (agg.get("text") or "").strip()
        if text or agg.get("tool_calls"):
            add("ok", f"调用 {current['id']}",
                f"{usage['input_tokens']}→{usage['output_tokens']} tokens · "
                f"{credit:g} credits · {text[:24]}")
        else:
            add("error", f"调用 {current['id']}",
                f"空响应 (finish={agg.get('finish_reason') or 'none'})")
    except upstream.UpstreamError as exc:
        msg = exc.message
        if exc.status == 429:
            msg = f"限流 429 · 可换其他模型 · {msg[:160]}"
        add("error", f"调用 {current['id']}", msg[:300])
    except Exception as exc:
        add("error", f"调用 {current['id']}", str(exc)[:300])

    return _result(checks)
