"""``FakeConfigurationService`` with what declaring a source's attributes needs of the real service."""

from app.config.configuration_service import ConfigSnapshot
from tests.support.config_service import FakeConfigurationService


class SchemaConfig(FakeConfigurationService):
    async def create_config_if_absent(self, key: str, value: object, **_: object) -> bool:
        return await super().create_config_if_absent(key, value)

    async def compare_and_set_config(self, key: str, expected: object, new: object) -> bool:
        if await self.get_config(key) != expected:
            return False
        return await self.set_config(key, new)

    async def read_config_for_update(self, key: str) -> ConfigSnapshot:
        return ConfigSnapshot(await self.get_config(key), b"stored")

    async def delete_config_if_unchanged(self, key: str, snapshot: ConfigSnapshot) -> None:
        if await self.get_config(key) == snapshot.value:
            await self.delete_config(key)
