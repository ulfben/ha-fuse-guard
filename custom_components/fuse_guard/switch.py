"""One switch per switched load: whether the guard may shed it."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FuseGuardConfigEntry
from .const import CONF_LOAD_ID, CONF_NAME
from .entity import FuseGuardEntity
from .guard import FuseGuard


async def async_setup_entry(
    hass: HomeAssistant, entry: FuseGuardConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    guard = entry.runtime_data
    async_add_entities(AllowShedSwitch(guard, load) for load in guard.shedding.loads)


class AllowShedSwitch(FuseGuardEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:power-plug-outline"

    def __init__(self, guard: FuseGuard, load: dict[str, Any]) -> None:
        self.key = load[CONF_LOAD_ID]
        super().__init__(guard, "allow_shedding")
        self._attr_unique_id = f"{guard.entry.entry_id}_allow_shed_{self.key}"
        self._attr_translation_placeholders = {"load": load[CONF_NAME]}

    @property
    def is_on(self) -> bool:
        return self.guard.shedding.enabled.get(self.key, True)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.guard.async_set_shed_enabled(self.key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.guard.async_set_shed_enabled(self.key, False)
