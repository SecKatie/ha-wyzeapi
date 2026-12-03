# 0.1.43

This release handles Wyze rate limits more gracefully and updates the Wyze library to 0.9.2.

## Before updating

You need **Home Assistant 2026.11.0 or newer**. HACS installs the Wyze library automatically. After updating, restart Home Assistant.

## What's changed

- If Wyze rate limits or rejects your login partway through setup, setup now retries later or asks you to log in again, the same as when the first login fails. Before, it stopped with a setup error and didn't retry (#1010).
- When Wyze is rate limiting your network, turning a device on or off shows a short "try again later" error instead of failing with a traceback (#1010).
- After Wyze rate limits a token refresh, the integration waits before asking again (15 minutes, or as long as Wyze says) instead of retrying on every device update (#1011).
- Contact sensor, motion sensor and camera motion updates keep running after network errors such as timeouts. Before, one error could stop them until Home Assistant restarted (#1011).
- Thermostat and air purifier updates keep working after a device is removed. Before, removing one could stop updates for a different device, or for all of them (#1011).

[Full comparison](https://github.com/SecKatie/ha-wyzeapi/compare/v0.1.42...v0.1.43)

# 0.1.42

This release asks you to log in again when Wyze rejects your saved login, instead of retrying until Wyze blocks your network. It also updates the Wyze library to 0.9.0.

## Before updating

You need **Home Assistant 2026.11.0 or newer**. Earlier versions are no longer supported. HACS installs the Wyze library automatically. After updating, restart Home Assistant.

## What's changed

- When Wyze rejects your saved login, the integration now stops calling Wyze and asks you to log in again. Before, it retried every few seconds until Wyze rate limited your network, and the only fix was to delete and re-add the integration (#999).
- If Wyze is rate limiting logins from your network, setup waits an hour before retrying, and the login form tells you to try again later.
- The Wyze library update connects to Wyze's API through app.wyzecam.com, whose certificate newer trust stores accept.

[Full comparison](https://github.com/SecKatie/ha-wyzeapi/compare/v0.1.41...v0.1.42)

# 0.1.41

This release fixes thermostat setpoints, keeps lock names intact, and makes reauthentication safer. It also updates the Wyze library to 0.8.1.

## Before updating

You need **Home Assistant 2025.2.1 or newer**. HACS installs the Wyze library automatically. After updating, restart Home Assistant.

## What's changed

- Thermostat setpoint changes now turn on the furnace or AC. Wyze accepted the new target before but never acted on it (#971).
- Locks keep their own name when their battery sensor is added, instead of being renamed after the battery type (#946).
- Reauthentication updates only the Wyze entry that asked for it, and stops with a clear message if you sign in with a different Wyze account.

[Full comparison](https://github.com/SecKatie/ha-wyzeapi/compare/v0.1.40...v0.1.41)

# 0.1.40

This release improves authentication recovery, thermostat controls, and camera and sensor state updates. It also updates the Wyze library to 0.8.0.

## Before updating

You need **Home Assistant 2025.2.1 or newer**. If you use an older version, update Home Assistant first: its aiohttp dependency is too old for the required Wyze library. HACS installs the library automatically.

After updating, restart Home Assistant. If Wyze asks you to sign in again, follow the reauthentication prompt with your Wyze credentials and API key.

## What's changed

- Refreshed tokens no longer erase your API key and key ID. Login failures now open Home Assistant's reauthentication flow.
- Thermostats show a single target in heat or cool mode. Setting that target leaves the other mode's setpoint unchanged.
- Camera floodlights reflect commands immediately and become unavailable when their camera is offline.
- Duo Cam Doorbell devices now have a battery sensor.
- Cameras without motion or notification settings no longer fail when those properties are read.
- Irrigation sensors retain completed updates, and stale switch entities are removed correctly.

The new camera-streaming features and additional platforms proposed in other pull requests are not included in this release. Live-device and streaming validation is still outstanding.

[Full comparison](https://github.com/SecKatie/ha-wyzeapi/compare/v0.1.39...v0.1.40)
