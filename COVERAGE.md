# What the web app can do, and the tool for it

State 2026-12-29, firmware 3.5.3. "live" = done and undone on test objects. "installer" = needs
`installer=true`, which logs in with the installer account.

| Web app | Tool | Tested |
|---|---|---|
| Devices, channels, values, parameters | `list_devices`, `get_device`, `find_parameters` | live |
| Change parameters, also many at once | `set_parameters` | live |
| Switch | `switch` | live |
| Timer programs, sun times, presence simulation | `save_timer_program`, `delete` | live (simulation: created only) |
| Logics with conditions, events, actions, notifications | `save_logic`, `delete` | live, never triggered; mail not sent |
| Scenes, groups | `save_scene`, `save_group`, `delete` | live |
| Links | `link` | live; button to scene not tested |
| Floors, rooms | `save_floor`, `save_room`, `delete` | live |
| Name, place, icon of devices | `set_device` | live |
| Channel function | `set_device` | live, installer |
| Replace or copy a device | `replace_device` | no (needs two real devices) |
| Remove a device | `delete` device | only virtual devices |
| Favorites (own user only), bookmarks, locations, messages | `save_item`, `delete` | live |
| Users and roles | `save_user`, `delete` | live; setting a password not |
| Settings: time, place, network, cloud, Hue, Sonos, radio | `set_settings` | only time server |
| Backups: create, download | `create_backup`, `call_read getBackup` | live |
| Backups: delete | `delete` backup | live, installer |
| Backups: restore, upload | `call_danger` restoreBackup, setBackup | no (replaces everything) |
| Add-ons | `addon`, `call_danger` downloadAddon... | no |
| Firmware, restart, radio channel, radio key | `call_danger` | no (risky) |
| Logs and support data | `read_log`, `call_read` | live |
| Smoke detectors: remove | `delete` smoke_detector, installer | preview only |
| Smoke detectors: pair new ones | `call_danger` allowDetectorPairing, installer | only closing the pairing |
| Alarm system (domus), configurator, push notifications | `call_danger` or `call_write`, installer | no |
| Bluetooth devices, Matter pairing, settings of the phone app | none | not part of the SysAP interface |

Beyond the web app: hidden and installer parameters, virtual devices, `show problems`,
`watch_events`, `save_snapshot` and `compare_snapshot`, `undo`.
