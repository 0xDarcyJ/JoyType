# JoyType

Use a Bluetooth Joy-Con or IINE Gamebrick Mini as a compact Windows or macOS input device for dictation, coding, and fast desktop actions.

![JoyType configuration UI](assets/joytype-config-ui.png)

JoyType maps the controls physically present on each supported device to keyboard shortcuts, window switching, and dictation hotkeys. Joy-Con sticks can also drive pointer movement and clicks. The configuration UI keeps a clean base profile visible while letting you add per-app overrides, tune control behavior, choose a device, and adjust the stick pointer without hand-editing YAML.

## Why JoyType

- Drive dictation tools with Joy-Con buttons: hold to talk, or tap to toggle.
- Use the IINE Gamebrick Mini's real six-control layout: A, B, and four d-pad directions.
- Move the pointer with the analog stick and click by pressing the stick.
- Send common coding/chat actions like Enter, arrows, Escape, and window switching.
- Edit mappings in a visual Joy-Con UI instead of memorizing raw config.
- Use profile layers to keep one clean base profile and add per-app overrides only where they help.
- Switch directly between a focused set of apps, such as ChatGPT and Claude, with the APP SWITCH action.
- Tune click feedback, double-tap timing, hold timing, and stick pointer sensitivity from the Config view.
- When multiple devices are connected, choose one from the device-name menu in the center workspace; a single connected device is shown as plain text.

## IINE Gamebrick Mini

![IINE Gamebrick Mini connected alongside Joy-Con L and Joy-Con R](assets/joytype-iine-multi-device.png)

JoyType v0.0.5 supports the IINE Gamebrick Mini's A, B, and four d-pad
directions. Joy-Con L, Joy-Con R, and IINE can stay connected together. Open
the device menu to choose which controller is shown and configured; this does
not disable the other connected devices. Both platforms show the IINE's live
battery level.

Simultaneous Joy-Con L + Joy-Con R + IINE use is experimental on macOS in
v0.0.5. To keep Bluetooth input responsive with all three connected, JoyType
keeps one Joy-Con in full analog mode and switches the active side when the
other Joy-Con is used. The first input after a side switch can take a fraction
of a second, and a very short tap may need to be repeated. This limitation
applies only to the three-device combination on macOS.

On macOS, Joy-Con L, Joy-Con R, and the exact verified IINE Wireless Controller
interface share one Cocoa-owned native HID manager. JoyType does not create
parallel hidapi or SDL controller readers there; IINE power status still comes
from its BLE Battery Service.

## Download

Download the latest JoyType release from [GitHub Releases](https://github.com/0xDarcyJ/JoyType/releases/latest). JoyType v0.0.5 is available as `JoyType-v0.0.5-windows-x64.zip` for Windows and `JoyType-v0.0.5-macos-arm64.dmg` for Apple silicon Macs.
Pair your supported device in your operating system's Bluetooth settings before launching JoyType. Voice actions trigger configurable hotkeys for your own dictation tool.

## Quick Start

1. Download the package for your operating system from the latest release.
2. On Windows, extract the zip to a folder such as `C:\JoyType\`. On macOS, open the DMG and drag `JoyType.app` to Applications.
3. Pair your Joy-Con normally. For IINE, move its mode switch to **C**, then press and hold the **pairing button + A** together to switch to Wireless Controller Mode before pairing it in Bluetooth settings.
4. Run `JoyType.exe` or open `JoyType.app`.
5. On macOS, enable JoyType in System Settings > Privacy & Security > Accessibility when the in-app blocker asks for it, then restart JoyType.
6. Confirm that an IINE Mini opens the `IINE MINI` six-control Device Profile.
7. Open the Config view to adjust profile layers, control actions, stick pointer feel, Tune settings, and dictation hotkeys.

## Default Controls

Windows starter profile:

| Control | Action |
|---|---|
| Stick | Mouse move |
| L3 / R3 stick press | Left click |
| ZL / ZR hold | Push-to-talk hotkey |
| L / R tap | Toggle dictation hotkey |
| D-pad | Arrow keys |
| X / B / Y / A | Up / Down / Left / Right |
| MINUS | Enter / send |
| PLUS | Tab |
| CAPTURE / HOME | Escape |
| LEFT_SL / RIGHT_SL | Window forward |
| LEFT_SR / RIGHT_SR | App switch between ChatGPT and Claude |

macOS starter profile:

| Control | Action |
|---|---|
| Stick | Mouse move |
| L3 / R3 stick press | Left click |
| ZL / ZR hold | Push-to-talk hotkey |
| L / R tap | Toggle dictation hotkey |
| A | Enter |
| B | Escape |
| X | Command+C |
| Y | Command+V |
| LEFT_SL / RIGHT_SL | Window forward |
| LEFT_SR / RIGHT_SR | App switch between ChatGPT and Claude |

Voice buttons trigger configurable hotkeys for your existing dictation tool.
Windows defaults to `LeftShift + LeftCtrl + F8` for push-to-talk and
`LeftCtrl + LeftAlt + F8` for toggle dictation. macOS defaults to
`LeftShift + LeftCommand + F8` for the optional push-to-talk action and the
Typeless-standard `Fn` key for toggle dictation.

The IINE Gamebrick Mini exposes only `A`, `B`, `UP`, `DOWN`, `LEFT`, and `RIGHT`. JoyType intentionally does not show sticks, shoulder buttons, system buttons, triggers, or haptic settings for this device.

JoyType supports the IINE Mini in Wireless Controller Mode. If it was paired in
another mode, remove the old Bluetooth entry, move the mode switch to **C**,
then press and hold **pairing button + A** before pairing it again.

## Configuration

Packaged Windows builds keep the user-editable config beside the app:

```text
JoyType/
  JoyType.exe
  config.yaml
  _internal/
```

Packaged macOS builds keep the user-editable config at
`~/Library/Application Support/JoyType/config.yaml`. Replacing or reinstalling
`JoyType.app` does not remove this file, so users do not need to back up or
recreate their mappings for an ordinary app update. JoyType migrates only exact
older starter shortcut values; custom shortcuts and mappings remain unchanged.

Most settings can be edited from the UI, including profile overrides, actions, Tune settings, and stick pointer behavior. `config.yaml` is still there for advanced edits and backup.

The `APP SWITCH` action cycles only through visible windows owned by configured
apps instead of opening the full OS window switcher. In YAML it is written as
`{app_switch: [ChatGPT.exe, Claude.exe]}` on Windows or
`{app_switch: [ChatGPT.app, Claude.app]}` on macOS. A short press jumps to the
next matching window; holding the button shows JoyType's candidate overlay and
advances through the list until release. On macOS, JoyType activates the owning
app for the selected visible window.

When running from source, JoyType writes ignored `config.local.yaml` from the checked-in `config.default.yaml`, so local settings stay separate from the release default.

## macOS Notes

The v0.0.5 macOS build is an Apple silicon preview distributed as a DMG. It is not notarized yet, so macOS may require an Open Anyway step the first time you launch it.

JoyType must be granted Accessibility permission before it can send keyboard, mouse, or window-switching actions. Grant the exact installed app at `/Applications/JoyType.app`; approving a copy from the DMG volume or a development build does not authorize the installed app.

After replacing JoyType with a rebuilt or re-downloaded preview app, macOS may ask for Accessibility approval again. This is expected for the current unsigned preview.

The Accessibility prompt is separate from JoyType settings. Reauthorizing a
replacement app does not reset the configuration stored under Application
Support.

## Joy-Con Diagnosis

Run this when Windows says the Joy-Con is paired but JoyType cannot connect:

```cmd
python -m joytype.tools.connection_diag --seconds 8
```

Useful diagnoses:

- `streaming`: Windows HID is healthy and JoyType can read reports.
- `stale_bluetooth_pairing`: Windows remembers the Joy-Con, but the HID game controller node is missing. Remove the Joy-Con in Windows Bluetooth settings, then pair it again.
- `open_failed`: Windows exposes the HID device, but hidapi cannot open it.
- `no_hid_device`: Windows is not exposing a supported Joy-Con HID device.

On Windows, a paired Joy-Con may not expose its HID game-controller node until
you press a controller button to wake it. Launch JoyType after pairing, then
press any Joy-Con button if it still appears disconnected.

Joy-Con connections can require removing and re-pairing after the controller has connected to another host. `keep_alive_s` only helps after JoyType is already connected.

## IINE Mini Diagnosis

Run this while the IINE Gamebrick Mini is awake and in Wireless Controller Mode:

```cmd
python -m joytype.tools.gamepad_diag --seconds 8
```

The diagnostic reports the detected device, the number of input samples, and
the controls seen during the probe. Press A, B, and each d-pad direction while
it runs. A correct result lists only those six physical controls.

## Run From Source

Requirements: Python 3.10+ on Windows or macOS.

```cmd
pip install -r requirements.txt
python joytype_gui.py
```

## Feedback

Report problems or share feedback through [GitHub Issues](https://github.com/0xDarcyJ/JoyType/issues).

## License

MIT
