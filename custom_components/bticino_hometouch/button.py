"""One button per configured entrance (opening pulse) and per camera (new picture)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HometouchConfigEntry
from .api import ApiError
from .const import CONF_SECOND_CAMERA, DEFAULT_SECOND_CAMERA
from .entity import HometouchEntity

# Why a new picture could not be taken, as shown to the user.
OPEN_ERRORS = {
    "sip_unavailable": "il HOMETOUCH non è collegato da 20 secondi; se succede ancora, riavvialo",
    "rejected": "il HOMETOUCH ha rifiutato il comando",
    "send_failed": "comando non inviato al HOMETOUCH",
    "entrance_busy": "un'altra apertura è in corso",
    "staircase_light_disabled": "la luce scale non è configurata",
}
REFRESH_ERRORS = {
    "live_running": "è in corso una live: la foto si aggiorna quando finisce",
    "incoming_call_active": "sta suonando: la foto della suonata arriva da sola",
    "call_already_running": "il videocitofono è occupato in un'altra chiamata",
    "no_video": "il videocitofono non ha mandato video",
    "no_picture": "nessun fotogramma ricevuto",
}


async def async_setup_entry(hass: HomeAssistant, entry: HometouchConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    hub = entry.runtime_data
    buttons: list[ButtonEntity] = (
        [HometouchOpenButton(hub, name) for name in hub.entrances] if hub.info.get("opening_enabled") else [])
    if hub.info.get("staircase_light"):
        buttons.append(HometouchStaircaseLightButton(hub))
    for camera in sorted(hub.sources):
        name = (entry.options.get(CONF_SECOND_CAMERA) or DEFAULT_SECOND_CAMERA).strip()[:64] or DEFAULT_SECOND_CAMERA
        buttons.append(HometouchRefreshPictureButton(hub, camera, name if camera else None))
    # Buttons of entrances removed or renamed in the options do not linger as unavailable.
    current = {button.unique_id for button in buttons}
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.domain == "button" and item.unique_id not in current:
            registry.async_remove(item.entity_id)
    async_add_entities(buttons)


class HometouchOpenButton(HometouchEntity, ButtonEntity):
    _attr_translation_key = "open_entrance"
    _attr_icon = "mdi:gate-open"

    def __init__(self, hub, entrance: str) -> None:
        super().__init__(hub, f"open_{entrance}")
        self.entrance = entrance
        self._attr_translation_placeholders = {"entrance": entrance.replace("_", " ").title()}
        # Lets automations and the ring blueprint match the button to the detected entrance.
        self._attr_extra_state_attributes = {"entrance": entrance}

    async def async_press(self) -> None:
        try:
            result = await self.hub.api.open_entrance(self.entrance)
        except ApiError as err:
            raise HomeAssistantError(f"Apertura non inviata: {err}") from err
        if not result.get("ok"):
            error = result.get("error")
            raise HomeAssistantError(f"Apertura non riuscita: {OPEN_ERRORS.get(error, error)}")


class HometouchStaircaseLightButton(HometouchEntity, ButtonEntity):
    """Switches the entrance panel's staircase light (a single OpenWebNet frame)."""

    _attr_translation_key = "staircase_light"
    _attr_icon = "mdi:stairs"

    def __init__(self, hub) -> None:
        super().__init__(hub, "staircase_light")

    async def async_press(self) -> None:
        try:
            result = await self.hub.api.staircase_light()
        except ApiError as err:
            raise HomeAssistantError(f"Luce scale non inviata: {err}") from err
        if not result.get("ok"):
            error = result.get("error")
            raise HomeAssistantError(f"Luce scale non riuscita: {OPEN_ERRORS.get(error, error)}")


class HometouchRefreshPictureButton(HometouchEntity, ButtonEntity):
    """Takes a new picture with a short camera call (at most one every 30 s)."""

    _attr_icon = "mdi:camera-retake"

    def __init__(self, hub, camera: int, name: str | None) -> None:
        super().__init__(hub, "refresh_picture" if camera == 0 else f"refresh_picture_{camera}")
        self.camera = camera
        if name is None:
            self._attr_translation_key = "refresh_picture"
        else:
            self._attr_translation_key = "refresh_picture_named"
            self._attr_translation_placeholders = {"camera": name}

    async def async_press(self) -> None:
        reason = await self.hub.async_refresh_picture(self.camera)
        if reason:
            raise HomeAssistantError(f"Foto non aggiornata: {REFRESH_ERRORS.get(reason, reason)}")
