# DeviceFarm.io integration: what was verified, and the limitations

This document says plainly what is known, what was tested, and what was not.

## 1. What could be confirmed about DeviceFarm.io

The DeviceFarm.io website and dashboard (`devicefarm.io`, `app.devicefarm.io`)
**could not be reached from the environment this was built in**: the network
policy blocked the host. So the official documentation could not be read
directly. The only sources available were search-engine summaries of the
vendor's public marketing pages (devicefarm.io home, `/pricing`,
`/android-cloud-phone`, `/android-device-farm`). From those, consistently:

| Capability | What the public pages say |
|---|---|
| Devices | Real Android phones (ARM), Android 10-16, streamed to a browser. Not AWS Device Farm. |
| **ADB** | Available with the paid **Automation add-on**, **Android 11-16 only** (not Android 10). Enabled per device in the dashboard, then `adb connect <host:port>` plus "a one-line login" that the dashboard shows. |
| REST API | Mentioned as part of the same add-on. **No endpoint paths are published** on the public pages. |
| Claude MCP connector | Mentioned as part of the same add-on. **No tool names are published** on the public pages. |

## 2. What this application uses, and why

Because no REST endpoint or MCP tool name could be confirmed, this project
**does not call any DeviceFarm REST endpoint or MCP tool**. Inventing them
would be guessing. Instead it uses **standard ADB**, the one interface whose
existence *and* behaviour can be stated with confidence:

* `DEVICE_ADB_ADDRESS`: the `host:port` shown in the DeviceFarm dashboard.
* `DEVICE_ADB_LOGIN_COMMAND`: optional; paste the one-line login command the
  dashboard shows. It is split with `shlex` and run once after `adb connect`
  (no shell).

ADB commands the agent runs (`backend/app/services/device.py`):

| Purpose | Command |
|---|---|
| Connect | `adb connect <addr>` |
| Health | `adb -s <addr> get-state`, `getprop ro.product.model`, `getprop ro.build.version.release` |
| Open a video | `adb -s <addr> shell am start -W -a android.intent.action.VIEW -d https://www.youtube.com/watch?v=<id> -p com.google.android.youtube` |
| Read the screen | `adb -s <addr> exec-out screencap -p` |
| Stop playback | `input keyevent KEYCODE_MEDIA_PAUSE`, `input keyevent KEYCODE_HOME`, `am force-stop com.google.android.youtube` |

The controller has **no tap, swipe, text-input or free-form shell method**, so
the code cannot like, subscribe, comment or otherwise engage, even by accident
(this is asserted by a unit test).

## 3. Test status

| Component | Status |
|---|---|
| ADB controller logic (command construction, error handling, the "no engagement methods" guarantee, bounded watch window, playback always stopped) | **Tested** with a simulated command runner (`tests/test_units.py`). |
| Real `adb` binary with no device attached | **Tested**: connection refused / device not found are reported as `disconnected` with the error shown on the dashboard. |
| **A real DeviceFarm.io phone** | **NOT tested.** There was no DeviceFarm account, Automation add-on or ADB endpoint available. |
| YouTube app accepting the VIEW intent and `screencap` returning the player | **NOT tested on DeviceFarm.** Standard Android behaviour, but DeviceFarm's ROM, the app version, or `FLAG_SECURE` could change it. |
| Agent behaviour when the device fails mid-session | **Tested** with a fake device: the session continues with metadata-only analysis and marks the device `error`. |

### Before relying on the device, verify manually

```bash
adb connect <host:port>                 # from the DeviceFarm dashboard
<the one-line login command, if any>
adb -s <host:port> get-state            # expect: device
adb -s <host:port> shell am start -a android.intent.action.VIEW \
    -d https://www.youtube.com/watch?v=dQw4w9WgXcQ -p com.google.android.youtube
adb -s <host:port> exec-out screencap -p > frame.png   # open frame.png: is the player visible?
adb -s <host:port> shell am force-stop com.google.android.youtube
```

Then use **Reconnect / check** on the dashboard; the device card should show
*Connected* with the phone model.

## 4. Known limitations

* **Endpoint exposure.** The ADB endpoint lets anyone who can reach it control
  the phone. Keep `DEVICE_ADB_ADDRESS` and the login command out of version
  control (`.env` is git-ignored).
* **Captions are not read on the device.** The agent reads the screen (frames)
  plus public metadata. Reading another channel's transcript is not possible
  through the YouTube Data API: `captions.download` only works for the video's
  owner. The optional `TRANSCRIPT_PROVIDER=youtube_transcript_api` uses an
  **unofficial** library (not installed by default). Check that its use is
  acceptable for you under YouTube's Terms of Service before enabling it.
* **Watching affects the device's YouTube account.** Playing a video in the
  YouTube app registers as a view on whatever account (if any) is signed in.
  To keep research separate from recommendation and history signals, use the
  phone **signed out**, or pause watch history on the account used. Watching is
  bounded (default 90 s, at most 15 videos per day) and can be turned off
  entirely (`watch_enabled = false`); with it off, analysis uses metadata only.
* **One device, one session at a time.** A Redis lock enforces this; only one
  campaign can be running at a time.
* **If DeviceFarm's REST API or MCP connector is preferred**, implement the
  `DeviceController` protocol in `app/services/device.py` against the
  *documented* calls from your DeviceFarm dashboard, keeping the same
  restricted surface (open URL, screenshot, stop). Nothing else in the
  application needs to change.
