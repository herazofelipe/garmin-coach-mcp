# Security

## Reporting a problem
Please don't put secrets, connector URLs or exploit details in a public issue. If the
**Security** tab offers *Report a vulnerability*, use it; otherwise open an issue that only says
you found a security problem, and wait for a private way to share it. Never post your own
connector URL or Garmin data, even to show a bug.

## Threat model
For anyone (person or AI) who deploys or changes this server.

**Who uses it and where it runs.** One runner per deployment, from their own Claude account. One
process on the runner's own Render service, reachable over HTTPS. There are no shared accounts.

**What would hurt most, in order**
1. Garmin e-mail, password and tokens: they give the whole account.
2. The connector URL (`MCP_SECRET` / `MCP_PATH`): whoever has it can read everything and change things in Garmin.
3. Health and location data: HRV, sleep, menstrual cycle, GPS start points (often home).
4. Garmin blocking the account after too many logins or requests.

**What could go wrong, and what stops it**

| Path | Protection |
|---|---|
| Internet scanners | Only `/health` and the secret path exist; the server won't start in the cloud without a secret |
| A secret committed by mistake | gitleaks in CI, a pre-push hook for Claude Code, scrubbed errors, secret path masked in request logs |
| Instructions hidden in text (activity names, courses) | Treated as data; deleting asks first, account settings need `apply=true` |
| Malicious or vulnerable dependency | Hash-pinned versions, `pip-audit`, actions pinned by commit |
| Host logs | One line per call: tool, result, timing. Never arguments, answers or error text |

**What this design accepts**
- The URL is the only key; there is no second login. Treat it like a password.
- Automatic login needs a Garmin account without two-step verification, and its password in
  Render's environment variables. If you don't accept that, use `GARMIN_TOKENS` only and renew
  it by hand when it expires.
- When it starts, the server prints the full connector path once in your own host's logs, because
  that is where you copy it from. Never share those logs or a screenshot of them.
- Tool names appear in your own host's logs, so they show which features you use.

**Rules for changes**
- No secret or full connector URL in the repo, an issue or a third-party service.
- Nothing is deleted or changed in Garmin without the user's yes. New tools that write go in
  `WRITE_TOOLS` (`tests/test_security.py`).
- Don't add login retries: the 10-minute pause after a rejected login is deliberate.
- New log lines never include arguments, answers or error text.

## If something leaks
1. **Connector URL:** set a new `MCP_SECRET` (or `MCP_PATH`) in Render, redeploy, update the connector in Claude.
2. **Garmin password or tokens:** change the password at Garmin first, then update Render.
3. **Garmin Personal API key:** revoke it in Garmin Connect and create another.
4. Deleting a secret from the repo is not enough, because it stays in the history: replace it first.
