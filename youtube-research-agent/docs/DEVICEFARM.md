# DeviceFarm.io integration: what was verified, and the limitations

This document says plainly what is known, what was tested, and what was not.

## 0. Automatic start and stop (recommended)

Set `DEVICEFARM_API_KEY` and `DEVICEFARM_PHONE_ID` (find the id with
`GET https://devicefarm.io/api/v1/phones`, or ask Claude with the DeviceFarm
connector). For every research run and sample analysis the worker then, **only when the
run first needs the phone** (searching in the app, or watching a video Claude
selected; a run with nothing to do on the phone never starts it):

1. starts the phone with `max_minutes = DEVICEFARM_MAX_MINUTES` (DeviceFarm
   stops it at that deadline even if the worker crashes),
2. waits until it is running, turns ADB on and reads `host:port` (it can
   change on every boot, so `DEVICE_ADB_ADDRESS` is not used),
3. runs the research, then
4. stops the phone, also when the run fails. A phone that was already running
   before the run (for example opened from the dashboard) is left running.

Failure handling follows DeviceFarm's API reference (updated 2026-12-03):
a stop is sent after every start attempt, also when the start failed or got
no answer (`start_unconfirmed` may boot and bill the phone; a stop on a stopped
phone is safe). `stop_failed`, `phone_busy` and `upstream_busy` stops are
retried. 429/503 answers wait for `Retry-After`. A phone you started from the
DeviceFarm dashboard is used as is and left running, but DeviceFarm itself stops
such a phone after 10 idle minutes unless "Keep phones running 24/7" is on, so
prefer letting the worker start it.

**Two ways to drive the phone.** ADB is used first: it is fast (screenshots
and screen reads take well under a second). If ADB cannot connect, or the ADB
address could not be read, the rest of the run uses DeviceFarm's HTTPS API
instead (`POST /phones/{id}/shell`, `/screenshot`, `/ui-dump?format=xml`;
code: `DeviceFarmRestController`). It is slower (seconds per call, and it
counts against DeviceFarm's per-minute operations budget) but needs no ADB
connection. Both use the same research actions and the same guardrails
(`GuardedController`): taps are checked against like / subscribe / comment
controls, typing is allowed only into the focused search box, and there is no
free-form command method. The activity log notes a switch.

**Phone screen panel.** Every screenshot the agent takes (the frames of a
watched video) is also stored in Redis, downscaled to 720 px, for 15 minutes,
and shown in the dashboard's *Phone screen* card, refreshed every 3 s. No
extra phone actions are made for it, so it updates while a video is watched,
not during search or scrolling. To see every step live, open the phone on
devicefarm.io during a run (look, don't touch).

Not used on purpose: DeviceFarm's `prepare` "human-input library" and
accessibility mask (their purpose is to make automation undetectable to apps)
and its built-in "Automations" (engagement bots such as mass DMs).

If the phone cannot be started (for example no runtime minutes left), the run
continues with the YouTube Data API only and the activity log says why. The
5-minute health check only reads the phone's power state; it never starts it.

Routes used (`Authorization: Bearer <key>`, base `https://devicefarm.io/api/v1`),
taken from DeviceFarm's official connector package: `GET /phones/{id}`,
`POST /phones/{id}/start`, `POST /phones/{id}/stop`, `PUT /phones/{id}/adb`,
`GET /phones/{id}/adb`. Code: `backend/app/services/devicefarm.py`.

Verified on 2026-12-08: a Railway worker connected over ADB to a DeviceFarm
Android 14 phone with only `adb connect host:port` (no login command).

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
| Open the YouTube app | `adb -s <addr> shell monkey -p com.google.android.youtube -c android.intent.category.LAUNCHER 1` (fallback when the intent fails; only allow-listed packages) |
| Capture a frame | `adb -s <addr> exec-out screencap -p` |
| Read the screen's UI tree | `adb -s <addr> exec-out uiautomator dump /dev/tty` (fallback: `shell uiautomator dump /sdcard/research_ui.xml` + `exec-out cat`) |
| Tap | `adb -s <addr> shell input tap <x> <y>` (guarded, see below) |
| Swipe / scroll | `adb -s <addr> shell input swipe <x1> <y1> <x2> <y2> <ms>` |
| Back | `adb -s <addr> shell input keyevent KEYCODE_BACK` |
| Search in the app | `adb -s <addr> shell input text <query, spaces as %s>` then `input keyevent KEYCODE_ENTER` (only into the focused search box) |
| Stop playback | `input keyevent KEYCODE_MEDIA_PAUSE`, `input keyevent KEYCODE_HOME`, `am force-stop com.google.android.youtube` |

### What the gestures are used for

`backend/app/services/navigator.py`, while a video plays:

1. Skips skippable ads ("Skip ad") and waits out unskippable ones, so the
   captured frames show the video itself.
2. Dismisses pop-ups ("No thanks", "Not now", "Dismiss", ...).
3. Opens the description ("...more"), scrolls to **Show transcript**, opens it
   and reads the transcript text from the UI tree (no OCR). Claude then sees
   what was said, not only frames. Turn this off with *Read the video's
   transcript on the phone* in Settings.

4. **In-app search** (off by default; *Also search each query in the YouTube
   app* in Settings). For each query the agent opens the app, taps the search
   icon, types the query, reads the result list over a few slow scrolls, and
   closes the app. Results are matched by title to the YouTube Data API results
   for the same query; each matched video gets an `app_search_rank` (shown on
   the dashboard and given to Claude). **The app's order comes first**: triage
   and analysis take videos by app rank, then by Claude's relevance score.
   Results seen only in the app are identified with an exact-title API search
   (title and channel must match; about 101 quota units each), up to
   *Daily lookups of videos seen only in the app* (default 10) per campaign,
   and added as `discovered_via = app`. Results that could not be identified,
   or were over the cap, are listed in the activity log. When Claude selects a ranked video, the phone opens it
   the way a viewer would: it searches the same query again, scrolls to the
   result card and taps it (falling back to opening the link directly). The Data API stays the source of video IDs and stats,
   because the app's screen does not expose IDs.
5. **Whole-video watching** (off by default; *Watch the whole video*). The video
   plays until 5 s before its end (so autoplay never starts another video), up
   to *max video minutes*. Frames are spread over the whole video and ads are
   handled between frames. A session's total watching is capped at the
   stale-session timeout minus 20 minutes (`SESSION_STALE_AFTER_MINUTES`,
   default 120); further videos in that session are analysed from metadata.

Turn all gestures off with *Let the phone tap and swipe* in Settings; the
agent then only opens the video, captures frames and stops playback.

### Guardrails (enforced in code and covered by tests)

* **Engagement guard** (`backend/app/services/ui.py`). Before every tap the
  controller dumps the live UI tree, finds the clickable element under the
  point and refuses the tap if its text, description or resource id, or any
  child's, matches like, dislike, subscribe, comment, reply, share, save,
  playlist, download, join, membership, Super Thanks, notifications/bell,
  report, chat, follow, vote, remix, clip, buy/shop, cast, and similar.
* **Fails closed.** If the UI tree cannot be read, or nothing clickable is
  under the point, the tap is refused.
* **No double-tap likes.** Taps are at least 1.5 s apart, so double-tap-to-like
  on Shorts cannot happen; swipes must travel at least 150 px, so a "swipe" can
  not be used as a long-press.
* **Typing only into the search box.** `type_search` checks, before typing and
  again before Enter, that the focused field is an `EditText` identified as the
  YouTube search box, and refuses comment, reply or any other field. The query
  is reduced to letters, digits, spaces and `.,-` (max 100 characters) so it
  is safe for the device shell. There is no general text-input method and no
  way to run an arbitrary command; the public method set is asserted by a test.
* **App allowlist.** `open_app` only launches the YouTube package.
* **Playback is always stopped** at the end of the research window, even on
  errors.

## 3. Test status

| Component | Status |
|---|---|
| ADB controller logic (command construction, error handling, bounded watch window, playback always stopped) | **Tested** with a simulated command runner (`tests/test_units.py`). |
| Tap guard, tap spacing, swipe minimum, app allowlist, UI-dump fallback; ad skipping, pop-up dismissal and transcript reading on scripted screens | **Tested** (`tests/test_navigation.py`). |
| Search-box typing guard, query sanitising, result parsing, in-app search flow, rank matching, whole-video watching and its time budget | **Tested** (`tests/test_navigation.py`, `tests/test_workflow.py`). |
| **Navigation selectors against the real YouTube app** | **NOT tested.** The labels ("Skip ad", "...more", "Show transcript", the search icon and box, the result-card description format, ...) are best-effort English matches; other languages or app versions may need the patterns in `navigator.py` adjusted. A selector that misses only means the step is skipped, never that an unsafe tap happens. |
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
adb -s <host:port> exec-out uiautomator dump /dev/tty | head -c 400   # expect <?xml ... <hierarchy
adb -s <host:port> shell input swipe 540 1800 540 900 500          # scroll; harmless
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
