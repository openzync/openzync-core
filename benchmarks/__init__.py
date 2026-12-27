"""Benchmark harness — a standalone CLI, not a test suite.

Run from the repository root with ``python -m benchmarks``. The harness
ingests LongMemEval (default) or LoCoMo (``--benchmark locomo``, one
project per conversation) conversations into a live OpenZync instance,
measures retrieval quality (R@k) and retrieval-judge accuracy, and
checkpoints every question so interrupted runs resume instead of
restarting.

Modules:
    - ``cli`` — argument parsing, env loading, dependency factories, and
      checkpoint resolution (``--fresh`` / ``--resume``).
    - ``dataset_adapter`` — normalizes LongMemEval/LoCoMo datasets into
      project groups, ingest units, and QA entries.
    - ``checkpoint`` — manifest management under ``results/.in_progress/``.
    - ``run_longmemeval`` — the benchmark flow itself (both benchmarks).
"""
