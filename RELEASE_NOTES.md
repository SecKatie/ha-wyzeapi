# 0.1.42

This release asks you to log in again when Wyze rejects your saved login, instead of retrying until Wyze blocks your network. It also updates the Wyze library to 0.9.0.

## Before updating

You need **Home Assistant 2026.11.0 or newer**. Earlier versions are no longer supported. HACS installs the Wyze library automatically. After updating, restart Home Assistant.

## What's changed

- When Wyze rejects your saved login, the integration now stops calling Wyze and asks you to log in again. Before, it retried every few seconds until Wyze rate limited your network, and the only fix was to delete and re-add the integration (#999).
- If Wyze is rate limiting logins from your network, setup waits an hour before retrying, and the login form tells you to try again later.
- The Wyze library update connects to Wyze's API through app.wyzecam.com, whose certificate newer trust stores accept.

[Full comparison](https://github.com/SecKatie/ha-wyzeapi/compare/v0.1.41...v0.1.42)
