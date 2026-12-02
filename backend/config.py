import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    livekit_url: str  # API -> LiveKit, inside Docker
    livekit_public_url: str  # browser -> LiveKit
    livekit_api_key: str
    livekit_api_secret: str
    internal_token: str
    operator_key: str

    @classmethod
    def from_env(cls) -> "Settings":
        # Fail at startup rather than on the first call. An empty secret must never be valid.
        values = {name: os.environ.get(name.upper(), "") for name in cls.__dataclass_fields__}
        if missing := [name.upper() for name, value in values.items() if not value]:
            raise RuntimeError(f"missing environment variables: {', '.join(missing)}")
        return cls(**values)
