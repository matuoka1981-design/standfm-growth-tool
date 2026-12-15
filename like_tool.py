#!/usr/bin/env python3
"""
stand.fm いいね回りツール（v0.4）

他の配信者の放送に「いいね」を付けて回り、自分の配信も聴いてもらう
きっかけを作るためのツール。

- 普段は「いいね回り.command」をダブルクリックして、画面（app.py）から使う。
- このファイルは画面から呼ばれる本体。単体でも動く:
    python3 like_tool.py --dry-run   お試し（いいねは押さない）
    python3 like_tool.py             本実行
    python3 like_tool.py --limit 3   上限を上書き

stand.fm には公開 API がないため、
- 一覧や放送ページを「読む」のは、画面を出さないブラウザ（Playwright・ログインなし）
- いいねを「押す」のは、普段の Chrome に入れた拡張機能（chrome-extension/）。
  stand.fm には Google 連携でログインしていて、自動操作のブラウザでは Google に
  止められるため、ログイン済みの普段の Chrome で押す。認証情報は一切扱わない。

実行中の様子は logs/progress.json に書き出し、画面がそれを読んで表示する。
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import signal
import sys
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.yaml"
DEFAULT_TARGETS = BASE_DIR / "targets.txt"
LOG_DIR = BASE_DIR / "logs"
STATE_FILE = LOG_DIR / "state.json"
HISTORY_FILE = LOG_DIR / "liked_history.json"
LIKED_LOG_FILE = LOG_DIR / "liked_log.jsonl"
PROGRESS_FILE = LOG_DIR / "progress.json"

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------

DEFAULTS = {
    "daily_limit": 10,
    "wait_seconds_min": 20,
    "wait_seconds_max": 60,
    "episodes_per_channel": 1,
    "episodes_per_discovery": 5,
    # 放送の「属性」による絞り込み
    "skip_members_only": True,   # メンバー限定の放送を除く
    "max_likes": 0,              # いいね数がこれより多い放送は除く（0 = 制限なし）
    "max_age_days": 0,           # 配信からこの日数より古い放送は除く（0 = 制限なし）
    "my_channel_id": "",          # 自分のチャンネル（画面の最初に設定する）
    "like_button_selectors": [
        'button[aria-label*="いいね"]',
        'button:has-text("いいね")',
        '[aria-label*="いいね"]',
    ],
    "use_positional_fallback": True,
    "show_growth": True,         # 「分析」「コメント」タブを出すか（配る版は false）
    "support_creator": True,     # 作者のチャンネル（脳汁どぱぁラジオ）も回る。画面で外せる
}

# このツールを作った人のチャンネル。support_creator が true のとき、いつも最初に回る。
CREATOR_CHANNEL = "https://stand.fm/channels/6a7b4668a2c414cbbab7898b"


def load_config(path: Path = DEFAULT_CONFIG) -> dict:
    cfg = dict(DEFAULTS)
    if not path.exists():
        return cfg
    try:
        import yaml  # type: ignore

        with path.open(encoding="utf-8") as f:
            loaded = yaml.safe_load(f) or {}
        cfg.update({k: v for k, v in loaded.items() if v is not None})
    except Exception as exc:  # noqa: BLE001
        print(f"config.yaml の読み込みに失敗しました（{exc}）。既定の設定で動きます。", file=sys.stderr)
    return cfg


# ---------------------------------------------------------------------------
# 対象（targets.txt）
# ---------------------------------------------------------------------------

# stand.fm のカテゴリ名 → カテゴリページ（/section/<id>）の ID（2026-12-13 確認）
CATEGORY_SECTIONS = {
    "エンタメ": "62426459819d13000616d102",
    "ミュージック": "62426459819d13000616d103",
    "スポーツ": "62426459819d13000616d109",
    "カルチャー": "62426459819d13000616d10a",
    "ライフスタイル・生活": "62426459819d13000616d10b",
    "美容・メイク": "62426459819d13000616d10c",
    "トーク・雑談": "62426459819d13000616d112",
    "恋愛": "62426459819d13000616d113",
    "クリエイティブ・テック": "62426459819d13000616d114",
    "ビジネス": "62426459819d13000616d115",
}
SECTION_NAMES = {v: k for k, v in CATEGORY_SECTIONS.items()}
DISCOVERY_KINDS = ("category", "search")


def is_comment_line(line: str) -> bool:
    """# で始まる行はコメント。ただし「#副業」のように # の直後に
    空白を入れずに言葉が続く行はタグの指定として扱う。"""
    if not line.startswith("#"):
        return False
    rest = line[1:]
    return rest == "" or rest[0].isspace() or rest[0] in "#-=*"


def load_targets(path: Path = DEFAULT_TARGETS) -> list[str]:
    if not path.exists():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not is_comment_line(line):
            out.append(line)
    return out


def _strip_prefix(raw: str, prefixes: tuple[str, ...]) -> str | None:
    for prefix in prefixes:
        if raw.lower().startswith(prefix.lower()):
            return raw[len(prefix):].strip()
    return None


def search_url(query: str) -> str:
    return "https://stand.fm/search?search_query=" + quote(query)


def normalize_target(raw: str) -> tuple[str, str]:
    """(種別, URL) にする。種別は episode / channel / category / search / invalid。
    invalid のときは URL の代わりに理由が入る。"""
    raw = raw.strip()

    name = _strip_prefix(raw, ("カテゴリ:", "カテゴリ：", "category:"))
    if name is not None:
        sid = CATEGORY_SECTIONS.get(name)
        if not sid:
            return "invalid", f"カテゴリ「{name}」はありません（使える名前: {'、'.join(CATEGORY_SECTIONS)}）"
        return "category", f"https://stand.fm/section/{sid}"

    word = _strip_prefix(raw, ("タグ:", "タグ：", "tag:"))
    if word is None and raw.startswith(("#", "＃")):
        word = raw
    if word is not None:
        word = word.lstrip("#＃").strip()
        if not word:
            return "invalid", "タグの名前が空です"
        return "search", search_url("#" + word)

    word = _strip_prefix(raw, ("検索:", "検索：", "search:"))
    if word is not None:
        if not word:
            return "invalid", "検索する言葉が空です"
        return "search", search_url(word)

    if raw.startswith("http"):
        if "/section/" in raw:
            return "category", raw
        if "/search" in raw and "search_query=" in raw:
            return "search", raw
        if "/channels/" in raw:
            return "channel", raw
        if "/episodes/" in raw:
            return "episode", raw
        return "invalid", "stand.fm の放送・チャンネル・カテゴリ・検索のアドレスではありません"

    return "episode", f"https://stand.fm/episodes/{raw}"


def target_label(kind: str, url: str) -> str:
    """画面に出す、対象のわかりやすい名前。"""
    if kind == "category":
        sid = url.rstrip("/").split("/")[-1]
        return f"カテゴリ：{SECTION_NAMES.get(sid, sid)}"
    if kind == "search":
        q = parse_qs(urlparse(url).query).get("search_query", [""])[0]
        return f"タグ：{q}" if q.startswith("#") else f"検索：{q}"
    if kind == "channel":
        return "チャンネル"
    if kind == "episode":
        return "放送"
    return "対象外"


# ---------------------------------------------------------------------------
# 実行記録
# ---------------------------------------------------------------------------

def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_state() -> dict:
    today = date.today().isoformat()
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if state.get("date") == today:
                return state
        except Exception:  # noqa: BLE001
            pass
    return {"date": today, "liked_count": 0, "liked_targets": []}


def save_state(state: dict) -> None:
    _write_json(STATE_FILE, state)


# これまでにいいねした放送（日をまたいで残す）。いいねは押すたびに
# 付く・外れるが切り替わるので、一度いいねした放送は二度と押さない。
def load_history() -> set[str]:
    if HISTORY_FILE.exists():
        try:
            return set(json.loads(HISTORY_FILE.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            pass
    return set()


def save_history(history: set[str]) -> None:
    _write_json(HISTORY_FILE, sorted(history))


def append_liked_log(entry: dict) -> None:
    LIKED_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LIKED_LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("standfm-like-tool")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(LOG_DIR / f"like-tool-{date.today().isoformat()}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


class Progress:
    """実行中の様子を logs/progress.json に書き出す（画面が読む）。

    放送の status:
      checking 確認中 / planned いいね予定（お試し） / liked いいねした /
      already もともといいね済み（元に戻した） / skipped 対象外 / failed 失敗
    """

    def __init__(self, mode: str, limit: int, today_before: int):
        self.data = {
            "mode": mode,
            "phase": "準備しています",
            "started": datetime.now().isoformat(timespec="seconds"),
            "updated": "",
            "finished": False,
            "result": "",
            "limit": limit,
            "today_before": today_before,
            "done": 0,
            "targets": [],
        }
        self.save()

    def save(self) -> None:
        self.data["updated"] = datetime.now().isoformat(timespec="seconds")
        _write_json(PROGRESS_FILE, self.data)

    def phase(self, text: str) -> None:
        self.data["phase"] = text
        self.save()

    def add_target(self, raw: str, kind: str, url: str) -> dict:
        t = {"raw": raw, "kind": kind, "url": url, "label": target_label(kind, url),
             "note": "", "episodes": []}
        self.data["targets"].append(t)
        self.save()
        return t

    def add_episode(self, target: dict, url: str, **kw) -> dict:
        e = {"url": url, "title": "", "channel": "", "likes": None, "likes_after": None,
             "date": "", "status": "checking", "note": ""}
        e.update(kw)
        target["episodes"].append(e)
        self.save()
        return e

    def update(self, obj: dict, **kw) -> None:
        obj.update(kw)
        self.save()

    def finish(self, result: str) -> None:
        self.data["finished"] = True
        self.data["result"] = result
        self.data["phase"] = result
        self.save()


# ---------------------------------------------------------------------------
# ページの読み取り
# ---------------------------------------------------------------------------

# 一覧（チャンネル・カテゴリ・検索結果）の放送。innerText は
# 「タイトル / (メンバー限定) / 長さ / チャンネル名」の行に分かれている。
EPISODE_LINKS_JS = r"""() => {
  const seen = new Set(); const out = [];
  for (const a of document.querySelectorAll('a[href^="/episodes/"]')) {
    const href = a.getAttribute('href');
    if (seen.has(href)) continue;
    seen.add(href);
    out.push([href, a.innerText || '']);
  }
  return out;
}"""

# 放送ページ：見出し直下の「ハート＋件数」。click は使わず、位置を返す。
FIND_LIKE_JS = r"""() => {
  const h1 = document.querySelector('h1');
  if (!h1) return {ok: false, reason: 'h1 が見つかりませんでした'};
  const h1Rect = h1.getBoundingClientRect();
  const els = Array.from(document.querySelectorAll('body *'));
  const h1Idx = els.indexOf(h1);
  for (let i = h1Idx + 1; i < els.length; i++) {
    const el = els[i];
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (r.top < h1Rect.bottom - 5) continue;
    if (r.top > h1Rect.bottom + 200) break;
    const text = (el.textContent || '').trim();
    if (!/^\d+$/.test(text)) continue;
    // 「いいね 172」と「コメント 10」をまとめた入れ物は textContent が "17210" に
    // なってしまうので飛ばす（中身の要素が後で順に調べられる）。
    const kids = Array.from(el.children).map(c => (c.textContent || '').trim()).filter(Boolean);
    if (kids.some(k => k !== text)) continue;
    // コメントが 0 件だと、ハート・コメント・共有が並んだ横長の行ごと
    // 当たるので、数字を含む子へ降りて「ハート＋数字」の小さな塊にする。
    let cur = el;
    while (cur.getBoundingClientRect().width > 150) {
      const tk = Array.from(cur.children).filter(c => (c.textContent || '').trim());
      if (tk.length !== 1) break;
      cur = tk[0];
    }
    const cr = cur.getBoundingClientRect();
    return {ok: true, text: text, cx: cr.left + cr.width / 2, cy: cr.top + cr.height / 2,
            w: Math.round(cr.width)};
  }
  return {ok: false, reason: '見出しの直下にいいねの件数が見つかりませんでした'};
}"""

# 放送ページ：タイトル・チャンネル・配信日
EPISODE_INFO_JS = r"""() => {
  const h1 = document.querySelector('h1');
  let chId = null, chName = '';
  for (const a of document.querySelectorAll('a[href^="/channels/"]')) {
    if (h1 && (h1.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING)) {
      chId = a.getAttribute('href').split('/')[2] || null;
      chName = (a.innerText || '').trim();
      break;
    }
  }
  const body = document.body.innerText || '';
  // 配信日は説明文の後、「このチャンネルの新着放送」の直前に
  // 「2026/12/11」か「11月10日」の形で出る。その区間の最後の日付を使う。
  let seg = body;
  if (h1) { const i = body.indexOf(h1.innerText.trim()); if (i >= 0) seg = seg.slice(i); }
  const j = seg.indexOf('このチャンネルの新着放送');
  if (j >= 0) seg = seg.slice(0, j);
  const all = seg.match(/\d{4}\/\d{1,2}\/\d{1,2}|\d{1,2}月\d{1,2}日/g) || [];
  return {title: h1 ? h1.innerText.trim() : '', channel_id: chId, channel: chName,
          date: all.length ? all[all.length - 1] : '', members: seg.includes('メンバー限定')};
}"""


def open_page(page, url: str, wait_ms: int = 4000) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(wait_ms)


def collect_candidates(page, kind: str, url: str, max_count: int, skip: set[str],
                       skip_members: bool) -> tuple[list[dict], int]:
    """一覧ページから候補の放送を上から集める。(候補, 除いたメンバー限定の数)"""
    open_page(page, url, 5000)
    if kind == "search":
        try:
            page.get_by_text("放送", exact=True).first.click(timeout=5000)
            page.wait_for_timeout(4000)
        except Exception:  # noqa: BLE001
            pass
    out: list[dict] = []
    members = 0
    for href, text in page.evaluate(EPISODE_LINKS_JS):
        ep = f"https://stand.fm{href}"
        if ep in skip or any(c["url"] == ep for c in out):
            continue
        lines = [x.strip() for x in text.split("\n") if x.strip()]
        is_members = "メンバー限定" in lines
        if is_members and skip_members and kind != "channel":
            members += 1
            continue
        lines = [x for x in lines if x != "メンバー限定"]
        out.append({"url": ep,
                    "title": lines[0] if lines else "",
                    "channel": lines[-1] if len(lines) >= 3 else ""})
        if len(out) >= max_count:
            break
    return out, members


def inspect_episode(page, url: str) -> dict:
    open_page(page, url, 3500)
    info = page.evaluate(EPISODE_INFO_JS)
    heart = page.evaluate(FIND_LIKE_JS)
    info["likes"] = int(heart["text"]) if heart.get("ok") else None
    return info


def filter_reason(info: dict, cfg: dict) -> str:
    """属性の条件に合わなければ、その理由を返す（合えば空文字）。"""
    own = str(cfg.get("my_channel_id") or "").strip()
    if own and info.get("channel_id") == own:
        return "自分のチャンネル"
    if cfg.get("skip_members_only", True) and info.get("members"):
        return "メンバー限定"
    max_likes = int(cfg.get("max_likes") or 0)
    if max_likes and info.get("likes") is not None and info["likes"] > max_likes:
        return f"いいね {info['likes']} 件（{max_likes} 件以下だけにしている）"
    max_age = int(cfg.get("max_age_days") or 0)
    if max_age and info.get("date"):
        try:
            raw = info["date"]
            if "/" in raw:
                d = datetime.strptime(raw, "%Y/%m/%d").date()
            else:  # 「11月10日」は今年（未来になるなら去年）
                mo, dy = re.match(r"(\d{1,2})月(\d{1,2})日", raw).groups()
                d = date(date.today().year, int(mo), int(dy))
                if d > date.today():
                    d = date(d.year - 1, d.month, d.day)
            age = (date.today() - d).days
            if age > max_age:
                return f"{age} 日前の放送（{max_age} 日以内だけにしている）"
        except ValueError:
            pass
    return ""


# ---------------------------------------------------------------------------
# ブラウザ
# ---------------------------------------------------------------------------

class Browser:
    """一覧や放送ページを「読む」ための、画面を出さないブラウザ（ログインしない）。"""

    def __init__(self):
        self._pw = None
        self._browser = None
        self.page = None

    def start(self) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self.page = self._browser.new_page(viewport={"width": 1280, "height": 800})

    def stop(self) -> None:
        try:
            if self._browser:
                self._browser.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# いいねを押すのは、普段の Chrome に入れた拡張機能（chrome-extension/）。
# ここから logs/ext_job.json に「この放送を押して」と書き、画面のサーバー経由で
# 拡張機能が受け取って押し、結果を logs/ext_result.json に返す。
# ---------------------------------------------------------------------------

EXT_JOB_FILE = LOG_DIR / "ext_job.json"
EXT_RESULT_FILE = LOG_DIR / "ext_result.json"


class ExtensionNotConnected(Exception):
    pass


def request_click(url: str, timeout_s: int = 120) -> dict:
    job_id = f"{int(time.time() * 1000)}"
    EXT_RESULT_FILE.unlink(missing_ok=True)
    _write_json(EXT_JOB_FILE, {"id": job_id, "url": url, "taken": False})
    waited = 0.0
    while waited < timeout_s:
        time.sleep(1)
        waited += 1
        if EXT_RESULT_FILE.exists():
            try:
                res = json.loads(EXT_RESULT_FILE.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if str(res.get("id")) == job_id:
                EXT_RESULT_FILE.unlink(missing_ok=True)
                EXT_JOB_FILE.unlink(missing_ok=True)
                return res
    EXT_JOB_FILE.unlink(missing_ok=True)
    raise ExtensionNotConnected()


# ---------------------------------------------------------------------------
# メイン
# ---------------------------------------------------------------------------

class StopRun(Exception):
    pass


def _on_term(signum, frame):  # noqa: ARG001
    raise KeyboardInterrupt


def main() -> int:
    parser = argparse.ArgumentParser(description="stand.fm いいね回りツール")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--targets", default=str(DEFAULT_TARGETS))
    parser.add_argument("--limit", type=int, default=None, help="1日の上限を上書きする")
    parser.add_argument("--dry-run", action="store_true", help="お試し（いいねは押さない）")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, _on_term)

    logger = setup_logging()
    cfg = load_config(Path(args.config))
    if args.limit is not None:
        cfg["daily_limit"] = args.limit
    dry = args.dry_run

    state = load_state()
    history = load_history()
    remaining = int(cfg["daily_limit"]) - int(state["liked_count"])
    progress = Progress("dry" if dry else "real",
                        int(cfg["daily_limit"]), int(state["liked_count"]))
    logger.info("=== いいね回り開始（%s）上限 %s 件・今日の残り %d 件 ===",
                "お試し" if dry else "本番", cfg["daily_limit"], max(remaining, 0))

    targets = load_targets(Path(args.targets))
    targets = [t for t in targets if t.rstrip("/") != CREATOR_CHANNEL]
    if cfg.get("support_creator", True):
        targets.insert(0, CREATOR_CHANNEL)
    if not targets:
        progress.finish("対象が 0 件です。設定でカテゴリやタグを選んでください。")
        return 0
    if remaining <= 0:
        progress.finish(f"今日の上限（{cfg['daily_limit']} 件）に達しています。明日また動かしてください。")
        return 0

    skip: set[str] = set(state["liked_targets"]) | history
    per_discovery = int(cfg.get("episodes_per_discovery", 5))
    per_channel = int(cfg.get("episodes_per_channel", 1))
    browser = Browser()
    done = 0
    result = ""
    try:
        progress.phase("ブラウザを起動しています")
        browser.start()
        page = browser.page

        for raw in targets:
            if done >= remaining:
                break
            kind, url = normalize_target(raw)
            target = progress.add_target(raw, kind, url)
            if kind == "invalid":
                progress.update(target, note=url)
                continue
            own = str(cfg.get("my_channel_id") or "")
            if kind == "channel" and own and own in url:
                progress.update(target, note="自分のチャンネルなので飛ばしました")
                continue

            want = 1 if kind == "episode" else (per_channel if kind == "channel" else per_discovery)
            progress.phase(f"{target['label']} の一覧を見ています")
            if kind == "episode":
                candidates = [{"url": url, "title": "", "channel": ""}]
                if url in skip:
                    progress.add_episode(target, url, status="skipped", note="いいね済み")
                    continue
            else:
                try:
                    candidates, members = collect_candidates(
                        page, kind, url, max(want * 4, 12), skip,
                        bool(cfg.get("skip_members_only", True)))
                except Exception as exc:  # noqa: BLE001
                    progress.update(target, note=f"一覧を開けませんでした（{exc}）")
                    continue
                notes = [f"候補 {len(candidates)} 件"]
                if members:
                    notes.append(f"メンバー限定 {members} 件を除外")
                progress.update(target, note="・".join(notes))

            picked = 0
            for cand in candidates:
                if done >= remaining or picked >= want:
                    break
                ep = progress.add_episode(target, cand["url"], title=cand.get("title", ""),
                                          channel=cand.get("channel", ""))
                progress.phase(f"確認中：{cand.get('title') or cand['url']}")
                try:
                    info = inspect_episode(page, cand["url"])
                except Exception as exc:  # noqa: BLE001
                    progress.update(ep, status="failed", note=f"開けませんでした（{exc}）")
                    continue
                progress.update(ep, title=info.get("title") or ep["title"],
                                channel=info.get("channel") or ep["channel"],
                                likes=info.get("likes"), date=info.get("date", ""))
                reason = filter_reason(info, cfg)
                if reason:
                    progress.update(ep, status="skipped", note=reason)
                    continue
                if dry:
                    progress.update(ep, status="planned", note="いいね予定（お試しなので押していません）")
                    done += 1
                    picked += 1
                    progress.data["done"] = done
                    progress.save()
                    continue

                progress.phase(f"いいねしています（普段の Chrome の裏のタブで開いています）：{ep['title']}")
                res = request_click(cand["url"])
                outcome = res.get("outcome", "failed")
                after = res.get("likes_after")
                skip.add(cand["url"])
                if outcome == "not_logged_in":
                    progress.update(ep, status="failed", note="stand.fm にログインしていません")
                    result = "普段の Chrome で stand.fm にログインしてから、もう一度始めてください。"
                    raise StopRun(result)
                if outcome == "liked":
                    done += 1
                    picked += 1
                    state["liked_count"] += 1
                    state["liked_targets"].append(cand["url"])
                    history.add(cand["url"])
                    save_state(state)
                    save_history(history)
                    append_liked_log({"at": datetime.now().isoformat(timespec="seconds"),
                                      "url": cand["url"], "title": ep["title"],
                                      "channel": ep["channel"], "target": target["label"]})
                    progress.update(ep, status="liked", likes_after=after, note="いいねしました")
                    progress.data["done"] = done
                    progress.save()
                    logger.info("いいねしました: %s（%s）", ep["title"], cand["url"])
                    if done < remaining:
                        wait = random.uniform(float(cfg.get("wait_seconds_min", 20)),
                                              float(cfg.get("wait_seconds_max", 60)))
                        progress.phase(f"次のいいねまで {wait:.0f} 秒待っています")
                        time.sleep(wait)
                elif outcome == "already":
                    history.add(cand["url"])
                    save_history(history)
                    progress.update(ep, status="already", likes_after=after,
                                    note="もともといいね済みでした（取り消さないよう元に戻しました）")
                else:
                    progress.update(ep, status="failed",
                                    note=res.get("note") or "ハートを押しましたが、いいねの数が変わりませんでした")
                    logger.warning("いいねできませんでした: %s", cand["url"])

        if dry:
            result = f"お試しが終わりました。本番なら {done} 件いいねします（押していません）。"
        else:
            result = f"終わりました。今回 {done} 件いいねしました（今日の合計 {state['liked_count']} 件）。"
    except StopRun as stop:
        result = str(stop)
    except ExtensionNotConnected:
        result = ("Chrome の拡張機能から返事がありませんでした。普段の Chrome でこの画面を開いたまま、"
                  "拡張機能が入っているか確かめてください。")
    except KeyboardInterrupt:
        result = f"止めました。それまでに {done} 件" + ("を予定に入れました。" if dry else "いいねしました。")
    except Exception as exc:  # noqa: BLE001
        logger.exception("エラーが発生しました")
        result = f"エラーで止まりました：{exc}"
    finally:
        browser.stop()
        EXT_JOB_FILE.unlink(missing_ok=True)
    progress.finish(result)
    logger.info(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
