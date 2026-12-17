![Detail page of a Nest Protect device](https://github.com/iMicknl/ha-nest-protect/assets/1424596/8fd15c57-2a9c-4c20-8c8f-65a526573d1e)

[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/hacs/integration)
[![GitHub release](https://img.shields.io/github/release/iMicknl/ha-nest-protect.svg)](https://GitHub.com/iMicknl/ha-nest-protect/releases/)
[![HA integration usage](https://img.shields.io/badge/dynamic/json?color=41BDF5&logo=home-assistant&label=integration%20usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.nest_protect.total)](https://analytics.home-assistant.io/custom_integrations.json)

# Nest Protect integration for Home Assistant

Custom component for Home Assistant to interact with Nest Protect devices via an undocumented and unofficial Nest API. Unfortunately, Google SDM doesn't support Nest Protect devices and thus the core [Nest integration](https://www.home-assistant.io/integrations/nest/) won't work for Nest Protect.

This integration will add the most important sensors of your Nest Protect device (CO, heat and smoke) and the occupancy if your device is wired (to main power). In addition, it will expose several diagnostic and configuration entities. All sensor values will be updated real-time.

Nest x Yale locks on the same account are also supported. Each lock exposes a `lock` entity (with `lock` / `unlock` actions) and a `sensor` for battery percentage.

## Known limitations

- Only Google Accounts are supported, there is no plan to support legacy Nest accounts
- When Nest Protect (wired) occupancy is triggered, it will stay 'on' for 10 minutes. (API limitation)
- Nest Protect firmware 5.0 and later (5.0rc31, 5.0rc38) no longer reports occupancy to Nest, so the occupancy sensor of those devices is shown as unavailable instead of a frozen value. It becomes available again once the Protect reports a change. ([#476](https://github.com/iMicknl/ha-nest-protect/issues/476))
- Only _cookie authentication_ is supported as Google removed the API key authentication method. This means that you need to login to the Nest website at least once to generate a cookie. This cookie will be used to authenticate with the Nest API. The cookie will be stored in the Home Assistant configuration folder and will be used for future requests. If you logout from your browser or change your password, you need to reautenticate and and replace the current issue_token and cookies.

## Installation

You can install this integration via [HACS](#hacs) or [manually](#manual).

### HACS

Search for the Nest Protect integration and choose install, then reboot Home Assistant. Configure the Nest Protect integration either via the integrations page or press the blue button below.


[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=nest_protect)

### Manual

Copy the `custom_components/nest_protect` to your custom_components folder and reboot Home Assistant. Configure the Nest Protect integration either via the integrations page or press the blue button below.


[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=nest_protect)

## Authentication

The values of "issue_token" and "cookies" are specific to your Google Account. You only need to retrieve them once, as long as you stay logged into your Google Account.

### Recommended: Nest Auth Helper extension

The easiest way to get your credentials is with the **Nest Auth Helper** browser extension, which works in Chrome, Edge and Firefox (121+):

1. Download [`nest-auth-helper.zip`](https://github.com/iMicknl/ha-nest-protect/releases/latest/download/nest-auth-helper.zip) from the latest release and unzip it.
1. Load the extension:
   - **Chrome/Edge**: go to `chrome://extensions`, enable **Developer mode**, and click **Load unpacked** to load the unzipped folder.
   - **Firefox**: go to `about:debugging` → **This Firefox** → **Load Temporary Add-on**, and select `manifest.json` in the unzipped folder.
1. Sign in to [home.nest.com](https://home.nest.com).
1. Click the extension icon → **Extract Credentials** → **Copy Code**.
1. Paste the code into the Home Assistant configuration flow.

Keep the extension installed — you may need it again if Home Assistant requests re-authentication.

> [!TIP]
> **Getting credentials that last.** Google can end a captured session within hours if the browser you captured it from keeps using the same Google sign-in. Users report the longest-lasting credentials when they:
>
> - capture in a **separate browser profile** that is only used for this (Firefox works well; Chrome/Edge captures have more often expired within hours),
> - close that profile right after copying the code, **without signing out**, and don't use Google in it afterwards.
>
> If your cookie string contains `__Secure-1PSIDTS` or `__Secure-3PSIDTS`, the session may be bound to that browser and expire sooner.
>
> If you capture from the browser you use every day and it stays open and signed in to Google, it rotates the shared session in the background and Home Assistant gets logged out, often within hours (`USER_LOGGED_OUT - No active session found` in the log). In that case use the [master token](#experimental-master-token) instead: it doesn't depend on browser cookies.

### Manual: Developer Tools

If you prefer not to use the extension, you can extract the credentials manually using Chrome/Edge DevTools.

> **Important:** Third-party cookies must be enabled for `home.nest.com`, otherwise the site will enter a redirect loop. Do **not** use an Incognito/Private window, as these block third-party cookies by default.
>
> - **Chrome**: Settings → Privacy and Security → Third-party cookies → Allow third-party cookies (or add `home.nest.com` to "Sites that can always use cookies").
> - **Edge**: Settings → Cookies and site permissions → Manage and delete cookies and site data → Disable "Block third-party cookies."

1. Open a Chrome/Edge browser tab (regular window, not incognito).
1. Open Developer Tools (F12 or View → Developer → Developer Tools).
1. Click on the **Network** tab. Make sure **Preserve Log** is checked.
1. In the **Filter** box, enter `issueToken`.
1. Go to [home.nest.com](https://home.nest.com), and click **Sign in with Google**. Log into your account.
1. One network call (beginning with `iframerpc`) will appear in the Dev Tools window. Click on it.
1. In the Headers tab, under General, copy the entire **Request URL** (beginning with `https://accounts.google.com`). This is your `issue_token`.
1. In the **Filter** box, enter `oauth2/iframe`.
1. Several network calls will appear in the Dev Tools window. Click on the last iframe call.
1. In the **Headers** tab, under **Request Headers**, copy the entire **cookie** value (the whole string with many field/value pairs — do not include the `cookie:` name). This is your `cookies`.
1. Do not log out of home.nest.com, as this will invalidate your credentials. Just close the browser tab.

(adapted from [homebridge-nest documentation](https://github.com/chrisjshull/homebridge-nest))

### Experimental: Google Home

> [!WARNING]
> **Experimental.** This uses an unofficial Google service, which Google might change or block at any time. Don't rely on it as your only smoke or CO alert: the Protect itself is the alarm.

This method reads your Protects from Google Home. It doesn't contact `home.nest.com`, and it needs no browser cookies or master token. Home Assistant stores a token that is limited to your Nest account, in its configuration and backups.

To sign in, choose **Google Home (experimental)** and follow the steps in the form. You need Chrome on a computer, because you copy a value from its Developer Tools.

To switch an existing entry, go to **Settings → Devices & services → Nest Protect**, open the entry's menu (⋮) and choose **Reconfigure**, or use the re-authentication prompt. Home Assistant matches your Protects by the device ID that Nest gave them, so their devices, entities and history are kept. If it can't match them, it changes nothing.

Google Home sends less than Nest does. An entry that uses it has the following for each Protect:

- Smoke and CO status and alarm state. A state that Google doesn't send, or that the integration doesn't recognise, is unknown and never OK. An alarm is always an emergency, because Google Home doesn't tell a warning or a test apart.
- Alarm hushed, online, battery health and replacement date.
- Battery level and voltage. Google Home rounds the voltage down to 0.1 V, so the level can be about 10 percentage points out.

It doesn't have the following. If you switch an existing entry, these entities become unavailable:

- Settings: pathlight, nightly promise, heads-up and steam check.
- Heat status, occupancy, line power, CO previous peak, component tests and the dates of the last tests.
- The home's safety warnings and failures.
- Temperature sensors and Nest × Yale locks.

Home Assistant asks for the state of your Protects every 30 seconds. If Google leaves one Protect's readings out of three answers in a row, its entities become unknown. If there's no answer at all for five minutes, all the entities become unavailable.

### Experimental: Master token

> [!WARNING]
> **Experimental.** This uses an unofficial Google sign-in flow, which Google may change or block at any time. The master token gives lasting access to your whole Google account, not just Nest, and is stored in your Home Assistant configuration and backups. Treat it like your password and keep your backups safe.

Instead of browser cookies, you can sign in with a master token, the same kind of long-lived login the mobile apps use:

1. Open a private/incognito window on a desktop browser and go to [accounts.google.com/EmbeddedSetup](https://accounts.google.com/EmbeddedSetup).
1. Sign in with the Google account that owns your Nest devices. 2-step verification and passkeys are fine.
1. If asked **"Who will be using this device?"**, choose **I will be using this device**, then click **I agree**. The page may then show a spinner forever; that is expected.
1. Open Developer Tools (F12) → **Application** (Chrome/Edge) or **Storage** (Firefox) → **Cookies** → `https://accounts.google.com`.
1. Copy the value of the `oauth_token` cookie (it starts with `oauth2_4/`).
1. In Home Assistant, choose **Master token (experimental)**, then enter your Google email and paste the value.

The `oauth_token` expires within minutes and works only once, so paste it right away. If setup fails, repeat the steps to get a new one.

To switch an existing entry from browser cookies to a master token, go to **Settings → Devices & services → Nest Protect**, open the entry's menu (⋮) and choose **Reconfigure**, or use the re-authentication prompt when Home Assistant asks for it. Then pick **Master token (experimental)** and follow the steps above. Your devices and entities are kept.

Home Assistant exchanges it for a master token and keeps you signed in with it. It stops working if you change your Google password or Google signs it out for security reasons; Home Assistant then asks you to re-authenticate. To revoke it yourself, change your Google password.

## Advanced

Feel free to [create an issue on GitHub](https://github.com/iMicknl/ha-nest-protect/issues/new/choose) if you find an issue or if you have a suggestion. It is always helpful to download the diagnostics information and to include debug logging.

### Enable debug logging

The [logger](https://www.home-assistant.io/integrations/logger/) integration lets you define the level of logging activities in Home Assistant. Turning on debug mode will show more information about unsupported devices in your logbook.

```
logger:
  default: critical
  logs:
    custom_components.nest_protect: debug
```

## Credits

Based on the research and implementation of [homebridge-nest](https://github.com/chrisjshull/homebridge-nest).
