"""Authentication helpers for Mi Fitness cloud API.

Uses the OS keyring (DPAPI / Keychain / Secret Service) on desktops and falls back
to the AES-256-GCM encrypted local vault when MI_FITNESS_SECRET_KEY or
MI_FITNESS_SECRET_KEY_FILE is configured (e.g. headless Linux servers or Docker).
Never stores credentials in plaintext.
"""

import logging

from mi_fitness_mcp import config as config_store
from mi_fitness_mcp.security import (
    SERVICE_NAME,
    delete_secrets,
    load_secret,
    secret_vault_configured,
    store_secrets,
)

logger = logging.getLogger(__name__)

ACCOUNT_NAME = "mi_fitness_auth"
_USER_KEY = f"{ACCOUNT_NAME}_user_id"
_TOKEN_KEY = f"{ACCOUNT_NAME}_pass_token"


def save_mi_fitness_token(user_id: str, pass_token: str) -> None:
    if not store_secrets({_USER_KEY: user_id, _TOKEN_KEY: pass_token}):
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


def load_mi_fitness_token(*, strict: bool = False) -> tuple[str | None, str | None]:
    user_id = load_secret(_USER_KEY, strict=strict)
    pass_token = load_secret(_TOKEN_KEY, strict=strict)
    return user_id, pass_token


def delete_mi_fitness_token() -> None:
    delete_secrets((_USER_KEY, _TOKEN_KEY))


def load_default_account() -> tuple[config_store.Config, str | None, str | None]:
    """Read the account and its configuration under the same lock as setup."""
    with config_store.config_lock():
        config = config_store.load_config(initialize=False)
        if config.mode != "mi_fitness_cloud":
            return config, None, None
        return config, *load_mi_fitness_token()


def _restore_default_tokens(previous: tuple[str | None, str | None]) -> None:
    present = {key: value for key, value in zip((_USER_KEY, _TOKEN_KEY), previous, strict=True) if value is not None}
    if present and not store_secrets(present):
        raise RuntimeError("Restoring default credentials failed")
    delete_secrets(key for key in (_USER_KEY, _TOKEN_KEY) if key not in present)
    if load_mi_fitness_token(strict=True) != previous:
        raise RuntimeError("Restoring default credentials failed verification")


def save_default_account(
    user_id: str, pass_token: str, region: str, *, first_setup: bool = False
) -> tuple[config_store.Config, str | None, str | None]:
    """Save the default account without publishing a partial setup on failure."""
    with config_store.config_lock():
        try:
            config = config_store.load_config(initialize=False)
        except (OSError, ValueError):
            if first_setup:
                raise
            config = config_store.Config()

        previous = load_mi_fitness_token(strict=True)
        if first_setup:
            if config.mode != "not_configured":
                return config, *previous
            if previous[0] and previous[1]:
                if previous[0] != user_id:
                    return config, *previous
                # Repair a same-account legacy partial setup without replacing its token.
                pass_token = previous[1]

        config = config.model_copy(update={"mode": "mi_fitness_cloud", "region": region})
        changed = previous != (user_id, pass_token)
        if changed:
            save_mi_fitness_token(user_id, pass_token)
        try:
            config_store.save_config(config)
        except BaseException:
            if changed:
                try:
                    _restore_default_tokens(previous)
                except Exception as exc:
                    raise RuntimeError("Default setup failed and credential rollback also failed") from exc
            raise
        return config, user_id, pass_token


__all__ = [
    "ACCOUNT_NAME",
    "SERVICE_NAME",
    "delete_mi_fitness_token",
    "load_default_account",
    "load_mi_fitness_token",
    "save_default_account",
    "save_mi_fitness_token",
]
