// Spending Trends as an installed app. Nothing is stored on the phone: every page and every number comes
// straight from your Umbrel. Without a connection the app says so instead of showing the browser's error.
const OFFLINE = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="theme-color" content="#0d1016">
<title>Spending Trends</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1016;color:#e9edf3;
font:15px/1.5 system-ui,-apple-system,Roboto,sans-serif;text-align:center;padding:24px;box-sizing:border-box}
h1{font-size:19px;margin:0 0 6px}p{color:#93a0b2;margin:0 0 18px}
button{background:#6ea8fe;color:#0d1016;border:0;border-radius:10px;padding:10px 18px;font:inherit;font-weight:600}
</style></head><body><div><h1>Can't reach your Umbrel</h1>
<p>Is Tailscale on? Away from home Spending Trends only works through it.</p>
<button onclick="location.reload()">Try again</button></div></body></html>`;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (e) => {
  if (e.request.mode !== "navigate") return; // data, icons …: straight to the network, never cached
  e.respondWith(fetch(e.request).catch(() => new Response(OFFLINE, { headers: { "Content-Type": "text/html; charset=utf-8" } })));
});
