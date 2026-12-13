"""A config service holding the JWT secrets: a scoped client mints its service token with it, and a route verifies it."""

JWT_SECRET = "session-secret-for-tests"
SCOPED_JWT_SECRET = "scoped-secret-for-tests"


class SecretsConfig:
    async def get_config(self, key, **kwargs) -> dict[str, str]:
        return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_JWT_SECRET}
