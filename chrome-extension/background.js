// 頼まれた放送を、普段の Chrome（stand.fm にログイン済み）の裏のタブで開き、
// 見出し直下のハートを押して、いいねの数の変化で結果を確かめる。
//   liked         … 数が増えた（いいねできた）
//   already       … 数が減った＝もともといいね済みだった。もう一度押して元に戻した
//   failed        … 数が変わらなかった・ハートが見つからなかった
//   not_logged_in … stand.fm にログインしていない

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg && msg.type === "reload") {
    sendResponse({ ok: true });
    setTimeout(() => chrome.runtime.reload(), 200);
    return false;
  }
  if (msg && msg.type === "like") {
    doLike(msg.job).then(sendResponse, e => sendResponse({ outcome: "failed", note: String(e) }));
    return true;
  }
  return false;
});

const sleep = ms => new Promise(r => setTimeout(r, ms));

function waitComplete(tabId, timeoutMs = 30000) {
  return new Promise(resolve => {
    const t = setTimeout(done, timeoutMs);
    function done() {
      clearTimeout(t);
      chrome.tabs.onUpdated.removeListener(onUpd);
      resolve();
    }
    function onUpd(id, info) {
      if (id === tabId && info.status === "complete") done();
    }
    chrome.tabs.onUpdated.addListener(onUpd);
  });
}

// ページの中で実行：ハート＋件数の場所と数を返す（like_tool.py と同じ探し方）
function findHeart() {
  const loggedIn = !document.querySelector('a[href^="/signup"]');
  const h1 = document.querySelector("h1");
  if (!h1) return { ok: false, loggedIn, reason: "見出しが見つかりませんでした" };
  h1.scrollIntoView({ block: "center" });
  const h1Rect = h1.getBoundingClientRect();
  const els = Array.from(document.querySelectorAll("body *"));
  const h1Idx = els.indexOf(h1);
  for (let i = h1Idx + 1; i < els.length; i++) {
    const el = els[i];
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (r.top < h1Rect.bottom - 5) continue;
    if (r.top > h1Rect.bottom + 200) break;
    const text = (el.textContent || "").trim();
    if (!/^\d+$/.test(text)) continue;
    const kids = Array.from(el.children).map(c => (c.textContent || "").trim()).filter(Boolean);
    if (kids.some(k => k !== text)) continue;
    let cur = el;
    while (cur.getBoundingClientRect().width > 150) {
      const tk = Array.from(cur.children).filter(c => (c.textContent || "").trim());
      if (tk.length !== 1) break;
      cur = tk[0];
    }
    const cr = cur.getBoundingClientRect();
    return { ok: true, loggedIn, text, x: cr.left + cr.width / 2, y: cr.top + cr.height / 2 };
  }
  return { ok: false, loggedIn, reason: "見出しの直下にいいねの件数が見つかりませんでした" };
}

// ページの中で実行：その場所の要素にマウス操作のイベントを送る
function syntheticClick(x, y) {
  const el = document.elementFromPoint(x, y);
  if (!el) return false;
  const opts = { bubbles: true, cancelable: true, composed: true, clientX: x, clientY: y, button: 0, view: window };
  el.dispatchEvent(new PointerEvent("pointerdown", Object.assign({ pointerId: 1, isPrimary: true, pointerType: "mouse" }, opts)));
  el.dispatchEvent(new MouseEvent("mousedown", opts));
  el.dispatchEvent(new PointerEvent("pointerup", Object.assign({ pointerId: 1, isPrimary: true, pointerType: "mouse" }, opts)));
  el.dispatchEvent(new MouseEvent("mouseup", opts));
  el.dispatchEvent(new MouseEvent("click", opts));
  return true;
}

async function read(tabId) {
  const [r] = await chrome.scripting.executeScript({ target: { tabId }, func: findHeart });
  return r && r.result ? r.result : { ok: false, reason: "読めませんでした" };
}

async function clickSynthetic(tabId, h) {
  await chrome.scripting.executeScript({ target: { tabId }, func: syntheticClick, args: [h.x, h.y] });
}

// 本物のマウス操作として押す（Chrome 上部に「デバッグ中」の帯が一瞬出る）
async function clickTrusted(tabId, h) {
  const target = { tabId };
  await chrome.debugger.attach(target, "1.3");
  try {
    const base = { x: h.x, y: h.y, button: "left", clickCount: 1 };
    await chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", Object.assign({ type: "mouseMoved" }, base));
    await chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", Object.assign({ type: "mousePressed" }, base));
    await chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", Object.assign({ type: "mouseReleased" }, base));
  } finally {
    await chrome.debugger.detach(target).catch(() => {});
  }
}

async function doLike(job) {
  const tab = await chrome.tabs.create({ url: job.url, active: false });
  try {
    await waitComplete(tab.id);
    await sleep(4000);
    let h = await read(tab.id);
    if (!h.loggedIn) return { outcome: "not_logged_in", note: "stand.fm にログインしていません" };
    if (!h.ok) return { outcome: "failed", note: h.reason };
    const before = parseInt(h.text, 10);

    // まず普通の方法で押し、数が変わらなければ本物のマウス操作で押す
    let method = clickSynthetic;
    await method(tab.id, h);
    await sleep(2500);
    let a = await read(tab.id);
    let after = a.ok ? parseInt(a.text, 10) : before;
    if (after === before) {
      method = clickTrusted;
      h = a.ok ? a : h;
      await method(tab.id, h);
      await sleep(2500);
      a = await read(tab.id);
      after = a.ok ? parseInt(a.text, 10) : before;
    }

    if (after > before) return { outcome: "liked", likes_before: before, likes_after: after };
    if (after < before) {
      // もともといいね済みだった → 取り消してしまったので元に戻す
      const h2 = await read(tab.id);
      if (h2.ok) {
        await method(tab.id, h2);
        await sleep(2500);
      }
      const c = await read(tab.id);
      return { outcome: "already", likes_before: before, likes_after: c.ok ? parseInt(c.text, 10) : null,
               note: "もともといいね済みでした（取り消さないよう元に戻しました）" };
    }
    return { outcome: "failed", likes_before: before, likes_after: after, note: "ハートを押しましたが、いいねの数が変わりませんでした" };
  } finally {
    chrome.tabs.remove(tab.id).catch(() => {});
  }
}
