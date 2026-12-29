"""
`promptcore/scripts/check_providers.py`
Verifies configured provider API keys via `GET /models`, benchmarks total latency (p50/p95)
on 10 / 50 / 150-word inputs, writes `benchmark_results.md`, and prints a recommended routing chain.
"""

from __future__ import annotations

import statistics
import time
from pathlib import Path
from typing import Any

from promptcore.config import CoreSettings
from promptcore.llm.net import ConnectionManager
from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.llm.providers import PRESETS
from promptcore.prompts.builder import build_system_prompt, build_user_message
from promptcore.prompts.schemas import StructuredPrompt, extract_json_object
from promptcore.secrets import get as get_secret
from promptcore.secrets import redact_key

BENCH_INPUTS: dict[str, str] = {
    "10w": "pls fix teh connection timeout bug in ⟦0⟧ right now",
    "50w": (
        "we need to refactor the authentication middleware in ⟦0⟧ because right now "
        "it queries sqlite wait actually postgres on every single request instead of caching "
        "the verified JWT session in redis for five minutes and returning a 401 status code "
        "whenever the bearer token is expired or malformed"
    ),
    "150w": (
        "can you help me design a background worker service in python using fastapi and asyncio "
        "that reads pending webhook events from ⟦0⟧ and dispatches them over HTTP/2 with httpx. "
        "First we should make sure each webhook payload is validated with pydantic before sending. "
        "Second if the remote endpoint returns a 429 rate limit or a 503 server error we need "
        "exponential backoff with jitter up to five retries while respecting the retry after header. "
        "Third if a delivery still fails after five attempts move the record into a dead letter queue "
        "table in postgres and log a structured warning without leaking any secret headers. "
        "Finally expose a lightweight healthcheck endpoint at ⟦1⟧ that reports current queue depth, "
        "average delivery latency, and worker task status so prometheus can scrape it every fifteen seconds."
    ),
}


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    sorted_vals = sorted(values)
    idx = min(len(sorted_vals) - 1, max(0, round((pct / 100.0) * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def check_and_benchmark(
    settings: CoreSettings | None = None,
    output_md_path: Path | None = None,
) -> dict[str, Any]:
    cfg = settings or CoreSettings()
    base_urls = {name: p.base_url for name, p in cfg.providers.items() if p.base_url}
    backend = OpenAICompatibleBackend(conn_manager=ConnectionManager(base_urls=base_urls))
    report_rows: list[dict[str, Any]] = []

    print("=====================================================================")
    print("  PromptCore — Provider Check & Latency Benchmark")
    print("=====================================================================\n")

    for name, prov_cfg in cfg.providers.items():
        preset = PRESETS.get(name)
        if not preset:
            continue
        api_key = get_secret(name)
        if preset.requires_api_key and not api_key:
            print(f"[-] {name:<12}: Skipped (no API key in 'PromptCore' keyring)")
            continue
        if name == "custom" and (not prov_cfg.enabled or not prov_cfg.base_url.strip()):
            print(f"[-] {name:<12}: Skipped (custom provider disabled or base_url empty)")
            continue

        client = backend.conn_manager.get_client(name)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            resp = client.get("/models", headers=headers, timeout=5.0)
            if resp.status_code >= 400:
                print(f"[!] {name:<12}: /models failed with HTTP {resp.status_code}")
                continue
            models_data = resp.json().get("data", [])
            model_ids = [m.get("id", "") for m in models_data if isinstance(m, dict) and m.get("id")]
            if name == "openrouter":
                model_ids = [m for m in model_ids if m.endswith(":free")]
            print(f"[✓] {name:<12}: Verified ({len(model_ids)} models available)")
        except Exception as exc:
            print(f"[!] {name:<12}: Connection error during /models check: {redact_key(str(exc))}")
            continue

        for role, model_name, mode in [
            ("fast", prov_cfg.models.fast, "clean_only"),
            ("quality", prov_cfg.models.quality, "structured_json"),
        ]:
            totals: list[float] = []
            tps_list: list[float] = []
            json_ok = True

            sys_prompt = build_system_prompt(mode, "typed")  # type: ignore[arg-type]
            schema = StructuredPrompt.model_json_schema() if mode == "structured_json" else None

            for label, sample_text in BENCH_INPUTS.items():
                user_msg = build_user_message(sample_text, "typed", ["PostgreSQL", "FastAPI", "Redis", "Pydantic"])
                try:
                    res = backend.generate(
                        sys_prompt,
                        user_msg,
                        provider=name,
                        model=model_name,
                        json_schema=schema,
                        max_tokens=220 if mode == "clean_only" else 350,
                        timeout_s=4.5,
                        stop=["</output>"] if mode == "clean_only" else None,
                    )
                    totals.append(res.total_ms)
                    if res.total_ms > 0 and res.output_tokens > 0:
                        tps_list.append(res.output_tokens / (res.total_ms / 1000.0))
                    if mode == "structured_json":
                        try:
                            StructuredPrompt.model_validate(extract_json_object(res.text))
                        except Exception:
                            json_ok = False
                except Exception as exc:
                    print(f"    [!] {name}.{role} ({model_name}) failed on {label}: {redact_key(str(exc))}")
                    if mode == "structured_json":
                        json_ok = False

            if totals:
                p50_ms = statistics.median(totals)
                p95_ms = _percentile(totals, 95.0)
                avg_tps = statistics.mean(tps_list) if tps_list else 0.0
                print(
                    f"    -> {name}.{role:<7} ({model_name}): "
                    f"Total p50={p50_ms:.0f}ms p95={p95_ms:.0f}ms | {avg_tps:.0f} tok/s"
                )
                report_rows.append(
                    {
                        "provider": name,
                        "role": role,
                        "model": model_name,
                        "mode": mode,
                        "total_p50_ms": round(p50_ms, 1),
                        "total_p95_ms": round(p95_ms, 1),
                        "tok_per_s": round(avg_tps, 1),
                        "json_ok": json_ok,
                    }
                )

    backend.close()

    fast_rows = sorted(
        [r for r in report_rows if r["role"] == "fast"],
        key=lambda r: r["total_p50_ms"],
    )
    quality_rows = sorted(
        [r for r in report_rows if r["role"] == "quality" and r["json_ok"]],
        key=lambda r: r["total_p50_ms"],
    )
    rec_mode1 = [f"{r['provider']}.{r['role']}" for r in fast_rows] + [
        f"{r['provider']}.{r['role']}" for r in quality_rows
    ]
    rec_mode23 = [f"{r['provider']}.{r['role']}" for r in quality_rows] + [
        f"{r['provider']}.{r['role']}" for r in fast_rows
    ]
    if rec_mode1:
        print("\nRecommended routing chains based on measured latency:")
        print(f"  clean_only          : {rec_mode1}")
        print(f"  clean_plus_improved : {rec_mode23}")
        print(f"  structured_json     : {rec_mode23}")

    md_path = output_md_path or Path("benchmark_results.md")
    lines = [
        "# Provider Benchmark Results",
        "",
        f"Generated: `{time.strftime('%Y-%m-%d %H:%M:%S')}`",
        "",
        "| Provider | Alias | Model | Mode | Total p50 (ms) | Total p95 (ms) | Tokens/s | JSON OK |",
        "|---|---|---|---|---:|---:|---:|:---:|",
    ]
    for r in report_rows:
        json_badge = "✓" if r["json_ok"] else "✗"
        lines.append(
            f"| `{r['provider']}` | `{r['role']}` | `{r['model']}` | `{r['mode']}` | "
            f"{r['total_p50_ms']} | {r['total_p95_ms']} | {r['tok_per_s']} | {json_badge} |"
        )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[✓] Wrote benchmark report to: {md_path.resolve()}")

    return {"rows": report_rows}


if __name__ == "__main__":
    check_and_benchmark()