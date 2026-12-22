#!/usr/bin/env node
// VISUAL-STUDY, automatic watching: play one public video in a browser that is NOT logged in, the way any
// visitor would, and keep a still of the picture every few seconds. No media file is downloaded by us, no
// account is used, nothing is clicked except "play", the video is played once at normal speed and muted.
//
// The direct media download was refused by the site (HTTP 567/403); a
// browser playing the page is the site's own way in. If the page asks for a login or a captcha, or the
// picture does not move, or the page itself comes back as an HTTP error, this stops and says so. It never
// retries (a folder is watched once, whatever the outcome), never logs in, never closes a pop-up, presses
// "play" at most three times, and stops at the first HTTP 412 from any of the site's hosts.
//
//   node scripts/video_watch_browser.mjs <video page url> --out .local/visual-study/<id>
//        [--every 2] [--max-minutes 20] [--dependency-root .local/standalone-playwright] [--browser-path EXE]
//
// Output: <out>/shots/00000.jpg ... and <out>/shots.json [{t, file}], t = the video's own clock in seconds.
// Then: python scripts/visual_study.py shots <out>   (picks the frames worth reading, deletes the rest)
import { promises as fs } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseArgs } from "node:util";

// Runs inside the page. Says why the site is standing in the way, or null when it is not. It looks at what a
// visitor would actually see: we were sent off the video page, the page's title is a verification or refusal
// page, or a slider-captcha box is on screen. It does NOT search the page text: a normal Bilibili video page
// carries the hidden text of its login pop-up ("验证码"), which stopped the first real run before it started
// (12-21).
export function blockInPage() {
  if (!/(^|\.)bilibili\.com$/.test(location.hostname) || /passport\./.test(location.hostname)) {
    return "LEFT_VIDEO_SITE";
  }
  if (!/\/video\//.test(location.pathname)) {
    return "LEFT_VIDEO_PAGE";
  }
  if (/验证|verify|captcha|访问被拒绝|access denied|出错啦/i.test(document.title)) {
    return "VERIFICATION_TITLE";
  }
  const seen = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 40 && r.height > 40 && st.visibility !== "hidden" && st.display !== "none" && Number(st.opacity) > 0;
  };
  const captcha = [...document.querySelectorAll('[class*="geetest"], [class*="captcha"], iframe[src*="captcha"], iframe[src*="geetest"]')];
  if (captcha.some(seen)) {
    return "CAPTCHA_ON_SCREEN";
  }
  // Anything laid over the page (positioned on top of it, the size of a box, on screen, with only a little text
  // in it) that says in words that a verification is wanted, whatever the site calls its classes and however the
  // words are split into tags. Text that only sits in the page (a comment, a title in a list) is not laid over
  // it, and a whole-page wrapper has far more text than a box does: neither counts.
  const words = /安全验证|完成验证|人机验证|请先验证|输入验证码|verify you are human|security check/i;
  const layers = [...document.querySelectorAll("body *")].filter((el) => {
    const position = getComputedStyle(el).position;
    return (position === "fixed" || position === "absolute") && seen(el);
  });
  const little = (el) => (el.innerText || "").replace(/\s+/g, "");
  const asks = (el) => {
    const r = el.getBoundingClientRect();
    const text = little(el);
    return r.width >= 200 && r.height >= 100 && text.length <= 300 && words.test(text);
  };
  if (layers.some(asks)) {
    return "VERIFICATION_ON_SCREEN";
  }
  // A login box on screen is a wall in two cases: it lies over half or more of the video (what a visitor sees
  // is the box, not the video, even if the video keeps running underneath), or it is the size of a dialog while
  // the video is not playing (the site is holding the video back until someone logs in). A login prompt beside
  // a playing video is what every visitor sees and is left alone: not clicked, not closed.
  const v = [...document.querySelectorAll("video")].sort((a, b) => b.videoWidth * b.videoHeight - a.videoWidth * a.videoHeight)[0];
  const held = !v || v.paused || v.ended || v.readyState < 2;
  const vr = v ? v.getBoundingClientRect() : null;
  const covers = (el) => {
    if (!vr || vr.width * vr.height === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    const w = Math.min(r.right, vr.right) - Math.max(r.left, vr.left);
    const h = Math.min(r.bottom, vr.bottom) - Math.max(r.top, vr.top);
    return w > 0 && h > 0 && w * h >= 0.5 * vr.width * vr.height;
  };
  const dialog = (el) => {
    const r = el.getBoundingClientRect();
    return r.width >= 300 && r.height >= 200;
  };
  const says = (el) => {
    const text = little(el);
    return text.length <= 300 && /登录|登入|扫码|login|signin/i.test(text);
  };
  const named = [...document.querySelectorAll('.bili-mini-mask, [class*="login"], [class*="Login"], [class*="passport"], iframe[src*="passport"]')];
  const login = [...new Set([...named, ...layers.filter(says)])].filter(seen);
  return login.some(covers) || (held && login.some(dialog)) ? "LOGIN_WALL_ON_SCREEN" : null;
}

// The answer to opening the page: null when the site served it, the reason when it refused (412, 403, 567...).
export function refusal(response) {
  const code = response && typeof response.status === "function" ? response.status() : null;
  return code !== null && code >= 400 ? `HTTP ${code}` : null;
}

// Any later answer from the site (player API, media) that is its "you are being rate-limited / checked" code.
// 412 is the code Bilibili's risk control answers with; only the status and the host are looked at, never the URL's
// query (media URLs are signed).
export function laterRefusal(response) {
  let host = "";
  try {
    host = new URL(response.url()).hostname;
  } catch {
    return null;
  }
  const ours = /(^|\.)(bilibili\.com|bilivideo\.com|bilivideo\.cn|hdslb\.com|akamaized\.net)$/.test(host);
  return ours && response.status() === 412 ? `HTTP 412 from ${host}` : null;
}

// Runs inside the page. One still of the <video> itself (drawn to a canvas, so no player buttons, pop-ups or
// bullet comments are in it), plus where the video is.
export function grabInPage() {
  const v = [...document.querySelectorAll("video")].sort((a, b) => b.videoWidth * b.videoHeight - a.videoWidth * a.videoHeight)[0];
  if (!v || !v.videoWidth) {
    return { ok: false, why: "NO_VIDEO" };
  }
  const c = document.createElement("canvas");
  c.width = v.videoWidth;
  c.height = v.videoHeight;
  c.getContext("2d").drawImage(v, 0, 0);
  let jpeg;
  try {
    jpeg = c.toDataURL("image/jpeg", 0.9).split(",")[1];
  } catch {
    return { ok: false, why: "CANVAS_BLOCKED" };
  }
  return { ok: true, t: v.currentTime, duration: Number.isFinite(v.duration) ? v.duration : null, ended: v.ended,
           paused: v.paused, width: v.videoWidth, height: v.videoHeight, jpeg };
}

export function startInPage() {
  const v = [...document.querySelectorAll("video")].sort((a, b) => b.videoWidth * b.videoHeight - a.videoWidth * a.videoHeight)[0];
  if (!v) {
    return false;
  }
  v.muted = true;
  v.play().catch(() => {});
  return true;
}

// The watching loop. `page` needs evaluate(fn) (and screenshot(), if it has one, is used when giving up); `sleep(ms)` and `now()` are passed
// in so a test can run it without waiting.
export async function watch(page, outDir, { every = 2, maxMinutes = 20, stallSeconds = 40, maxStarts = 3, refused = () => null, sleep, now = Date.now } = {}) {
  const shotsDir = path.join(outDir, "shots");
  await fs.mkdir(outDir, { recursive: true });
  await fs.mkdir(shotsDir);                 // must be new: a folder that is already there is not ours to fill or delete
  const shots = [];
  const started = now();
  let lastT = -1;
  let lastMove = now();
  let status = "DONE";
  let size = null;
  let why = null;
  let starts = 0;
  // "play" is pressed at most `maxStarts` times in a run: once to begin, and a couple more for a player that
  // pauses itself while loading. A video that will not stay playing is left alone and reported as stalled.
  const press = async () => {
    if (starts < maxStarts && !refused()) {
      starts += 1;
      await page.evaluate(startInPage);
    }
  };
  for (;;) {
    if (now() - started > maxMinutes * 60_000) {
      status = "STOPPED_TIME_LIMIT";
      break;
    }
    why = refused();
    if (why) {
      status = "STOPPED_SITE_REFUSED";
      break;
    }
    why = await page.evaluate(blockInPage);
    if (why) {
      status = "STOPPED_SITE_ASKED_FOR_VERIFICATION";
      break;
    }
    const g = await page.evaluate(grabInPage);
    why = refused();                        // said no while we were looking: this look is not kept, play is not pressed
    if (why) {
      status = "STOPPED_SITE_REFUSED";
      break;
    }
    if (g.ok) {
      size = { width: g.width, height: g.height };
      if (g.t > lastT + 0.2) {
        const file = `${String(shots.length).padStart(5, "0")}.jpg`;
        await fs.writeFile(path.join(shotsDir, file), Buffer.from(g.jpeg, "base64"));
        shots.push({ t: Math.round(g.t * 100) / 100, file });
        lastT = g.t;
        lastMove = now();
      }
      if (g.ended || (g.duration && g.t >= g.duration - 0.5)) {
        break;
      }
      if (g.paused) {
        await press();
      }
    } else if (g.why === "CANVAS_BLOCKED") {
      status = "STOPPED_PICTURE_NOT_READABLE";
      break;
    } else {
      await press();
    }
    if (now() - lastMove > stallSeconds * 1000) {
      status = shots.length ? "STOPPED_PICTURE_STOPPED_MOVING" : "STOPPED_NEVER_PLAYED";
      break;
    }
    await sleep(every * 1000);
  }
  if (status === "DONE" && (why = refused())) {       // said no after the last look was taken: not a clean end
    status = "STOPPED_SITE_REFUSED";
  }
  if (status !== "DONE" && page.screenshot) {
    // what the page looked like when we gave up: stays in the output folder, for a person to look at
    await page.screenshot({ path: path.join(outDir, "stopped-page.png") }).catch(() => {});
  }
  await fs.writeFile(path.join(outDir, "shots.json"), JSON.stringify(shots, null, 1), "utf8");
  return { status, ...(why ? { why } : {}), shots: shots.length,
           seconds: shots.length ? Math.round(shots[shots.length - 1].t) : 0, ...size };
}

// Open the page and watch it. A refusal from the site ends the run: an HTTP error for the page itself before
// anything is played, a 412 from any later request at the next look.
export async function openAndWatch(page, url, outDir, options = {}) {
  let later = null;
  if (typeof page.on === "function") {
    page.on("response", (response) => {
      later = later || laterRefusal(response);
    });
  }
  const response = await page.goto(url, { waitUntil: "domcontentloaded" });
  const refused = refusal(response);
  return refused
    ? { status: "STOPPED_SITE_REFUSED", why: refused, shots: 0, seconds: 0 }
    : watch(page, outDir, { ...options, refused: () => later });
}

export async function record(outDir, result) {
  await fs.mkdir(outDir, { recursive: true });
  await fs.writeFile(path.join(outDir, "watch-result.json"), JSON.stringify(result), "utf8");
}

// What an earlier run in this folder ended with, or null when there was none. A folder is never watched twice:
// a run that was stopped by the site, crashed, or left anything behind stays that way until a person looks at it.
export async function earlierRun(outDir) {
  const read = (name) => fs.readFile(path.join(outDir, name), "utf8").then(JSON.parse).catch(() => null);   // missing or unreadable
  const there = (name) => fs.stat(path.join(outDir, name)).then(() => true, () => false);
  const result = await read("watch-result.json");
  if (result) {
    return { status: "EXISTING", earlier: result.status, ...(result.why ? { why: result.why } : {}) };
  }
  const saidNo = await read("refused.json");                // visual_study.py fetch was refused in this folder
  if (saidNo || (await there("refused.json"))) {
    return { status: "EXISTING", earlier: "REFUSED", ...(saidNo?.reason ? { why: String(saidNo.reason) } : {}) };
  }
  for (const name of ["watch-result.json", "shots.json", "shots", "frames.json", "frames"]) {
    if (await there(name)) {               // something was already made here, by this tool or by visual_study.py
      return { status: "EXISTING", earlier: "UNKNOWN" };
    }
  }
  return null;
}

// Claim the folder for this run. The file is created only if it is not there yet, so of two runs started at the
// same moment exactly one gets it; the other is told false and must not open the site.
export async function claim(outDir) {
  await fs.mkdir(outDir, { recursive: true });
  try {
    await fs.writeFile(path.join(outDir, "watch-result.json"), JSON.stringify({ status: "STARTED" }), { encoding: "utf8", flag: "wx" });
    return true;
  } catch (error) {
    if (error?.code === "EEXIST") {
      return false;
    }
    throw error;
  }
}

// True only when the folder is known to be gone. Any other answer (still there, or cannot tell) is "not gone".
export async function gone(dir, stat = fs.stat) {
  try {
    await stat(dir);
    return false;
  } catch (error) {
    return error?.code === "ENOENT";
  }
}

async function main() {
  const { values, positionals } = parseArgs({
    allowPositionals: true,
    options: {
      out: { type: "string" }, every: { type: "string", default: "2" }, "max-minutes": { type: "string", default: "20" },
      "dependency-root": { type: "string", default: ".local/standalone-playwright" },
      "browser-path": { type: "string", default: "" }, headless: { type: "boolean", default: false },
    },
  });
  const url = positionals[0];
  if (!url || !/^https:\/\//.test(url) || !values.out) {
    console.log(JSON.stringify({ status: "USAGE", why: "need an https video page url and --out" }));
    return 2;
  }
  // The helpers live in the repo's scripts/ folder. When this file is run from somewhere else (a copy taken
  // from a branch into .scratch/), they are loaded from the current directory's scripts/ instead.
  const here = path.dirname(fileURLToPath(import.meta.url));
  const sibling = await fs.stat(path.join(here, "bili_login.mjs")).then(() => true, () => false);
  const helper = (name) => pathToFileURL(path.join(sibling ? here : path.resolve("scripts"), name)).href;
  const { assertInsideLocal } = await import(helper("bili_login.mjs"));
  const { launchStandaloneBrowser, resolveBrowserPath } = await import(helper("playwright_browser_reader.mjs"));
  const outDir = assertInsideLocal(values.out);              // only ever under .local/
  const earlier = await earlierRun(outDir);
  if (earlier) {
    console.log(JSON.stringify(earlier));
    return earlier.earlier === "DONE" ? 0 : 3;               // a stopped run is not a success the second time either
  }
  if (!(await claim(outDir))) {                              // a run that dies before the end is still a run
    console.log(JSON.stringify({ status: "EXISTING", earlier: "STARTED" }));
    return 3;
  }
  const profileDir = path.join(outDir, "browser-profile");   // a fresh, empty profile: not logged in to anything
  await fs.rm(profileDir, { recursive: true, force: true });
  await fs.mkdir(profileDir, { recursive: true });
  let result;
  let browser = null;
  try {
    browser = await launchStandaloneBrowser({
      dependencyRoot: values["dependency-root"], profileDir,
      browserPath: resolveBrowserPath(values["browser-path"]), headless: values.headless,
    });
    result = await openAndWatch(browser.page, url, outDir, {
      every: Number(values.every) || 2, maxMinutes: Number(values["max-minutes"]) || 20,
      sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
    });
  } catch (error) {
    result = { status: "FAILED", why: String(error?.name || "Error") };
  } finally {
    if (browser) {
      await browser.close().catch(() => {});
    }
    await fs.rm(profileDir, { recursive: true, force: true }).catch(() => {});
  }
  if (!(await gone(profileDir))) {
    result.profile_left_behind = profileDir;                 // could not be deleted: say so instead of hiding it
    result.status = result.status === "DONE" ? "DONE_BUT_PROFILE_LEFT_BEHIND" : result.status;
  }
  await record(outDir, result);                               // written last: what a second run will be told
  console.log(JSON.stringify(result));
  return result.status === "DONE" ? 0 : 3;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exit(await main());
}
