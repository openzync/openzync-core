"""Dataset adapters normalizing LongMemEval/LoCoMo into benchmark units.

One adapter per benchmark produces a common ``BenchmarkData`` shape —
project groups (one ingest target per group), ingest units (one session
per unit), and QA entries — so the pipeline in ``run_longmemeval`` is
benchmark-agnostic. LongMemEval uses a single group/project; LoCoMo uses
one project per conversation.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from benchmarks.longmemeval_utils import is_abstention

logger = logging.getLogger(__name__)

LOCOMO_CATEGORY_NAMES: dict[int, str] = {
    1: "multi-hop",
    2: "temporal-reasoning",
    3: "open-domain",
    4: "single-hop",
    5: "adversarial",
}
"""LoCoMo numeric QA categories mapped to canonical names."""


@dataclass
class QuestionEntry:
    """One QA question with its ground truth and routing metadata.

    Attributes:
        question_id: Stable question id (also the checkpoint result id).
        question: Question text sent to search/context/judge.
        expected_answer: Ground-truth answer string. For LoCoMo category
            5 this is the adversarial (false-premise) answer.
        question_type: Category label for per-category reporting.
        abstention: Whether the correct verdict is abstention-inverted.
        adversarial: Whether this is a LoCoMo adversarial (category 5)
            question — judged by premise non-support, excluded from R@k.
        group_id: Owning project group (see ``ProjectGroup``).
    """

    question_id: str
    question: str
    expected_answer: str
    question_type: str
    abstention: bool
    adversarial: bool
    group_id: str


@dataclass
class IngestUnit:
    """One ingestible session: its external id and flattened messages.

    Attributes:
        external_id: Session external id unique within the project.
        messages: ``{"role": str, "content": str}`` dicts in chat order.
    """

    external_id: str
    messages: list[dict[str, str]]


@dataclass
class ProjectGroup:
    """A set of ingest units targeted at one project, plus its questions.

    Attributes:
        group_id: Checkpoint key pinning this group's project.
        project_name: Deterministic server-side project name.
        allow_legacy_fallback: Whether the legacy substring project
            lookup (priority 2) may reuse another project's data. True
            only for LongMemEval, whose historical projects predate the
            deterministic naming.
        units: Sessions to ingest into the group's project.
    """

    group_id: str
    project_name: str
    allow_legacy_fallback: bool
    units: list[IngestUnit] = field(default_factory=list)


@dataclass
class BenchmarkData:
    """Normalized benchmark dataset: project groups plus QA entries.

    Attributes:
        benchmark: ``"longmemeval"`` or ``"locomo"``.
        variant: Dataset variant key (``"s"``/``"oracle"``/``"locomo"``).
        groups: Project groups in deterministic order.
        entries: QA entries in deterministic dataset order.
        dataset_sha256: Upstream dataset *file* sha256, when the loader
            pins one (LoCoMo); ``None`` for LongMemEval, whose identity
            is the question-id hash in the fingerprint.
    """

    benchmark: str
    variant: str
    groups: list[ProjectGroup]
    entries: list[QuestionEntry]
    dataset_sha256: str | None = None


def _flatten_messages(
    haystack_sessions: list[list[dict[str, Any]]],
) -> list[dict[str, str]]:
    """Flatten LongMemEval sessions into a single message list.

    Args:
        haystack_sessions: List of sessions, each a list of
            ``{role, content}`` dicts.

    Returns:
        A single flat list of ``{"role": str, "content": str}`` dicts.

    Raises:
        TypeError: If ``haystack_sessions`` is not a list.
    """
    if not isinstance(haystack_sessions, list):
        raise TypeError(
            f"Expected list of sessions, got {type(haystack_sessions).__name__}. "
            "LongMemEval shape: haystack_sessions = [[{role, content}, ...], ...]"
        )

    flat: list[dict[str, str]] = []
    for session_idx, session in enumerate(haystack_sessions):
        if not isinstance(session, list):
            logger.warning(
                "Session %d is %s, expected list — skipping",
                session_idx,
                type(session).__name__,
            )
            continue
        for msg in session:
            flat.append(
                {
                    "role": msg.get("role", "user"),
                    "content": msg.get("content", ""),
                }
            )
    return flat


def _as_str(value: Any) -> str:
    """Return ``""`` for ``None``, else ``str(value)``.

    Args:
        value: Raw dataset value (may be ``None``/``int``/``str``).

    Returns:
        String form of the value.
    """
    return "" if value is None else str(value)


def adapt_longmemeval(dataset: list[dict[str, Any]], variant: str) -> BenchmarkData:
    """Adapt LongMemEval entries into the common benchmark shape.

    One group/project for the whole dataset, one ingest unit (session)
    per entry — preserving the historical single-project layout and the
    legacy substring fallback.

    Args:
        dataset: LongMemEval question entries, already limit-sliced.
        variant: Dataset variant key (``"s"`` or ``"oracle"``).

    Returns:
        Normalized ``BenchmarkData`` with entries in dataset order.
    """
    group_id = f"longmemeval-{variant}"
    group = ProjectGroup(
        group_id=group_id,
        project_name=f"longmemeval-benchmark-{variant}",
        allow_legacy_fallback=True,
    )
    entries: list[QuestionEntry] = []
    for idx, entry in enumerate(dataset):
        raw_qid = entry.get("question_id")
        question_id = str(idx) if raw_qid is None else str(raw_qid)
        raw_expected = entry.get("answer") or entry.get("expected_answer") or ""
        entries.append(
            QuestionEntry(
                question_id=question_id,
                question=_as_str(entry.get("question")),
                expected_answer=_as_str(raw_expected),
                question_type=str(entry.get("question_type") or "unknown"),
                abstention=is_abstention(question_id),
                adversarial=False,
                group_id=group_id,
            )
        )
        group.units.append(
            IngestUnit(
                external_id=f"longmemeval_{question_id}",
                messages=_flatten_messages(entry.get("haystack_sessions", [])),
            )
        )
    return BenchmarkData(
        benchmark="longmemeval",
        variant=variant,
        groups=[group],
        entries=entries,
    )


def _locomo_units(conversation: dict[str, Any], sample_id: str) -> list[IngestUnit]:
    """Build ingest units from one LoCoMo conversation dict.

    Sessions are the ``session_N`` keys whose value is a list, taken in
    numeric order; ``session_N_date_time`` siblings and gaps (a missing
    ``session_20``) are skipped. Both speakers are ingested with
    ``role="user"`` — speaker identity is carried in the content prefix
    (``[{session_date_time}] {speaker}: {text}``) because the server
    restricts roles to user|assistant|system|tool. ``img_url`` is dropped;
    a ``blip_caption`` is appended as `` [image: {caption}]``.

    Args:
        conversation: The sample's ``conversation`` dict.
        sample_id: Conversation sample id (e.g. ``"conv-26"``).

    Returns:
        One ``IngestUnit`` per list-valued session, in session order.
    """
    session_keys: list[tuple[int, str]] = []
    for key in conversation:
        if not key.startswith("session_") or key.endswith("_date_time"):
            continue
        suffix = key[len("session_") :]
        if suffix.isdigit() and isinstance(conversation[key], list):
            session_keys.append((int(suffix), key))

    units: list[IngestUnit] = []
    for number, key in sorted(session_keys):
        date_time = _as_str(conversation.get(f"session_{number}_date_time"))
        messages: list[dict[str, str]] = []
        for turn in conversation[key]:
            if not isinstance(turn, dict):
                continue
            speaker = _as_str(turn.get("speaker"))
            text = _as_str(turn.get("text"))
            prefix = f"[{date_time}] " if date_time else ""
            content = f"{prefix}{speaker}: {text}"
            blip_caption = turn.get("blip_caption")
            if blip_caption:
                content += f" [image: {blip_caption}]"
            if not content.strip():
                continue
            messages.append({"role": "user", "content": content})
        units.append(
            IngestUnit(
                external_id=f"locomo_{sample_id}_s{number}",
                messages=messages,
            )
        )
    return units


def adapt_locomo(
    raw: list[dict[str, Any]],
    *,
    limit_conversations: int | None,
    benchmark_limit: int | None,
) -> BenchmarkData:
    """Adapt LoCoMo samples into the common benchmark shape.

    One project group per conversation. ``benchmark_limit`` is a global
    QA cap applied across adapted entries (in file order) *after* the
    ``limit_conversations`` cap. Groups left with zero entries after the
    cap are dropped — capped-out conversations are not ingested.

    Category 5 (adversarial) entries carry ``adversarial_answer`` as the
    expected answer plus both ``abstention`` and ``adversarial`` flags,
    so the judge inverts (correct iff the context does not support the
    false premise) while R@k excludes them from its denominators.

    Args:
        raw: Parsed ``locomo10.json`` samples in file order.
        limit_conversations: Max conversations to adapt (``None`` = all).
        benchmark_limit: Global QA cap (``None`` = all adapted entries).

    Returns:
        Normalized ``BenchmarkData`` (``dataset_sha256`` left ``None``
        for ``cli.main`` to stamp from the loader).
    """
    selected = raw[:limit_conversations] if limit_conversations is not None else raw

    groups: list[ProjectGroup] = []
    entries: list[QuestionEntry] = []
    for sample in selected:
        sample_id = _as_str(sample.get("sample_id"))
        groups.append(
            ProjectGroup(
                group_id=sample_id,
                project_name=f"locomo-benchmark-{sample_id}",
                allow_legacy_fallback=False,
                units=_locomo_units(sample.get("conversation") or {}, sample_id),
            )
        )
        for idx, qa in enumerate(sample.get("qa") or []):
            raw_category = qa.get("category")
            try:
                category = int(raw_category)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                category = 0
            is_adversarial = category == 5
            expected_raw = (
                qa.get("adversarial_answer") if is_adversarial else qa.get("answer")
            )
            entries.append(
                QuestionEntry(
                    question_id=f"{sample_id}_q{idx}",
                    question=_as_str(qa.get("question")),
                    expected_answer=_as_str(expected_raw),
                    question_type=LOCOMO_CATEGORY_NAMES.get(category, "other"),
                    abstention=is_adversarial,
                    adversarial=is_adversarial,
                    group_id=sample_id,
                )
            )

    if benchmark_limit is not None:
        entries = entries[:benchmark_limit]
    # Capped-out conversations are not ingested: drop groups with no
    # surviving entries (also drops QA-less conversations when uncapped).
    live_group_ids = {entry.group_id for entry in entries}
    groups = [group for group in groups if group.group_id in live_group_ids]

    return BenchmarkData(
        benchmark="locomo",
        variant="locomo",
        groups=groups,
        entries=entries,
    )
