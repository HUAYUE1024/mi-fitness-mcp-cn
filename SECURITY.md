# Security Policy

## Supported Versions

Security fixes are released on the latest minor release line (`0.7.x`). Older minor versions do not receive backports.

## Credential Storage & Privacy Model

- **Desktops (Windows / macOS / Linux desktop):** Mi Fitness `passToken` credentials and API key secrets are stored exclusively in the operating system keyring (Windows DPAPI, macOS Keychain, Linux Secret Service).
- **Headless Linux / Docker servers:** When no OS keyring is available, set `MI_FITNESS_SECRET_KEY` or `MI_FITNESS_SECRET_KEY_FILE` (e.g., a Docker secret at `/run/secrets/mi_fitness_key`). Secrets are encrypted at rest with **AES-256-GCM** using a Scrypt-derived key in `secrets.enc` (`0600` permissions). Plaintext credential storage is never used.
- **Local-only by default:** The HTTP server binds to `127.0.0.1` with a strict Host header allowlist (DNS rebinding protection), loopback CORS policy, strict Content Security Policy (`script-src 'self'`), and zero third-party network requests. See [docs/PRIVACY.md](docs/PRIVACY.md) for the full outbound audit.

## Safe Usage

- Never commit local configuration files, SQLite databases (`*.db`), encrypted vaults (`secrets.enc`), `.env` files, or captured payloads.
- Avoid passing `passToken` directly in shell command lines where it may be logged in shell history; prefer interactive `mi-fitness-mcp setup` or QR login.
- Treat any leaked `passToken` as compromised: revoke sessions in the Xiaomi Account Security Center and re-authenticate.
- Before binding the HTTP server to a non-loopback address (`--host 0.0.0.0`), always set both `MI_FITNESS_API_KEY` and `MI_FITNESS_ADMIN_KEY`.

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
