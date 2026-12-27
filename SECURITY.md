# Security Policy

## Supported Versions

Security fixes target the latest published minor release line. Older minor versions do not receive backports.

## Credential Storage & Privacy Model

- **Without an application vault key:** `--demo` needs no real credential store. A single-user install bound to `127.0.0.1` can omit the vault key if a working OS keyring is available (for example, macOS Keychain or Linux Secret Service). No temporary vault key or plaintext fallback is generated. Without a working keyring, real credential storage fails unless the encrypted vault is configured.
- **Shared, network-facing, and persistent Docker deployments:** Configure a stable, high-entropy `MI_FITNESS_SECRET_KEY` or `MI_FITNESS_SECRET_KEY_FILE` before sharing the service, binding to non-loopback interfaces, or reusing/backing up a container credential volume. The vault uses Scrypt and AES-256-GCM in `secrets.enc` (`0600` permissions). Keep a separate secure backup of the key; if it is lost, the old vault cannot be decrypted and you must set up fresh credentials. A vault key does not replace the HTTP access and admin keys below.
- **Local-only by default:** The HTTP server binds to `127.0.0.1` with a strict Host header allowlist (DNS rebinding protection), same-origin browser checks, strict Content Security Policy (`script-src 'self'` plus the pinned SHA-256 hash of the bundled Annual Report script on the dashboard for authenticated Blob previews, and per-request `nonce` on `/api/annual-report/html`), and zero third-party network requests. See [docs/PRIVACY.md](docs/PRIVACY.md) for the full outbound audit.

## Safe Usage

- Never commit local configuration files, SQLite databases (`*.db`), encrypted vaults (`secrets.enc`), `.env` files, or captured payloads.
- Avoid passing `passToken` directly in shell command lines where it may be logged in shell history; prefer interactive `mi-fitness-mcp setup` or QR login.
- Treat any leaked `passToken` as compromised: revoke sessions in the Xiaomi Account Security Center and re-authenticate.
- Before binding the HTTP server to a non-loopback address (`--host 0.0.0.0`), set `MI_FITNESS_API_KEY` (required). Remote or static-key administration is disabled unless a distinct `MI_FITNESS_ADMIN_KEY` is set. On a single-user loopback `mi-fitness-mcp dashboard` launch with neither static key set, a per-launch local unlock secret (`HttpOnly; SameSite=Strict` session cookie, 24h max, invalidated on restart) is enabled by default for local browser convenience; disable it explicitly with `MI_FITNESS_DASHBOARD_NO_SESSION=1`. Use TLS for remote traffic; forwarded headers do not grant local privileges. Rotate keys if historical copies may have been disclosed.

## Reporting a Vulnerability

**Please do not report security vulnerabilities or secret leaks in public GitHub issues.**

1. **Preferred — GitHub Private Vulnerability Reporting:**
   Use the **Security → Advisories → Report a vulnerability** form at:
   https://github.com/HUAYUE1024/mi-fitness-mcp-cn/security/advisories/new
2. **Alternative:** Contact the maintainer (`@HUAYUE1024`) via GitHub profile email if private advisories are unavailable.

### What to Include

- Affected version (`mi-fitness-mcp --version`) and OS / deployment mode (desktop, headless Linux, Docker).
- Minimal steps to reproduce and expected vs. actual security impact.
- Never include live `passToken`, `ssecurity`, cookies, or real personal health data in your report.

### Response Timeline

- **Acknowledgement:** within 72 hours.
- **Triage & fix target:** within 14 days for confirmed high/critical issues, with coordinated disclosure once a patched release is published.
