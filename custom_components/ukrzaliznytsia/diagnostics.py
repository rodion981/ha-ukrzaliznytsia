"""Export source status without profile or station identifiers."""

from .const import SOURCE_URL


async def async_get_config_entry_diagnostics(hass, entry):
    coordinator = entry.runtime_data
    return {
        "source": SOURCE_URL,
        "coverage": {day.isoformat(): status for day, status in coordinator.data.items()},
        "issues": sorted(coordinator.issues),
        "last_sync": coordinator.last_sync.isoformat() if coordinator.last_sync else None,
        "operational_status": "unknown",
    }
