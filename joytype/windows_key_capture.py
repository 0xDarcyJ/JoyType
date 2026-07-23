"""Transient Windows keyboard capture used only by the binding recorder.

Qt receives the Windows key after the shell has already observed it. During an
explicit recording session this adapter owns a short-lived WH_KEYBOARD_LL hook
so physical key transitions can be normalized and consumed before Windows
opens Start or handles an OS shortcut. The hook is never installed while the
recorder is idle and never consumes injected or background input.
"""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
from ctypes import wintypes
from typing import Callable, Protocol

from .host_key_capture import NativeKeyEvent


_WH_KEYBOARD_LL = 13
_HC_ACTION = 0
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105
_KEYDOWN_MESSAGES = {_WM_KEYDOWN, _WM_SYSKEYDOWN}
_KEYUP_MESSAGES = {_WM_KEYUP, _WM_SYSKEYUP}
_KEY_MESSAGES = _KEYDOWN_MESSAGES | _KEYUP_MESSAGES

_LLKHF_EXTENDED = 0x01
_LLKHF_INJECTED = 0x10

_VK_SHIFT = 0x10
_VK_CONTROL = 0x11
_VK_MENU = 0x12
_VK_LSHIFT = 0xA0
_VK_RSHIFT = 0xA1
_VK_LCONTROL = 0xA2
_VK_RCONTROL = 0xA3
_VK_LMENU = 0xA4
_VK_RMENU = 0xA5

_SIDE_MODIFIER_BITS = {
    _VK_LSHIFT: 0x01,
    _VK_RSHIFT: 0x10,
    _VK_LCONTROL: 0x02,
    _VK_RCONTROL: 0x20,
    _VK_LMENU: 0x04,
    _VK_RMENU: 0x40,
    0x5B: 0x08,
    0x5C: 0x80,
}


@dataclass(frozen=True, slots=True)
class WindowsHookEvent:
    """One immutable event copied out of KBDLLHOOKSTRUCT."""

    vk_code: int
    scan_code: int
    flags: int


NativeEventConsumer = Callable[[NativeKeyEvent], bool]


class WindowsHookApi(Protocol):
    def install(self, dispatch: Callable[[int, int, WindowsHookEvent], bool]): ...

    def uninstall(self, handle) -> None: ...


class _KbdLlHookStruct(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", wintypes.WPARAM),
    ]


class Win32KeyboardHookApi:
    """Minimal ctypes boundary around the documented Win32 hook API."""

    def __init__(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except (AttributeError, OSError) as exc:
            raise OSError("Windows keyboard capture API is unavailable") from exc

        result_type = ctypes.c_ssize_t
        hook_type = ctypes.WINFUNCTYPE(
            result_type,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        user32.SetWindowsHookExW.argtypes = (
            ctypes.c_int,
            hook_type,
            wintypes.HINSTANCE,
            wintypes.DWORD,
        )
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = (
            ctypes.c_void_p,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        user32.CallNextHookEx.restype = result_type
        user32.UnhookWindowsHookEx.argtypes = (ctypes.c_void_p,)
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        self._user32 = user32
        self._kernel32 = kernel32
        self._hook_type = hook_type
        self._callback = None
        self._handle = None

    def install(
        self,
        dispatch: Callable[[int, int, WindowsHookEvent], bool],
    ):
        if self._handle is not None:
            raise RuntimeError("Windows keyboard hook is already installed")

        def callback(n_code, message, data_pointer):
            try:
                if n_code >= _HC_ACTION and int(message) in _KEY_MESSAGES:
                    data = ctypes.cast(
                        data_pointer,
                        ctypes.POINTER(_KbdLlHookStruct),
                    ).contents
                    event = WindowsHookEvent(
                        vk_code=int(data.vkCode),
                        scan_code=int(data.scanCode),
                        flags=int(data.flags),
                    )
                    if dispatch(int(n_code), int(message), event):
                        return 1
            except Exception:
                # Never let a Python exception escape a ctypes callback. The
                # event must be passed through if capture cannot handle it.
                pass
            return self._user32.CallNextHookEx(
                self._handle,
                n_code,
                message,
                data_pointer,
            )

        self._callback = self._hook_type(callback)
        module = self._kernel32.GetModuleHandleW(None)
        handle = self._user32.SetWindowsHookExW(
            _WH_KEYBOARD_LL,
            self._callback,
            module,
            0,
        )
        if not handle:
            error = ctypes.get_last_error()
            self._callback = None
            raise OSError(error, "Unable to start Windows key capture")
        self._handle = handle
        return handle

    def uninstall(self, handle) -> None:
        if handle is None:
            return
        if not self._user32.UnhookWindowsHookEx(handle):
            error = ctypes.get_last_error()
            raise OSError(error, "Unable to stop Windows key capture")
        if self._handle == handle:
            self._handle = None
        self._callback = None


class WindowsNativeKeyCapture:
    """Capture and suppress physical keys for one foreground REC session."""

    def __init__(
        self,
        *,
        is_application_active: Callable[[], bool],
        api: WindowsHookApi | None = None,
    ) -> None:
        self._is_application_active = is_application_active
        # Defer Win32 API construction until REC starts. If the API is not
        # available, the Host can return one explicit unavailable status while
        # ordinary JoyType startup remains unaffected.
        self._api = api
        self._consumer: NativeEventConsumer | None = None
        self._handle = None
        self._pressed: set[int] = set()

    @property
    def active(self) -> bool:
        return self._handle is not None

    def start(self, consumer: NativeEventConsumer) -> None:
        self.stop()
        self._consumer = consumer
        self._pressed.clear()
        try:
            if self._api is None:
                self._api = Win32KeyboardHookApi()
            self._handle = self._api.install(self._dispatch)
        except Exception:
            self._consumer = None
            self._pressed.clear()
            raise

    def stop(self) -> None:
        handle = self._handle
        self._consumer = None
        self._pressed.clear()
        if handle is not None:
            if self._api is None:
                raise RuntimeError("Windows keyboard hook API is unavailable")
            try:
                self._api.uninstall(handle)
            except Exception:
                self._handle = handle
                raise
        self._handle = None

    def _dispatch(
        self,
        n_code: int,
        message: int,
        event: WindowsHookEvent,
    ) -> bool:
        consumer = self._consumer
        if (
            n_code < _HC_ACTION
            or consumer is None
            or message not in _KEY_MESSAGES
            or event.flags & _LLKHF_INJECTED
            or not self._is_application_active()
        ):
            return False

        native_key = _side_specific_vk(
            event.vk_code,
            event.scan_code,
            event.flags,
        )
        pressed = message in _KEYDOWN_MESSAGES
        auto_repeat = pressed and native_key in self._pressed
        if pressed:
            self._pressed.add(native_key)
        else:
            self._pressed.discard(native_key)

        modifiers = 0
        for held in self._pressed:
            modifiers |= _SIDE_MODIFIER_BITS.get(held, 0)
        return bool(consumer(NativeKeyEvent(
            native_key=native_key,
            logical_hint=None,
            pressed=pressed,
            auto_repeat=auto_repeat,
            native_scan_code=event.scan_code,
            native_modifiers=modifiers,
        )))


def _side_specific_vk(vk_code: int, scan_code: int, flags: int) -> int:
    if vk_code == _VK_SHIFT:
        return _VK_RSHIFT if scan_code == 0x36 else _VK_LSHIFT
    if vk_code == _VK_CONTROL:
        return _VK_RCONTROL if flags & _LLKHF_EXTENDED else _VK_LCONTROL
    if vk_code == _VK_MENU:
        return _VK_RMENU if flags & _LLKHF_EXTENDED else _VK_LMENU
    return vk_code
