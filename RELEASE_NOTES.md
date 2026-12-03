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
