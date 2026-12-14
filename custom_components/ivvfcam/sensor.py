"""Sensors: battery, voltage, Wi-Fi signal, SD card, recordings and diagnostics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfElectricPotential, UnitOfInformation
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import RECORDINGS_ATTRIBUTE_LIMIT
from .coordinator import IVVFCamConfigEntry, IVVFCamCoordinator, IVVFCamStatusCoordinator
from .entity import IVVFCamEntity, IVVFCamFirmwareEntity, IVVFCamRecordingsEntity, IVVFCamStatusEntity
from .firmware import FirmwareInfo, IVVFCamFirmwareCoordinator
from .protocol import CameraStatus, IVVFCamClient
from .protocol.firmware import STOCK_MIDDLE_TOKEN, model_token
from .recordings import IVVFCamRecordingsCoordinator

# Shown by the firmware variant sensor for the stock middle token.
VARIANT_STOCK = "stock"

# Values of the session state sensor (translated in strings.json).
SESSION_STATES = ["idle", "connected", "streaming"]


def _session_state(client: IVVFCamClient, _: IVVFCamCoordinator) -> str:
    """idle = no session, connected = logged in, streaming = live video."""
    if client.streaming:
        return "streaming"
    return "connected" if client.connected else "idle"


def _session_port(_: IVVFCamClient, coordinator: IVVFCamCoordinator) -> int | None:
    """UDP port of the session service from the last search reply."""
    return coordinator.data.port if coordinator.data else None


def _video_frames(client: IVVFCamClient, _: IVVFCamCoordinator) -> int:
    """Video frames received since Home Assistant started."""
    return client.stats.video_frames


@dataclass(frozen=True, kw_only=True)
class IVVFCamSensorDescription(SensorEntityDescription):
    """Sensor description with a value function."""

    value_fn: Callable[[IVVFCamClient, IVVFCamCoordinator], str | int | None]


SENSORS: tuple[IVVFCamSensorDescription, ...] = (
    IVVFCamSensorDescription(
        key="session",
        translation_key="session",
        device_class=SensorDeviceClass.ENUM,
        options=SESSION_STATES,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_session_state,
    ),
    IVVFCamSensorDescription(
        key="session_port",
        translation_key="session_port",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_session_port,
    ),
    IVVFCamSensorDescription(
        key="video_frames",
        translation_key="video_frames",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_video_frames,
    ),
)


@dataclass(frozen=True, kw_only=True)
class IVVFCamStatusSensorDescription(SensorEntityDescription):
    """Sensor description with a value function on the merged camera status."""

    value_fn: Callable[[CameraStatus], int | float | str | None]


def _sd_total(status: CameraStatus) -> int | None:
    """Capacity in MiB; unknown (not 0) without a card, so the sensor is unavailable then."""
    return status.sd_total_mib or None


def _sd_free(status: CameraStatus) -> int | None:
    """Free space in MiB; unavailable without a card."""
    return status.sd_free_mib if status.sd_total_mib else None


def _sd_used_percent(status: CameraStatus) -> float | None:
    """Used share of the card in percent, derived from capacity and free space."""
    if not status.sd_total_mib or status.sd_free_mib is None:
        return None
    return round(100 * (status.sd_total_mib - status.sd_free_mib) / status.sd_total_mib, 1)


def _resolution(status: CameraStatus) -> str | None:
    """Recording resolution as ``640x480`` (read-only: the camera ignores resolution requests)."""
    if not status.rec_width or not status.rec_height:
        return None
    return f"{status.rec_width}x{status.rec_height}"


STATUS_SENSORS: tuple[IVVFCamStatusSensorDescription, ...] = (
    IVVFCamStatusSensorDescription(
        key="battery",
        translation_key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda status: status.percent,
    ),
    IVVFCamStatusSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.millivolt,
    ),
    IVVFCamStatusSensorDescription(
        # Signal quality of the connected network; a percentage, not dBm, so no signal_strength class.
        key="wifi_signal",
        translation_key="wifi_signal",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda status: status.wifi_signal,
    ),
    IVVFCamStatusSensorDescription(
        # The camera's "MB" is binary (a 32 GB card reports 30434), so the unit is MiB.
        key="sd_total",
        translation_key="sd_total",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEBIBYTES,
        suggested_display_precision=0,
        value_fn=_sd_total,
    ),
    IVVFCamStatusSensorDescription(
        key="sd_free",
        translation_key="sd_free",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEBIBYTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_sd_free,
    ),
    IVVFCamStatusSensorDescription(
        key="sd_used_percent",
        translation_key="sd_used_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=_sd_used_percent,
    ),
    IVVFCamStatusSensorDescription(
        key="sd_resolution",
        translation_key="sd_resolution",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_resolution,
    ),
)


def _variant(info: FirmwareInfo) -> str | None:
    """Middle token of the model string; the stock token is shown as ``stock``.

    Any other token (single or multi character, e.g. ``B`` or ``C01``) is shown
    unchanged. None when the model string is unknown or has no middle token.
    """
    token = model_token(info.model) if info.model else None
    return VARIANT_STOCK if token == STOCK_MIDDLE_TOKEN else token


@dataclass(frozen=True, kw_only=True)
class IVVFCamFirmwareSensorDescription(SensorEntityDescription):
    """Sensor description with a value function on the firmware coordinator data."""

    value_fn: Callable[[FirmwareInfo], str | None]


FIRMWARE_SENSORS: tuple[IVVFCamFirmwareSensorDescription, ...] = (
    IVVFCamFirmwareSensorDescription(
        key="firmware_installed",
        translation_key="firmware_installed",
        value_fn=lambda info: info.installed,
    ),
    IVVFCamFirmwareSensorDescription(
        key="firmware_latest",
        translation_key="firmware_latest",
        value_fn=lambda info: info.latest,
    ),
    IVVFCamFirmwareSensorDescription(
        key="firmware_model",
        translation_key="firmware_model",
        value_fn=lambda info: info.model,
    ),
    IVVFCamFirmwareSensorDescription(
        key="firmware_variant",
        translation_key="firmware_variant",
        value_fn=_variant,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IVVFCamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the diagnostic sensors and the status sensors."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(IVVFCamSensor(coordinator, desc) for desc in SENSORS)
    async_add_entities([IVVFCamIpAddressSensor(coordinator)])
    status_coordinator = entry.runtime_data.status_coordinator
    async_add_entities(IVVFCamStatusSensor(status_coordinator, desc) for desc in STATUS_SENSORS)
    async_add_entities([IVVFCamRecordingsSensor(entry.runtime_data.recordings)])
    firmware = entry.runtime_data.firmware
    async_add_entities(IVVFCamFirmwareSensor(firmware, desc) for desc in FIRMWARE_SENSORS)
    async_add_entities([IVVFCamStockImageSensor(firmware)])


class IVVFCamSensor(IVVFCamEntity, SensorEntity):
    """A diagnostic value of the client."""

    entity_description: IVVFCamSensorDescription

    def __init__(self, coordinator: IVVFCamCoordinator, description: IVVFCamSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | int | None:
        return self.entity_description.value_fn(self.client, self.coordinator)


class IVVFCamIpAddressSensor(IVVFCamEntity, SensorEntity):
    """The current (last known) IPv4 address of the camera.

    The address comes from the last search, so it stays visible while the camera is
    offline; the sensor is unavailable only as long as no address is known at all.
    """

    _attr_translation_key = "ip_address"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: IVVFCamCoordinator) -> None:
        super().__init__(coordinator, "ip_address")

    @property
    def available(self) -> bool:
        """Available as soon as an address is known (also while the camera is unreachable)."""
        return self.client.address is not None

    @property
    def native_value(self) -> str | None:
        return self.client.address


class IVVFCamStatusSensor(IVVFCamStatusEntity, SensorEntity):
    """A value of the camera status (battery level, voltage, Wi-Fi signal)."""

    entity_description: IVVFCamStatusSensorDescription

    def __init__(
        self, coordinator: IVVFCamStatusCoordinator, description: IVVFCamStatusSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    def _status_value(self) -> int | None:
        status = self.coordinator.data  # None until the first poll succeeded
        return None if status is None else self.entity_description.value_fn(status)

    @property
    def native_value(self) -> int | float | str | None:
        return self._status_value()


class IVVFCamRecordingsSensor(IVVFCamRecordingsEntity, SensorEntity):
    """Number of recordings on the card; the newest 20 are attributes (use the service for all).

    Times are the camera's local wall clock as naive ISO strings (no time zone, never converted).
    Unavailable until the list was read successfully.
    """

    _attr_translation_key = "recordings"
    _attr_icon = "mdi:filmstrip-box-multiple"

    def __init__(self, coordinator: IVVFCamRecordingsCoordinator) -> None:
        super().__init__(coordinator, "recordings")

    @property
    def available(self) -> bool:
        """Available once a list was read."""
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> int | None:
        """Number of recordings."""
        data = self.coordinator.data
        return None if data is None else len(data.files)

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """The newest recordings plus totals; ``truncated`` tells whether older ones are not listed."""
        data = self.coordinator.data
        if data is None:
            return None
        shown = data.files[:RECORDINGS_ATTRIBUTE_LIMIT]
        return {
            "recordings": [
                {
                    "name": f.name,
                    "start": f.start_local,
                    "end": f.end_local,
                    "duration_s": f.duration_s,
                    "size_bytes": f.size_bytes,
                }
                for f in shown
            ],
            "total_size_bytes": data.total_size,
            "newest_start": data.files[0].start_local if data.files else None,
            "oldest_start": data.files[-1].start_local if data.files else None,
            "truncated": len(data.files) > len(shown),
        }


class IVVFCamFirmwareSensor(IVVFCamFirmwareEntity, SensorEntity):
    """A firmware version value, always visible (unlike the update entity's versions).

    Fed by the existing firmware coordinator (no extra network calls). The
    sensor is unavailable while its value is unknown, e.g. the latest version
    when the vendor server cannot be reached; the other sensors stay available.
    """

    entity_description: IVVFCamFirmwareSensorDescription

    def __init__(
        self, coordinator: IVVFCamFirmwareCoordinator, description: IVVFCamFirmwareSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | None:
        """The value from the coordinator data (None while unknown)."""
        data = self.coordinator.data
        return None if data is None else self.entity_description.value_fn(data)

    @property
    def available(self) -> bool:
        """Available only while this value is known."""
        return self.native_value is not None


class IVVFCamStockImageSensor(IVVFCamFirmwareEntity, SensorEntity):
    """The version of the cached latest official firmware image.

    State = dotted version (e.g. ``1.5.12``); the attributes name the file the
    image is kept in (``path``), its ``size`` in bytes and its ``sha256``, so the
    ``file`` flash source can be pointed at it. Unavailable while nothing is cached.
    """

    _attr_translation_key = "firmware_saved"

    def __init__(self, coordinator: IVVFCamFirmwareCoordinator) -> None:
        super().__init__(coordinator, "firmware_saved")

    @property
    def native_value(self) -> str | None:
        """Cached version, None when nothing is cached."""
        stock = self.coordinator.stock
        return stock.version if stock else None

    @property
    def extra_state_attributes(self) -> dict[str, str | int] | None:
        """Path, size and SHA-256 of the cached image."""
        stock = self.coordinator.stock
        if stock is None:
            return None
        return {"path": str(stock.path), "size": stock.size, "sha256": stock.sha256}

    @property
    def available(self) -> bool:
        """Available only while an image is cached."""
        return self.coordinator.stock is not None
