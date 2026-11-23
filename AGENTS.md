# YT Music development

Read this file and `README.md` before changes. Prefer Python.

- This is a separate optional YT Library plugin. Use public, feature-negotiated
  host services; never open the core database or copy its credentials.
- Preserve exact listening occurrences and the distinction between Google
  activity and the coarse YTM feed. Never infer YTM use from a music category.
- Keep cookies, config, databases and personal captures out of Git.
- Run local unit tests, Python compilation, Ruff and `git diff --check`.
- Browser changes require live QA, reload and rapid-input checks. Runtime changes
  require the host's `scripts\service.ps1` restart and API smoke checks.
- Commit verified coherent work with a substantive body. Push only if requested.
