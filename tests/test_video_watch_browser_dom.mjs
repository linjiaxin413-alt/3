// The in-page functions of scripts/video_watch_browser.mjs, run in a real (headless) browser against pages we
// serve ourselves under a bilibili.com address. No request leaves the machine: every one is answered here.
// Review round 1: the other test file replaces these functions with canned answers, so
// it would still pass if blockInPage() always returned null. Skipped where no Playwright browser is installed.
import assert from "node:assert/strict";
import test from "node:test";

import { blockInPage, grabInPage, refusal, startInPage } from "../scripts/video_watch_browser.mjs";

import { createRequire } from "node:module";

let chromium = null;
try {
  ({ chromium } = createRequire(import.meta.url)("playwright"));   // require() also finds a global install
} catch {
  chromium = null;
}

const VIDEO = "https://www.bilibili.com/video/BV1xx411c7mD/";
// A <video> fed by a canvas that keeps repainting: a real, playing picture without any media file.
const PLAYER = `<canvas id="src" width="320" height="180"></canvas><video id="v" muted></video><script>
  const c = document.getElementById("src"), x = c.getContext("2d"); let n = 0;
  setInterval(() => { x.fillStyle = "rgb(" + (n++ % 255) + ",80,160)"; x.fillRect(0, 0, 320, 180); }, 40);
  document.getElementById("v").srcObject = c.captureStream(25);
</script>`;
const page_ = (title, body) => `<!doctype html><html><head><meta charset="utf-8"><title>${title}</title></head><body>${body}</body></html>`;

async function open(t, routes) {
  const browser = await chromium.launch({ args: ["--autoplay-policy=no-user-gesture-required"] });
  t.after(() => browser.close());
  const context = await browser.newContext();
  await context.route("**/*", (route) => {
    const hit = routes[route.request().url()];
    return hit ? route.fulfill({ status: hit.status ?? 200, contentType: "text/html; charset=utf-8", body: hit.body ?? "" })
      : route.abort();
  });
  return context.newPage();
}

const playing = async (page) => {
  assert.equal(await page.evaluate(startInPage), true);
  await page.waitForFunction(() => { const v = document.querySelector("video"); return v && !v.paused && v.videoWidth > 0 && v.currentTime > 0.2; });
};

test("an ordinary video page is not mistaken for a wall, even with hidden login and captcha text in it", { skip: !chromium }, async (t) => {
  const body = PLAYER + `<div style="display:none" class="bili-mini-mask"><div class="login-panel" style="width:400px;height:300px">请输入验证码 登录</div></div>
    <div class="geetest_holder" style="display:none;width:300px;height:200px"></div><a class="header-login-entry" style="display:inline-block;width:60px;height:30px">登录</a>`;
  const page = await open(t, { [VIDEO]: { body: page_("某个视频_哔哩哔哩_bilibili", body) } });
  assert.equal(refusal(await page.goto(VIDEO)), null);
  await playing(page);
  assert.equal(await page.evaluate(blockInPage), null);
  const g = await page.evaluate(grabInPage);
  assert.equal(g.ok, true);
  assert.equal(g.paused, false);
  assert.deepEqual([g.width, g.height], [320, 180]);
  assert.ok(g.jpeg.startsWith("/9j/") && g.jpeg.length > 500);          // a real JPEG of the video's picture
});

test("a slider captcha on screen stops it", { skip: !chromium }, async (t) => {
  const body = PLAYER + `<div class="geetest_panel" style="position:fixed;top:50px;left:50px;width:320px;height:240px;background:#fff">拖动滑块</div>`;
  const page = await open(t, { [VIDEO]: { body: page_("某个视频_哔哩哔哩_bilibili", body) } });
  await page.goto(VIDEO);
  await playing(page);
  assert.equal(await page.evaluate(blockInPage), "CAPTCHA_ON_SCREEN");
});

test("a login dialog holding a paused video stops it; a small login prompt beside a playing video does not", { skip: !chromium }, async (t) => {
  const body = `<div style="position:absolute;left:0;top:0">${PLAYER}</div>
    <div class="login-tip-panel" style="position:fixed;right:0;bottom:0;width:320px;height:220px;background:#fff">登录后享受高清</div>`;
  const page = await open(t, { [VIDEO]: { body: page_("某个视频_哔哩哔哩_bilibili", body) } });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(VIDEO);
  assert.equal(await page.evaluate(blockInPage), "LOGIN_WALL_ON_SCREEN");   // not started yet: the box is all there is
  await playing(page);
  assert.equal(await page.evaluate(blockInPage), null);
  await page.evaluate(() => document.querySelector("video").pause());
  assert.equal(await page.evaluate(blockInPage), "LOGIN_WALL_ON_SCREEN");
});

// Review round 2: a login mask lying over the player is a wall even while the video runs.
test("a login mask over the player stops it even while the video keeps playing underneath", { skip: !chromium }, async (t) => {
  const body = PLAYER + `<div class="bili-mini-mask" style="position:fixed;inset:0;background:rgba(0,0,0,.5)"><div class="bili-mini-login" style="width:420px;height:320px;background:#fff">扫码登录</div></div>`;
  const page = await open(t, { [VIDEO]: { body: page_("某个视频_哔哩哔哩_bilibili", body) } });
  await page.goto(VIDEO);
  await playing(page);
  assert.equal(await page.evaluate(blockInPage), "LOGIN_WALL_ON_SCREEN");
});

// Review round 2: a verification box that uses none of the known captcha class names.
test("a box that asks for a security verification in words stops it, whatever its classes are", { skip: !chromium }, async (t) => {
  const body = PLAYER + `<div class="xyz-popup" style="position:fixed;top:40px;left:40px;width:360px;height:200px;background:#fff">请完成安全验证</div>`;
  const page = await open(t, { [VIDEO]: { body: page_("某个视频_哔哩哔哩_bilibili", body) } });
  await page.goto(VIDEO);
  await playing(page);
  assert.equal(await page.evaluate(blockInPage), "VERIFICATION_ON_SCREEN");
});

// Review round 3: no class name and no size threshold may be needed to see a wall.
test("a small login box over most of a small player, and a verification box with any class name, both stop it", { skip: !chromium }, async (t) => {
  const small = `<div style="position:absolute;left:0;top:0;width:400px;height:240px"><canvas id="src" width="400" height="240" style="display:none"></canvas>
    <video id="v" muted style="width:400px;height:240px"></video></div><script>
    const c = document.getElementById("src"), x = c.getContext("2d"); let n = 0;
    setInterval(() => { x.fillStyle = "rgb(" + (n++ % 255) + ",80,160)"; x.fillRect(0, 0, 400, 240); }, 40);
    document.getElementById("v").srcObject = c.captureStream(25);</script>`;
  const box = `<div class="login-panel" style="position:absolute;left:60px;top:25px;width:280px;height:190px;background:#fff">扫码登录</div>`;
  const plain = `<div class="qz81" style="position:fixed;left:60px;top:25px;width:280px;height:190px;background:#fff">请先登录后观看</div>`;
  const challenge = `<div class="challenge-panel" style="position:fixed;inset:100px auto auto 100px;width:360px;height:200px;background:white">请完成安全验证</div>`;
  const comment = `<div class="reply-list" style="margin-top:300px;width:600px;height:200px">这个视频讲了怎么完成安全验证，很有用</div>`;
  const page = await open(t, {
    [VIDEO]: { body: page_("某个视频_哔哩哔哩_bilibili", small + box) },
    [VIDEO + "?plain"]: { body: page_("某个视频_哔哩哔哩_bilibili", small + plain) },
    [VIDEO + "?challenge"]: { body: page_("某个视频_哔哩哔哩_bilibili", PLAYER + challenge) },
    [VIDEO + "?comment"]: { body: page_("某个视频_哔哩哔哩_bilibili", PLAYER + comment) },
  });
  for (const [suffix, expected] of [["", "LOGIN_WALL_ON_SCREEN"], ["?plain", "LOGIN_WALL_ON_SCREEN"],
                                    ["?challenge", "VERIFICATION_ON_SCREEN"], ["?comment", null]]) {
    await page.goto(VIDEO + suffix);
    await playing(page);
    assert.equal(await page.evaluate(blockInPage), expected, suffix || "small login box");
  }
});

// Review round 4.
test("a plain overlay inside the player asking for login, and a verification split across tags, both stop it", { skip: !chromium }, async (t) => {
  const inside = `<div style="position:relative;display:inline-block">${PLAYER}
    <div class="player-overlay" style="position:absolute;inset:0;background:rgba(0,0,0,.6);color:#fff">请先登录后观看</div></div>`;
  const split = PLAYER + `<div class="tip-box" style="position:fixed;top:40px;left:40px;width:360px;height:200px;background:#fff"><div>请完成<span>安全</span><strong>验证</strong></div></div>`;
  const wrapper = `<div style="position:absolute;left:0;top:0;width:900px">${PLAYER}<p>${"这是一段很长的评论区文字。".repeat(40)}有人说要先登录才能完成安全验证。</p></div>`;
  const page = await open(t, {
    [VIDEO + "?inside"]: { body: page_("某个视频_哔哩哔哩_bilibili", inside) },
    [VIDEO + "?split"]: { body: page_("某个视频_哔哩哔哩_bilibili", split) },
    [VIDEO + "?wrapper"]: { body: page_("某个视频_哔哩哔哩_bilibili", wrapper) },
  });
  for (const [suffix, expected] of [["?inside", "LOGIN_WALL_ON_SCREEN"], ["?split", "VERIFICATION_ON_SCREEN"], ["?wrapper", null]]) {
    await page.goto(VIDEO + suffix);
    await playing(page);
    assert.equal(await page.evaluate(blockInPage), expected, suffix);
  }
});

test("a verification title, a refusal status and being sent to the login site are each recognised", { skip: !chromium }, async (t) => {
  const passport = "https://passport.bilibili.com/login";
  const home = "https://www.bilibili.com/";
  const other = "https://example.com/video/x/";
  const refused = "https://www.bilibili.com/video/BVrefused/";
  const page = await open(t, {
    [VIDEO]: { body: page_("验证码_哔哩哔哩", PLAYER) }, [passport]: { body: page_("登录", "") },
    [home]: { body: page_("哔哩哔哩", PLAYER) }, [other]: { body: page_("x", PLAYER) },
    [refused]: { status: 412, body: page_("某个视频_哔哩哔哩_bilibili", PLAYER) },
  });
  await page.goto(VIDEO);
  assert.equal(await page.evaluate(blockInPage), "VERIFICATION_TITLE");
  await page.goto(passport);
  assert.equal(await page.evaluate(blockInPage), "LEFT_VIDEO_SITE");
  await page.goto(other);
  assert.equal(await page.evaluate(blockInPage), "LEFT_VIDEO_SITE");
  await page.goto(home);
  assert.equal(await page.evaluate(blockInPage), "LEFT_VIDEO_PAGE");
  assert.equal(refusal(await page.goto(refused)), "HTTP 412");             // a normal-looking page, refused all the same
});
