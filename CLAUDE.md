# Commands
- Install: `python -m pip install --require-hashes -r requirements.txt -r requirements-dev.txt`
- Tests: `python -m pytest -q tests` (one file: `python -m pytest -q tests/test_features.py`)
- If tool names or parameters change: `UPDATE_SNAPSHOT=1 python -m pytest -q tests/test_features.py`, and refresh the connector in claude.ai.

# Public repo
- This is a template other people deploy: no personal data, tokens, the connector's secret path or full connector URL. Commits use a GitHub noreply e-mail (CI checks it).
- The paid coach method (`skills/garmin-run-coach/`) never lives here (`test_paid_coach_never_in_public_repo`).
- `.claude/hooks/verificar_push.py` runs the tests and a secret scan before any push, and blocks force pushes to `main`.

# Conventions
- Tools that change something in Garmin show the change with `apply=false` and apply it only after the user says yes. The list of tools that write is `WRITE_TOOLS` in `tests/test_security.py`.
- Before proposing security changes, read `SECURITY.md`: what is protected and what the design accepts.
- Diagnose from the host logs first (lines starting with `llamada`, explained in the README). Log lines never include arguments, answers or error text.
- Errors go through `_scrub`: no paths, tokens or internal details.
