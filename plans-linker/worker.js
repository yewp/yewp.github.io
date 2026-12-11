/* Standard Plans Linker, browser edition: the worker.
 *
 * Runs the same Python program as the Windows .exe, in Pyodide (Python
 * compiled for the web), with PyMuPDF for the PDFs and Tesseract compiled for
 * the web for the scanned pages.  Those come from their official releases on
 * the jsDelivr CDN, pinned to exact versions; the program's own Python files
 * come from this site (py/).  Nothing is uploaded: the PDFs are read straight
 * from the files picked on the page.
 *
 * The engine is saved on the device (Cache API) the first time, so later the
 * page works without internet; sw.js keeps the page's own files.
 *
 * Page -> worker:  {cmd: "prepare", plans, sp, book (File), scope, range ("Only these sheets" of the full set)}
 *                  {cmd: "build", checkSheet, addIndex, bake, extra (plan numbers ticked in the review)}
 * Worker -> page:  loading, ready, bootfailed, progress, log, review, done, failed
 */
"use strict";

const SITE = new URL("./", self.location.href).href;
const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.29.5/full/";          // Python 3.13 + numpy, Pillow, PyMuPDF 1.26.3
const TESS = "https://cdn.jsdelivr.net/npm/tesseract.js-core@6.1.2/";      // Tesseract 5 for the web
const ENG = "https://cdn.jsdelivr.net/gh/tesseract-ocr/tessdata_fast@4.1.0/eng.traineddata";  // same file as the .exe's
const PY_FILES = ["__init__", "util", "scan", "book", "contract", "callouts", "plan", "build", "check", "pipeline", "web"];
// Bytes fetched while starting up, for the loading bar.
const TOTAL = 8647684 + 2424003 + 122027 + 2823762 + 1037865 + 16761689 + 2871377 + 4113088 + 135000;
const TSV_HEAD = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n";
// A tiny module that only validates where WebAssembly SIMD is supported.
const SIMD_TEST = new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0, 1, 5, 1, 96, 0, 1, 123, 3, 2, 1, 0, 10, 10, 1, 8, 0, 65, 0, 253, 15, 253, 98, 11]);

const CDN = "https://cdn.jsdelivr.net/";
const ENGINE_CACHE = "spl-engine-pyodide-0.29.5-tess-6.1.2-eng-4.1.0";   // the URLs above never change
const ENGINE_FILES = 11;               // pyodide.js, .asm.js, .asm.wasm, stdlib, lock, 3 wheels, OCR .js, .wasm, data

let py = null, W = null, tess = null, idb = false, engineCache = null;
const saving = [];                     // engine files still being written to the device

const post = (m, transfer) => self.postMessage(m, transfer || []);

// ---- the engine's files: from the copy saved on this device, else from jsDelivr
// (and then saved), counting bytes as they arrive for the loading bar
let loaded = 0, lastPost = 0;
const realFetch = self.fetch.bind(self);
self.fetch = async (input, init) => {
  const url = typeof input === "string" ? input : (input && input.url) || String(input);   // string, Request or URL
  if (url.startsWith(CDN) && engineCache) {
    const hit = await engineCache.match(url).catch(() => undefined);
    if (hit) return counted(hit);
    const res = await realFetch(input, init);
    if (res.ok) saving.push(engineCache.put(url, res.clone()).catch(() => {}));
    return counted(res);
  }
  return counted(await realFetch(input, init));
};

function counted(res) {
  if (!res.ok || !res.body) return res;
  const reader = res.body.getReader();
  const stream = new ReadableStream({
    async pull(ctrl) {
      const { done, value } = await reader.read();
      if (done) { ctrl.close(); return; }
      loaded += value.byteLength;
      const now = Date.now();
      if (now - lastPost > 200) { lastPost = now; post({ kind: "loading", loaded, total: TOTAL }); }
      ctrl.enqueue(value);
    },
    cancel(reason) { reader.cancel(reason); },
  });
  return new Response(stream, { status: res.status, statusText: res.statusText, headers: res.headers });
}

// A script of the engine, run in this worker from the same saved copy.
async function importCached(url) {
  const res = await self.fetch(url);
  if (!res.ok) throw new Error(`couldn't load ${url.split("/").pop()} (${res.status})`);
  const src = URL.createObjectURL(new Blob([await res.text()], { type: "text/javascript" }));
  try { importScripts(src); } finally { URL.revokeObjectURL(src); }
}

// ---- if a .wasm file comes with the wrong content type, compile it from bytes instead
if (WebAssembly.instantiateStreaming) {
  const orig = WebAssembly.instantiateStreaming.bind(WebAssembly);
  WebAssembly.instantiateStreaming = async (source, imports) => {
    const res = await source;
    const copy = res.clone();
    try { return await orig(res, imports); }
    catch (e) { return WebAssembly.instantiate(await copy.arrayBuffer(), imports); }
  };
}

// ---- Tesseract, called synchronously from Python (stdplans_linker.util._ocr_png_web)
self.splOCR = (png, psm, tsv, whitelist) => {
  const { T, api } = tess;
  api.SetVariable("tessedit_char_whitelist", whitelist || "");
  api.SetVariable("tessedit_pageseg_mode", String(psm));
  T.FS.writeFile("/input", png);
  if (api.SetImageFile(1, 0) === 1) throw new Error("The text reader couldn't read an image.");
  api.Recognize(null);
  const out = tsv ? TSV_HEAD + api.GetTSVText(0) : api.GetUTF8Text();
  api.Clear();
  try { T.FS.unlink("/input"); } catch (e) { /* already gone */ }
  return out;
};

function syncfs(populate) {
  return new Promise((resolve) => {
    if (!idb) return resolve();
    try { py.FS.syncfs(populate, () => resolve()); } catch (e) { resolve(); }
  });
}

async function getText(url) {
  // The program's own files: always the latest when online, else the copy sw.js keeps.
  try {
    const r = await realFetch(url, { cache: "no-cache" });
    if (r.ok) return await r.text();
  } catch (e) { /* offline */ }
  const hit = self.caches ? await caches.match(url, { ignoreSearch: true }).catch(() => undefined) : undefined;
  if (hit) return hit.text();
  throw new Error(`couldn't load ${url.replace(SITE, "")}`);
}

async function boot() {
  try { if (self.caches) engineCache = await caches.open(ENGINE_CACHE); } catch (e) { engineCache = null; }
  const simd = WebAssembly.validate(SIMD_TEST);
  await importCached(TESS + (simd ? "tesseract-core-simd-lstm.js" : "tesseract-core-lstm.js"));  // TesseractCore
  await importCached(PYODIDE + "pyodide.js");                // loadPyodide
  await importCached(PYODIDE + "pyodide.asm.js");            // so Pyodide doesn't fetch it again itself
  const quiet = () => {};
  const tessReady = (async () => {
    const T = await self.TesseractCore({ locateFile: (f) => TESS + f, print: quiet, printErr: quiet });
    const r = await fetch(ENG);
    if (!r.ok) throw new Error("couldn't load the OCR language data (" + r.status + ")");
    T.FS.writeFile("/eng.traineddata", new Uint8Array(await r.arrayBuffer()));
    const api = new T.TessBaseAPI();
    if (api.Init("/", "eng", 1) !== 0) throw new Error("the text reader (OCR) didn't start");
    tess = { T, api };
  })();
  // On the site, __init__.py is called init.py (GitHub Pages skips names starting with "_").
  const sources = Promise.all(PY_FILES.map((n) => getText(`${SITE}py/stdplans_linker/${n === "__init__" ? "init" : n}.py`)));
  py = await self.loadPyodide({ indexURL: PYODIDE, stdout: quiet, stderr: quiet });
  await py.loadPackage(["numpy", "pillow", "pymupdf"], { messageCallback: quiet, errorCallback: quiet });
  py.FS.mkdirTree("/app/stdplans_linker");
  (await sources).forEach((text, i) => py.FS.writeFile(`/app/stdplans_linker/${PY_FILES[i]}.py`, text));
  try {                                   // keep what was read before (book index, OCR) between visits
    py.FS.mkdirTree("/cache");
    py.FS.mount(py.FS.filesystems.IDBFS, {}, "/cache");
    idb = true;
    await syncfs(true);
  } catch (e) { idb = false; }
  py.runPython("import sys\nsys.path.insert(0, '/app')");
  W = py.pyimport("stdplans_linker.web");
  await tessReady;
  await Promise.all(saving);
}

async function savedOnDevice() {
  try { return !!engineCache && (await engineCache.keys()).length >= ENGINE_FILES; } catch (e) { return false; }
}

// The picked files are read in place (no copy), a megabyte at a time: MuPDF asks
// for a few KB at once, and one browser read per request is several times slower.
const BLOCK = 1 << 20, MAX_BLOCKS = 48;
const blocks = new Map();                  // "file:block" -> bytes, oldest first
const blobIds = new WeakMap();
let nextBlobId = 1, fileReader = null;
function fastReads() {
  const WFS = py.FS.filesystems.WORKERFS;
  if (WFS.stream_ops._splFast) return;
  fileReader = new FileReaderSync();
  WFS.stream_ops.read = function (stream, buffer, offset, length, position) {
    const node = stream.node, blob = node.contents, size = node.size;
    if (position >= size) return 0;
    length = Math.min(length, size - position);
    if (!blobIds.has(blob)) blobIds.set(blob, nextBlobId++);
    const id = blobIds.get(blob);
    let done = 0;
    while (done < length) {
      const pos = position + done, bi = Math.floor(pos / BLOCK), bo = pos - bi * BLOCK, key = id + ":" + bi;
      let block = blocks.get(key);
      if (block) { blocks.delete(key); blocks.set(key, block); }
      else {
        block = new Uint8Array(fileReader.readAsArrayBuffer(blob.slice(bi * BLOCK, Math.min(size, (bi + 1) * BLOCK))));
        blocks.set(key, block);
        if (blocks.size > MAX_BLOCKS) blocks.delete(blocks.keys().next().value);
      }
      const n = Math.min(length - done, block.length - bo);
      buffer.set(block.subarray(bo, bo + n), offset + done);
      done += n;
    }
    return length;
  };
  WFS.stream_ops._splFast = true;
}

function mountInputs(files) {
  fastReads();
  blocks.clear();
  try { py.FS.unmount("/in"); } catch (e) { /* not mounted */ }
  try { py.FS.rmdir("/in"); } catch (e) { /* not there */ }
  py.FS.mkdirTree("/in");
  const used = new Set();
  const blobs = files.map((f, i) => {
    let n = (f.name || `file${i + 1}.pdf`).replace(/[\/\\\u0000-\u001f]/g, "_");
    if (!/\.pdf$/i.test(n)) n += ".pdf";
    if (used.has(n.toLowerCase())) n = `${i + 1} ${n}`;
    used.add(n.toLowerCase());
    return { name: n, data: f };
  });
  py.FS.mount(py.FS.filesystems.WORKERFS, { blobs }, "/in");
  return blobs.map((b) => "/in/" + b.name);
}

function heapMB() {
  try { return Math.round(py._module.HEAP8.length / 1e6); } catch (e) { return 0; }
}

function take(path) {
  if (!path) return null;
  const data = py.FS.readFile(path);
  try { py.FS.unlink(path); } catch (e) { /* fine */ }
  return { name: path.split("/").pop(), data: data.buffer };
}

async function prepare(m) {
  const names = mountInputs([m.plans, m.sp, m.book].filter(Boolean));     // the Special Provisions are optional
  const sp = m.sp ? names[1] : "";
  const r = JSON.parse(W.prepare(names[0], sp, names[names.length - 1], m.scope, m.range || ""));
  if (!r.ok) { post({ kind: "failed", stage: "prepare", ...r }); return; }
  post({ kind: "review", text: r.review, summary: r.summary, items: r.items });
}

async function build(m) {
  const r = JSON.parse(W.build(!!m.checkSheet, !!m.addIndex, JSON.stringify(m.extra || []), m.bake !== false));
  await syncfs(false);
  if (!r.ok) { post({ kind: "failed", stage: "build", ...r }); return; }
  const pdf = take(r.out), sheet = take(r.sheet);
  const transfer = [pdf.data].concat(sheet ? [sheet.data] : []);
  post({ kind: "done", summary: r, pdf, sheet, heapMB: heapMB() }, transfer);
}

const booted = boot().then(
  async () => post({ kind: "ready", idb, offline: await savedOnDevice(), heapMB: heapMB() }),
  (e) => {
    const net = e instanceof TypeError || self.navigator.onLine === false;
    post({ kind: "bootfailed", offline: net, error: String(e && e.message || e) });
    throw e;
  },
);

self.onmessage = async (ev) => {
  const m = ev.data;
  try {
    await booted;
    if (m.cmd === "prepare") await prepare(m);
    else if (m.cmd === "build") await build(m);
  } catch (e) {
    post({ kind: "failed", stage: m.cmd, error: String(e && e.message || e), expected: false,
           trace: String(e && e.stack || e) });
  }
};
