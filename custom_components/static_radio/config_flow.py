"""Setup and options from Home Assistant's UI.

Adding the integration asks for nothing: Static's interface is public and
needs no account. The one step says what is being added, and that Static does
not make it. Nothing is fetched here, so adding the integration costs Static
one schedule request, made at setup, and not two.

The Configure screen holds the choices that belong to a home:

- which media players can be tuned to Static;
- for each of them, the lead: how far ahead of the live moment a stream is
  started, to cover the time that speaker takes to make sound;
- for each of them, optionally, the button whose double press turns its
  volume dial into a tuning dial for a few seconds (dial.py);
- which phone a show's Support link is sent to when a listener asks for it.
"""

from __future__ import annotations

from typing import Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.util import slugify

from .const import (
    CONF_ANNOUNCE,
    CONF_DIALS,
    CONF_LEADS_MS,
    CONF_NOTIFY_SERVICE,
    CONF_SPEAKERS,
    DEFAULT_LEAD_MS,
    DOMAIN,
    LEAD_MAX_MS,
    STATIC_URL,
    TITLE,
)
from .tune import speaker_name

NO_PHONE = "none"  # the choice that means "send Support links nowhere"
PHONE_PREFIX = "mobile_app_"  # how the Home Assistant app names a phone's notify action
MOBILE_APP = "mobile_app"  # the Home Assistant app's integration: one entry per phone
MOBILE_APP_NAME = "device_name"  # in that entry's data: the name the phone was given


class StaticConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add the integration. The manifest allows only one entry."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the notice, then create the entry."""
        if user_input is None:
            return self.async_show_form(
                step_id="user", description_placeholders={"static_url": STATIC_URL}
            )
        return self.async_create_entry(title=TITLE, data={})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> StaticOptionsFlow:
        """The Configure screen."""
        return StaticOptionsFlow()


class StaticOptionsFlow(OptionsFlowWithReload):
    """Speakers and the phone first, then a lead and a dial button for each speaker."""

    def __init__(self) -> None:
        self._chosen: dict[str, Any] = {}
        self._fields_by_speaker: dict[str, str] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Which speakers, and which phone."""
        options = self.config_entry.options
        if user_input is not None:
            self._chosen = {
                CONF_SPEAKERS: list(user_input.get(CONF_SPEAKERS, [])),
                CONF_ANNOUNCE: bool(user_input.get(CONF_ANNOUNCE, True)),
            }
            phone = user_input.get(CONF_NOTIFY_SERVICE, NO_PHONE)
            if phone != NO_PHONE:
                self._chosen[CONF_NOTIFY_SERVICE] = phone
            if self._chosen[CONF_SPEAKERS]:
                return await self.async_step_leads()
            return self.async_create_entry(data={**self._chosen, CONF_LEADS_MS: {}, CONF_DIALS: {}})

        # Only phones with the Home Assistant app: other notify actions take
        # different fields, and would not be "your phone" in the reply.
        apps = sorted(
            name
            for name in self.hass.services.async_services_for_domain("notify")
            if name.startswith(PHONE_PREFIX)
        )
        phones = [NO_PHONE, *apps]
        current_phone = options.get(CONF_NOTIFY_SERVICE, NO_PHONE)
        if current_phone not in phones:
            phones.append(current_phone)  # keep a choice whose phone is offline just now
        labels = self._phone_names()
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_SPEAKERS, default=list(options.get(CONF_SPEAKERS, []))
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="media_player", multiple=True)
                ),
                vol.Optional(CONF_NOTIFY_SERVICE, default=current_phone): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=phone, label=labels.get(phone, phone))
                            for phone in phones
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_NOTIFY_SERVICE,
                    )
                ),
                vol.Optional(
                    CONF_ANNOUNCE, default=bool(options.get(CONF_ANNOUNCE, True))
                ): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    def _phone_names(self) -> dict[str, str]:
        """Each phone's notify action, and the name the phone was given in its app.

        The Home Assistant app names the action mobile_app_ and the phone's
        name made into an id, so a phone is shown by the name and not the id.
        """
        names: dict[str, str] = {}
        for app in self.hass.config_entries.async_entries(MOBILE_APP):
            name = str(app.data.get(MOBILE_APP_NAME) or app.title)
            names[slugify(f"{PHONE_PREFIX}{name}")] = name
        return names

    def _fields(self) -> dict[str, str]:
        """Each chosen speaker's field on the next two forms, which is its label: its name.

        A field with no translation is shown by its key, so the key is what
        the speaker is called. Two speakers of the same name have their ids added.
        """
        if not self._fields_by_speaker:
            speakers: list[str] = self._chosen[CONF_SPEAKERS]
            names = {speaker: speaker_name(self.hass, speaker) for speaker in speakers}
            shared = {name for name in names.values() if list(names.values()).count(name) > 1}
            self._fields_by_speaker = {
                speaker: f"{name} ({speaker})" if name in shared else name
                for speaker, name in names.items()
            }
        return self._fields_by_speaker

    async def async_step_leads(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A lead for each speaker, in milliseconds."""
        fields = self._fields()
        if user_input is not None:
            self._chosen[CONF_LEADS_MS] = {
                speaker: int(user_input[field]) for speaker, field in fields.items()
            }
            return await self.async_step_dials()

        known: dict[str, int] = self.config_entry.options.get(CONF_LEADS_MS, {})
        schema = vol.Schema(
            {
                vol.Required(
                    field, default=known.get(speaker, DEFAULT_LEAD_MS)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0,
                        max=LEAD_MAX_MS,
                        step=50,
                        unit_of_measurement="ms",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                )
                for speaker, field in fields.items()
            }
        )
        return self.async_show_form(
            step_id="leads",
            data_schema=schema,
            description_placeholders={"default_ms": str(DEFAULT_LEAD_MS)},
        )

    async def async_step_dials(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """For each speaker, the button that arms its dial. Left empty, its dial stays volume."""
        fields = self._fields()
        if user_input is not None:
            dials = {
                speaker: user_input[field]
                for speaker, field in fields.items()
                if user_input.get(field)
            }
            return self.async_create_entry(data={**self._chosen, CONF_DIALS: dials})

        known: dict[str, str] = self.config_entry.options.get(CONF_DIALS, {})
        schema = vol.Schema(
            {
                vol.Optional(
                    field, description={"suggested_value": known.get(speaker)}
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain="event"))
                for speaker, field in fields.items()
            }
        )
        return self.async_show_form(step_id="dials", data_schema=schema)
