# Ukrzaliznytsia for Home Assistant

English · [Українська](README.uk.md)

Unofficial integration for planning Ukrainian suburban rail commutes and monitoring timetable changes. It reads [Ukrzaliznytsia's public timetable](https://swrailway.gov.ua/timetable/eltrain/) without a railway account. This project is independent and is not affiliated with Ukrzaliznytsia.

**Public preview · Home Assistant 2026.12.0 or later**

**0.3.0-alpha.1 for field testing.** Start with three days or select 7, 14 or 30. The integration fills later dates gradually and retries incomplete work roughly hourly. Back up HA before upgrading and keep existing entries. [Migration, YAML and replay results](PLANNING.md)

The shared rolling budget is 90 requests per hour, including at most 64 for near dates and 10 for distant dates. Completed near dates follow the configured interval. Later dates use at least 12 or 24 hours. Each date needs its own verified board. Check `days` and the referenced `anchors` in the diagnostics response. Set `include_candidates: true` for row evidence. Operational diagnostics without a train number now show up to 12 relevant rejections.

## Features

- Independent commute profiles with multiple boarding and destination stations, a return direction, travel time to the station, and a departure buffer.
- Direct trips grouped by train, with all available boarding and alighting options. Choose the next reachable train or sort by departure, arrival, or duration.
- Scheduled timetable comparisons, stale and partial data indicators, and a persistent change journal with a cursor.
- Home Assistant entities, action responses, and change events. English and Ukrainian interface translations.
- An upcoming departures sensor per enabled direction. Use it in templates or with the optional M3 Departures Card.
- Optional UZ Vezemo monitoring for matched cancellations and station-specific arrival forecasts.

## Install with Marketplace

[![Open in My Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=rodion981&repository=ha-ukrzaliznytsia&category=integration)

Home Assistant 2026.12 uses the built-in Marketplace, which replaced HACS and reads the same repository format.

1. Open **Settings → Marketplace → Add from link** and enter `https://github.com/rodion981/ha-ukrzaliznytsia`. Connect GitHub in the Marketplace if prompted. Select **Integration** if asked.
2. Open the repository, choose **⋮ → Install another version**, and select `v0.3.0-alpha.1`.
3. Install and restart Home Assistant. Go to **Settings → Devices & services → Add integration**, search for **Ukrzaliznytsia**, and create a profile.

The [legacy HACS link](https://my.home-assistant.io/redirect/hacs_repository/?owner=rodion981&repository=ha-ukrzaliznytsia&category=integration) opens Marketplace on supported Home Assistant versions.

### Manual installation

Download the [source archive for v0.3.0-alpha.1](https://github.com/rodion981/ha-ukrzaliznytsia/archive/refs/tags/v0.3.0-alpha.1.zip). Copy the entire `custom_components/ukrzaliznytsia` directory into `<HA configuration>/custom_components/`, restart, and add the integration from **Devices & services**. No YAML configuration is required.

### Update

Use **Settings → Updates** or the repository page, select the release, and restart after installation. To receive future previews, enable and turn on the installed repository's **Pre-release** switch in **Settings → Devices & services → Marketplace**. Keep the existing integration entries so their configuration and journal remain available. Deleting an integration entry deletes its local journal.

## Configure a commute profile

Search for `Ірпінь` as the origin and `Святошин, Київ-Пасажирський` as the destinations. Select one or more stations, configure the return direction, and enter your actual walk time and departure buffer. Search again with a second profile for an independent commute. The first valid sync sets the baseline silently.

Enable **Operational monitoring (UZ Vezemo)** in the profile options if you want live observations. Arrival forecasts are specific to the matched station. Reachability and when to leave still use the scheduled departure. A positively matched cancellation stays visible on the board and is omitted from journey recommendations. Existing profiles start with monitoring off. [Source research and matching rules](OPERATIONS.md)

## Entities, actions, and events

Each direction offers the next reachable train, planned departure and arrival, counts for today and tomorrow, the last departure, and a binary sensor for reachable trips. Each profile has data freshness, last complete near-term refresh, and a schedule-change event entity.

| Action | Use |
| --- | --- |
| `ukrzaliznytsia.get_departures` | Read planned trips for a day, including first or last departure. |
| `ukrzaliznytsia.find_journeys` | Find reachable trips within a time window or arrival deadline. |
| `ukrzaliznytsia.get_schedule_diagnostics` | Inspect dated progress, deferrals, shared cache and HTTP budgets. |
| `ukrzaliznytsia.get_schedule_changes` | Read stored changes and continue with a cursor. |
| `ukrzaliznytsia.get_operational_changes` | Read the separate operational event journal and continue with a cursor. |
| `ukrzaliznytsia.get_operational_diagnostics` | Inspect source freshness and profile matching, optionally for a train number. |

Use the [verification examples](OPERATIONS.md#повторна-перевірка-в-home-assistant) to compare the schedule with a train's operational matches. Count sensors now publish a number with their localized name and no unit suffix.

`arrive_by` applies to the boarding date. For a deadline after midnight, pass an offset-aware ISO 8601 value in `arrive_by_datetime`. Schedule events include a change ID and compact before/after values. See [entity and action contracts and automation examples](ENTITY_DESIGN.md).

## Departure boards with M3 Departures Card

After adding a profile, find the two **Upcoming departures** sensors on the profile's device page. Use their actual entity IDs in these examples. The second sensor is created when the return direction is enabled. The integration and its sensors also work without [M3 Departures Card](https://github.com/j0sp0r/m3-cards/blob/main/docs/cards/departures-card.md).

```yaml
type: custom:m3-departures-card
entity: sensor.irpin_kyiv_upcoming_departures_to_destination
name: Irpin to Kyiv
max: 8
show_hero: false
```

```yaml
type: custom:m3-departures-card
entity: sensor.irpin_kyiv_upcoming_departures_back_to_origin
max: 8
show_hero: false
fields:
  list: departures
  planned_time: planned_departure
  stop: boarding_station
```

The first example uses automatic detection. The second maps the boarding stop, which is visible in the hero when enabled. Each board shows up to eight trains from the cached timetable, with the earliest upcoming boarding per train. Leave `walking_time` unset to use the profile's walk time plus departure buffer. The card checks reachability for the displayed boarding. Use `find_journeys` to check a later boarding stop. Arrival forecasts are shown as notes in the list, which is why both examples disable the hero. Arrival options and `schedule_status` are available on the sensor.

## Limits and issue reports

The verified corridor is Irpin ↔ Sviatoshyn / Kyiv-Pasazhyrskyi on selected dates. Other corridors depend on the public schedules and whether operational records can be matched. No matching observation means operational status is unknown. Departure predictions, automatic reinstatement, partial cancellations, Telegram monitoring, and a Kyiv City Express adapter are outside this preview. The 30-day horizon has not been validated under sustained load. [Operational evidence](OPERATIONS.md) · [Schedule pilot](PILOT.md)

Report a problem in [GitHub Issues](https://github.com/rodion981/ha-ukrzaliznytsia/issues). Include your Home Assistant and integration versions, the affected station pair and date, and reproduction steps. Remove credentials and private configuration from any logs.

[Roadmap](ROADMAP.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE). The software license does not license third-party timetable content.
