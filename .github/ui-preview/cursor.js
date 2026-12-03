// Injected via context.addInitScript so Playwright recordings render a smooth
// mouse cursor, red motion trail, click ripple rings, and Chinese step captions.
(() => {
  if (typeof window === "undefined" || window !== window.top || window.__uiPreviewCursor) {
    return;
  }
  window.__uiPreviewCursor = true;

  const TRAIL_MS = 1400;
  const RING_MS = 900;
  const SVG_NS = "http://www.w3.org/2000/svg";

  let root;
  let canvas;
  let ctx;
  let arrow;
  let badge;
  let caption;
  const points = [];
  const rings = [];
  let x = -100;
  let y = -100;
  let down = false;

  function size() {
    if (!canvas || !ctx) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = window.innerWidth * ratio;
    canvas.height = window.innerHeight * ratio;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  }

  function mount() {
    if (root?.isConnected) return;
    root = document.createElement("div");
    root.setAttribute("data-ui-preview", "");
    root.style.cssText =
      "position:fixed;inset:0;pointer-events:none;z-index:2147483647;contain:strict;";

    canvas = document.createElement("canvas");
    canvas.style.cssText = "position:absolute;inset:0;width:100%;height:100%;";
    ctx = canvas.getContext("2d");

    arrow = document.createElementNS(SVG_NS, "svg");
    arrow.setAttribute("width", "26");
    arrow.setAttribute("height", "26");
    arrow.setAttribute("viewBox", "0 0 26 26");
    arrow.style.cssText =
      "position:absolute;left:0;top:0;transform-origin:3px 3px;filter:drop-shadow(0 1px 2px rgba(0,0,0,.35));transition:scale .08s;";
    arrow.innerHTML =
      '<path d="M3 2.5v18.2l4.6-4.4 3.1 7.2 3.3-1.4-3.1-7.1h6.4z" fill="#111" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"/>';

    const badgeCfg = window.__UI_PREVIEW_BADGE;
    if (badgeCfg && badgeCfg.text) {
      badge = document.createElement("div");
      const isBefore = badgeCfg.tone === "before";
      badge.style.cssText =
        "position:absolute;left:50%;top:10px;translate:-50% 0;padding:5px 14px;border-radius:999px;font:700 13px/1.3 -apple-system,'Segoe UI','Noto Sans CJK SC','PingFang SC',sans-serif;letter-spacing:.02em;box-shadow:0 4px 14px rgba(0,0,0,.32);backdrop-filter:blur(6px);" +
        (isBefore
          ? "background:rgba(30,41,59,.9);color:#e2e8f0;border:1px solid rgba(255,255,255,.22);"
          : "background:rgba(200,96,25,.94);color:#fff;border:1px solid rgba(255,255,255,.28);");
      badge.textContent = badgeCfg.text;
    } else {
      badge = null;
    }

    caption = document.createElement("div");
    caption.style.cssText =
      "position:absolute;left:50%;bottom:28px;translate:-50% 0;max-width:78%;padding:9px 18px;border-radius:10px;border:1px solid rgba(255,255,255,.16);background:rgba(20,17,15,.86);color:#fff;font:600 14px/1.4 -apple-system,'Segoe UI','Noto Sans CJK SC','PingFang SC',sans-serif;text-align:center;opacity:0;transition:opacity .2s;white-space:normal;word-break:break-word;box-shadow:0 8px 22px rgba(0,0,0,.38);backdrop-filter:blur(8px);";

    root.append(...(badge ? [canvas, arrow, badge, caption] : [canvas, arrow, caption]));
    (document.documentElement || document.body).append(root);
    size();
  }

  function frame() {
    mount();
    const now = performance.now();
    while (points.length && now - points[0].t > TRAIL_MS) points.shift();
    while (rings.length && now - rings[0].t > RING_MS) rings.shift();

    ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);
    ctx.lineCap = "round";
    ctx.lineJoin = "round";

    for (let i = 1; i < points.length; i++) {
      const a = points[i - 1];
      const b = points[i];
      const age = (now - b.t) / TRAIL_MS;
      ctx.strokeStyle = `rgba(225, 29, 72, ${0.8 * (1 - age)})`;
      ctx.lineWidth = 4.2 * (1 - age) + 1.2;
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.stroke();
    }

    for (const r of rings) {
      const k = (now - r.t) / RING_MS;
      ctx.strokeStyle = `rgba(225, 29, 72, ${1 - k})`;
      ctx.lineWidth = 3.2;
      ctx.beginPath();
      ctx.arc(r.x, r.y, 8 + 26 * Math.sqrt(k), 0, Math.PI * 2);
      ctx.stroke();
      ctx.fillStyle = `rgba(225, 29, 72, ${0.88 * (1 - k)})`;
      ctx.beginPath();
      ctx.arc(r.x, r.y, 5, 0, Math.PI * 2);
      ctx.fill();
    }

    if (down) {
      ctx.fillStyle = "rgba(225, 29, 72, .32)";
      ctx.beginPath();
      ctx.arc(x, y, 14, 0, Math.PI * 2);
      ctx.fill();
    }

    arrow.style.translate = `${x - 3}px ${y - 3}px`;
    arrow.style.scale = down ? "0.85" : "1";
    window.requestAnimationFrame(frame);
  }

  function recordMove(px, py) {
    x = px;
    y = py;
    points.push({ x, y, t: performance.now() });
  }

  function recordDown(isDown) {
    down = Boolean(isDown);
    if (down) rings.push({ x, y, t: performance.now() });
  }

  const opts = { capture: true, passive: true };
  window.addEventListener("mousemove", (e) => recordMove(e.clientX, e.clientY), opts);
  window.addEventListener(
    "mousedown",
    (e) => {
      x = e.clientX;
      y = e.clientY;
      recordDown(true);
    },
    opts
  );
  window.addEventListener("mouseup", () => recordDown(false), opts);
  window.addEventListener("resize", () => canvas && size());

  window.__uiPreviewCaption = (text) => {
    mount();
    caption.textContent = text || "";
    caption.style.opacity = text ? "1" : "0";
  };
  window.__uiPreviewAt = (px, py) => {
    x = px;
    y = py;
  };
  window.__uiPreviewMove = (px, py) => recordMove(px, py);
  window.__uiPreviewDown = (isDown) => recordDown(isDown);

  if (document.readyState === "loading") {
    window.addEventListener("DOMContentLoaded", () => window.requestAnimationFrame(frame));
  } else {
    window.requestAnimationFrame(frame);
  }
})();
