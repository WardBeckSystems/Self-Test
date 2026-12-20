#!/usr/bin/env node
/*! Copyright (c) 2016 Tony Kuzub, contributor and maintainer (i@like.audio). Licensed under the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0). Ward-Beck Systems is a trademark (Ward-Beck.com - Ward-Beck.ca). */
/**
 * Self-Test stage 7: the XTM (Ward-Beck XTM console) meters on a flow. Builds the XTM into a scratch folder, opens
 * it in its own headless Chrome (random debugging port, fresh profile) with INPUT 1 assigned to the flow
 * (`dev:__XMXL_0_<flow>__`, set before the page loads), and every request to the Tap (localhost / 127.0.0.1 :8467)
 * sent to the Self-Test's own Tap on --port instead (CDP (Chrome DevTools Protocol) Fetch: the page never reaches the
 * live Tap). After the meters settle, reads the meter's own levels (window.xtmAudio.getLevels(): dBFS (decibels
 * relative to Full Scale) peaks, VU (Volume Unit), RMS (Root Mean Square)) for 4 seconds, then 3 seconds on the
 * JavaScript path, and prints one line:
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

const { values: options } = parseArgs({ options: {
  xtm: { type: 'string' }, port: { type: 'string', default: '18467' }, flow: { type: 'string', default: 'wbs-router-out-1' },
  scratch: { type: 'string' }, shot: { type: 'string' }, wait: { type: 'string', default: '25000' }, 'reuse-build': { type: 'boolean' },
} });
const sleep = (milliseconds) => new Promise((wake) => setTimeout(wake, milliseconds));
const randomPort = () => 20000 + Math.floor(Math.random() * 20000);
const scratch = resolve(options.scratch || mkdtempSync(join(tmpdir(), 'wbs-meters-')));
mkdirSync(scratch, { recursive: true });
const printResult = (result) => console.log('meters: ' + JSON.stringify(result));

// 1 the XTM, built where nobody else serves from
const build = join(scratch, 'build');
if (!process.argv.includes('--reuse-build') || !existsSync(join(build, 'index.html'))) try {
  execFileSync('npx', ['vite', 'build', '--outDir', build, '--emptyOutDir', '--logLevel', 'error'], { cwd: resolve(options.xtm), stdio: ['ignore', 'ignore', 'pipe'] });
} catch (buildError) { printResult({ peak_db: [], note: 'XTM build failed: ' + String(buildError.stderr || buildError).split('\n')[0] }); process.exit(1); }

// 2 its own server and Chrome
const processes = [];
const profile = mkdtempSync(join(tmpdir(), 'wbs-meters-profile-'));
const done = async (code) => {
  for (const childProcess of processes) { try { childProcess.kill('SIGTERM'); } catch { /* gone */ } }
  await sleep(500);
  try { rmSync(profile, { recursive: true, force: true }); } catch { /* the temporary profile is already gone */ }
  process.exit(code);
};
const serverPort = randomPort();
processes.push(spawn('python3', ['-m', 'http.server', String(serverPort), '-b', '127.0.0.1', '-d', build], { stdio: 'ignore' }));
const chrome = process.env.CHROME || ['google-chrome', 'chromium', 'chromium-browser'].find((browserName) => { try { execFileSync('which', [browserName], { stdio: 'ignore' }); return true; } catch { return false; } });
if (!chrome) { printResult({ peak_db: [], note: 'no Chrome' }); await done(1); }
const debuggingPort = randomPort();
processes.push(spawn(chrome, ['--headless=new', '--disable-gpu', '--no-first-run', `--user-data-dir=${profile}`, `--remote-debugging-port=${debuggingPort}`,
  '--autoplay-policy=no-user-gesture-required', '--window-size=1600,1000', 'about:blank'], { stdio: 'ignore' }));
let target;
for (let attempt = 0; attempt < 50 && !target; attempt++) { await sleep(200); try { target = (await (await fetch(`http://127.0.0.1:${debuggingPort}/json`)).json()).find((candidate) => candidate.type === 'page'); } catch { /* starting */ } }
if (!target) { printResult({ peak_db: [], note: 'Chrome did not start' }); await done(1); }
const socket = new WebSocket(target.webSocketDebuggerUrl);
let lastMessageId = 0; const pending = {};
const send = (method, parameters = {}) => new Promise((resolveReply, rejectReply) => {
  const messageId = ++lastMessageId;
  pending[messageId] = { resolveReply, rejectReply };
  socket.send(JSON.stringify({ id: messageId, method, params: parameters }));
});
const TAP = /^(https?:\/\/)(localhost|127\.0\.0\.1):8467(\/.*)?$/;
let rewritten = 0;
socket.onmessage = async (messageEvent) => {
  const message = JSON.parse(messageEvent.data);
  if (message.id && pending[message.id]) { (message.error ? pending[message.id].rejectReply(new Error(message.error.message)) : pending[message.id].resolveReply(message.result)); return; }
  // every request to the Tap goes to the Self-Test's Tap instead
  // (Chrome's own URL (Uniform Resource Locator) rewrite hides the answer's exposed headers from the page: X-Cursor, X-Frames, so the meter's
  // feed reads nothing; asked here and handed back whole, the page sees the Tap's answer as it is)
  if (message.method === 'Fetch.requestPaused') {
    const { requestId, request } = message.params;
    const tapMatch = TAP.exec(request.url);
    if (!tapMatch) { send('Fetch.continueRequest', { requestId }).catch(() => {}); return; }
    rewritten++;
    if (process.env.METERS_DEBUG) console.error('paused', request.method, request.url);
    const url = `http://127.0.0.1:${options.port}${tapMatch[3] || '/'}`;
    const accept = Object.entries(request.headers || {}).find(([headerName]) => headerName.toLowerCase() === 'accept')?.[1] || '';
    if (/event-stream/.test(accept)) { send('Fetch.continueRequest', { requestId, url }).catch(() => {}); return; }
    try {
      // the page's origin, which the paused request does not show yet: the Tap answers CORS (Cross-Origin Resource
      // Sharing) to it
      const headers = { ...request.headers, Origin: `http://127.0.0.1:${serverPort}` };
      const response = await fetch(url, { method: request.method, headers, body: request.hasPostData ? request.postData : undefined });
      const body = Buffer.from(await response.arrayBuffer()).toString('base64');
      if (process.env.METERS_DEBUG && /\/pcm/.test(url)) console.error('pcm', request.method, url, response.status, response.headers.get('x-cursor'), response.headers.get('access-control-expose-headers'), JSON.stringify(request.headers));
      const responseHeaders = [...response.headers.entries()].filter(([headerName]) => !/^(content-encoding|content-length|transfer-encoding)$/i.test(headerName)).map(([name, value]) => ({ name, value }));
      send('Fetch.fulfillRequest', { requestId, responseCode: response.status, responseHeaders, body }).catch(() => {});
    } catch (proxyError) {
      if (process.env.METERS_DEBUG) console.error('proxy failed', request.url, String(proxyError));
      send('Fetch.failRequest', { requestId, errorReason: 'ConnectionRefused' }).catch(() => {});
    }
  }
};
await new Promise((opened) => { socket.onopen = opened; });
await send('Fetch.enable', { patterns: [{ urlPattern: '*://localhost:8467/*' }, { urlPattern: '*://127.0.0.1:8467/*' }] });
await send('Page.enable');
// INPUT 1 = the flow, before any script of the page runs; the console's memory allowed (no banner in the way)
const input = `dev:__XMXL_0_${options.flow}__`;
await send('Page.addScriptToEvaluateOnNewDocument', { source: `try {
  localStorage.setItem('xtm.inputAssign', JSON.stringify([${JSON.stringify(input)}, 'tab', 'bitbuddy', 'pod33']));
} catch (storageError) {}` });
await send('Page.navigate', { url: `http://127.0.0.1:${serverPort}/#loudness` });

// 3 wait for the meter to take it, then read it for 4 seconds (each value the loudest seen)
const read = `(async () => {
  const sleep = (milliseconds) => new Promise((wake) => setTimeout(wake, milliseconds));
  const audio = window.xtmAudio;
  if (!audio) return { note: 'no window.xtmAudio' };
  // one input at a time, as an INPUT key does (input-assign.ts): the POD-33 tones and the Bit Buddy quiet
  const webRouter = window.xtmWebRouter;
  try { webRouter?.quietPod33?.(); if (webRouter?.bitBuddyEngaged) webRouter.setBitBuddy(false); } catch (missing) { /* not there */ }
  // the meter onto the flow, the way the INPUT keys put it on a Tap flow (input-assign.ts: xtm:meter-flow)
  if (audio.mxlFeed?.flowId !== ${JSON.stringify(options.flow)}) {
    window.dispatchEvent(new CustomEvent('xtm:meter-flow', { detail: { port: 8467, flowId: ${JSON.stringify(options.flow)} } }));
    await sleep(2500);
  }
  if (audio.mxlFeed?.flowId !== ${JSON.stringify(options.flow)}) return { note: 'the meter is on ' + (audio.mxlFeed?.flowId || audio.sourceType || 'nothing') + ', not the flow' };
  // what the page itself gets from the flow (the feed's own request)
  let probe = '';
  try {
    const pcmUrl = 'http://localhost:8467/api/mxl/flow/' + encodeURIComponent(${JSON.stringify(options.flow)}) + '/pcm';
    const firstResponse = await fetch(pcmUrl + '?since=-1&max=9600', { cache: 'no-store' });
    await sleep(300);
    const secondResponse = await fetch(pcmUrl + '?since=' + firstResponse.headers.get('X-Cursor') + '&max=9600', { cache: 'no-store' });
    const samples = await secondResponse.arrayBuffer();
    if (samples.byteLength % 4) throw new Error(secondResponse.status + ' ' + secondResponse.url + ' ' + secondResponse.headers.get('content-type') + ' ' + samples.byteLength + ': ' + new TextDecoder().decode(samples.slice(0, 160)));
    const frameCount = Number(secondResponse.headers.get('X-Frames')) || 0, allSamples = new Float32Array(samples);
    const channelPeak = (channel) => {
      let loudest = 0;
      for (let sampleIndex = channel * frameCount; sampleIndex < (channel + 1) * frameCount; sampleIndex++) loudest = Math.max(loudest, Math.abs(allSamples[sampleIndex]));
      return loudest ? Math.round(2000 * Math.log10(loudest)) / 100 : -200;
    };
    probe = secondResponse.status + ' ' + frameCount + ' frames, peaks ' + channelPeak(0) + ' / ' + channelPeak(1);
  } catch (fetchError) { probe = 'fetch failed: ' + fetchError; }
  const peaks = [-200, -200], vuLevels = [-200, -200], rmsLevels = [-200, -200];
  let blockCount = 0;
  for (let reading = 0; reading < 40; reading++) {
    const levels = audio.getLevels();
    if (levels && levels.hasAudio) {
      blockCount++;
      // peaks: the loudest seen; VU and RMS: as they read at the end (ballistics settled)
      for (const channel of [0, 1]) { peaks[channel] = Math.max(peaks[channel], levels.dbfs[channel]); vuLevels[channel] = levels.vuDb[channel]; rmsLevels[channel] = levels.rmsDb[channel]; }
    }
    await sleep(100);
  }
  const roundToHundredths = (level) => Math.round(level * 100) / 100;
  // the same feed through the JavaScript level path too (the WASM (WebAssembly) one is the default): the two must agree
  const javascriptPath = { vu_db: [], rms_db: [], peak_db: [] };
  // (wasmDsp.ready is a getter: isLoaded turns the WASM path off; setting ready did nothing, XTM#77)
  if (audio.wasmDsp && audio.wasmDsp.ready) {
    audio.wasmDsp.isLoaded = false;
    const javascriptPeaks = [-200, -200];
    for (let reading = 0; reading < 30; reading++) { const levels = audio.getLevels(); for (const channel of [0, 1]) javascriptPeaks[channel] = Math.max(javascriptPeaks[channel], levels.dbfs[channel]); await sleep(100); }
    const levels = audio.getLevels();
    javascriptPath.vu_db = levels.vuDb.map(roundToHundredths); javascriptPath.rms_db = levels.rmsDb.map(roundToHundredths); javascriptPath.peak_db = javascriptPeaks.map(roundToHundredths);
    audio.wasmDsp.isLoaded = true;
  }
  return { peak_db: blockCount ? peaks.map(roundToHundredths) : [], vu_db: blockCount ? vuLevels.map(roundToHundredths) : [], rms_db: blockCount ? rmsLevels.map(roundToHundredths) : [], blocks: blockCount,
    source: String(audio.sourceType || ''), flow: audio.mxlFeed?.flowId || '', pod33: !!audio.pod33Node, bitbuddy: !!audio.bitBuddyNode, probe, js: javascriptPath };
})()`;
let got = {};
const end = Date.now() + Number(options.wait);
while (Date.now() < end) {
  await sleep(3000);
  try { got = (await send('Runtime.evaluate', { expression: read, returnByValue: true, awaitPromise: true })).result?.value || {}; } catch (evaluateError) { got = { note: String(evaluateError) }; }
  if (got.blocks > 0) break;
}
got.input = input;
got.rewritten = rewritten;
if (!(got.blocks > 0)) got.note = (got.note ? got.note + '; ' : '') + `no audio on the meters after ${options.wait} ms (${rewritten} Tap requests sent to :${options.port})`;
if (options.shot) {
  const { data } = await send('Page.captureScreenshot', { format: 'png' });
  writeFileSync(options.shot, Buffer.from(data, 'base64'));
}
printResult(got);
socket.close();
await done(got.blocks > 0 ? 0 : 1);
