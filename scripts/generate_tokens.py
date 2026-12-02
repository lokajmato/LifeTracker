"""Generate cryptographically secure 256-bit hex tokens for ingest clients."""

import secrets

TOKEN_ENV_KEYS = (
    "INGEST_TOKEN_IPHONE",
    "INGEST_TOKEN_PC_HOME",
    "INGEST_TOKEN_LAPTOP_FIELD",
)


def generate_device_tokens() -> dict[str, str]:
    """Return a mapping of device ingest env var names to fresh 256-bit hex tokens."""
    return {key: secrets.token_hex(32) for key in TOKEN_ENV_KEYS}


if __name__ == "__main__":
    for env_key, token in generate_device_tokens().items():
        print(f"{env_key}={token}")
