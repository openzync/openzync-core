"""Checkpoint manifests for resumable benchmark runs.

A manifest records the run's identity (fingerprint) and its per-question
results under ``benchmarks/results/.in_progress/``.  Manifests are written
atomically after every question, so an interrupted run loses at most the
question in flight and resumes instead of restarting.

Manifest schema (schema_version 2)::

    {
        "schema_version": 2,
        "label": "full",                  # or "baseline"
        "completed": false,
        "projects": {                     # group_id -> pinned project + ingest state
            "longmemeval-s": {
                "project_id": null,
                "ingested": false,
                "ingested_units": [],     # session external_ids fully ingested
            }
        },
        "fingerprint": {...},             # run identity — see cli.build_fingerprint
        "started_at": "2026-10-08T12:00:00+00:00",
        "updated_at": "2026-10-08T12:05:00+00:00",
        "results": [...]                  # per-question result dicts
    }

Schema v1 manifests (scalar ``project_id``/``ingested``) are still
accepted on load and synthesized into the v2 ``projects`` map; the next
``save()`` rewrites them as v2. LongMemEval is a single group, so its
v1 project lands under ``longmemeval-{variant}``; LoCoMo groups are
keyed by conversation ``sample_id``.

``ingested_units`` is an additive, optional key within schema v2 (it
stays v2 rather than bumping the version): v2 manifests written before
it existed load with an empty list. It records, per group, the session
external_ids whose ingest fully completed, so a run killed mid-ingest
resumes by skipping finished units instead of re-creating their
sessions (which the server rejects with 409).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION: int = 2
"""Current manifest schema version written by ``save()``.

Stays 2 when ``ingested_units`` was added: the key is additive/optional
within v2 (missing loads as ``[]``), and v1 still loads synthesized.
"""

RESULTS_DIR: Path = Path(__file__).resolve().parent / "results"
"""Directory holding final result JSON files and in-progress manifests."""

IN_PROGRESS_DIR: Path = RESULTS_DIR / ".in_progress"
"""Directory holding checkpoint manifests for unfinished runs."""

_REQUIRED_KEYS: tuple[str, ...] = (
    "label",
    "fingerprint",
    "started_at",
    "updated_at",
    "results",
)
"""Keys every manifest must carry for ``load`` to accept it."""


def _utcnow_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(UTC).isoformat()


def _projects_from_v1(
    manifest: dict[str, Any], fingerprint: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Synthesize the v2 ``projects`` map from a v1 scalar manifest.

    Args:
        manifest: Parsed v1 manifest (scalar ``project_id``/``ingested``).
        fingerprint: Manifest fingerprint; ``variant`` keys the group.

    Returns:
        ``{f"longmemeval-{variant}": {...}}`` when a project was pinned,
        else an empty dict.
    """
    project_id = manifest.get("project_id")
    if project_id is None:
        return {}
    group_id = f"longmemeval-{fingerprint.get('variant', 's')}"
    return {
        group_id: {
            "project_id": project_id,
            "ingested": bool(manifest.get("ingested", False)),
            "ingested_units": [],
        }
    }


class Checkpoint:
    """A resumable benchmark run: identity fingerprint plus per-question results.

    The manifest is the single source of truth for what a run has already
    answered.  Mutating methods update ``updated_at``; ``set_project``,
    ``mark_ingested``, ``mark_unit_ingested`` and ``mark_completed``
    persist immediately, while ``append_result`` leaves persistence to
    an explicit ``save`` call (the harness saves after every question).

    Attributes:
        path: Manifest file path.
        label: Run label (``"full"`` or ``"baseline"``).
        completed: Whether the run finished and its results were saved.
        projects: ``group_id -> {"project_id": str | None, "ingested":
            bool, "ingested_units": list[str]}``. ``ingested=True``
            means that group's ingest + enrichment wait completed; a
            resumed group with a project id but ``ingested=False`` was
            interrupted mid-ingest and must re-ingest (skipping the
            units in ``ingested_units``, whose sessions already exist
            server-side).
        fingerprint: Run identity dict — see ``cli.build_fingerprint``.
        started_at: ISO timestamp of run start (preserved across resumes).
        updated_at: ISO timestamp of the last manifest mutation.
        results: Per-question result dicts in completion order.
    """

    def __init__(
        self,
        path: Path,
        label: str,
        fingerprint: dict[str, Any],
        started_at: str,
        updated_at: str,
        results: list[dict[str, Any]],
        completed: bool = False,
        projects: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Initialize a checkpoint in memory.

        Prefer ``create_new`` and ``load`` — they apply the on-disk
        naming and validation rules.
        """
        self.path = path
        self.label = label
        self.completed = completed
        self.projects = projects if projects is not None else {}
        self.fingerprint = fingerprint
        self.started_at = started_at
        self.updated_at = updated_at
        self.results = results

    @classmethod
    def create_new(
        cls,
        fingerprint: dict[str, Any],
        label: str,
        projects: dict[str, dict[str, Any]] | None = None,
    ) -> Checkpoint:
        """Create a new checkpoint manifest on disk.

        Args:
            fingerprint: Run identity dict; must contain ``variant``.
            label: Run label (``"full"`` or ``"baseline"``) used in the
                manifest filename.
            projects: Per-group project pins if already known.

        Returns:
            A new ``Checkpoint`` with an empty result list, already written
            to ``results/.in_progress/run_{variant}_{label}_{ts}.json``.
        """
        variant = str(fingerprint.get("variant", "unknown"))
        # Microseconds in the filename: two manifests created within the
        # same second must never collide.
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        IN_PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        checkpoint = cls(
            path=IN_PROGRESS_DIR / f"run_{variant}_{label}_{timestamp}.json",
            label=label,
            fingerprint=dict(fingerprint),
            started_at=_utcnow_iso(),
            updated_at=_utcnow_iso(),
            results=[],
            completed=False,
            projects=dict(projects) if projects is not None else {},
        )
        checkpoint.save()
        logger.info("Created checkpoint manifest %s", checkpoint.path)
        return checkpoint

    @classmethod
    def load(cls, path: Path) -> Checkpoint:
        """Load a checkpoint manifest from disk.

        Args:
            path: Manifest JSON path.

        Returns:
            The loaded ``Checkpoint``.

        Raises:
            ValueError: If the file is not valid JSON, has an unsupported
                ``schema_version``, or is missing required keys.
        """
        with open(path) as f:
            manifest: dict[str, Any] = json.load(f)
        return cls._from_manifest(path, manifest)

    @classmethod
    def _from_manifest(cls, path: Path, manifest: dict[str, Any]) -> Checkpoint:
        """Validate a parsed manifest dict and build a ``Checkpoint``.

        Args:
            path: Manifest path (used in error messages).
            manifest: Parsed manifest contents.

        Returns:
            The validated ``Checkpoint``.

        Raises:
            ValueError: If the manifest fails any schema check.
        """
        version = manifest.get("schema_version")
        if version not in (1, 2):
            raise ValueError(
                f"{path}: unsupported schema_version {version!r} "
                f"(expected 1 or {SCHEMA_VERSION})"
            )
        missing = [key for key in _REQUIRED_KEYS if key not in manifest]
        if missing:
            raise ValueError(f"{path}: manifest missing keys: {', '.join(missing)}")
        results = manifest["results"]
        if not isinstance(results, list):
            raise ValueError(
                f"{path}: 'results' must be a list, got {type(results).__name__}"
            )
        fingerprint = manifest["fingerprint"]
        if not isinstance(fingerprint, dict):
            raise ValueError(
                f"{path}: 'fingerprint' must be an object, "
                f"got {type(fingerprint).__name__}"
            )
        if version == 1:
            projects = _projects_from_v1(manifest, fingerprint)
        else:
            raw_projects = manifest.get("projects", {})
            if not isinstance(raw_projects, dict):
                raise ValueError(
                    f"{path}: 'projects' must be an object, "
                    f"got {type(raw_projects).__name__}"
                )
            projects = raw_projects
            for group_id, group_entry in projects.items():
                if not isinstance(group_entry, dict):
                    continue
                # Additive within v2: manifests predating ingested_units
                # load with [] (see SCHEMA_VERSION note).
                group_entry.setdefault("ingested_units", [])
                ingested_units = group_entry["ingested_units"]
                if not isinstance(ingested_units, list) or not all(
                    isinstance(unit, str) for unit in ingested_units
                ):
                    raise ValueError(
                        f"{path}: projects[{group_id!r}]['ingested_units'] "
                        "must be a list of strings, got "
                        f"{type(ingested_units).__name__}"
                    )
        return cls(
            path=path,
            label=str(manifest["label"]),
            completed=bool(manifest.get("completed", False)),
            projects=projects,
            fingerprint=fingerprint,
            started_at=str(manifest["started_at"]),
            updated_at=str(manifest["updated_at"]),
            results=results,
        )

    def save(self) -> None:
        """Write the manifest atomically (temp file + ``os.replace``).

        The harness calls this after every question, so a killed run
        loses at most the question in flight.
        """
        manifest = self._to_manifest()
        tmp_path = self.path.with_suffix(".json.tmp")
        with open(tmp_path, "w") as f:
            json.dump(manifest, f, indent=2, default=str)
        os.replace(tmp_path, self.path)

    def _project_entry(self, group_id: str) -> dict[str, Any]:
        """Return (creating if needed) the mutable projects entry for a group.

        Args:
            group_id: Project group key.

        Returns:
            The group's ``{"project_id": ..., "ingested": ...,
            "ingested_units": ...}`` dict.
        """
        entry = self.projects.get(group_id)
        if not isinstance(entry, dict):
            entry = {"project_id": None, "ingested": False, "ingested_units": []}
            self.projects[group_id] = entry
        entry.setdefault("project_id", None)
        entry.setdefault("ingested", False)
        entry.setdefault("ingested_units", [])
        return entry

    def project_for(self, group_id: str) -> str | None:
        """Return the pinned project id for a group, if recorded.

        Args:
            group_id: Project group key.

        Returns:
            Project UUID string, or ``None`` when unpinned.
        """
        entry = self.projects.get(group_id)
        if not isinstance(entry, dict):
            return None
        project_id = entry.get("project_id")
        return None if project_id is None else str(project_id)

    def set_project(self, group_id: str, project_id: str) -> None:
        """Pin a group's OpenZync project id and persist the manifest.

        Resumed runs read this back instead of re-listing projects.

        Args:
            group_id: Project group key.
            project_id: Project UUID used for this group.
        """
        self._project_entry(group_id)["project_id"] = project_id
        self.updated_at = _utcnow_iso()
        self.save()
        logger.info(
            "Checkpoint %s now pins project %s for group %s",
            self.path,
            project_id,
            group_id,
        )

    def is_ingested(self, group_id: str) -> bool:
        """Return whether a group's ingest + enrichment wait completed.

        Args:
            group_id: Project group key.

        Returns:
            ``True`` only when the group was marked ingested (False
            default for unknown groups).
        """
        entry = self.projects.get(group_id)
        return isinstance(entry, dict) and bool(entry.get("ingested", False))

    def mark_ingested(self, group_id: str) -> None:
        """Record that a group's ingest + enrichment wait completed.

        The pipeline calls this right after ``_wait_for_enrichment``
        returns for the group. Resumed runs with ``ingested=False``
        re-run ingest into the pinned project instead of querying
        partial data.

        Args:
            group_id: Project group key.
        """
        self._project_entry(group_id)["ingested"] = True
        self.updated_at = _utcnow_iso()
        self.save()
        logger.info("Checkpoint %s marked ingested for group %s", self.path, group_id)

    def ingested_units(self, group_id: str) -> set[str]:
        """Return external_ids of units whose ingest fully completed.

        Args:
            group_id: Project group key.

        Returns:
            Set of session external_ids recorded by
            ``mark_unit_ingested`` (empty for unknown groups and for
            manifests predating the additive ``ingested_units`` key).
        """
        entry = self.projects.get(group_id)
        if not isinstance(entry, dict):
            return set()
        raw_units = entry.get("ingested_units", [])
        if not isinstance(raw_units, list):
            return set()
        return {unit for unit in raw_units if isinstance(unit, str)}

    def mark_unit_ingested(self, group_id: str, external_id: str) -> None:
        """Record one unit's completed ingest and persist immediately.

        The pipeline calls this right after a unit's final batch POST
        succeeds, before touching the next unit. A kill mid-group then
        resumes by skipping these units (their sessions already exist
        server-side — re-creating them would 409) and re-ingesting only
        the rest. Entries are kept after ``mark_ingested`` as an audit
        trail of what was sent.

        Args:
            group_id: Project group key.
            external_id: Session external_id of the completed unit.
        """
        entry = self._project_entry(group_id)
        units = entry.get("ingested_units")
        if not isinstance(units, list):
            units = []
            entry["ingested_units"] = units
        if external_id not in units:
            units.append(external_id)
        self.updated_at = _utcnow_iso()
        self.save()
        logger.info(
            "Checkpoint %s marked unit %s ingested for group %s",
            self.path,
            external_id,
            group_id,
        )

    def append_result(self, entry: dict[str, Any]) -> None:
        """Append a per-question result and refresh ``updated_at``.

        Persistence is an explicit ``save()`` call so the caller controls
        write frequency (the harness saves after every question).

        Args:
            entry: Per-question result dict; must contain an ``id`` key.

        Raises:
            ValueError: If ``entry`` has no ``id`` key.
        """
        if "id" not in entry:
            raise ValueError(f"result entry missing 'id' key: {sorted(entry)}")
        self.results.append(entry)
        self.updated_at = _utcnow_iso()

    def completed_ids(self) -> set[str]:
        """Return the ids of questions already recorded in this manifest.

        Returns:
            Set of question id strings (the ``id`` field of each stored
            result entry).
        """
        return {str(entry["id"]) for entry in self.results if "id" in entry}

    def mark_completed(self) -> None:
        """Mark the run complete and persist the manifest.

        The manifest stays in ``results/.in_progress/`` for audit; the
        human-readable results live in the timestamped files beside it.
        """
        self.completed = True
        self.updated_at = _utcnow_iso()
        self.save()
        logger.info("Checkpoint %s marked completed", self.path)

    def _to_manifest(self) -> dict[str, Any]:
        """Serialize the checkpoint to the manifest schema.

        Returns:
            A dict with exactly the schema_version 2 keys.
        """
        # Normalize additive key so every written group entry carries it,
        # even if constructed in memory without one.
        for group_entry in self.projects.values():
            if isinstance(group_entry, dict):
                group_entry.setdefault("ingested_units", [])
        return {
            "schema_version": SCHEMA_VERSION,
            "label": self.label,
            "completed": self.completed,
            "projects": self.projects,
            "fingerprint": self.fingerprint,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "results": self.results,
        }
