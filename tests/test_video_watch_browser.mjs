import assert from "node:assert/strict";
import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { blockInPage, claim, earlierRun, gone, grabInPage, laterRefusal, openAndWatch, record, refusal, startInPage, watch } from "../scripts/video_watch_browser.mjs";

const JPEG = Buffer.from("fake-jpeg").toString("base64");

// A page whose video advances 2 s per look. `script(n)` may override what the n-th look returns.
function fakePage({ duration = 10, block = () => null, script = () => null } = {}) {
  const page = { looks: 0, starts: 0, screenshots: [] };
  page.screenshot = async ({ path: file }) => { page.screenshots.push(file); };
  page.evaluate = async (fn) => {
    if (fn === blockInPage) {
      return block(page.looks);
    }
    if (fn === startInPage) {
      page.starts += 1;
      return true;
    }
    assert.equal(fn, grabInPage);
    const n = page.looks++;
    const t = n * 2;
    return script(n) || { ok: true, t, duration, ended: t >= duration, paused: false, width: 1920, height: 1080, jpeg: JPEG };
  };
  return page;
}

function clock() {
  let ms = 0;
  return { now: () => ms, sleep: async (d) => { ms += d; } };
}

async function tmp() {
  return fs.mkdtemp(path.join(os.tmpdir(), "watch-"));
}

test("plays to the end and keeps one still per look, timed by the video's own clock", async () => {
  const out = await tmp();
  const c = clock();
  const result = await watch(fakePage({ duration: 10 }), out, { every: 2, sleep: c.sleep, now: c.now });
  assert.deepEqual(result, { status: "DONE", shots: 6, seconds: 10, width: 1920, height: 1080 });
  const shots = JSON.parse(await fs.readFile(path.join(out, "shots.json"), "utf8"));
  assert.deepEqual(shots.map((s) => s.t), [0, 2, 4, 6, 8, 10]);
  assert.equal((await fs.readFile(path.join(out, "shots", "00003.jpg"))).toString(), "fake-jpeg");
});

test("stops at once when the page asks for a verification, and keeps what it had", async () => {
  const out = await tmp();
  const c = clock();
  const page = fakePage({ duration: 600, block: (n) => (n >= 2 ? "CAPTCHA_ON_SCREEN" : null) });
  const result = await watch(page, out, { sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_SITE_ASKED_FOR_VERIFICATION");
  assert.equal(result.why, "CAPTCHA_ON_SCREEN");
  assert.equal(result.shots, 2);
  assert.equal(page.looks, 2);                       // it did not look again after the wall appeared
  assert.deepEqual(page.screenshots, [path.join(out, "stopped-page.png")]);   // one picture of the wall, kept locally
});

test("a picture that never moves is reported, not waited on forever", async () => {
  const out = await tmp();
  const c = clock();
  const page = fakePage({ script: () => ({ ok: false, why: "NO_VIDEO" }) });
  const result = await watch(page, out, { stallSeconds: 40, sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_NEVER_PLAYED");
  assert.equal(result.shots, 0);
  assert.ok(page.starts >= 1 && c.now() <= 60_000);
});

test("a video that freezes midway stops with what was seen; a paused one is asked to play again", async () => {
  const out = await tmp();
  const c = clock();
  const page = fakePage({
    script: (n) => (n >= 3 ? { ok: true, t: 4, duration: 600, ended: false, paused: true, width: 640, height: 360, jpeg: JPEG } : null),
    duration: 600,
  });
  const result = await watch(page, out, { stallSeconds: 20, sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_PICTURE_STOPPED_MOVING");
  assert.equal(result.shots, 3);
  assert.ok(page.starts >= 1);
});

test("there is a time limit", async () => {
  const out = await tmp();
  const c = clock();
  const result = await watch(fakePage({ duration: 100000 }), out, { maxMinutes: 1, sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_TIME_LIMIT");
  assert.ok(result.shots >= 29 && result.shots <= 32);
});

// ---------- review round 1 ----------

test("a page the site refuses (412, 403, 567) is never played", async () => {
  for (const code of [412, 403, 567]) {
    const out = await tmp();
    const page = fakePage();
    page.goto = async () => ({ status: () => code });
    const result = await openAndWatch(page, "https://www.bilibili.com/video/BVx/", out, {});
    assert.deepEqual(result, { status: "STOPPED_SITE_REFUSED", why: `HTTP ${code}`, shots: 0, seconds: 0 });
    assert.equal(page.looks, 0);
    assert.equal(page.starts, 0);
  }
  assert.equal(refusal({ status: () => 200 }), null);
  assert.equal(refusal(null), null);
});

test("play is pressed three times at most, however long the video stays paused", async () => {
  const out = await tmp();
  const c = clock();
  const page = fakePage({
    script: () => ({ ok: true, t: 0, duration: 600, ended: false, paused: true, width: 640, height: 360, jpeg: JPEG }),
  });
  const result = await watch(page, out, { stallSeconds: 40, sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_PICTURE_STOPPED_MOVING");
  assert.equal(page.starts, 3);
});

test("a folder is not watched twice, and a run the site stopped stays a failure", async () => {
  const out = await tmp();
  assert.equal(await earlierRun(out), null);
  const page = fakePage({ block: () => "CAPTCHA_ON_SCREEN" });
  page.goto = async () => ({ status: () => 200 });
  const c = clock();
  const result = await openAndWatch(page, "https://www.bilibili.com/video/BVx/", out, { sleep: c.sleep, now: c.now });
  assert.deepEqual(await earlierRun(out), { status: "EXISTING", earlier: "UNKNOWN" });   // even before the result is written
  await record(out, result);
  assert.deepEqual(await earlierRun(out), { status: "EXISTING", earlier: "STOPPED_SITE_ASKED_FOR_VERIFICATION", why: "CAPTCHA_ON_SCREEN" });
});

// ---------- review round 2 ----------

test("a run that died before the end, or left its profile behind, is still a run the next time", async () => {
  const crashed = await tmp();
  await record(crashed, { status: "STARTED" });
  assert.deepEqual(await earlierRun(crashed), { status: "EXISTING", earlier: "STARTED" });
  const left = await tmp();
  await record(left, { status: "DONE_BUT_PROFILE_LEFT_BEHIND" });
  assert.equal((await earlierRun(left)).earlier, "DONE_BUT_PROFILE_LEFT_BEHIND");
});

test("a shots folder that is already there is neither filled nor reused", async () => {
  const out = await tmp();
  await fs.mkdir(path.join(out, "shots"));
  await fs.writeFile(path.join(out, "shots", "important.jpg"), "mine");
  assert.deepEqual(await earlierRun(out), { status: "EXISTING", earlier: "UNKNOWN" });
  const c = clock();
  await assert.rejects(watch(fakePage(), out, { sleep: c.sleep, now: c.now }), { code: "EEXIST" });
  assert.deepEqual(await fs.readdir(path.join(out, "shots")), ["important.jpg"]);
});

test("a 412 from the player's own requests stops the run at the next look", async () => {
  const out = await tmp();
  const c = clock();
  const page = fakePage({ duration: 600 });
  let onResponse = null;
  page.on = (name, fn) => { assert.equal(name, "response"); onResponse = fn; };
  page.goto = async () => ({ status: () => 200 });
  const looked = page.evaluate;
  page.evaluate = async (fn) => {
    if (fn === grabInPage && page.looks === 2) {
      onResponse({ url: () => "https://api.bilibili.com/x/player/wbi/playurl?sign=SECRET", status: () => 412 });
    }
    return looked(fn);
  };
  const result = await openAndWatch(page, "https://www.bilibili.com/video/BVx/", out, { sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_SITE_REFUSED");
  assert.equal(result.why, "HTTP 412 from api.bilibili.com");      // host only: nothing of the signed URL
  assert.equal(page.looks, 3);
  assert.equal(laterRefusal({ url: () => "https://example.com/x", status: () => 412 }), null);
  assert.equal(laterRefusal({ url: () => "https://api.bilibili.com/x", status: () => 200 }), null);
});

// ---------- review round 3 ----------

test("a 412 that arrives during the last look is not reported as done, and that look is not kept", async () => {
  const out = await tmp();
  const c = clock();
  const page = fakePage({ duration: 4 });                    // looks at t = 0, 2, 4; the third one is the end
  let onResponse = null;
  page.on = (name, fn) => { onResponse = fn; };
  page.goto = async () => ({ status: () => 200 });
  const looked = page.evaluate;
  page.evaluate = async (fn) => {
    if (fn === grabInPage && page.looks === 2) {
      onResponse({ url: () => "https://api.bilibili.com/x/player/online", status: () => 412 });
    }
    return looked(fn);
  };
  const result = await openAndWatch(page, "https://www.bilibili.com/video/BVx/", out, { sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_SITE_REFUSED");
  assert.equal(result.shots, 2);
  assert.equal(page.starts, 0);
});

test("a folder where the download was refused is not opened in the browser either", async () => {
  const out = await tmp();
  await fs.writeFile(path.join(out, "refused.json"), JSON.stringify({ reason: "HTTP 412" }));
  assert.deepEqual(await earlierRun(out), { status: "EXISTING", earlier: "REFUSED", why: "HTTP 412" });
  await fs.writeFile(path.join(out, "refused.json"), "broken");
  assert.equal((await earlierRun(out)).earlier, "REFUSED");
});

test("of two runs claiming one folder, exactly one gets it", async () => {
  const out = path.join(await tmp(), "new");
  const got = await Promise.all([claim(out), claim(out), claim(out)]);
  assert.deepEqual(got.sort(), [false, false, true]);
  assert.deepEqual(await earlierRun(out), { status: "EXISTING", earlier: "STARTED" });
});

test("a profile folder counts as gone only when the system says it does not exist", async () => {
  const out = await tmp();
  assert.equal(await gone(path.join(out, "nope")), true);
  assert.equal(await gone(out), false);
  const denied = async () => { throw Object.assign(new Error("denied"), { code: "EACCES" }); };
  assert.equal(await gone(out, denied), false);
});

// ---------- review round 4 ----------

test("a 412 that arrives while the last still is being written is not reported as done either", async () => {
  const out = await tmp();
  const c = clock();
  const page = fakePage({ duration: 4 });
  let onResponse = null;
  page.on = (name, fn) => { onResponse = fn; };
  page.goto = async () => ({ status: () => 200 });
  const looked = page.evaluate;
  let grabs = 0;
  page.evaluate = async (fn) => {
    const got = await looked(fn);
    if (fn === grabInPage && ++grabs === 3) {               // after the look came back clean, before the loop ends
      setImmediate(() => onResponse({ url: () => "https://api.bilibili.com/x", status: () => 412 }));
    }
    return got;
  };
  const result = await openAndWatch(page, "https://www.bilibili.com/video/BVx/", out, { sleep: c.sleep, now: c.now });
  assert.equal(result.status, "STOPPED_SITE_REFUSED");
});

test("a folder that already holds picked frames is not watched", async () => {
  const out = await tmp();
  await fs.writeFile(path.join(out, "frames.json"), "[]");
  assert.deepEqual(await earlierRun(out), { status: "EXISTING", earlier: "UNKNOWN" });
});
