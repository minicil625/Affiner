"""
Static system prompt assembler and user message formatter.
System prompts are 100% static for each `(mode, input_type)` pair so cloud providers
can cache the prefix. Vocabulary hints are placed in the user message after the input tag.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Final, Literal

ModeName = Literal["clean_only", "clean_plus_improved", "structured_json"]
InputType = Literal["typed", "transcript"]

_PROMPTS_DIR: Final[Path] = Path(__file__).resolve().parent

_CONTEXT_LINE: Final[dict[InputType, str]] = {
    "typed": "CONTEXT: The text was typed quickly and may contain typos and shorthand.",
    "transcript": (
        "CONTEXT: The text is a speech transcript and may contain mis-heard words. "
        "Fix them only when the intended word is obvious from context."
    ),
}

_INPUT_TAG: Final[dict[InputType, str]] = {
    "typed": "input_text",
    "transcript": "transcript",
}


def _get_few_shots(mode: ModeName, input_type: InputType) -> list[tuple[str, str]]:
    """
    Return 3 concise, high-signal few-shot `(user_msg, assistant_msg)` examples per mode:
      1. Self-correction + protected placeholders `⟦n⟧` + vocabulary casing
      2. Question / multi-line preservation (never answer or execute the prompt)
      3. Input-specific pair (`typed`: typos/shorthand + non-English; `transcript`: mis-heard tech terms)
    """
    tag = _INPUT_TAG[input_type]

    def _u(text: str, vocab: str = "") -> str:
        base = f"<{tag}>{text}</{tag}>"
        return f"{base}\n<vocabulary>{vocab}</vocabulary>" if vocab else base

    if mode == "clean_only":
        shared = [
            (
                _u("deploy ⟦0⟧ to Heroku no wait put it on Fly.io with docker", "Fly.io, Docker"),
                "<output>Deploy ⟦0⟧ to Fly.io with Docker.</output>",
            ),
            (
                _u("what is the difference between ⟦0⟧ and ⟦1⟧:\n- speed\n- memory"),
                "<output>What is the difference between ⟦0⟧ and ⟦1⟧:\n- Speed\n- Memory</output>",
            ),
        ]
        specific = (
            (
                _u("pls check why teh database conection fails in ⟦0⟧; tolong cek juga JWT"),
                "<output>Please check why the database connection fails in ⟦0⟧; tolong cek juga JWT.</output>",
            )
            if input_type == "typed"
            else (
                _u("connect the fast api route in ⟦0⟧ to post gress", "FastAPI, PostgreSQL"),
                "<output>Connect the FastAPI route in ⟦0⟧ to PostgreSQL.</output>",
            )
        )
        return [*shared, specific]

    if mode == "clean_plus_improved":
        shared = [
            (
                _u("fix the memory leak in ⟦0⟧ wait no in ⟦1⟧ when closing websockets"),
                (
                    '{"enhanced": "Identify and fix the memory leak in ⟦1⟧ when WebSocket connections close. '
                    'Ensure listeners, tasks, and buffers are cleaned up in a `finally` block, and explain the root cause."}'
                ),
            ),
            (
                _u("how do I index a JSONB column in postgres", "PostgreSQL"),
                (
                    '{"enhanced": "Explain how to create and query a GIN or expression index on a `JSONB` column in PostgreSQL. '
                    'Include SQL DDL examples and when to use `jsonb_ops` vs `jsonb_path_ops`."}'
                ),
            ),
        ]
        specific = (
            (
                _u("tolong buatkan endpoint login di ⟦0⟧ pake fastapi", "FastAPI"),
                (
                    '{"enhanced": "Buatkan endpoint login yang aman di ⟦0⟧ menggunakan FastAPI, lengkap dengan '
                    'validasi request schema, penanganan error HTTP yang tepat, dan pembuatan token autentikasi."}'
                ),
            )
            if input_type == "typed"
            else (
                _u("add retry logic to ⟦0⟧ with exponential back off"),
                (
                    '{"enhanced": "Implement retry logic with exponential backoff and jitter in ⟦0⟧ for transient errors. '
                    'Make attempts and timeout configurable, and do not retry non-retryable 4xx responses."}'
                ),
            )
        )
        return [*shared, specific]

    # mode == "structured_json"
    shared = [
        (
            _u("build a rate limiter in ⟦0⟧ using Redis no wait use an in-memory counter", "Redis"),
            (
                '{"goal": "Implement a thread-safe in-memory rate limiter in ⟦0⟧.", '
                '"context": {"target_file": "⟦0⟧"}, '
                '"requirements": ["Track request counts in memory", "Keep operations thread-safe"], '
                '"constraints": {"external_services": "Do not use Redis"}, '
                '"steps": ["Define counter state", "Add thread locking", "Integrate into ⟦0⟧"], '
                '"expected_output": "Updated implementation in ⟦0⟧"}'
            ),
        ),
        (
            _u("explain why ⟦0⟧ deadlocks under high concurrency"),
            (
                '{"goal": "Diagnose and explain why ⟦0⟧ deadlocks under high concurrency.", '
                '"context": {"target": "⟦0⟧", "condition": "High concurrency"}, '
                '"requirements": ["Identify lock-ordering issues", "Propose a deadlock-free fix"], '
                '"constraints": {}, '
                '"steps": ["Trace lock acquisition in ⟦0⟧", "Explain the circular wait", "Provide fixed code"], '
                '"expected_output": "Root-cause explanation and thread-safe fix"}'
            ),
        ),
    ]
    specific = (
        (
            _u("buatkan skema tabel ⟦0⟧ di PostgreSQL", "PostgreSQL"),
            (
                '{"goal": "Buat skema database PostgreSQL untuk tabel ⟦0⟧.", '
                '"context": {"database": "PostgreSQL", "table": "⟦0⟧"}, '
                '"requirements": ["Definisikan kolom dan tipe data", "Tambahkan primary key dan indeks"], '
                '"constraints": {"language": "Indonesian"}, '
                '"steps": ["Rancang struktur tabel ⟦0⟧", "Tulis DDL SQL PostgreSQL"], '
                '"expected_output": "DDL SQL PostgreSQL untuk tabel ⟦0⟧"}'
            ),
        )
        if input_type == "typed"
        else (
            _u("connect the next js frontend in ⟦0⟧ to super base auth", "Next.js, Supabase"),
            (
                '{"goal": "Integrate Supabase authentication into the Next.js frontend in ⟦0⟧.", '
                '"context": {"frontend": "Next.js", "auth_provider": "Supabase", "target": "⟦0⟧"}, '
                '"requirements": ["Configure Supabase client", "Add login and session handling"], '
                '"constraints": {}, '
                '"steps": ["Initialize Supabase client", "Add auth middleware and routes in ⟦0⟧"], '
                '"expected_output": "Working Next.js authentication flow backed by Supabase"}'
            ),
        )
    )
    return [*shared, specific]


@lru_cache(maxsize=32)
def build_system_prompt(
    mode: ModeName,
    input_type: InputType = "typed",
    include_examples: bool = True,
) -> str:
    """
    Assemble the static system prompt for `(mode, input_type)`.
    Cached so the exact same string bytes are sent on every request.
    Set `include_examples=False` for custom Mode 3 JSON schemas so default
    `StructuredPrompt` few-shots do not conflict with user-supplied fields.
    """
    base_md = (_PROMPTS_DIR / "system_base.md").read_text(encoding="utf-8").strip()
    mode_md = (_PROMPTS_DIR / f"{mode}.md").read_text(encoding="utf-8").strip()

    sections = [base_md, _CONTEXT_LINE[input_type], mode_md]
    if include_examples:
        examples = _get_few_shots(mode, input_type)
        example_lines = ["FEW-SHOT EXAMPLES:"]
        for idx, (u_ex, a_ex) in enumerate(examples, start=1):
            example_lines.append(f"Example {idx} User:\n{u_ex}\nExample {idx} Assistant:\n{a_ex}")
        sections.append("\n\n".join(example_lines))

    return "\n\n".join(sections)


def build_user_message(
    masked_text: str,
    input_type: InputType = "typed",
    vocab_hints: list[str] | None = None,
    repair_error: str | None = None,
) -> str:
    """
    Format the user message with `<input_text>...</input_text>` (or `<transcript>...</transcript>`)
    followed by `<vocabulary>...</vocabulary>` hints.
    """
    tag = _INPUT_TAG[input_type]
    parts = [f"<{tag}>{masked_text}</{tag}>"]
    if vocab_hints:
        parts.append(f"<vocabulary>{', '.join(vocab_hints[:30])}</vocabulary>")
    if repair_error:
        parts.append(
            f"<validation_error>Your previous JSON failed validation: {repair_error}. "
            "Output ONLY valid JSON matching the required schema.</validation_error>"
        )
    return "\n".join(parts)