"""Optional Windows current-user startup (HKCU Run) registration with zero admin rights."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Dict


_RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "WeChatAISummary"


def _launch_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --tray'
    script = Path(__file__).resolve().parent.parent / "gui_app.py"
    python_exe = Path(sys.executable).resolve()
    pythonw = python_exe.with_name("pythonw.exe")
    launcher = pythonw if pythonw.exists() else python_exe
    return f'"{launcher}" "{script}" --tray'


def _extract_exe_path(command: str) -> str:
    raw = str(command or "").strip()
    if not raw:
        return ""
    if raw.startswith('"'):
        end = raw.find('"', 1)
        return raw[1:end] if end > 1 else raw.strip('"')
    return raw.split(None, 1)[0]


def autostart_status() -> Dict[str, object]:
    if sys.platform != "win32":
        return {"supported": False, "enabled": False, "command": "", "stale": False}
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_SUBKEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _VALUE_NAME)
            cmd = str(val or "").strip()
            if not cmd:
                return {"supported": True, "enabled": False, "command": "", "stale": False}
            target = _extract_exe_path(cmd)
            exists = bool(target and Path(target).exists())
            matches_current = cmd == _launch_command()
            return {
                "supported": True,
                "enabled": exists,
                "command": cmd,
                "matches_current": matches_current,
                "stale": (not exists) or (not matches_current),
            }
    except FileNotFoundError:
        return {"supported": True, "enabled": False, "command": "", "stale": False}
    except OSError:
        return {"supported": True, "enabled": False, "command": "", "stale": False}


def set_autostart(enabled: bool) -> Dict[str, object]:
    if sys.platform != "win32":
        raise ValueError("开机自启动仅支持 Windows 系统")
    import winreg

    cmd = _launch_command()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_SUBKEY) as key:
        if enabled:
            winreg.SetValueEx(key, _VALUE_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, _VALUE_NAME)
            except FileNotFoundError:
                pass
    return {
        "supported": True,
        "enabled": bool(enabled),
        "command": cmd if enabled else "",
        "message": "已开启 Windows 开机自动启动" if enabled else "已关闭 Windows 开机自动启动",
    }
