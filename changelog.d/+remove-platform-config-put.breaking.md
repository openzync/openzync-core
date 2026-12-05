BREAKING: `PUT /admin/platform-config` (`replace_platform_config`) is removed.
It was a merge-alias for `PATCH /admin/platform-config` — never a true replace
— with zero in-repo callers outside tests. Use `PATCH /admin/platform-config`
for partial updates instead. The PATCH endpoint's behaviour is unchanged.
