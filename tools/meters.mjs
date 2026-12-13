#!/usr/bin/env node
/*! Copyright (c) 2016 Tony Kuzub, contributor and maintainer (i@like.audio). Licensed under the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0). Ward-Beck Systems is a trademark (Ward-Beck.com - Ward-Beck.ca). */
/**
 * Self-Test stage 7: the XTM's meters on a flow. Builds the XTM into a scratch folder, opens it in its own headless
 * Chrome (random debug port, fresh profile) with INPUT 1 assigned to the flow (`dev:__XMXL_0_<flow>__`, set before
 * the page loads), and every request to the Tap (localhost / 127.0.0.1 :8467) sent to the Self-Test's own Tap on
 * --port instead (CDP Fetch: the page never reaches the live Tap). After the meters settle, reads the meter's own
 * levels (window.xtmAudio.getLevels(): dBFS peaks, VU, RMS) for 4 s, then 3 s on the JS path, and prints one line:
 *
 *   meters: {"peak_db": [L, R], "vu_db": [L, R], "rms_db": [L, R], "input": "...", "note": "..."}
 *
 * Usage: node tools/meters.mjs --xtm ../XTM.WBSps.ca --port 18467 --flow wbs-router-out-1 --scratch /tmp/x [--shot out.png]
 */
import { spawn, execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync, mkdirSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { parseArgs } from 'node:util';

const { values: o } = parseArgs({ options: {
  xtm: { type: 'string' }, port: { type: 'string', default: '18467' }, flow: { type: 'string', default: 'wbs-router-out-1' },
  scratch: { type: 'string' }, shot: { type: 'string' }, wait: { type: 'string', default: '25000' }, 'reuse-build': { type: 'boolean' },
} });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const rport = () => 20000 + Math.floor(Math.random() * 20000);
const scratch = resolve(o.scratch || mkdtempSync(join(tmpdir(), 'wbs-meters-')));
mkdirSync(scratch, { recursive: true });
const out = (v) => console.log('meters: ' + JSON.stringify(v));

// 1 the XTM, built where nobody else serves from
const build = join(scratch, 'build');
if (!process.argv.includes('--reuse-build') || !existsSync(join(build, 'index.html'))) try {
  execFileSync('npx', ['vite', 'build', '--outDir', build, '--emptyOutDir', '--logLevel', 'error'], { cwd: resolve(o.xtm), stdio: ['ignore', 'ignore', 'pipe'] });
} catch (e) { out({ peak_db: [], note: 'XTM build failed: ' + String(e.stderr || e).split('\n')[0] }); process.exit(1); }

// 2 its own server and Chrome
const procs = [];
const profile = mkdtempSync(join(tmpdir(), 'wbs-meters-profile-'));
const done = async (code) => {
  for (const p of procs) { try { p.kill('SIGTERM'); } catch { /* gone */ } }
  await sleep(500);
  try { rmSync(profile, { recursive: true, force: true }); } catch { /* temp */ }
  process.exit(code);
};
const sp = rport();
procs.push(spawn('python3', ['-m', 'http.server', String(sp), '-b', '127.0.0.1', '-d', build], { stdio: 'ignore' }));
const chrome = process.env.CHROME || ['google-chrome', 'chromium', 'chromium-browser'].find((b) => { try { execFileSync('which', [b], { stdio: 'ignore' }); return true; } catch { return false; } });
if (!chrome) { out({ peak_db: [], note: 'no Chrome' }); await done(1); }
const dp = rport();
procs.push(spawn(chrome, ['--headless=new', '--disable-gpu', '--no-first-run', `--user-data-dir=${profile}`, `--remote-debugging-port=${dp}`,
  '--autoplay-policy=no-user-gesture-required', '--window-size=1600,1000', 'about:blank'], { stdio: 'ignore' }));
let target;
for (let i = 0; i < 50 && !target; i++) { await sleep(200); try { target = (await (await fetch(`http://127.0.0.1:${dp}/json`)).json()).find((t) => t.type === 'page'); } catch { /* starting */ } }
if (!target) { out({ peak_db: [], note: 'Chrome did not start' }); await done(1); }
const ws = new WebSocket(target.webSocketDebuggerUrl);
let id = 0; const pending = {};
const send = (method, params = {}) => new Promise((res, rej) => { const i = ++id; pending[i] = { res, rej }; ws.send(JSON.stringify({ id: i, method, params })); });
const TAP = /^(https?:\/\/)(localhost|127\.0\.0\.1):8467(\/.*)?$/;
let rewritten = 0;
ws.onmessage = async (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pending[m.id]) { (m.error ? pending[m.id].rej(new Error(m.error.message)) : pending[m.id].res(m.result)); return; }
  // every request to the Tap goes to the Self-Test's Tap instead
  // (Chrome's own URL rewrite hides the answer's exposed headers from the page: X-Cursor, X-Frames, so the meter's
  // feed reads nothing; asked here and handed back whole, the page sees the Tap's answer as it is)
  if (m.method === 'Fetch.requestPaused') {
    const { requestId, request } = m.params;
    const t = TAP.exec(request.url);
    if (!t) { send('Fetch.continueRequest', { requestId }).catch(() => {}); return; }
    rewritten++;
    if (process.env.METERS_DEBUG) console.error('paused', request.method, request.url);
    const url = `http://127.0.0.1:${o.port}${t[3] || '/'}`;
    const accept = Object.entries(request.headers || {}).find(([k]) => k.toLowerCase() === 'accept')?.[1] || '';
    if (/event-stream/.test(accept)) { send('Fetch.continueRequest', { requestId, url }).catch(() => {}); return; }
    try {
      // the page's origin, which the paused request does not show yet: the Tap answers CORS to it
      const headers = { ...request.headers, Origin: `http://127.0.0.1:${sp}` };
      const r = await fetch(url, { method: request.method, headers, body: request.hasPostData ? request.postData : undefined });
      const body = Buffer.from(await r.arrayBuffer()).toString('base64');
      if (process.env.METERS_DEBUG && /\/pcm/.test(url)) console.error('pcm', request.method, url, r.status, r.headers.get('x-cursor'), r.headers.get('access-control-expose-headers'), JSON.stringify(request.headers));
      const responseHeaders = [...r.headers.entries()].filter(([k]) => !/^(content-encoding|content-length|transfer-encoding)$/i.test(k)).map(([name, value]) => ({ name, value }));
      send('Fetch.fulfillRequest', { requestId, responseCode: r.status, responseHeaders, body }).catch(() => {});
    } catch (e) {
      if (process.env.METERS_DEBUG) console.error('proxy failed', request.url, String(e));
      send('Fetch.failRequest', { requestId, errorReason: 'ConnectionRefused' }).catch(() => {});
    }
  }
};
await new Promise((r) => { ws.onopen = r; });
await send('Fetch.enable', { patterns: [{ urlPattern: '*://localhost:8467/*' }, { urlPattern: '*://127.0.0.1:8467/*' }] });
await send('Page.enable');
// INPUT 1 = the flow, before any script of the page runs; the console's memory allowed (no banner in the way)
const input = `dev:__XMXL_0_${o.flow}__`;
await send('Page.addScriptToEvaluateOnNewDocument', { source: `try {
  localStorage.setItem('xtm.inputAssign', JSON.stringify([${JSON.stringify(input)}, 'tab', 'bitbuddy', 'pod33']));
} catch (e) {}` });
await send('Page.navigate', { url: `http://127.0.0.1:${sp}/#loudness` });

// 3 wait for the meter to take it, then read it for 4 s (each value the loudest seen)
const read = `(async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const a = window.xtmAudio;
  if (!a) return { note: 'no window.xtmAudio' };
  // one input at a time, as an INPUT key does (input-assign.ts): the POD-33 tones and the Bit Buddy quiet
  const wr = window.xtmWebRouter;
  try { wr?.quietPod33?.(); if (wr?.bitBuddyEngaged) wr.setBitBuddy(false); } catch (e) { /* not there */ }
  // the meter onto the flow, the way the INPUT keys put it on a Tap flow (input-assign.ts: xtm:meter-flow)
  if (a.mxlFeed?.flowId !== ${JSON.stringify(o.flow)}) {
    window.dispatchEvent(new CustomEvent('xtm:meter-flow', { detail: { port: 8467, flowId: ${JSON.stringify(o.flow)} } }));
    await sleep(2500);
  }
  if (a.mxlFeed?.flowId !== ${JSON.stringify(o.flow)}) return { note: 'the meter is on ' + (a.mxlFeed?.flowId || a.sourceType || 'nothing') + ', not the flow' };
  // what the page itself gets from the flow (the feed's own request)
  let probe = '';
  try {
    const u = 'http://localhost:8467/api/mxl/flow/' + encodeURIComponent(${JSON.stringify(o.flow)}) + '/pcm';
    const r0 = await fetch(u + '?since=-1&max=9600', { cache: 'no-store' });
    await sleep(300);
    const r1 = await fetch(u + '?since=' + r0.headers.get('X-Cursor') + '&max=9600', { cache: 'no-store' });
    const buf = await r1.arrayBuffer();
    if (buf.byteLength % 4) throw new Error(r1.status + ' ' + r1.url + ' ' + r1.headers.get('content-type') + ' ' + buf.byteLength + ': ' + new TextDecoder().decode(buf.slice(0, 160)));
    const f = Number(r1.headers.get('X-Frames')) || 0, all = new Float32Array(buf);
    const p = (c) => { let m = 0; for (let i = c * f; i < (c + 1) * f; i++) m = Math.max(m, Math.abs(all[i])); return m ? Math.round(2000 * Math.log10(m)) / 100 : -200; };
    probe = r1.status + ' ' + f + ' frames, peaks ' + p(0) + ' / ' + p(1);
  } catch (e) { probe = 'fetch failed: ' + e; }
  const pk = [-200, -200], vu = [-200, -200], rms = [-200, -200];
  let n = 0;
  for (let t = 0; t < 40; t++) {
    const l = a.getLevels();
    if (l && l.hasAudio) {
      n++;
      // peaks: the loudest seen; VU and RMS: as they read at the end (ballistics settled)
      for (const c of [0, 1]) { pk[c] = Math.max(pk[c], l.dbfs[c]); vu[c] = l.vuDb[c]; rms[c] = l.rmsDb[c]; }
    }
    await sleep(100);
  }
  const r = (v) => Math.round(v * 100) / 100;
  // the same feed through the JS level path too (the WASM one is the default): the two must agree
  const js = { vu_db: [], rms_db: [], peak_db: [] };
  // (wasmDsp.ready is a getter: isLoaded turns the WASM path off; setting ready did nothing, XTM#77)
  if (a.wasmDsp && a.wasmDsp.ready) {
    a.wasmDsp.isLoaded = false;
    const jp = [-200, -200];
    for (let t = 0; t < 30; t++) { const l = a.getLevels(); for (const c of [0, 1]) jp[c] = Math.max(jp[c], l.dbfs[c]); await sleep(100); }
    const l = a.getLevels();
    js.vu_db = l.vuDb.map(r); js.rms_db = l.rmsDb.map(r); js.peak_db = jp.map(r);
    a.wasmDsp.isLoaded = true;
  }
  return { peak_db: n ? pk.map(r) : [], vu_db: n ? vu.map(r) : [], rms_db: n ? rms.map(r) : [], blocks: n,
    source: String(a.sourceType || ''), flow: a.mxlFeed?.flowId || '', pod33: !!a.pod33Node, bitbuddy: !!a.bitBuddyNode, probe, js };
})()`;
let got = {};
const end = Date.now() + Number(o.wait);
while (Date.now() < end) {
  await sleep(3000);
  try { got = (await send('Runtime.evaluate', { expression: read, returnByValue: true, awaitPromise: true })).result?.value || {}; } catch (e) { got = { note: String(e) }; }
  if (got.blocks > 0) break;
}
got.input = input;
got.rewritten = rewritten;
if (!(got.blocks > 0)) got.note = (got.note ? got.note + '; ' : '') + `no audio on the meters after ${o.wait} ms (${rewritten} Tap requests sent to :${o.port})`;
if (o.shot) {
  const { data } = await send('Page.captureScreenshot', { format: 'png' });
  writeFileSync(o.shot, Buffer.from(data, 'base64'));
}
out(got);
ws.close();
await done(got.blocks > 0 ? 0 : 1);
