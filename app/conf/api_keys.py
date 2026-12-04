"""读取配置中的密钥或指定的系统环境变量。"""

import os
import sys


def get_api_key(setting: str) -> str:
    alias = os.getenv(f"{setting}_ENV", "").strip()
    if not alias:
        return os.getenv(setting, "").strip()
    value = os.getenv(alias, "").strip()
    if value or sys.platform != "win32":
        return value

    # 已打开的终端可能尚未继承新设置的 Windows 环境变量。
    import winreg

    for root, path in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(root, path) as key:
                stored, _ = winreg.QueryValueEx(key, alias)
        except OSError:
            continue
        if isinstance(stored, str) and stored.strip():
            return stored.strip()
    return ""
