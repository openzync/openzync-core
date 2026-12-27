"""CLI entry, environment loading, and dependency factories for the harness.

Benchmark options are argparse flags on ``python -m benchmarks``; missing
credentials fail loudly with exit code 2 instead of silently skipping the
run.

This module is the composition root — everything the benchmark needs is
built here (env, args, LLM backend, HTTP client, checkpoint manifest).
``run_longmemeval`` imports from here; this module never imports from it
at module level (``main`` defers that import to keep the graph acyclic).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import subprocess  # noqa: S404 — intentional git metadata read
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx
from dotenv import load_dotenv

from benchmarks.checkpoint import IN_PROGRESS_DIR, Checkpoint
from benchmarks.dataset_adapter import adapt_locomo, adapt_longmemeval
from benchmarks.longmemeval_evaluator import (
    LOCOMO_ADVERSARIAL_JUDGE_SYSTEM_PROMPT,
    RETRIEVAL_JUDGE_SYSTEM_PROMPT,
    EvaluationResult,
)
from benchmarks.longmemeval_utils import (
    DATASET_FILES,
    load_dataset,
    load_locomo_dataset,
)
from core.llm_backends import OpenAIBackend, OpenAILikeBackend

if TYPE_CHECKING:
    from collections.abc import Sequence

    from benchmarks.dataset_adapter import QuestionEntry
    from core.llm import LLMBackend

logger = logging.getLogger(__name__)

_ENV_FILE: Path = Path(__file__).resolve().parent / ".env"
"""Path to the benchmark-local .env (credentials, API keys)."""

_REPO_ROOT: Path = Path(__file__).resolve().parent.parent
"""Repository root — parent of the ``benchmarks`` package."""


class BenchmarkConfigError(Exception):
    """Raised when benchmark configuration is missing or inconsistent.

    ``benchmarks/__main__.py`` maps this to ``sys.exit(2)`` with the
    message on stderr — never to a silent skip.
    """


def load_env() -> None:
    """Load benchmark-local environment variables from ``benchmarks/.env``.

    The .env file is optional — if absent, the process relies on exported
    environment variables.  Exported variables always win over file
    values (``load_dotenv`` default).
    """
    if not _ENV_FILE.exists():
        logger.info(
            "No benchmark .env at %s — relying on exported env vars",
            _ENV_FILE,
        )
        return
    load_dotenv(_ENV_FILE)
    logger.info("Loaded benchmark environment from %s", _ENV_FILE)


def configure_logging() -> None:
    """Send harness INFO logs to stderr with timestamps.

    Without an explicit root handler, ``python -m benchmarks`` drops all
    INFO logs (Python's last-resort handler only emits WARNING and up) —
    the harness would run silently, with no enrichment progress, no
    checkpoint skips, and nothing to debug a run from.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def parse_args(argv: Sequence[str] | None = None) -> SimpleNamespace:
    """Parse benchmark CLI arguments.

    Args:
        argv: Argument list to parse (defaults to ``sys.argv[1:]``).

    Returns:
        A ``SimpleNamespace`` with ``benchmark``, ``variant`` (resolved:
        ``"s"`` default for LongMemEval, ``"locomo"`` for LoCoMo),
        ``benchmark_limit``, ``limit_conversations``, ``baseline``,
        ``reranker``, ``resume``, ``fresh``, ``base_url``, ``ingest``,
        and ``workers``.

    Raises:
        BenchmarkConfigError: If ``--workers`` is outside 1..32,
            ``--limit-conversations`` is outside 1..10, ``--variant``
            is combined with ``--benchmark locomo``, or
            ``--limit-conversations`` is combined with LongMemEval.
    """
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks",
        description=(
            "Run the LongMemEval or LoCoMo benchmark against a live "
            "OpenZync instance. Requires BENCH_EMAIL/BENCH_PASSWORD and "
            "an LLM key (NVIDIA_API_KEY or OPENAI_API_KEY); interrupted "
            "runs resume automatically."
        ),
    )
    parser.add_argument(
        "--benchmark",
        type=str,
        default="longmemeval",
        choices=["longmemeval", "locomo"],
        help="Benchmark to run (default: longmemeval)",
    )
    parser.add_argument(
        "--variant",
        type=str,
        default=None,
        choices=sorted(DATASET_FILES),
        help=(
            "LongMemEval dataset variant: 's' (small, default) or "
            "'oracle'. Only applies to --benchmark longmemeval."
        ),
    )
    parser.add_argument(
        "--limit-conversations",
        type=int,
        default=None,
        metavar="N",
        help=(
            "LoCoMo only: limit to the first N conversations (1..10, "
            "default: all). --benchmark-limit remains the global QA cap."
        ),
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        default=False,
        help="Run pure vector baseline for comparison (no reranker)",
    )
    parser.add_argument(
        "--reranker",
        action="store_true",
        default=False,
        help="Run with cross-encoder reranker enabled",
    )
    parser.add_argument(
        "--benchmark-limit",
        type=int,
        default=None,
        help="Limit number of questions for quick runs (default: all)",
    )
    parser.add_argument(
        "--resume",
        type=str,
        default=None,
        metavar="PATH",
        help=(
            "Resume a specific checkpoint manifest (default: auto-resume "
            "the newest incomplete manifest matching the current config)"
        ),
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        default=False,
        help="Ignore existing checkpoints and start a new run",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=os.environ.get("OPENZYNC_BASE_URL", "http://localhost:8000"),
        help=(
            "OpenZync API base URL "
            "(default: $OPENZYNC_BASE_URL or http://localhost:8000)"
        ),
    )
    parser.add_argument(
        "--ingest",
        action="store_true",
        default=False,
        help=(
            "Permit ingesting dataset conversations into a new or empty "
            "project. Without it the harness is query-only and errors if "
            "ingestion would be required."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help=(
            "Questions judged concurrently (default: 1). Higher values "
            "shorten wall-clock only — LLM cost is identical "
            "(1 call per question)."
        ),
    )
    parsed = parser.parse_args(argv)
    if not 1 <= parsed.workers <= 32:
        raise BenchmarkConfigError("--workers must be between 1 and 32")
    if parsed.limit_conversations is not None and not (
        1 <= parsed.limit_conversations <= 10
    ):
        raise BenchmarkConfigError("--limit-conversations must be between 1 and 10")
    if parsed.benchmark == "locomo" and parsed.variant is not None:
        raise BenchmarkConfigError("--variant only applies to --benchmark longmemeval")
    if parsed.benchmark != "locomo" and parsed.limit_conversations is not None:
        raise BenchmarkConfigError(
            "--limit-conversations only applies to --benchmark locomo"
        )
    if parsed.benchmark == "locomo":
        resolved_variant = "locomo"
    else:
        resolved_variant = parsed.variant or "s"
    return SimpleNamespace(
        benchmark=parsed.benchmark,
        variant=resolved_variant,
        benchmark_limit=parsed.benchmark_limit,
        limit_conversations=parsed.limit_conversations,
        baseline=parsed.baseline,
        reranker=parsed.reranker,
        resume=parsed.resume,
        fresh=parsed.fresh,
        base_url=parsed.base_url,
        ingest=parsed.ingest,
        workers=parsed.workers,
    )


def require_login_creds() -> None:
    """Verify benchmark login credentials before any network call.

    Raises:
        BenchmarkConfigError: If ``BENCH_EMAIL`` or ``BENCH_PASSWORD`` is
            unset, naming every missing variable.
    """
    missing = [
        name for name in ("BENCH_EMAIL", "BENCH_PASSWORD") if not os.environ.get(name)
    ]
    if missing:
        raise BenchmarkConfigError(
            f"Missing benchmark login credentials: {', '.join(missing)}. "
            "Set them in benchmarks/.env or export them before running."
        )


def build_llm_backend() -> LLMBackend:
    """Create the LLM backend for retrieval judging (NVIDIA-first).

    ``NVIDIA_API_KEY`` configures an ``OpenAILikeBackend`` against the
    NVIDIA OpenAI-compatible endpoint; ``OPENAI_API_KEY`` configures
    ``OpenAIBackend`` with its default chat model.

    Returns:
        A configured ``LLMBackend``.

    Raises:
        BenchmarkConfigError: If neither ``NVIDIA_API_KEY`` nor
            ``OPENAI_API_KEY`` is set.
    """
    nvidia_key = os.environ.get("NVIDIA_API_KEY")
    if nvidia_key:
        return OpenAILikeBackend(
            base_url=os.environ.get(
                "NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"
            ),
            api_key=nvidia_key,
            model=os.environ.get("NVIDIA_MODEL", "nvidia/nemotron-3-ultra-550b-a55b"),
        )

    api_key = os.environ.get("OPENAI_API_KEY")
    if api_key:
        return OpenAIBackend(api_key=api_key)

    raise BenchmarkConfigError(
        "No LLM backend configured: set NVIDIA_API_KEY (preferred; "
        "optional NVIDIA_BASE_URL and NVIDIA_MODEL overrides) or "
        "OPENAI_API_KEY in benchmarks/.env or the environment."
    )


class JudgeEnvSettings(NamedTuple):
    """Judge-call settings parsed from the environment.

    Attributes:
        max_tokens: Judge output-token cap (``BENCH_JUDGE_MAX_TOKENS``,
            default 512).
        thinking: Judge thinking toggle (``BENCH_JUDGE_THINKING``,
            ``"on"``/``"off"`` normalized lower-case, or ``None`` when
            unset — no thinking override is sent).
        structured: Whether to request provider-native structured
            output via ``response_format`` json_schema strict mode
            (``BENCH_JUDGE_STRUCTURED``, default ``False``).
    """

    max_tokens: int
    thinking: str | None
    structured: bool


def judge_env_settings() -> JudgeEnvSettings:
    """Parse the judge-call settings from the environment.

    ``BENCH_JUDGE_MAX_TOKENS`` caps judge output tokens (thinking judges
    can exhaust the historical 512 on reasoning alone); unset preserves
    the prior hardcoded 512 exactly. ``BENCH_JUDGE_THINKING`` toggles
    model thinking via the OpenAI-compatible ``chat_template_kwargs``
    pass-through; unset preserves the prior behavior of sending no
    thinking override at all. ``BENCH_JUDGE_STRUCTURED`` requests
    provider-native structured output (``response_format`` json_schema
    strict); unset preserves the prior prompt-injected JSON generation
    exactly.

    Returns:
        A :class:`JudgeEnvSettings` with a positive ``max_tokens``
        (default 512), ``thinking`` as ``"on"``/``"off"`` or ``None``
        when unset, and ``structured`` defaulting to ``False``.

    Raises:
        BenchmarkConfigError: If ``BENCH_JUDGE_MAX_TOKENS`` is not a
            positive integer, or ``BENCH_JUDGE_THINKING`` /
            ``BENCH_JUDGE_STRUCTURED`` is set to a value other than
            ``"on"``/``"off"`` (case-insensitive).
    """
    raw_max_tokens = os.environ.get("BENCH_JUDGE_MAX_TOKENS")
    if raw_max_tokens is None:
        judge_max_tokens = 512
    else:
        try:
            judge_max_tokens = int(raw_max_tokens)
        except ValueError as exc:
            raise BenchmarkConfigError(
                "BENCH_JUDGE_MAX_TOKENS must be a positive integer, "
                f"got {raw_max_tokens!r}"
            ) from exc
        if judge_max_tokens <= 0:
            raise BenchmarkConfigError(
                "BENCH_JUDGE_MAX_TOKENS must be a positive integer, "
                f"got {raw_max_tokens!r}"
            )

    raw_thinking = os.environ.get("BENCH_JUDGE_THINKING")
    if raw_thinking is None:
        judge_thinking: str | None = None
    else:
        normalized_thinking = raw_thinking.strip().lower()
        if normalized_thinking not in ("on", "off"):
            raise BenchmarkConfigError(
                'BENCH_JUDGE_THINKING must be "on" or "off" (or unset), '
                f"got {raw_thinking!r}"
            )
        judge_thinking = normalized_thinking

    raw_structured = os.environ.get("BENCH_JUDGE_STRUCTURED")
    if raw_structured is None:
        judge_structured = False
    else:
        normalized_structured = raw_structured.strip().lower()
        if normalized_structured not in ("on", "off"):
            raise BenchmarkConfigError(
                'BENCH_JUDGE_STRUCTURED must be "on" or "off" (or unset), '
                f"got {raw_structured!r}"
            )
        judge_structured = normalized_structured == "on"

    return JudgeEnvSettings(
        max_tokens=judge_max_tokens,
        thinking=judge_thinking,
        structured=judge_structured,
    )


def build_judge_kwargs(
    backend: LLMBackend,
    settings: JudgeEnvSettings | None = None,
) -> dict[str, Any]:
    """Build the extra ``evaluate_retrieval`` kwargs for judge calls.

    Defaults (no env overrides) preserve prior behavior exactly:
    ``{"max_tokens": 512}`` and no thinking override or
    ``response_format``. A thinking setting is only honored through
    the OpenAI-compatible backend's ``extra_body`` pass-through, and
    structured output is only honored via the OpenAI-compatible
    ``response_format`` json_schema strict pass-through — with any
    other backend either fails loud instead of silently no-oping,
    because only ``openai_like`` forwards these kwargs to
    ``completions.create``.

    Args:
        backend: Configured judge LLM backend.
        settings: Judge settings; parsed from the environment when
            omitted.

    Returns:
        Kwarg dict with ``max_tokens`` and, when thinking is configured,
        ``extra_body={"chat_template_kwargs": {"enable_thinking": …}}``;
        when structured is enabled, ``response_format`` requesting
        strict json_schema output for ``EvaluationResult``.

    Raises:
        BenchmarkConfigError: If ``BENCH_JUDGE_THINKING`` or
            ``BENCH_JUDGE_STRUCTURED`` is set but the backend's
            ``provider_name`` is not ``"openai_like"``, or the env
            settings themselves are invalid (see
            ``judge_env_settings``).
    """
    if settings is None:
        settings = judge_env_settings()
    judge_kwargs: dict[str, Any] = {"max_tokens": settings.max_tokens}
    if settings.thinking is not None:
        provider_name = getattr(backend, "provider_name", None)
        if provider_name != "openai_like":
            raise BenchmarkConfigError(
                "BENCH_JUDGE_THINKING requires an openai_like judge "
                f"backend, got provider_name={provider_name!r}. Unset "
                "BENCH_JUDGE_THINKING or configure an OpenAI-compatible "
                "backend (e.g. via NVIDIA_API_KEY)."
            )
        judge_kwargs["extra_body"] = {
            "chat_template_kwargs": {"enable_thinking": settings.thinking == "on"}
        }
    if settings.structured:
        provider_name = getattr(backend, "provider_name", None)
        if provider_name != "openai_like":
            raise BenchmarkConfigError(
                "BENCH_JUDGE_STRUCTURED requires an openai_like judge "
                f"backend, got provider_name={provider_name!r}. Unset "
                "BENCH_JUDGE_STRUCTURED or configure an OpenAI-compatible "
                "backend (e.g. via NVIDIA_API_KEY)."
            )
        # Strict mode requires additionalProperties=False at the top
        # level; the model's own properties/required/type stay as-is.
        schema = {
            **EvaluationResult.model_json_schema(),
            "additionalProperties": False,
        }
        judge_kwargs["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "EvaluationResult",
                "strict": True,
                "schema": schema,
            },
        }
    return judge_kwargs


def make_api_client(base_url: str) -> httpx.AsyncClient:
    """Create the HTTP client for the OpenZync API.

    Args:
        base_url: API base URL (e.g. ``http://localhost:8000``).

    Returns:
        An ``httpx.AsyncClient`` with a 60 s default timeout, shared for
        the whole run (connection reuse keeps ingest fast).
    """
    return httpx.AsyncClient(base_url=base_url, timeout=60.0)


def get_git_info() -> tuple[str | None, str | None]:
    """Read the current git commit hash and project version.

    Returns:
        A tuple of ``(git_commit_hash, project_version)``; the version
        is display-only metadata and may be ``None``.

    Raises:
        BenchmarkConfigError: If the git commit cannot be determined —
            without it the run has no benchmark identity and could
            auto-resume a manifest from different code.
    """
    git_commit: str | None = None
    version: str | None = None

    try:
        result = subprocess.run(  # noqa: S607
            ["git", "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            cwd=_REPO_ROOT,
        )
    except Exception as exc:
        raise BenchmarkConfigError(
            "cannot determine git commit: 'git rev-parse HEAD' failed "
            f"({exc}). Run from a git checkout so the benchmark run is "
            "identifiable."
        ) from exc
    if result.returncode != 0:
        raise BenchmarkConfigError(
            "cannot determine git commit: 'git rev-parse HEAD' exited "
            f"with status {result.returncode} "
            f"({result.stderr.strip()}). Run from a git checkout so the "
            "benchmark run is identifiable."
        )
    git_commit = result.stdout.strip()
    if not git_commit:
        raise BenchmarkConfigError(
            "cannot determine git commit: 'git rev-parse HEAD' returned "
            "empty output. Run from a git checkout so the benchmark run "
            "is identifiable."
        )

    try:
        import tomllib  # Python 3.11+

        pyproject = _REPO_ROOT / "pyproject.toml"
        if pyproject.exists():
            with open(pyproject, "rb") as f:
                data = tomllib.load(f)
            version = data.get("project", {}).get("version", None)
    except Exception:  # noqa: S110 — best-effort, safe to ignore
        pass

    return git_commit, version


def dataset_question_ids(entries: list[QuestionEntry]) -> list[str]:
    """Return the stable id of every adapted question, in order.

    Single source of truth for the id-extraction rule so fingerprinting
    and the query loop can never disagree about which questions exist.

    Args:
        entries: Adapted question entries (see ``dataset_adapter``).

    Returns:
        List of question id strings, one per entry, in dataset order.
    """
    return [entry.question_id for entry in entries]


def build_fingerprint(
    *,
    variant: str,
    label: str,
    reranker: bool,
    judge_model: str,
    git_commit: str | None,
    question_ids: list[str],
    limit: int | None,
    benchmark: str = "longmemeval",
    dataset_file_sha256: str | None = None,
    adversarial_prompt_sha: str | None = None,
    limit_conversations: int | None = None,
    judge_max_tokens: int = 512,
    judge_thinking: str | None = None,
    judge_structured: bool = False,
) -> dict[str, Any]:
    """Build the run fingerprint that gates checkpoint resumption.

    A manifest is only resumed when every field matches the current run,
    so a resumed run answers exactly the same questions with the same
    dataset, model, and configuration. The fingerprint includes the
    retrieval-judge prompt hash, so old manifests holding answer-based
    verdicts (no hash key) never match — a fresh run auto-starts instead
    of resuming incomparable results.

    Args:
        variant: Dataset variant key.
        label: Run label (``"full"`` or ``"baseline"``).
        reranker: Whether the reranker is enabled for this run.
        judge_model: Judge model name.
        git_commit: Current git commit hash (may be ``None``).
        question_ids: Ordered question ids of the dataset subset.
        limit: ``--benchmark-limit`` value (``None`` for all questions).
        benchmark: Benchmark key. The LongMemEval fingerprint is
            unchanged byte-for-byte (no new keys) so existing manifests
            still auto-resume; LoCoMo gets its own key set.
        dataset_file_sha256: LoCoMo only — pinned dataset file sha256.
        adversarial_prompt_sha: LoCoMo only — sha256 of the adversarial
            judge prompt.
        limit_conversations: LoCoMo only — ``--limit-conversations``.
        judge_max_tokens: Judge output-token cap
            (``BENCH_JUDGE_MAX_TOKENS``, default 512).
        judge_thinking: Judge thinking toggle (``BENCH_JUDGE_THINKING``,
            ``"on"``/``"off"``/``None``).
        judge_structured: Provider-native structured judge output
            (``BENCH_JUDGE_STRUCTURED``, default ``False``).

    Returns:
        Fingerprint dict. LongMemEval keys: ``variant``, ``label``,
        ``reranker``, ``judge_model``, ``git_commit``,
        ``dataset_sha256`` (question-id hash), ``judge_prompt_sha``,
        and ``limit`` — plus ``judge_max_tokens``/``judge_thinking``/
        ``judge_structured`` only when any of the three is non-default,
        so the defaults return exactly the historical dict and old
        manifests still auto-resume. LoCoMo keys: ``benchmark``,
        ``variant``, ``label``, ``reranker``, ``judge_model``,
        ``git_commit``, ``dataset_sha256`` (file sha),
        ``judge_prompt_sha``, ``adversarial_prompt_sha``, ``limit``,
        ``limit_conversations``, and always
        ``judge_max_tokens``/``judge_thinking``/``judge_structured``.
    """
    if benchmark == "locomo":
        return {
            "benchmark": "locomo",
            "variant": "locomo",
            "label": label,
            "reranker": reranker,
            "judge_model": judge_model,
            "git_commit": git_commit,
            "dataset_sha256": dataset_file_sha256,
            "judge_prompt_sha": hashlib.sha256(
                RETRIEVAL_JUDGE_SYSTEM_PROMPT.encode()
            ).hexdigest(),
            "adversarial_prompt_sha": adversarial_prompt_sha,
            "limit": limit,
            "limit_conversations": limit_conversations,
            "judge_max_tokens": judge_max_tokens,
            "judge_thinking": judge_thinking,
            "judge_structured": judge_structured,
        }
    fingerprint: dict[str, Any] = {
        "variant": variant,
        "label": label,
        "reranker": reranker,
        "judge_model": judge_model,
        "git_commit": git_commit,
        "dataset_sha256": hashlib.sha256(
            json.dumps(sorted(question_ids)).encode()
        ).hexdigest(),
        "judge_prompt_sha": hashlib.sha256(
            RETRIEVAL_JUDGE_SYSTEM_PROMPT.encode()
        ).hexdigest(),
        "limit": limit,
    }
    # Non-default judge settings change verdicts, so they must gate
    # resume; defaults stay key-free for byte-identical compat.
    if judge_max_tokens != 512 or judge_thinking is not None or judge_structured:
        fingerprint["judge_max_tokens"] = judge_max_tokens
        fingerprint["judge_thinking"] = judge_thinking
        fingerprint["judge_structured"] = judge_structured
    return fingerprint


def resolve_checkpoint(
    fingerprint: dict[str, Any],
    args: SimpleNamespace,
) -> Checkpoint:
    """Resolve the checkpoint manifest for a run, honouring resume flags.

    Resolution order:
        1. ``--fresh`` — always start a new manifest.
        2. ``--resume PATH`` — load exactly that manifest; missing file,
           corruption, fingerprint mismatch, or an already-completed
           manifest are all hard errors.
        3. Auto-resume — the newest incomplete manifest whose fingerprint
           matches every field; otherwise a new manifest.

    Args:
        fingerprint: Current run fingerprint (see ``build_fingerprint``).
        args: Parsed CLI args (``resume``, ``fresh``).

    Returns:
        A ``Checkpoint`` — loaded from a matching manifest or newly created.

    Raises:
        BenchmarkConfigError: If an explicit ``--resume`` manifest cannot
            be used, or a manifest in the auto-resume directory is
            unreadable.
    """
    label = str(fingerprint.get("label", "run"))

    if args.fresh:
        logger.info("--fresh set — starting a new checkpoint manifest")
        return Checkpoint.create_new(fingerprint, label=label)

    if args.resume:
        source = f"--resume manifest {args.resume}"
        return _load_verified_checkpoint(Path(args.resume), fingerprint, source)

    return _autodiscover_checkpoint(fingerprint, label)


def _load_verified_checkpoint(
    path: Path,
    fingerprint: dict[str, Any],
    source: str,
) -> Checkpoint:
    """Load a manifest and verify it fits the current run.

    Args:
        path: Manifest path to load.
        fingerprint: Current run fingerprint.
        source: Human-readable origin for error messages.

    Returns:
        The loaded, fingerprint-matching ``Checkpoint``.

    Raises:
        BenchmarkConfigError: If the file is missing, unreadable,
            corrupt, already completed, or its fingerprint differs.
    """
    if not path.is_file():
        raise BenchmarkConfigError(
            f"{source}: manifest not found at {path}. Drop --resume to "
            "auto-resume the newest matching manifest, or pass a valid "
            "path."
        )
    try:
        checkpoint = Checkpoint.load(path)
    except (OSError, ValueError) as exc:
        raise BenchmarkConfigError(
            f"{source}: cannot read manifest {path}: {exc}"
        ) from exc

    _require_fingerprint_match(checkpoint.fingerprint, fingerprint, source=source)
    if checkpoint.completed:
        raise BenchmarkConfigError(
            f"{source}: manifest {path} is already completed. Start a new "
            "run with --fresh."
        )
    logger.info("%s: resuming from %s", source, path)
    return checkpoint


def _autodiscover_checkpoint(
    fingerprint: dict[str, Any],
    label: str,
) -> Checkpoint:
    """Resume the newest incomplete manifest matching the current run.

    Args:
        fingerprint: Current run fingerprint.
        label: Run label for a newly created manifest.

    Returns:
        The matched ``Checkpoint``, or a brand-new one when nothing
        matches.

    Raises:
        BenchmarkConfigError: If a candidate manifest cannot be read.
    """
    if not IN_PROGRESS_DIR.is_dir():
        return Checkpoint.create_new(fingerprint, label=label)

    candidates: list[Path] = []
    for path in sorted(IN_PROGRESS_DIR.glob("run_*.json")):
        try:
            manifest: dict[str, Any] = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise BenchmarkConfigError(
                f"Cannot read checkpoint manifest {path}: {exc}. Fix or "
                "remove the file, or pass --fresh to start a new run."
            ) from exc
        if not isinstance(manifest, dict) or manifest.get("completed"):
            continue
        if manifest.get("fingerprint") == fingerprint:
            candidates.append(path)

    if not candidates:
        return Checkpoint.create_new(fingerprint, label=label)

    newest = max(candidates, key=lambda path: path.stat().st_mtime)
    return _load_verified_checkpoint(
        newest,
        fingerprint,
        source=f"auto-resumed manifest {newest}",
    )


def _require_fingerprint_match(
    stored: dict[str, Any],
    current: dict[str, Any],
    source: str,
) -> None:
    """Raise if a stored manifest fingerprint differs from the current run.

    Args:
        stored: Fingerprint recorded in the manifest.
        current: Fingerprint of the current run.
        source: Human-readable origin for the error message.

    Raises:
        BenchmarkConfigError: Listing every differing field.
    """
    differing = [
        f"{key}: manifest={stored.get(key)!r} current={current.get(key)!r}"
        for key in sorted(set(stored) | set(current))
        if stored.get(key) != current.get(key)
    ]
    if not differing:
        return
    raise BenchmarkConfigError(
        f"{source} does not match the current run configuration:\n  "
        + "\n  ".join(differing)
        + "\nStart a new run with --fresh, or pass a manifest that matches."
    )


async def main() -> None:
    """Run the benchmark end-to-end — entry point for ``python -m benchmarks``.

    Loads environment, validates credentials, builds the LLM backend and
    API client, resolves the full-run checkpoint manifest, and delegates
    to ``run_benchmark``.

    Raises:
        BenchmarkConfigError: On any missing or inconsistent configuration
            (mapped to exit code 2 by ``benchmarks/__main__.py``).
    """
    load_env()
    configure_logging()
    args = parse_args()
    judge_settings = judge_env_settings()
    if args.resume and args.baseline:
        raise BenchmarkConfigError(
            f"--resume {args.resume} names a full-run manifest, which can "
            "never match the baseline run (different label fingerprint). "
            "Drop --resume to auto-resolve the baseline manifest, or drop "
            "--baseline to resume the full run."
        )
    require_login_creds()
    llm_backend = build_llm_backend()
    api_client = make_api_client(args.base_url)

    # The fingerprint hashes the question ids, so the dataset is loaded
    # and adapted here — before the harness — to decide resume-vs-fresh.
    # Downloads are cached under benchmarks/data/. This is the single
    # load: the adapted data is passed into run_benchmark, which must
    # not re-load (and re-parse 265 MB of) the dataset.
    git_commit, _version = get_git_info()

    if args.benchmark == "locomo":
        raw_dataset, dataset_sha256 = load_locomo_dataset()
        adapted = adapt_locomo(
            raw_dataset,
            limit_conversations=args.limit_conversations,
            benchmark_limit=args.benchmark_limit,
        )
        adapted.dataset_sha256 = dataset_sha256
        del raw_dataset  # adapted holds everything the harness needs
        fingerprint = build_fingerprint(
            variant=args.variant,
            label="full",
            reranker=args.reranker,
            judge_model=llm_backend.model_name,
            git_commit=git_commit,
            question_ids=dataset_question_ids(adapted.entries),
            limit=args.benchmark_limit,
            benchmark="locomo",
            dataset_file_sha256=dataset_sha256,
            adversarial_prompt_sha=hashlib.sha256(
                LOCOMO_ADVERSARIAL_JUDGE_SYSTEM_PROMPT.encode()
            ).hexdigest(),
            limit_conversations=args.limit_conversations,
            judge_max_tokens=judge_settings.max_tokens,
            judge_thinking=judge_settings.thinking,
            judge_structured=judge_settings.structured,
        )
    else:
        dataset = load_dataset(args.variant)
        if args.benchmark_limit and args.benchmark_limit < len(dataset):
            dataset = dataset[: args.benchmark_limit]
        adapted = adapt_longmemeval(dataset, args.variant)
        del dataset  # adapted holds everything the harness needs
        fingerprint = build_fingerprint(
            variant=args.variant,
            label="full",
            reranker=args.reranker,
            judge_model=llm_backend.model_name,
            git_commit=git_commit,
            question_ids=dataset_question_ids(adapted.entries),
            limit=args.benchmark_limit,
            judge_max_tokens=judge_settings.max_tokens,
            judge_thinking=judge_settings.thinking,
            judge_structured=judge_settings.structured,
        )
    checkpoint = resolve_checkpoint(fingerprint, args)
    logger.info("Full-run checkpoint manifest: %s", checkpoint.path)

    # Deferred import: run_longmemeval imports the factories above from
    # this module — a top-level import here would be circular.
    from benchmarks.run_longmemeval import run_benchmark

    await run_benchmark(args, llm_backend, api_client, checkpoint, adapted)
