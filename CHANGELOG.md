# Changelog

All notable changes to this project are documented in this file.

## [0.2.5] - 2026-12-10

### Fixed

- Scheduled incoming MQTT commands on Home Assistant's event loop instead of
  calling `hass.async_create_task()` from the MQTT worker thread.
- Prevented command coroutines from being left unawaited during shutdown or
  event-loop scheduling failures.

## [0.2.4] - 2026-12-09

### Fixed

- Updated device registry access to use Home Assistant's current
  `DeviceEntry.config_entry_id` API, with a compatibility fallback for older
  Home Assistant releases.

## [0.2.3] - 2026-12-09

### Fixed

- Fixed panel device discovery by enumerating the device registry collection
  instead of calling `async_get_devices()` without lookup filters.

## [0.2.2] - 2026-12-09

### Fixed

- Moved initial and periodic MQTT synchronization out of config-entry setup into
  a bounded, serialized background worker per integration entry.
- Coalesced full-sync requests, queued state snapshots with a bounded fallback,
  and preserved repeated state changes without creating one publish task per
  event.
- Delayed work until Home Assistant is started, paused publishing while MQTT is
  disconnected, retried transient broker failures with bounded backoff, and
  synchronized device IDs after MQTT reconnects.
- Made MQTT command and notification setup/unload resilient to delayed broker
  availability and removed deprecated device-registry mapping access.
- Added Core API compatibility tests and CI checks against the current stable
  Home Assistant release and the next available beta/RC release.

## [0.2.1] - 2026-10-19

### Security

- Removed the unused HTTP control endpoint that allowed target selectors to override the validated entity.
- Restricted MQTT light attributes to an explicit allow-list of service parameters.
- Required administrator access for the sidebar panel and the data, options, and publish APIs.

### Changed

- Immediately display the last panel data when returning within the same authenticated connection, preserving source, search, integration filter, and view while refreshing in the background.
- Keep existing devices visible during refresh, report loading failures, and avoid showing an empty-source message before data arrives.
- Index registry entities once per data request instead of repeatedly scanning them for each device and source.

## [0.2.0] - 2026-08-27

### Added

- Added a data-flow view to the sidebar panel that visualizes imports from ioBroker through MQTT into Home Assistant and label-based exports back to ioBroker.
- Grouped exported devices by their originating Home Assistant integration, including integration brand icons and direct links to device pages.
- Added source and label match metadata to distinguish imported devices, exported devices, and devices participating in both directions.
- Added warnings and direct device links for potential feedback loops where an imported device also carries the configured export label.

### Changed

- Improved source matching by considering the configured source device and its direct downstream devices.
- Added a Devices/Data Flow view switch while retaining source, search, and integration filters.

## [0.1.4] - 2026-08-21

### Fixed

- Added a stable synthetic Home Assistant device for helpers and other entities without a device association, allowing ioBroker to consume their complete entity payloads.

## [0.1.3] - 2026-08-19

### Changed

- Reduced routine bridge logging: startup messages now use the `info` level, while MQTT publishes, received commands, notifications, service calls, and other high-frequency diagnostics use `debug`.

### Fixed

- Prevented successful bridge activity from appearing as warnings in the Home Assistant system log.
- Synchronized the version reported by the diagnostics panel with the integration version.

## [0.1.2] - 2026-08-09

### Changed

- Expanded the README with HACS installation, configuration, troubleshooting, updating, removal, and security guidance.
- Added complete English and German translations for the configuration and options flows.
- Optimized the integration icon for distribution.

## [0.1.1] - 2026-07-09

### Fixed

- Corrected MQTT device identifier handling.

## [0.1.0] - 2026-07-09

### Added

- Initial release of the ioBroker LoRaWAN Bridge integration for Home Assistant.

[0.2.5]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.2.2...v0.2.3
[0.2.0]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.1.4...v0.2.0
[0.1.4]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/BenAhrdt/home-assistant-lorawan-iobroker/releases/tag/v0.1.0
