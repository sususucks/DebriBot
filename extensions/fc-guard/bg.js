/* Closes tabs/popups that are not filecrypt or its captcha.
   The main filecrypt tab is left alone. */

const KEEP = [
  "filecrypt.cc",
  "filecrypt.co",
  "filecrypt.to",
  "cutcaptcha.net",
  "captcha.filecrypt.cc",
  "pow.filecrypt.cc",
  "static.filecrypt.to",
  "chrome-extension://",
  "about:blank",
  "chrome://",
];

function isKept(url) {
  if (!url) return true;
  const u = String(url).toLowerCase();
  return KEEP.some((k) => u.includes(k));
}

// Popups opened from filecrypt → close them if they go to ads
chrome.tabs.onCreated.addListener((tab) => {
  // give them a moment to set the real URL
  setTimeout(() => {
    chrome.tabs.get(tab.id, (t) => {
      if (chrome.runtime.lastError || !t) return;
      if (t.openerTabId == null) return; // no es popup
      if (!isKept(t.url || t.pendingUrl || "")) {
        chrome.tabs.remove(t.id).catch(() => {});
      }
    });
  }, 400);
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  if (!changeInfo.url) return;
  if (isKept(changeInfo.url)) return;
  // Only close if it was born as a popup (has an opener)
  if (tab.openerTabId != null) {
    chrome.tabs.remove(tabId).catch(() => {});
  }
});
