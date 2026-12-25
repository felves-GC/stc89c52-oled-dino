#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Optional Windows keyboard '1' test sink for the dino voice project.

Used ONLY when voice_asr_events.py is explicitly started with ``--emit key1``.
The default mode is dry-run, and the final MCU voice-control mode
(``--emit mcu``) never imports or uses this module.

Mapping: main-row '1' = VK_1 0x31, scan 0x02.  Each voice hit injects one real
keydown + keyup via SendInput.  Events carry a private dwExtraInfo tag so the
optional low-level observer can attribute them to this process.  The observer
never suppresses events: if a text control has focus, Windows receives a '1'.
No serial port / MCU traffic is involved here.
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t
MAGIC = 0x51A7D10A
VK_ONE = 0x31
KEYEVENTF_KEYUP = 0x0002
LLKHF_INJECTED = 0x10
WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = ctypes.c_void_p
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

STATE = {"hook": None, "thread_id": 0, "ready": threading.Event(), "errors": [],
         "down": 0, "up": 0}
_HOOK_REF = None


def log(text: str) -> None:
    print("%s %s" % (time.strftime("%H:%M:%S"), text), flush=True)


def _hook_cb(nCode, wParam, lParam):
    if nCode == 0:
        try:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            if kb.vkCode == VK_ONE and (kb.flags & LLKHF_INJECTED) and kb.dwExtraInfo == MAGIC:
                if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    STATE["down"] += 1
                    log("[HOOK] observed injected keyboard '1' (VK=0x%02X scan=0x%02X flags=0x%X) KEYDOWN total down=%d up=%d"
                        % (kb.vkCode, kb.scanCode, kb.flags, STATE["down"], STATE["up"]))
                elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                    STATE["up"] += 1
                    log("[HOOK] observed injected keyboard '1' (VK=0x%02X scan=0x%02X flags=0x%X) KEYUP total down=%d up=%d"
                        % (kb.vkCode, kb.scanCode, kb.flags, STATE["down"], STATE["up"]))
        except Exception as exc:
            STATE["errors"].append(repr(exc))
    return user32.CallNextHookEx(None, nCode, wParam, lParam)


def _hook_thread():
    global _HOOK_REF
    try:
        _HOOK_REF = HOOKPROC(_hook_cb)
        STATE["thread_id"] = kernel32.GetCurrentThreadId()
        h = user32.SetWindowsHookExW(WH_KEYBOARD_LL, _HOOK_REF, kernel32.GetModuleHandleW(None), 0)
        if not h:
            STATE["errors"].append("SetWindowsHookExW failed err=%d" % ctypes.get_last_error())
            log("[HOOK] INSTALL FAILED: %s" % STATE["errors"][-1])
            STATE["ready"].set()
            return
        STATE["hook"] = h
        log("[HOOK] low-level keyboard observer installed")
        STATE["ready"].set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        log("[HOOK] message loop ended")
        user32.UnhookWindowsHookEx(h)
        STATE["hook"] = None
    except Exception as exc:
        STATE["errors"].append(repr(exc))
        STATE["ready"].set()
        log("[HOOK] thread exception: %r" % exc)


def start_observer() -> bool:
    STATE["ready"].clear()
    t = threading.Thread(target=_hook_thread, name="key1-observer", daemon=True)
    t.start()
    STATE["ready"].wait(3.0)
    return STATE["hook"] is not None


def stop_observer() -> None:
    if STATE["thread_id"]:
        user32.PostThreadMessageW(STATE["thread_id"], 0x0012, 0, 0)  # WM_QUIT


def send_key_one() -> int:
    """Inject one real main-row '1' keydown + keyup. Returns SendInput count (2=ok)."""
    scan = user32.MapVirtualKeyW(VK_ONE, 0) & 0xFF
    arr = (INPUT * 2)()
    for i, flags in enumerate((0, KEYEVENTF_KEYUP)):
        arr[i].type = 1  # INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(wVk=VK_ONE, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=MAGIC)
    sent = user32.SendInput(2, arr, ctypes.sizeof(INPUT))
    if sent != 2:
        log("[SEND] SendInput returned %d/%d err=%d size=%d" % (sent, 2, ctypes.get_last_error(), ctypes.sizeof(INPUT)))
    return sent
