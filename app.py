#!/usr/bin/env python3
"""
stand.fm いいね回り — 画面（このパソコンの中だけで動く小さなサーバー）

「いいね回り.command」をダブルクリックすると起動し、ブラウザで
http://127.0.0.1:8765 が開く。設定・お試し・本番・進み具合をここで見る。
外部には公開しない（127.0.0.1 のみで待ち受ける）。
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import sys
import threading
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import growth
import updater
import like_tool as lt

BASE_DIR = Path(__file__).resolve().parent
UI_FILE = BASE_DIR / "ui.html"
WAIT_PRESETS = {"slow": (60, 120), "normal": (20, 60), "fast": (10, 30)}

_proc: subprocess.Popen | None = None
_lock = threading.Lock()
_last_ping = 0.0   # 拡張機能から最後に連絡があった時刻
_aproc: subprocess.Popen | None = None   # 分析を集めているプロセス
_draft_lock = threading.Lock()           # 下書きは 1 件ずつ作る


def ext_connected() -> bool:
    return time.time() - _last_ping < 10


# ---------------------------------------------------------------------------
# 設定の読み書き
# ---------------------------------------------------------------------------

def read_settings() -> dict:
    cfg = lt.load_config()
    categories, tags, searches, others = [], [], [], []
    for raw in lt.load_targets():
        kind, url = lt.normalize_target(raw)
        if kind == "category":
            name = lt.SECTION_NAMES.get(url.rstrip("/").split("/")[-1])
            if name:
                categories.append(name)
                continue
        if kind == "search":
            q = parse_qs(urlparse(url).query).get("search_query", [""])[0]
            (tags if q.startswith("#") else searches).append(q.lstrip("#"))
            continue
        if raw.strip().rstrip("/") == lt.CREATOR_CHANNEL:
            continue   # 作者のチャンネルは「応援する」スイッチで出し入れする
        others.append(raw)
    wmin, wmax = int(cfg["wait_seconds_min"]), int(cfg["wait_seconds_max"])
    wait = next((k for k, v in WAIT_PRESETS.items() if v == (wmin, wmax)), "normal")
    return {
        "all_categories": list(lt.CATEGORY_SECTIONS),
        "categories": categories, "tags": tags, "searches": searches, "others": others,
        "daily_limit": int(cfg["daily_limit"]),
        "episodes_per_discovery": int(cfg["episodes_per_discovery"]),
        "episodes_per_channel": int(cfg["episodes_per_channel"]),
        "wait": wait,
        "skip_members_only": bool(cfg.get("skip_members_only", True)),
        "max_likes": int(cfg.get("max_likes") or 0),
        "max_age_days": int(cfg.get("max_age_days") or 0),
        "my_channel_id": str(cfg.get("my_channel_id") or ""),
        "show_growth": bool(cfg.get("show_growth", True)),
        "support_creator": bool(cfg.get("support_creator", True)),
        "channel_title": channel_title(),
        "ext_path": str(BASE_DIR / "chrome-extension"),
    }


def channel_title() -> str:
    try:
        snaps = sorted((lt.LOG_DIR / "analytics").glob("*.json"))
        if snaps:
            return json.loads(snaps[-1].read_text(encoding="utf-8")).get("channel_title", "")
    except Exception:  # noqa: BLE001
        pass
    f = lt.LOG_DIR / "channel.json"
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8")).get("title", "")
        except Exception:  # noqa: BLE001
            pass
    return ""


def set_channel(raw: str) -> tuple[bool, str]:
    """「自分のチャンネル」を設定する。チャンネルのアドレス（または ID）を受け取る。"""
    raw = raw.strip()
    m = re.search(r"stand\.fm/channels/([0-9a-f]{24})", raw) or re.fullmatch(r"([0-9a-f]{24})", raw)
    if not m:
        return False, ("チャンネルのアドレスを貼ってください（例：https://stand.fm/channels/…）。"
                       "アプリなら、自分のチャンネルの「共有」→「リンクをコピー」で取れます。")
    cid = m.group(1)
    title = ""
    browser = lt.Browser()
    try:
        browser.start()
        lt.open_page(browser.page, f"https://stand.fm/channels/{cid}", 4000)
        title = browser.page.evaluate("(document.querySelector('h1')||{}).innerText || ''").strip()
    except Exception:  # noqa: BLE001
        pass
    finally:
        browser.stop()
    if not title:
        return False, "そのチャンネルが見つかりませんでした。アドレスを確かめてください。"
    cur = read_settings()
    cur["my_channel_id"] = cid
    write_settings(cur)
    lt._write_json(lt.LOG_DIR / "channel.json", {"id": cid, "title": title})
    return True, title


def _clamp(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def write_settings(s: dict) -> None:
    cfg = lt.load_config()
    wmin, wmax = WAIT_PRESETS.get(s.get("wait"), WAIT_PRESETS["normal"])
    daily = _clamp(s.get("daily_limit"), 1, 50, 10)
    per = _clamp(s.get("episodes_per_discovery"), 1, 20, 5)
    per_ch = _clamp(s.get("episodes_per_channel"), 1, 5, 1)
    max_likes = _clamp(s.get("max_likes"), 0, 100000, 0)
    max_age = _clamp(s.get("max_age_days"), 0, 3650, 0)
    members = bool(s.get("skip_members_only", True))
    sel = "\n".join(f"  - '{x}'" for x in cfg.get("like_button_selectors", []))
    lt.DEFAULT_CONFIG.write_text(f"""# stand.fm いいね回り — 設定（画面から保存しました。直接書き換えても使えます）

# 1日に付けるいいねの上限（件）
daily_limit: {daily}

# いいねとの間の待ち時間（秒）。この範囲でランダムに待つ。
wait_seconds_min: {wmin}
wait_seconds_max: {wmax}

# カテゴリ・タグ・検索 1 つにつき、いいねする放送の数
episodes_per_discovery: {per}
# チャンネル指定のとき、最新から何件
episodes_per_channel: {per_ch}

# 放送の属性による絞り込み
skip_members_only: {str(members).lower()}   # メンバー限定を除く
max_likes: {max_likes}            # いいね数がこれより多い放送は除く（0 = 制限なし）
max_age_days: {max_age}         # 配信からこの日数より古い放送は除く（0 = 制限なし）

# 自分のチャンネル（この放送にはいいねしない）
my_channel_id: "{s.get('my_channel_id', cfg.get('my_channel_id', ''))}"

# 「分析」「コメント」タブを出すか
show_growth: {str(bool(cfg.get('show_growth', True))).lower()}

# このツールを作った人のチャンネル（脳汁どぱぁラジオ）も最初に回るか
support_creator: {str(bool(s.get('support_creator', cfg.get('support_creator', True)))).lower()}

# いいねボタンの探し方
use_positional_fallback: true
like_button_selectors:
{sel}
""", encoding="utf-8")

    lines = ["# stand.fm いいね回り — 対象（画面から保存しました）",
             "# 書き方: カテゴリ:ビジネス / #副業 / 検索:朝活 / 放送・チャンネルのアドレス", ""]
    valid = set(lt.CATEGORY_SECTIONS)
    lines += [f"カテゴリ:{c}" for c in s.get("categories", []) if c in valid]
    lines += ["#" + t.strip().lstrip("#＃") for t in s.get("tags", []) if t.strip().lstrip("#＃")]
    lines += [f"検索:{w.strip()}" for w in s.get("searches", []) if w.strip()]
    lines += [o.strip() for o in s.get("others", []) if o.strip() and o.strip().rstrip("/") != lt.CREATOR_CHANNEL]
    lt.DEFAULT_TARGETS.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 状態
# ---------------------------------------------------------------------------

def running() -> bool:
    return _proc is not None and _proc.poll() is None


def read_status() -> dict:
    progress = None
    if lt.PROGRESS_FILE.exists():
        try:
            progress = json.loads(lt.PROGRESS_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            progress = None
    state = lt.load_state()
    recent = []
    if lt.LIKED_LOG_FILE.exists():
        for line in lt.LIKED_LOG_FILE.read_text(encoding="utf-8").splitlines()[-30:]:
            try:
                recent.append(json.loads(line))
            except Exception:  # noqa: BLE001
                pass
    recent.reverse()
    cfg = lt.load_config()
    return {
        "running": running(),
        "progress": progress,
        "today": state["liked_count"] if state.get("date") == date.today().isoformat() else 0,
        "limit": int(cfg["daily_limit"]),
        "total": len(lt.load_history()),
        "recent": recent,
        "ext_connected": ext_connected(),
    }


def start(mode: str) -> tuple[bool, str]:
    global _proc
    with _lock:
        if running():
            return False, "すでに動いています"
        if mode != "dry" and not ext_connected():
            return False, ("Chrome の拡張機能とつながっていません。普段の Chrome でこの画面を開き、"
                           "拡張機能を入れてください（画面の「拡張機能の入れ方」を見てください）。")
        args = [sys.executable, str(BASE_DIR / "like_tool.py")]
        if mode == "dry":
            args.append("--dry-run")
        elif mode == "test1":
            args += ["--limit", str(lt.load_state()["liked_count"] + 1)]
        _proc = subprocess.Popen(args, cwd=str(BASE_DIR),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, "開始しました"


def stop() -> None:
    if running():
        _proc.terminate()


# ---------------------------------------------------------------------------
# 分析・コメント
# ---------------------------------------------------------------------------

def analytics_running() -> bool:
    return _aproc is not None and _aproc.poll() is None


def start_analytics() -> tuple[bool, str]:
    global _aproc
    with _lock:
        if analytics_running():
            return False, "いま集めています"
        _aproc = subprocess.Popen([sys.executable, str(BASE_DIR / "growth.py"), "analytics"],
                                  cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, "集め始めました"


def analytics_data() -> dict:
    d = growth.analytics_summary()
    d["running"] = analytics_running()
    return d


def comments_data() -> dict:
    liked = []
    if lt.LIKED_LOG_FILE.exists():
        for line in lt.LIKED_LOG_FILE.read_text(encoding="utf-8").splitlines()[-40:]:
            try:
                liked.append(json.loads(line))
            except Exception:  # noqa: BLE001
                pass
    liked.reverse()
    drafts = growth.load_drafts()
    drafted = {d["url"] for d in drafts if d.get("mode") == "comment"}
    for r in liked:
        r["drafted"] = r.get("url") in drafted
    drafts.reverse()
    return {"key_set": bool(growth.get_api_key()), "settings": growth.load_comment_settings(),
            "liked": liked, "drafts": drafts, "busy": _draft_lock.locked()}


def make_draft(body: dict) -> dict:
    if not _draft_lock.acquire(blocking=False):
        return {"ok": False, "message": "ほかの下書きを作っています。終わってからもう一度押してください。"}
    try:
        reply_to = body.get("reply_to") or None
        if reply_to:
            reply_to = {"name": str(reply_to.get("name", ""))[:100], "text": str(reply_to.get("text", ""))[:2000]}
        item = growth.create_draft(str(body.get("url", "")), reply_to, str(body.get("hint", "")))
        return {"ok": True, "item": item}
    except growth.DraftError as exc:
        return {"ok": False, "message": str(exc)}
    finally:
        _draft_lock.release()


# ---------------------------------------------------------------------------
# サーバー
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 黒い画面を静かに保つ
        pass

    def _json(self, data, code=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = UI_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/settings":
            self._json(read_settings())
        elif path == "/api/status":
            self._json(read_status())
        elif path == "/api/analytics":
            self._json(analytics_data())
        elif path == "/api/comments":
            self._json(comments_data())
        elif path == "/api/update":
            self._json(updater.check())
        elif path == "/api/ext/next":
            job = None
            if lt.EXT_JOB_FILE.exists():
                try:
                    job = json.loads(lt.EXT_JOB_FILE.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    job = None
            if job and not job.get("taken"):
                job["taken"] = True
                lt._write_json(lt.EXT_JOB_FILE, job)
                self._json(job)
            else:
                self._json({})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        # 別のサイトから勝手に操作されないよう、同じ画面からの依頼だけ受け付ける
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if origin and urlparse(origin).netloc != host:
            self._json({"error": "forbidden"}, 403)
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/settings":
                if running():
                    self._json({"ok": False, "message": "動いている間は保存できません"})
                    return
                write_settings(self._body())
                self._json({"ok": True, "settings": read_settings()})
            elif path == "/api/run":
                ok, msg = start(self._body().get("mode", "dry"))
                self._json({"ok": ok, "message": msg})
            elif path == "/api/ext/ping":
                global _last_ping
                _last_ping = time.time()
                self._body()
                self._json({"ok": True, "ext_version": updater.ext_version()})
            elif path == "/api/update/apply":
                if running() or analytics_running():
                    self._json({"ok": False, "message": "動いている間は更新できません。止めてから押してください。"})
                    return
                ok, msg = updater.apply()
                self._json({"ok": ok, "message": msg})
                if ok:
                    threading.Timer(1.0, _restart).start()
            elif path == "/api/ext/result":
                lt._write_json(lt.EXT_RESULT_FILE, self._body())
                self._json({"ok": True})
            elif path == "/api/stop":
                stop()
                self._json({"ok": True})
            elif path == "/api/channel":
                if running():
                    self._json({"ok": False, "message": "いいね回りが動いている間は変えられません"})
                    return
                ok, msg = set_channel(str(self._body().get("url", "")))
                if ok and lt.load_config().get("show_growth", True):
                    start_analytics()
                self._json({"ok": ok, "message": msg, "settings": read_settings() if ok else None})
            elif path == "/api/analytics/run":
                ok, msg = start_analytics()
                self._json({"ok": ok, "message": msg})
            elif path == "/api/comments/key":
                key = str(self._body().get("key", "")).strip()
                if key and not key.startswith("sk-ant-"):
                    self._json({"ok": False, "message": "Claude のキーは sk-ant- で始まります。コピーし直してください。"})
                    return
                growth.save_api_key(key)
                self._json({"ok": True, "key_set": bool(key)})
            elif path == "/api/comments/settings":
                self._json({"ok": True, "settings": growth.save_comment_settings(self._body())})
            elif path == "/api/comments/draft":
                self._json(make_draft(self._body()))
            elif path == "/api/comments/update":
                b = self._body()
                growth.update_draft(str(b.get("id", "")), str(b.get("action", "")), b.get("texts"))
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "message": str(exc)}, 500)


def open_in_chrome(url: str) -> None:
    """拡張機能は普段の Chrome に入れるので、画面も Chrome で開く（なければ普段のブラウザ）。"""
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", "-a", "Google Chrome", url], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        if sys.platform.startswith("win"):
            import os
            for base in (os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""),
                         os.environ.get("LOCALAPPDATA", "")):
                exe = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if base and exe.exists():
                    subprocess.Popen([str(exe), url])
                    return
    except Exception:  # noqa: BLE001
        pass
    webbrowser.open(url)


_server: ThreadingHTTPServer | None = None


def _restart() -> None:
    if _server is not None:
        _server.socket.close()   # 同じ番号で開き直せるように空ける
    updater.restart()


def main() -> int:
    global _server
    server = None
    for port in range(8765, 8785):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        print("画面を開けませんでした（ポートが空いていません）。")
        return 1
    _server = server
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print("=" * 50)
    print(" stand.fm いいね回り の画面を開きました")
    print(f" {url}")
    print(" この黒い画面を閉じると、画面も止まります。")
    print("=" * 50)
    if "--no-open" not in sys.argv:
        open_in_chrome(url)
    # 分析は 1 日 1 回、画面を開いたときに自動で集める
    cfg0 = lt.load_config()
    if cfg0.get("show_growth", True) and cfg0.get("my_channel_id") and growth.analytics_needed_today():
        start_analytics()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop()
        if analytics_running():
            _aproc.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
