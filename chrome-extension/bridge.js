// いいね回りの画面（127.0.0.1）に入り込み、画面のサーバーと拡張機能の間をつなぐ。
// 画面に <meta name="iine-app"> があるときだけ動く。
(() => {
  if (!document.querySelector('meta[name="iine-app"]')) return;
  document.documentElement.dataset.iineExt = "1";

  let busy = false;
  const post = (path, body) =>
    fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });

  async function tick() {
    try {
      const pong = await post("/api/ext/ping", { busy }).then(r => r.json()).catch(() => ({}));
      // フォルダの拡張機能が新しくなっていたら、1 回だけ自分を読み込み直す（遠隔アップデート）
      const want = pong && pong.ext_version, have = chrome.runtime.getManifest().version;
      if (!busy && want && want !== have && sessionStorage.getItem("iineExtReload") !== want) {
        sessionStorage.setItem("iineExtReload", want);
        chrome.runtime.sendMessage({ type: "reload" }).catch(() => {});
        setTimeout(() => location.reload(), 1500);
        return;
      }
      if (!busy) {
        const job = await fetch("/api/ext/next", { cache: "no-store" }).then(r => r.json());
        if (job && job.id) {
          busy = true;
          let res;
          try {
            res = await chrome.runtime.sendMessage({ type: "like", job });
          } catch (e) {
            res = { outcome: "failed", note: "拡張機能の呼び出しに失敗: " + e };
          }
          await post("/api/ext/result", Object.assign({ id: job.id }, res || { outcome: "failed", note: "応答なし" }));
          busy = false;
        }
      }
    } catch (e) {
      busy = false;
    }
    setTimeout(tick, 2000);
  }
  tick();
})();
