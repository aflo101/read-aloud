// Render the read-aloud app icons (PNG) from one SVG with Playwright/Chromium.
//   NODE_PATH=<dir with playwright> node cloud/icons/make_icons.js
const { chromium } = require('playwright');
const path = require('path');

// pad = fraction of the canvas kept clear around the glyph (maskable needs ~20%).
function svg(pad) {
  const s = 1 - 2 * pad, o = 512 * pad;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512">
  <defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#3b82f6"/><stop offset="1" stop-color="#1d4ed8"/></linearGradient></defs>
  <rect width="512" height="512" fill="url(#g)"/>
  <g transform="translate(${o} ${o}) scale(${s})" fill="none" stroke="#fff" stroke-linecap="round" stroke-linejoin="round">
    <path d="M110 205 H170 L250 135 V377 L170 307 H110 Z" fill="#fff" stroke-width="14"/>
    <path d="M300 205 Q330 256 300 307" stroke-width="30"/>
    <path d="M345 165 Q400 256 345 347" stroke-width="30"/>
    <path d="M390 125 Q470 256 390 387" stroke-width="30"/>
  </g></svg>`;
}

(async () => {
  const out = __dirname;
  const jobs = [
    ['apple-touch-icon.png', 180, 0.08],
    ['icon-192.png', 192, 0.08],
    ['icon-512.png', 512, 0.08],
    ['icon-maskable-512.png', 512, 0.2],
  ];
  const browser = await chromium.launch();
  for (const [name, size, pad] of jobs) {
    const page = await browser.newPage({ viewport: { width: size, height: size } });
    await page.setContent(`<html><body style="margin:0">${svg(pad).replace('width="512" height="512"', `width="${size}" height="${size}"`)}</body></html>`);
    await page.screenshot({ path: path.join(out, name), clip: { x: 0, y: 0, width: size, height: size } });
    await page.close();
  }
  await browser.close();
  console.log('icons written to', out);
})();
