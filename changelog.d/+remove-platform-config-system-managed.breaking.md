BREAKING: `GET /admin/platform-config` (`PlatformConfigResponse`) no
longer returns `system_managed_fields` — it was always `[]` because
graph connection details live only in `.env` with no per-user override,
so there is nothing locked at the system level. Any caller reading the
key will now get nothing; no field replacement exists for `GET /admin/platform-config`.
