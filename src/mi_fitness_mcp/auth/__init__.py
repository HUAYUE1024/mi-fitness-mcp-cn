"""Authentication helpers for Mi Fitness cloud API.

Uses the OS keyring (DPAPI / Keychain / Secret Service) on desktops and falls back
to the AES-256-GCM encrypted local vault when MI_FITNESS_SECRET_KEY or
MI_FITNESS_SECRET_KEY_FILE is configured (e.g. headless Linux servers or Docker).
Never stores credentials in plaintext.
"""

import logging

from mi_fitness_mcp.security import (
    SERVICE_NAME,
    delete_secret,
    load_secret,
    secret_vault_configured,
    store_secret,
)

logger = logging.getLogger(__name__)

ACCOUNT_NAME = "mi_fitness_auth"
_USER_KEY = f"{ACCOUNT_NAME}_user_id"
_TOKEN_KEY = f"{ACCOUNT_NAME}_pass_token"


def save_mi_fitness_token(user_id: str, pass_token: str) -> None:
    if not (store_secret(_USER_KEY, user_id) and store_secret(_TOKEN_KEY, pass_token)):
        if secret_vault_configured():
            msg = (
                "Failed to write credentials to the encrypted secret vault. "
                "Verify MI_FITNESS_SECRET_KEY / MI_FITNESS_SECRET_KEY_FILE matches any existing vault."
            )
        else:
            msg = (
                "No OS keyring backend is available (e.g. headless Linux or Docker). "
                "Set MI_FITNESS_SECRET_KEY or MI_FITNESS_SECRET_KEY_FILE to enable "
                "AES-256-GCM encrypted local credential storage (plaintext storage is not used)."
            )
        logger.error(msg)
        raise RuntimeError(msg)


def load_mi_fitness_token() -> tuple[str | None, str | None]:
    user_id = load_secret(_USER_KEY)
    pass_token = load_secret(_TOKEN_KEY)
    return user_id, pass_token


def delete_mi_fitness_token() -> None:
    delete_secret(_USER_KEY)
    delete_secret(_TOKEN_KEY)


__all__ = [
    "ACCOUNT_NAME",
    "SERVICE_NAME",
    "delete_mi_fitness_token",
    "load_mi_fitness_token",
    "save_mi_fitness_token",
]
