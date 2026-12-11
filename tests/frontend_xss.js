// Exercise the actual inline dashboard code without browser or npm dependencies.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "../web/sos_beacon.html"), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const elements = new Map();
const canvasContext = new Proxy({}, {
  get: (_, key) => key === "createLinearGradient" ? () => ({ addColorStop() {} })
    : key === "measureText" ? () => ({ width: 10 }) : () => {},
  set: () => true,
});
function element() {
  return {
    innerHTML: "", textContent: "", dataset: {}, listeners: {},
    classList: { add() {}, remove() {} },
    addEventListener(name, callback) { this.listeners[name] = callback; },
    getBoundingClientRect() { return { width: 400, height: 200 }; },
    getContext() { return canvasContext; },
    querySelector() { return element(); },
    querySelectorAll() { return []; },
  };
}
const document = { getElementById(id) {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
} };
const sandbox = {
  document, URL, console,
  window: { addEventListener() {}, location: { href: "https://example.test/" } },
  fetch: () => new Promise(() => {}), setInterval() {},
};
vm.createContext(sandbox);
vm.runInContext(script, sandbox);

// Keep the real map renderer for its separate tests; stub unrelated renderers.
vm.runInContext(`
  globalThis.realDrawTacticalMap = drawTacticalMap;
  drawTacticalMap = () => {};
  drawFallWave = () => {};
  renderPhoneMirror = () => {};
  renderTimeline = () => {};
  globalThis.calls = [];
  selectAlert = id => calls.push(["select", id]);
  ackAlert = (device, id) => calls.push(["ack", device, id]);
  resolveAlert = (device, id) => calls.push(["resolve", device, id]);
`, sandbox);

const item = element();
const actions = element();
const ack = element();
const resolve = element();
item.dataset.alertIndex = "0";
item.querySelector = selector => ({ ".alert-actions": actions, ".alert-ack": ack, ".alert-resolve": resolve })[selector];
document.getElementById("alertList").querySelectorAll = () => [item];
const payload = `<img src=x onerror="globalThis.pwned=1">`;
const alert = {
  event_id: `event'&${payload}`, device_id: `device'&${payload}`,
  status: "ACTIVE", type: payload, worker_name: payload, worker_id: payload,
  queued_retry: true, retry_count: payload, battery_pct: payload,
  latest_location_age_s: payload, latest_amap_url: "javascript:alert(1)",
};
sandbox.renderAll({ alerts: [alert], beacons: [], timeline: [], mqtt: { detail: payload } });
const markup = document.getElementById("alertList").innerHTML;
assert.ok(!markup.includes(payload));
assert.ok(markup.includes("&lt;img src=x onerror=&quot;globalThis.pwned=1&quot;&gt;"));
assert.ok(!markup.includes("javascript:"));
assert.ok(!/\son(?:click|keydown)=/.test(markup));
item.listeners.click();
let prevented = false;
item.listeners.keydown({ target: item, key: "Enter", preventDefault() { prevented = true; } });
assert.ok(prevented);
item.listeners.keydown({ target: ack, key: "Enter", preventDefault() { throw new Error("child key intercepted"); } });
ack.listeners.click();
resolve.listeners.click();
let stopped = false;
actions.listeners.click({ stopPropagation() { stopped = true; } });
assert.ok(stopped);
assert.deepEqual(JSON.parse(JSON.stringify(sandbox.calls)), [
  ["select", alert.event_id], ["select", alert.event_id],
  ["ack", alert.device_id, alert.event_id], ["resolve", alert.device_id, alert.event_id],
]);

for (const unsafe of ["javascript:alert(1)", " JAVASCRIPT:alert(1)", "data:text/html,evil", "//evil.test/", "/relative"]) {
  assert.equal(sandbox.safeMapUrl(unsafe), "", unsafe);
  alert.latest_amap_url = unsafe;
  sandbox.renderAll({ alerts: [alert] });
  assert.ok(!document.getElementById("alertList").innerHTML.includes("打开高德地图"), unsafe);
  sandbox.realDrawTacticalMap({ lat: 1, lon: 2, amap_url: unsafe }, null);
  assert.equal(document.getElementById("mapLinks").innerHTML, "", unsafe);
}
for (const safe of ["http://example.test/map?a=1&b=2", "https://uri.amap.com/marker?name=SOS"]) {
  alert.latest_amap_url = safe;
  sandbox.renderAll({ alerts: [alert] });
  assert.ok(document.getElementById("alertList").innerHTML.includes(`href="${sandbox.escapeHtml(safe)}"`));
  sandbox.realDrawTacticalMap({ lat: 1, lon: 2, amap_url: safe }, null);
  assert.ok(document.getElementById("mapLinks").innerHTML.includes(`href="${sandbox.escapeHtml(safe)}"`));
}

// Restore the real SMS and timeline renderers and test their dynamic markup too.
vm.runInContext(script.match(/    function renderPhoneMirror\([\s\S]*?(?=    function populateConfigForm\()/)[0], sandbox);
sandbox.renderPhoneMirror([{ received_ts: 1, sms_sent: [{ name: payload, phone: payload, text: `${payload} https://example.test/?a=1&b=2` }] }], []);
const phone = document.getElementById("phoneMirror").innerHTML;
assert.ok(!phone.includes(payload));
assert.ok(phone.includes('href="https://example.test/?a=1&amp;b=2"'));
sandbox.renderTimeline([{ severity: payload, title: payload, detail: payload, device_id: payload }]);
assert.ok(!document.getElementById("timelineList").innerHTML.includes(payload));
