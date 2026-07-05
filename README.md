# JoyType

Use a Bluetooth Joy-Con as a compact Windows or macOS controller for dictation, coding, and fast desktop actions.

![JoyType configuration UI](assets/joytype-config-ui.png)

JoyType maps Joy-Con L/R controls to pointer movement, clicks, keyboard shortcuts, window switching, and dictation hotkeys. The configuration UI keeps a clean base profile visible while letting you add per-app overrides, tune button behavior, and adjust the stick pointer without hand-editing YAML.

## Why JoyType

- Drive dictation tools with Joy-Con buttons: hold to talk, or tap to toggle.
- Move the pointer with the analog stick and click by pressing the stick.
- Send common coding/chat actions like Enter, arrows, Escape, and window switching.
- Edit mappings in a visual Joy-Con UI instead of memorizing raw config.
- Use profile layers to keep one clean base profile and add per-app overrides only where they help.
- Tune click feedback, double-tap timing, hold timing, and stick pointer sensitivity from the Config view.

## Download

Download the latest JoyType release from [GitHub Releases](https://github.com/0xDarcyJ/JoyType/releases/latest). The v0.0.4 preview is available as `JoyType-v0.0.4-windows-x64.zip` for Windows and `JoyType-v0.0.4-macos-arm64.dmg` for Apple silicon Macs.
Pair your Joy-Con in your operating system's Bluetooth settings before launching JoyType. Voice actions trigger configurable hotkeys for your own dictation tool.

## Quick Start

1. Download the package for your operating system from the latest release.
2. On Windows, extract the zip to a folder such as `C:\JoyType\`. On macOS, open the DMG and drag `JoyType.app` to Applications.
3. Pair your Joy-Con in Bluetooth settings.
4. Run `JoyType.exe` or open `JoyType.app`.
5. On macOS, enable JoyType in System Settings > Privacy & Security > Accessibility when the in-app blocker asks for it, then restart JoyType.
6. Open the Config view to adjust profile layers, button actions, stick pointer feel, Tune settings, and dictation hotkeys.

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
| LEFT_SR / RIGHT_SR | Window reverse |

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
| LEFT_SR / RIGHT_SR | Window reverse |

Voice buttons trigger configurable hotkeys for your existing dictation tool. The default voice hotkeys are `LeftShift + LeftCtrl + F8` for push-to-talk and `LeftCtrl + LeftAlt + F8` for toggle dictation.

## Configuration

Packaged Windows builds keep the user-editable config beside the app:

```text
JoyType/
  JoyType.exe
  config.yaml
  _internal/
```

Packaged macOS builds keep the user-editable config at `~/Library/Application Support/JoyType/config.yaml`.

Most settings can be edited from the UI, including profile overrides, actions, Tune settings, and stick pointer behavior. `config.yaml` is still there for advanced edits and backup.

When running from source, JoyType writes ignored `config.local.yaml` from the checked-in `config.default.yaml`, so local settings stay separate from the release default.

## macOS Notes

The v0.0.4 macOS build is an early Apple silicon preview distributed as a DMG. It is not notarized yet, so macOS may require an Open Anyway step the first time you launch it.

JoyType must be granted Accessibility permission before it can send keyboard, mouse, or window-switching actions. Grant the exact installed app at `/Applications/JoyType.app`; approving a copy from the DMG volume or a development build does not authorize the installed app.

After replacing JoyType with a rebuilt or re-downloaded preview app, macOS may ask for Accessibility approval again. This is expected for the current unsigned preview.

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

## Run From Source

Requirements: Python 3.10+ on Windows or macOS.

```cmd
pip install -r requirements.txt
python joytype_gui.py
```

## License

MIT
