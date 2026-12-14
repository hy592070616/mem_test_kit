// Keep at most one live sandbox per period. Moving a connected iframe with
// appendChild would navigate it again, so older browsers use the usual src path.
const parked = new Map();

function chartHeight(event, frame) {
  if (event.source !== frame.contentWindow) return 0;
  if (event.origin !== "null" && event.origin !== location.origin) return 0;
  if (event.data?.type !== "mem-eval-daily-trend-height") return 0;
  const height = Number(event.data.height);
  return Number.isFinite(height) && height > 0 ? Math.max(520, Math.ceil(height)) : 0;
}

export function warmDailyTrend({ sig, expires }, signal) {
  const url = "/daily-reports/daily-trend.html?embed=1&period=daily";
  if (!document.body.moveBefore || parked.has(url) || document.hidden) return;
  const frame = document.createElement("iframe");
  // display:none suspends the chart's animation frame. Only keep a document
  // that actually rendered and reported its height, never an error response.
  frame.inert = true;
  frame.style.cssText = "position:fixed;inset:0;opacity:0;width:100%;height:1px";
  frame.fetchPriority = "low";
  frame.dataset.src = url;
  function stopListening() {
    window.removeEventListener("message", onReady);
    signal.removeEventListener("abort", discard);
  }
  function discard() {
    stopListening();
    clearTimeout(timer);
    if (parked.get(url)?.frame === frame) parked.delete(url);
    frame.remove();
  }
  const timer = setTimeout(discard, Math.max(0, expires - Date.now()));
  function onReady(event) {
    const height = chartHeight(event, frame);
    if (!height) return;
    stopListening();
    frame.hidden = true;
    frame.inert = false;
    frame.style.cssText = "height:" + height + "px";
    parked.set(url, { frame, signature: sig, timer });
  }
  signal.addEventListener("abort", discard, { once: true });
  window.addEventListener("message", onReady);
  frame.src = url;
  document.body.appendChild(frame);
}

function park(frame, signature) {
  const url = frame.dataset.src;
  const previous = parked.get(url);
  if (previous) previous.frame.remove();
  frame.onload = null;
  frame.hidden = true;
  frame.removeAttribute("id");
  document.body.moveBefore(frame, null);
  parked.set(url, { frame, signature });
}

export function mountTrend(pane, status, signal) {
  let frame = pane.querySelector("#daily-trend-frame");
  const url = frame.dataset.src;
  let signature;
  let reused = false;
  let ready = false;
  let visible = true;
  const resize = event => {
    const height = chartHeight(event, frame);
    if (!height) return;
    frame.style.height = height + "px";
    ready = true;
    if (visible) status.hidden = true;
  };
  window.addEventListener("message", resize, { signal });
  signal.addEventListener("abort", () => {
    if (ready && visible && signature && frame.isConnected && document.body.moveBefore) {
      park(frame, signature);
    }
  }, { once: true });

  function load() {
    if (!visible || pane.hidden || frame.hasAttribute("src")) return;
    const cached = parked.get(url);
    parked.delete(url);
    clearTimeout(cached?.timer);
    if (cached && signature && cached.signature === signature) {
      cached.frame.title = frame.title;
      cached.frame.className = frame.className;
      pane.moveBefore(cached.frame, frame);
      frame.remove();
      frame = cached.frame;
      frame.id = "daily-trend-frame";
      frame.hidden = false;
      ready = Boolean(frame.style.height);
      reused = true;
      status.hidden = ready;
      return;
    }
    cached?.frame.remove();
    frame.onload = () => { if (visible) status.hidden = true; };
    frame.src = url;
  }

  function update(catalog, available) {
    const next = JSON.stringify(catalog);
    const changed = reused && next !== signature;
    signature = next;
    if (changed || !available) {
      ready = reused = false;
      frame.removeAttribute("src");
      frame.onload = null;
    }
    const showLoading = !visible || changed;
    visible = available;
    frame.hidden = !available;
    return showLoading;
  }

  return { load, update };
}
