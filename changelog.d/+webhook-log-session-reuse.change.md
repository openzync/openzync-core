Fix webhook delivery logging opening a DB engine per row: _log_delivery reuses the worker ctx db_session_factory when present, engine fallback only when absent.
