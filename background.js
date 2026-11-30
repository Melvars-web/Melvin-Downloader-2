const API = "http://127.0.0.1:9614";
const api = typeof browser !== "undefined" ? browser : chrome;

// Forward the browser's cookies so logged-in / protected downloads work.
async function cookieFor(url) {
  try {
    const list = await api.cookies.getAll({ url });
    return list.map((c) => c.name + "=" + c.value).join("; ");
  } catch (e) {
    return "";
  }
}

async function send(url, referer) {
  try {
    const r = await fetch(API + "/add", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Melvin": "1" },
      body: JSON.stringify({
        url,
        referer: referer || "",
        cookie: await cookieFor(url),
        ua: navigator.userAgent,
      }),
    });
    return r.ok;
  } catch (e) {
    return false; // Melvin not running
  }
}

async function badge(flash) {
  const { intercept = true } = await api.storage.local.get("intercept");
  api.action.setBadgeBackgroundColor({ color: flash ? "#ff5d6c" : intercept ? "#3ecf8e" : "#6b7280" });
  api.action.setBadgeText({ text: flash ? "!" : intercept ? "ON" : "OFF" });
}

api.runtime.onInstalled.addListener(() => {
  api.contextMenus.create({
    id: "melvin",
    title: "Download with Melvin Downloader",
    contexts: ["link", "video", "audio", "image"],
  });
  badge();
});
api.runtime.onStartup.addListener(() => badge());

api.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.srcUrl;
  if (!url) return;
  if (!(await send(url, tab && tab.url))) {
    badge(true);
    setTimeout(() => badge(), 3000);
  }
});

api.action.onClicked.addListener(async () => {
  const { intercept = true } = await api.storage.local.get("intercept");
  await api.storage.local.set({ intercept: !intercept });
  badge();
});

// Capture normal browser downloads. If Melvin isn't running, the browser keeps them.
api.downloads.onCreated.addListener(async (item) => {
  const { intercept = true } = await api.storage.local.get("intercept");
  if (!intercept) return;
  const url = item.finalUrl || item.url;
  if (!/^https?:/i.test(url)) return;
  if (await send(url, item.referrer)) {
    api.downloads.cancel(item.id).then(() => api.downloads.erase({ id: item.id }));
  }
});
