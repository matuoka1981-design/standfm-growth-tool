#!/usr/bin/env python3
"""
stand.fm 成長ツール — 分析とコメントの下書き

・分析：自分のチャンネルの最新の放送（10 件ほど）について、いいね・コメント・
  コメントをくれた人を毎日記録し、前回からの増え方を出す。
  `python growth.py analytics` で集める（画面の「分析」から自動で動く）。
・コメント：放送の説明文・チャプター・ほかの人のコメントを読み、
  Claude が中身に合ったコメントの下書きを作る。
  stand.fm はウェブからコメントを投稿できない（アプリのみ）ので、
  投稿は本人がアプリに貼り付けて行う。

ログインはしない。読むのは誰でも見られる公開ページだけ。
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import like_tool as lt

BASE_DIR = lt.BASE_DIR
ANALYTICS_DIR = lt.LOG_DIR / "analytics"
ANALYTICS_STATUS = lt.LOG_DIR / "analytics_status.json"
DRAFTS_FILE = lt.LOG_DIR / "comment_drafts.json"
COMMENT_SETTINGS_FILE = lt.LOG_DIR / "comment_settings.json"
ENV_FILE = BASE_DIR / ".env"

MODEL = "claude-opus-5-5"

# ---------------------------------------------------------------------------
# 放送ページを読む
# ---------------------------------------------------------------------------

# 放送ページの文字から、説明文・コメントを取り出す。
# 並び：タイトル → いいね数 →（コメント数）→ チャンネル名 → 説明文 → 配信日
#       →「コメント（N）」→ 名前・本文・時刻・「いいね N」の繰り返し →「コメントは無料アプリから…」
EPISODE_DETAIL_JS = r"""() => {
  const h1 = document.querySelector('h1');
  const title = h1 ? h1.innerText.trim() : '';
  let chId = null, chName = '';
  for (const a of document.querySelectorAll('a[href^="/channels/"]')) {
    if (h1 && (h1.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING)) {
      chId = a.getAttribute('href').split('/')[2] || null;
      chName = (a.innerText || '').trim();
      break;
    }
  }
  let body = document.body.innerText || '';
  if (title) { const i = body.indexOf(title); if (i >= 0) body = body.slice(i + title.length); }
  const j = body.indexOf('このチャンネルの新着放送');
  if (j >= 0) body = body.slice(0, j);
  const lines = body.split('\n').map(s => s.trim());

  const isDate = s => /^(\d{4}\/\d{1,2}\/\d{1,2}.*|\d{1,2}月\d{1,2}日.*|\d+\s*(秒|分|時間|日|週間|か月|ヶ月|年)前|昨日.*|たった今)$/.test(s);
  let chIdx = chName ? lines.indexOf(chName) : -1;
  let cIdx = lines.findIndex(s => /^コメント（\d+）$/.test(s));
  let endIdx = lines.findIndex(s => s === 'コメントは');
  const descEnd = cIdx >= 0 ? cIdx : (endIdx >= 0 ? endIdx : lines.length);

  // 説明文の後ろに付く配信日の行を外す
  let k = descEnd;
  const dateLines = [];
  while (k - 1 > chIdx && (lines[k - 1] === '' || isDate(lines[k - 1]))) {
    if (lines[k - 1]) dateLines.unshift(lines[k - 1]);
    k--;
  }
  const description = lines.slice(chIdx + 1, k).join('\n').trim();

  const comments = [];
  let commentCount = 0;
  if (cIdx >= 0) {
    commentCount = parseInt(lines[cIdx].match(/\d+/)[0], 10);
    const seg = lines.slice(cIdx + 1, endIdx > cIdx ? endIdx : lines.length).filter(s => s !== '');
    // 1件 = 名前 → 本文（複数行）→ 時刻 →（いいね N：0件なら出ない）
    let buf = [];
    for (const s of seg) {
      const m = s.match(/^いいね\s*(\d*)$/);
      if (m) {
        if (comments.length && !buf.length) comments[comments.length - 1].likes = m[1] ? parseInt(m[1], 10) : 0;
        continue;
      }
      if (isDate(s) && buf.length >= 1) {
        comments.push({name: buf[0], text: buf.slice(1).join('\n'), time: s, likes: 0});
        buf = [];
        continue;
      }
      buf.push(s);
    }
  }
  return {title, channel_id: chId, channel: chName, description, comments,
          comment_count: commentCount, date_text: dateLines.join(' '),
          members: body.includes('メンバー限定')};
}"""


def _decode_ref(ref: str) -> str:
    try:
        return base64.b64decode(ref + "=" * (-len(ref) % 4)).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def _ssr_episodes(page) -> list[dict]:
    """ページに埋め込まれたデータから、放送の記録（公開日時・長さ）を集める。"""
    raw = page.evaluate("JSON.stringify(window.__SERVER_RELAY_STATE__ || null)")
    out: list[dict] = []
    if not raw:
        return out

    def walk(o):
        if isinstance(o, dict):
            if o.get("__typename") == "Episode" and o.get("episodeId"):
                ch = _decode_ref((o.get("channel") or {}).get("__ref", ""))
                out.append({"id": o["episodeId"], "title": o.get("title", ""),
                            "channel_id": ch.split(":", 1)[1] if ch.startswith("Channel:") else "",
                            "published_ms": o.get("publishedAt"),
                            "duration_ms": o.get("totalDuration"),
                            "members": bool(o.get("isSupporterOnly"))})
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(json.loads(raw))
    return out


def episode_id(url: str) -> str:
    m = re.search(r"/episodes/([0-9a-f]+)", url)
    return m.group(1) if m else ""


def fetch_episode(page, url: str) -> dict:
    lt.open_page(page, url, 3500)
    info = page.evaluate(EPISODE_DETAIL_JS)
    heart = page.evaluate(lt.FIND_LIKE_JS)
    info["likes"] = int(heart["text"]) if heart.get("ok") else None
    eid = episode_id(url)
    info["id"] = eid
    info["url"] = f"https://stand.fm/episodes/{eid}" if eid else url
    for rec in _ssr_episodes(page):
        if rec["id"] == eid:
            if rec.get("published_ms"):
                info["published_at"] = datetime.fromtimestamp(rec["published_ms"] / 1000).isoformat(timespec="minutes")
            if rec.get("duration_ms"):
                info["duration_s"] = int(rec["duration_ms"] / 1000)
            break
    return info


def fetch_episode_standalone(url: str) -> dict:
    """画面のサーバーから 1 件だけ読むとき用（自分でブラウザを開いて閉じる）。"""
    browser = lt.Browser()
    try:
        browser.start()
        return fetch_episode(browser.page, url)
    finally:
        browser.stop()


# ---------------------------------------------------------------------------
# 分析
# ---------------------------------------------------------------------------

def _status(**kw) -> None:
    data = {}
    if ANALYTICS_STATUS.exists():
        try:
            data = json.loads(ANALYTICS_STATUS.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
    data.update(kw)
    lt._write_json(ANALYTICS_STATUS, data)


def run_analytics() -> int:
    cfg = lt.load_config()
    own = str(cfg.get("my_channel_id") or "").strip()
    if not own:
        _status(running=False, phase="", error="自分のチャンネルが設定されていません（config.yaml の my_channel_id）")
        return 1
    ANALYTICS_DIR.mkdir(parents=True, exist_ok=True)
    _status(running=True, phase="自分のチャンネルを開いています", error="", done=0, total=0,
            started_at=datetime.now().isoformat(timespec="seconds"))
    browser = lt.Browser()
    try:
        browser.start()
        page = browser.page
        lt.open_page(page, f"https://stand.fm/channels/{own}", 5000)
        # チャンネルページの放送は持ち主の記録を持たないことがある（空なら自分の放送とみなし、
        # 放送ページを読んだときに別のチャンネルだと分かったものは外す）
        recs = [r for r in _ssr_episodes(page) if r["channel_id"] in (own, "")]
        seen, mine = set(), []
        for r in recs:
            if r["id"] not in seen:
                seen.add(r["id"])
                mine.append(r)
        mine.sort(key=lambda r: r.get("published_ms") or 0, reverse=True)
        channel_title = page.evaluate("(document.querySelector('h1')||{}).innerText || ''").strip()
        _status(total=len(mine))
        episodes = []
        for i, r in enumerate(mine, 1):
            _status(phase=f"放送を読んでいます（{i}/{len(mine)}）：{r['title']}", done=i - 1)
            url = f"https://stand.fm/episodes/{r['id']}"
            try:
                d = fetch_episode(page, url)
            except Exception as exc:  # noqa: BLE001
                d = {"url": url, "id": r["id"], "title": r["title"], "error": str(exc)}
            if d.get("channel_id") and d["channel_id"] != own:
                continue
            d.setdefault("title", r["title"])
            if r.get("published_ms") and not d.get("published_at"):
                d["published_at"] = datetime.fromtimestamp(r["published_ms"] / 1000).isoformat(timespec="minutes")
            if r.get("duration_ms") and not d.get("duration_s"):
                d["duration_s"] = int(r["duration_ms"] / 1000)
            d["members"] = r.get("members", False)
            episodes.append(d)
            time.sleep(1.0)
        snap = {"date": date.today().isoformat(), "at": datetime.now().isoformat(timespec="seconds"),
                "channel_id": own, "channel_title": channel_title, "episodes": episodes}
        lt._write_json(ANALYTICS_DIR / f"{snap['date']}.json", snap)
        _status(running=False, phase="", done=len(episodes),
                finished_at=snap["at"], error="")
        return 0
    except Exception as exc:  # noqa: BLE001
        _status(running=False, phase="", error=f"集められませんでした：{exc}")
        return 1
    finally:
        browser.stop()


def _snapshots() -> list[dict]:
    out = []
    if ANALYTICS_DIR.exists():
        for f in sorted(ANALYTICS_DIR.glob("*.json")):
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001
                pass
    return out


def _liked_log() -> list[dict]:
    out = []
    if lt.LIKED_LOG_FILE.exists():
        for line in lt.LIKED_LOG_FILE.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                pass
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def analytics_summary() -> dict:
    snaps = _snapshots()
    status = {}
    if ANALYTICS_STATUS.exists():
        try:
            status = json.loads(ANALYTICS_STATUS.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            status = {}
    liked = _liked_log()
    if not snaps:
        return {"status": status, "has_data": False}

    latest = snaps[-1]
    prev = snaps[-2] if len(snaps) >= 2 else None
    prev_by_id = {e.get("id"): e for e in (prev or {}).get("episodes", [])}

    # いいね回りで訪ねたチャンネル名（コメントをくれた人と照らし合わせる）
    visited = {}
    for r in liked:
        if r.get("channel"):
            visited.setdefault(_norm(r["channel"]), r["channel"])

    def visited_match(name: str) -> str:
        n = _norm(name)
        if not n:
            return ""
        for k, v in visited.items():
            if n == k or (len(n) >= 3 and (n in k or k in n)):
                return v
        return ""

    my_name = _norm(load_comment_settings().get("my_name", ""))

    def is_me(name: str) -> bool:
        return bool(my_name) and my_name in _norm(name)

    episodes = []
    people: dict[str, dict] = {}
    for e in latest.get("episodes", []):
        listener = []
        for c in e.get("comments", []):
            if is_me(c["name"]):
                if listener:
                    listener[-1]["replied"] = True
            else:
                listener.append(dict(c, replied=False))
        p = prev_by_id.get(e.get("id"))
        likes, comments = e.get("likes"), e.get("comment_count", 0)
        episodes.append({
            "id": e.get("id"), "url": e.get("url"), "title": e.get("title"),
            "published_at": e.get("published_at", ""), "duration_s": e.get("duration_s"),
            "likes": likes, "comment_count": comments,
            "likes_delta": (likes - p["likes"]) if (p and likes is not None and p.get("likes") is not None) else None,
            "comments_delta": (comments - p.get("comment_count", 0)) if p else None,
            "comments": listener, "description": (e.get("description") or "")[:400],
        })
        for c in listener:
            who = people.setdefault(c["name"], {"name": c["name"], "count": 0, "episodes": [], "visited": ""})
            who["count"] += 1
            if e.get("title") not in who["episodes"]:
                who["episodes"].append(e.get("title"))
    for who in people.values():
        who["visited"] = visited_match(who["name"])

    # 毎日の動き：受け取ったいいね（記録している放送の合計）と、いいね回りで付けたいいね
    by_day = {}
    for s in snaps:
        tot = sum((e.get("likes") or 0) for e in s.get("episodes", []))
        by_day[s["date"]] = {"date": s["date"], "received_total": tot, "given": 0}
    for r in liked:
        d = (r.get("at") or "")[:10]
        if d:
            by_day.setdefault(d, {"date": d, "received_total": None, "given": 0})["given"] += 1
    days = sorted(by_day.values(), key=lambda x: x["date"])[-30:]
    last_total = None
    for d in days:
        if d["received_total"] is not None:
            d["received_delta"] = (d["received_total"] - last_total) if last_total is not None else None
            last_total = d["received_total"]
        else:
            d["received_delta"] = None

    total_likes = sum((e["likes"] or 0) for e in episodes)
    total_comments = sum(e["comment_count"] or 0 for e in episodes)
    return {
        "status": status, "has_data": True,
        "date": latest["date"], "at": latest.get("at"), "prev_date": prev["date"] if prev else None,
        "channel_title": latest.get("channel_title", ""),
        "episodes": episodes,
        "totals": {
            "episodes": len(episodes), "likes": total_likes, "comments": total_comments,
            "avg_likes": round(total_likes / len(episodes), 1) if episodes else 0,
            "likes_delta": sum(e["likes_delta"] for e in episodes if e["likes_delta"] is not None) if prev else None,
            "comments_delta": sum(e["comments_delta"] for e in episodes if e["comments_delta"] is not None) if prev else None,
            "given_total": len(liked),
        },
        "people": sorted(people.values(), key=lambda x: (-x["count"], x["name"])),
        "days": days,
    }


def analytics_needed_today() -> bool:
    return not (ANALYTICS_DIR / f"{date.today().isoformat()}.json").exists()


# ---------------------------------------------------------------------------
# Claude のキー（このフォルダの .env に保存。画面には出さない）
# ---------------------------------------------------------------------------

def get_api_key() -> str:
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("ANTHROPIC_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get("ANTHROPIC_API_KEY", "")


def save_api_key(key: str) -> None:
    key = key.strip()
    lines = []
    if ENV_FILE.exists():
        lines = [l for l in ENV_FILE.read_text(encoding="utf-8").splitlines()
                 if not l.startswith("ANTHROPIC_API_KEY=")]
    if key:
        lines.append(f"ANTHROPIC_API_KEY={key}")
    ENV_FILE.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    os.chmod(ENV_FILE, 0o600)


# ---------------------------------------------------------------------------
# コメントの下書き
# ---------------------------------------------------------------------------

DEFAULT_COMMENT_SETTINGS = {
    "me": "",                  # 自分の紹介（空ならチャンネル名から作る）
    "tone": "friendly",        # friendly / polite
    "length": "short",         # short / medium
    "self_promo": False,       # 自分の番組の宣伝を入れるか
    "my_name": "",             # コメント欄での自分の名前（返事したコメントを見分ける）
}


def load_comment_settings() -> dict:
    s = dict(DEFAULT_COMMENT_SETTINGS)
    if COMMENT_SETTINGS_FILE.exists():
        try:
            s.update(json.loads(COMMENT_SETTINGS_FILE.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            pass
    return s


def save_comment_settings(new: dict) -> dict:
    s = load_comment_settings()
    for k in DEFAULT_COMMENT_SETTINGS:
        if k in new:
            s[k] = new[k]
    s["me"] = str(s["me"])[:300]
    s["tone"] = s["tone"] if s["tone"] in ("friendly", "polite") else "friendly"
    s["length"] = s["length"] if s["length"] in ("short", "medium") else "short"
    s["self_promo"] = bool(s["self_promo"])
    s["my_name"] = str(s.get("my_name") or "").strip()[:50]
    lt._write_json(COMMENT_SETTINGS_FILE, s)
    return s


def load_drafts() -> list[dict]:
    if DRAFTS_FILE.exists():
        try:
            return json.loads(DRAFTS_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return []
    return []


def save_drafts(items: list[dict]) -> None:
    lt._write_json(DRAFTS_FILE, items[-200:])


SYSTEM_PROMPT = """あなたは stand.fm（音声配信アプリ）のリスナー兼配信者として、ほかの人の放送に付けるコメントの下書きを書きます。

書き手について：{me}

大事にすること
- 放送の中身に触れること。説明文・チャプター・ほかのリスナーのコメントに出てくる具体的な言葉や話題を1つ拾って、そこへの感想や気づきを書く。「素敵な放送でした」「勉強になりました」だけのような、どの放送にも付けられる文は書かない。
- 材料に書かれていないことを、聞いたかのように書かない。放送で話された中身を作り上げない。材料がタイトルだけのときは、タイトルへの素直な反応と、配信者が答えやすい短い質問にとどめる。
- 配信者が読んでうれしく、返事をしやすいこと。上から目線の助言、長い自分語り、説教はしない。
- 宣伝やフォローのお願いは入れない（書き手が許可したときだけ、最後に一言そっと添えてよい）。
- stand.fm のコメント欄に合う自然な日本語。絵文字は0〜1個まで。ハッシュタグは付けない。
- 3つの案は、切り口を変える：①感想（心に残った点を1つ）②質問（話の続きを聞きたくなる問い）③共感（自分の経験や気持ちを短く重ねる。経験は「〜なことがあって」くらいの一般的なものにとどめ、具体的な作り話はしない）。

口調：{tone}
長さ：{length}
宣伝：{promo}

出力は JSON で、drafts（3件。各 style と text）、basis（どの材料のどの言葉を手がかりにしたか、短く）、material（材料の量：「多い」「ふつう」「少ない」のどれか）を返してください。"""

REPLY_SYSTEM_PROMPT = """あなたは stand.fm（音声配信アプリ）の配信者本人として、自分の放送に来たリスナーのコメントへの返事の下書きを書きます。

配信者について：{me}

大事にすること
- コメントの中身にきちんと触れる。相手の言葉を1つ拾い、うれしかった点や、そこから広がる一言を返す。
- 放送の材料（タイトル・説明文・チャプター）に書かれていないことを、放送で話したかのように書かない。
- 相手がまた聞きたくなる、温かく短い返事。説教・売り込みはしない。
- 絵文字は0〜1個まで。
- 3つの案は、切り口を変える：①お礼と共感 ②相手の言葉に一歩踏み込む ③次の放送や続きにつなげる（約束はしない）。

口調：{tone}
長さ：{length}

出力は JSON で、drafts（3件。各 style と text）、basis（どの言葉を手がかりにしたか、短く）、material（「多い」「ふつう」「少ない」）を返してください。"""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "drafts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"style": {"type": "string"}, "text": {"type": "string"}},
                "required": ["style", "text"],
                "additionalProperties": False,
            },
        },
        "basis": {"type": "string"},
        "material": {"type": "string"},
    },
    "required": ["drafts", "basis", "material"],
    "additionalProperties": False,
}


class DraftError(Exception):
    pass


def _material(detail: dict, reply_to: dict | None) -> str:
    parts = [f"放送タイトル：{detail.get('title', '')}",
             f"チャンネル：{detail.get('channel', '')}"]
    if detail.get("duration_s"):
        parts.append(f"長さ：約{max(1, round(detail['duration_s'] / 60))}分")
    desc = (detail.get("description") or "").strip()
    parts.append("説明文・チャプター：\n" + (desc[:4000] if desc else "（なし）"))
    others = detail.get("comments") or []
    if reply_to:
        parts.append(f"返事をするコメント（{reply_to.get('name', '')}さん）：\n{reply_to.get('text', '')}")
        rest = [c for c in others if c.get("text") != reply_to.get("text")]
        if rest:
            parts.append("ほかのコメント（参考）：\n" + "\n".join(f"- {c['name']}：{c['text'][:200]}" for c in rest[:8]))
    elif others:
        parts.append("ほかのリスナーのコメント（同じ内容の繰り返しは避けること）：\n"
                     + "\n".join(f"- {c['name']}：{c['text'][:200]}" for c in others[:10]))
    return "\n\n".join(parts)


def draft_with_claude(detail: dict, reply_to: dict | None = None, hint: str = "") -> dict:
    try:
        import anthropic
    except ImportError as exc:
        raise DraftError("Claude の部品が入っていません。いいね回り.command を開き直してください。") from exc

    key = get_api_key()
    if not key:
        raise DraftError("Claude のキーが未設定です。コメント画面の「Claude のキー」に入れてください。")
    s = load_comment_settings()
    tone = "親しみやすく、くだけすぎない（です・ます中心）" if s["tone"] == "friendly" else "丁寧で落ち着いた敬語"
    length = "1〜2文、60〜100文字くらい" if s["length"] == "short" else "2〜4文、100〜200文字くらい"
    promo = "最後に一言だけ、自分も配信していることに触れてよい" if s["self_promo"] else "入れない"
    me = s["me"].strip()
    if not me:
        snaps = _snapshots()
        title = snaps[-1].get("channel_title", "") if snaps else ""
        me = f"stand.fm で「{title}」を配信している人" if title else "stand.fm で配信している人"
    system = (REPLY_SYSTEM_PROMPT if reply_to else SYSTEM_PROMPT).format(
        me=me, tone=tone, length=length, promo=promo)
    user = _material(detail, reply_to)
    if hint.strip():
        user += f"\n\n書き手からのメモ（実際に聞いて感じたこと。最優先で使う）：\n{hint.strip()[:1000]}"

    client = anthropic.Anthropic(api_key=key)
    kwargs = dict(
        model=MODEL, max_tokens=16000, system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
    )
    try:
        try:
            # 安全のための判定で断られたとき、別のモデルで書き直してもらう設定（fallbacks）
            resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                               fallbacks="default", **kwargs)
        except anthropic.BadRequestError as exc:
            if "fallback" not in str(exc).lower():
                raise
            resp = client.messages.create(**kwargs)
    except anthropic.AuthenticationError as exc:
        raise DraftError("Claude のキーが正しくないようです。入れ直してください。") from exc
    except anthropic.PermissionDeniedError as exc:
        raise DraftError("このキーでは Claude を使えないようです（権限・残高を確かめてください）。") from exc
    except anthropic.RateLimitError as exc:
        raise DraftError("Claude が混み合っています。少し待ってからもう一度押してください。") from exc
    except anthropic.APIStatusError as exc:
        raise DraftError(f"Claude でエラーが出ました（{exc.status_code}）：{exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise DraftError("Claude につながりませんでした。インターネットを確かめてください。") from exc

    if resp.stop_reason == "refusal":
        raise DraftError("この放送には、Claude が下書きを作れませんでした。")
    text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DraftError("下書きの形が崩れていました。もう一度押してください。") from exc
    data["drafts"] = [d for d in data.get("drafts", []) if d.get("text")][:3]
    if not data["drafts"]:
        raise DraftError("下書きが空でした。もう一度押してください。")
    return data


def create_draft(url: str, reply_to: dict | None = None, hint: str = "") -> dict:
    url = url.strip()
    if not re.match(r"^https://stand\.fm/episodes/[0-9a-f]+", url):
        raise DraftError("stand.fm の放送のアドレス（https://stand.fm/episodes/…）を入れてください。")
    try:
        detail = fetch_episode_standalone(url)
    except Exception as exc:  # noqa: BLE001
        raise DraftError(f"放送のページを開けませんでした：{exc}") from exc
    if not detail.get("title"):
        raise DraftError("放送のページを読めませんでした（非公開・削除の可能性）。")
    out = draft_with_claude(detail, reply_to, hint)
    item = {
        "id": f"{int(time.time() * 1000)}",
        "at": datetime.now().isoformat(timespec="seconds"),
        "url": detail["url"], "title": detail.get("title", ""), "channel": detail.get("channel", ""),
        "mode": "reply" if reply_to else "comment",
        "reply_to": reply_to, "hint": hint,
        "drafts": out["drafts"], "basis": out.get("basis", ""), "material": out.get("material", ""),
        "has_description": bool(detail.get("description")),
        "posted": False,
    }
    items = load_drafts()
    items.append(item)
    save_drafts(items)
    return item


def update_draft(item_id: str, action: str, texts: list[str] | None = None) -> None:
    items = load_drafts()
    if action == "delete":
        items = [i for i in items if i["id"] != item_id]
    else:
        for i in items:
            if i["id"] == item_id:
                if action == "posted":
                    i["posted"] = True
                    i["posted_at"] = datetime.now().isoformat(timespec="seconds")
                elif action == "unposted":
                    i["posted"] = False
                elif action == "edit" and texts is not None:
                    for d, t in zip(i["drafts"], texts):
                        d["text"] = str(t)[:2000]
    save_drafts(items)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "analytics":
        raise SystemExit(run_analytics())
    print("使い方: python growth.py analytics")
