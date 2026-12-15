"""
遠隔アップデート。

作者が GitHub（公開リポジトリ）に新しい版を置くと、配った先の画面に
「新しい版があります【更新する】」が出る。押すと、プログラムの部分だけを入れ替えて開き直す。
その人の設定・回る先・いいねした記録（config.yaml / targets.txt / logs/）には触らない。

version.txt がないフォルダ（作者自身の手元）では、確かめも更新もしない。
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = "matuoka1981-design/standfm-growth-tool"
RAW = f"https://raw.githubusercontent.com/{REPO}/main/"
BASE = Path(__file__).resolve().parent
VERSION_FILE = BASE / "version.txt"

# 入れ替えてよいのはプログラムの部分だけ。設定や記録は名前が来ても書かない。
PROTECTED = {"config.yaml", "targets.txt", ".env", "version.txt"}
ALLOWED = re.compile(r"^(chrome-extension/)?[^/\\]+\.(py|html|js|json|txt|md|command|bat)$")

_cache: dict = {"at": 0.0, "data": None}


def local_version() -> int | None:
    try:
        return int(VERSION_FILE.read_text(encoding="utf-8").strip())
    except Exception:  # noqa: BLE001
        return None


def _get(name: str, timeout: float = 15) -> bytes:
    req = urllib.request.Request(RAW + urllib.parse.quote(name) + f"?t={int(time.time())}",
                                 headers={"User-Agent": "standfm-growth-tool-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310（固定の https のみ）
        return r.read()


def check(force: bool = False) -> dict:
    """新しい版があるか。結果は 10 分おぼえておく。"""
    cur = local_version()
    if cur is None:
        return {"enabled": False}
    if not force and _cache["data"] and time.time() - _cache["at"] < 600:
        return _cache["data"]
    try:
        latest = int(_get("version.txt", 5).decode("utf-8").strip())
        notes = ""
        try:
            notes = json.loads(_get("files.json", 5).decode("utf-8")).get("notes", "")
        except Exception:  # noqa: BLE001
            pass
        data = {"enabled": True, "current": cur, "latest": latest, "available": latest > cur, "notes": notes}
    except Exception:  # noqa: BLE001  ネットにつながらないときは、何も出さない
        data = {"enabled": True, "current": cur, "latest": None, "available": False}
    _cache.update(at=time.time(), data=data)
    return data


def apply() -> tuple[bool, str]:
    """新しい版を取ってきて入れ替える。全部そろってから書くので、途中で失敗しても壊れない。"""
    cur = local_version()
    if cur is None:
        return False, "このフォルダは更新の対象ではありません。"
    try:
        latest = int(_get("version.txt").decode("utf-8").strip())
        if latest <= cur:
            return False, "もう最新の版です。"
        manifest = json.loads(_get("files.json").decode("utf-8"))
        files = {}
        for name in manifest.get("files", []):
            if name in PROTECTED or ".." in name or not ALLOWED.match(name):
                return False, f"更新の中身がおかしいので止めました（{name}）。"
            files[name] = _get(name)
    except Exception as exc:  # noqa: BLE001
        return False, f"新しい版を取ってこられませんでした（ネットを確かめてください）：{exc}"

    old_req = (BASE / "requirements.txt").read_bytes() if (BASE / "requirements.txt").exists() else b""
    for name, data in files.items():
        dst = BASE / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".new")
        tmp.write_bytes(data)
        if name.endswith(".command"):
            tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp, dst)
    if files.get("requirements.txt", old_req) != old_req:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(BASE / "requirements.txt")],
                       cwd=BASE, check=False)
    VERSION_FILE.write_text(f"{latest}\n", encoding="utf-8")
    _cache.update(at=0.0, data=None)
    return True, f"v{latest} に更新しました。"


def restart() -> None:
    """画面のサーバーを開き直す（Chrome は開き直さない。画面が自分で読み込み直す）。"""
    args = [sys.executable, str(BASE / "app.py"), "--no-open"]
    if sys.platform.startswith("win"):
        subprocess.Popen(args, cwd=BASE)
        os._exit(0)
    os.execv(sys.executable, args)


def ext_version() -> str:
    try:
        return json.loads((BASE / "chrome-extension" / "manifest.json").read_text(encoding="utf-8"))["version"]
    except Exception:  # noqa: BLE001
        return ""
