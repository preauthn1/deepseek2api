"""用 Gemini 解 hCaptcha 的拖拽 / 配对题型（AgentV 只覆盖点击类）。"""
import asyncio
import base64
import json
import os
import re

import httpx
import websockets
import yaml

_cfg = yaml.safe_load(open("/root/.hermes/profiles/bot3/config.yaml"))["providers"]["cliproxyapi"]
BASE = _cfg["base_url"].rstrip("/")
KEY = _cfg["api_key"]
MODEL = os.environ.get("HC_GEMINI_MODEL", "gemini-4-hydrogen-xhigh")
SYS = "You are a precise visual grounding model for hCaptcha. Output JSON only, no prose."

DRAG_PROMPT = (
    "hCaptcha drag puzzle. ONE solid filled letter sits on a movable tile (it has a 'Move' handle). "
    "ONE hollow OUTLINE of the same letter is drawn on the striped background — stroke only, no fill, "
    "usually in the LOWER half of the puzzle, never on the movable tile.\n"
    "Give the center of the solid letter as 'from' and the center of the hollow outline as 'to'. "
    "The two points must be far apart. Coordinates normalized 0-1000, origin top-left. "
    'JSON only: {"desc":"where the outline is","from":[x,y],"to":[x,y]}'
)
MATCH_PROMPT = (
    "This image is an hCaptcha challenge widget. Inside it there is a 3x3 grid of picture tiles.\n"
    "Task 1: give the bounding box of the TILE GRID only (exclude the instruction text on top and the buttons at the bottom),\n"
    "        as [x0,y0,x1,y1] normalized 0-1000 over the whole image.\n"
    "Task 2: find the TWO tiles whose pictures are identical, and give them as grid indices [col,row] with 0<=col,row<=2,\n"
    "        col counted left-to-right, row top-to-bottom.\n"
    'Output strict JSON only: {"grid":[x0,y0,x1,y1],"a":[col,row],"b":[col,row]}'
)


async def patch_drag_route(route):
    """给 hCaptcha 拖拽模块加只读调试引用，暴露它自己的真实几何。"""
    r = await route.fetch()
    txt = await r.text()
    anchor = "w.prototype.load=function(t){"
    if anchor in txt:
        txt = txt.replace(anchor,
                          "w.prototype.load=function(t){window.__hc_view=this;window.__hc_task=t;", 1)
    await route.fulfill(response=r, body=txt,
                        headers={**r.headers, "content-type": "application/javascript"})


async def install_hooks(context):
    await context.route("**/challenge/image_drag_drop/challenge.js", patch_drag_route)


async def _ask(png: bytes, prompt: str) -> str:
    b64 = base64.b64encode(png).decode()
    payload = {
        "model": MODEL,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYS},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
            ]},
        ],
    }
    async with httpx.AsyncClient(timeout=150) as c:
        r = await c.post(BASE + "/chat/completions",
                         headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
                         json=payload)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


def _json(text: str):
    m = re.search(r"\{[^{}]*\}|\[[^\[\]]*\]", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# ---------------------------------------------------------------- OOPIF 直连截图
async def _browser_ws() -> str:
    port = os.environ.get("DS_CDP", "http://127.0.0.1:9366").rsplit(":", 1)[-1]
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"http://127.0.0.1:{port}/json/version")
        return r.json()["webSocketDebuggerUrl"]


class _CDP:
    def __init__(self, ws):
        self.ws = ws
        self.n = 0

    async def send(self, method, params=None, session=None, timeout=20):
        self.n += 1
        msg = {"id": self.n, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        await self.ws.send(json.dumps(msg))
        while True:
            raw = await asyncio.wait_for(self.ws.recv(), timeout=timeout)
            data = json.loads(raw)
            if data.get("id") == self.n:
                if "error" in data:
                    raise RuntimeError(data["error"].get("message", "cdp error"))
                return data.get("result", {})


async def oopif_shot(match: str = "challenge") -> bytes | None:
    """连浏览器级 CDP，挂到 hCaptcha 那个 OOPIF 上直接截它自己的画面。"""
    try:
        url = await _browser_ws()
        async with websockets.connect(url, max_size=32 * 1024 * 1024, open_timeout=10) as ws:
            cdp = _CDP(ws)
            targets = (await cdp.send("Target.getTargets")).get("targetInfos", [])
            cand = [t for t in targets if t.get("type") == "iframe" and match in (t.get("url") or "")]
            if not cand:
                return None
            sid = (await cdp.send("Target.attachToTarget",
                                  {"targetId": cand[0]["targetId"], "flatten": True}))["sessionId"]
            try:
                await cdp.send("Page.enable", {}, session=sid)
            except Exception:
                pass
            res = await cdp.send("Page.captureScreenshot", {"format": "png", "fromSurface": True},
                                 session=sid, timeout=30)
            return base64.b64decode(res["data"])
    except Exception:
        return None


async def _shot2x(page, box) -> tuple[bytes, str]:
    """多路抓图：hCaptcha 在 OOPIF 里，普通截图经常抓成空白。
    依次尝试 页面截图 / fromSurface=false / 元素截图，取体积最大的一张。"""
    await asyncio.sleep(1.2)
    cands = []
    shot = await oopif_shot()
    if shot:
        cands.append(("oopif", shot))
    # 按 widget 区域裁剪（坐标映射最准），box 需夹在视口内
    try:
        vp0 = page.viewport_size or await page.evaluate("()=>({width:innerWidth,height:innerHeight})")
        x = max(0.0, box["x"]); y = max(0.0, box["y"])
        w = min(box["width"], vp0["width"] - x); h = min(box["height"], vp0["height"] - y)
        if w > 80 and h > 80:
            crop = await page.screenshot(clip={"x": x, "y": y, "width": w, "height": h})
            if len(crop) > 12000:
                cands.append(("crop", crop))
    except Exception:
        pass
    try:
        cands.append(("page", await page.screenshot(full_page=False)))
    except Exception:
        pass
    try:
        cdp = await page.context.new_cdp_session(page)
        res = await cdp.send("Page.captureScreenshot", {"format": "png", "fromSurface": False})
        cands.append(("cdp_soft", base64.b64decode(res["data"])))
        await cdp.detach()
    except Exception:
        pass
    try:
        got = await _frame(page)
        if got:
            cands.append(("elem", await got[1].screenshot(timeout=15000)))
    except Exception:
        pass
    cands = [(m, p) for (m, p) in cands if not (m == "elem" and len(p) < 60000)]
    if not cands:
        raise RuntimeError("capture failed")
    mode, png = max(cands, key=lambda kv: len(kv[1]))
    return png, mode


async def _frame(page):
    best = None
    for f in page.frames:
        if "hcaptcha" not in f.url or "challenge" not in f.url:
            continue
        try:
            el = await f.frame_element()
            if not await el.is_visible():
                continue
            box = await el.bounding_box()
            if not box or box["width"] < 200 or box["height"] < 200:
                continue
            if box["y"] < -1000:
                await el.evaluate("e=>{e.style.position='fixed';e.style.left='60px';e.style.top='20px';e.style.zIndex='2147483646'}")
                await asyncio.sleep(0.2)
                box = await el.bounding_box()
            score = box["width"] * box["height"]
            if best is None or score > best[0]:
                best = (score, f, el, box)
        except Exception:
            continue
    return (best[1], best[2], best[3]) if best else None


def _to_page(box, pt):
    return (box.get("dx", 0.0) + float(pt[0]) / 1000.0 * box["width"],
            box.get("dy", 0.0) + float(pt[1]) / 1000.0 * box["height"])


async def _drag(page, src, dst):
    await page.mouse.move(src[0], src[1])
    await asyncio.sleep(0.2)
    await page.mouse.down()
    # image_drag_drop 的 hold 模式需要先把解锁进度跑满；0.15s 会导致图标始终留在 Move 方块里。
    await asyncio.sleep(2.2)
    await page.mouse.move(dst[0], dst[1], steps=36)
    await asyncio.sleep(0.3)
    await page.mouse.up()


async def challenge_passed(page) -> bool:
    """hCaptcha 成功后 challenge iframe 不会立刻销毁，只会隐藏；不能用 frame 是否存在判定。"""
    try:
        token = await page.evaluate("""()=>{
          const e=document.querySelector('textarea[name="h-captcha-response"],textarea[name="g-recaptcha-response"],input[name="h-captcha-response"]');
          return e ? e.value : ''}""")
        if token and len(token) > 20:
            return True
    except Exception:
        pass
    active = False
    for f in page.frames:
        if "hcaptcha" not in f.url or "challenge" not in f.url:
            continue
        try:
            el = await f.frame_element()
            if await el.is_visible():
                box = await el.bounding_box()
                if box and box["width"] > 200 and box["height"] > 200 and box["y"] > -1000:
                    active = True
        except Exception:
            continue
    return not active


async def solve(page, log=print) -> bool:
    """对当前 hCaptcha 拖拽/配对题做一次尝试；返回是否通过了本题。"""
    got = await _frame(page)
    if not got:
        log("  gemini: 无 challenge frame")
        return False
    _f, el, box = got
    kind = ""
    try:
        kind = await _f.evaluate("document.body.innerText.slice(0,120)")
    except Exception:
        pass
    # 题图画在 OOPIF 里，整页截图常常只有注册表单。只截 challenge iframe 自己的元素图，
    # 坐标按元素图尺寸映射回 iframe 的页面 bbox，避免整页坐标把落点偏到别处。
    # iframe 若被站点藏在视口外（y≈-9999），元素截图只会得到空白残影，先拉回视口。
    await asyncio.sleep(0.6)
    try:
        if box["y"] < 0 or box["y"] > 700 or box["x"] < 0:
            await el.evaluate("e=>{e.style.position='fixed';e.style.left='40px';e.style.top='20px';e.style.zIndex='2147483646'}")
            await asyncio.sleep(0.5)
            nb = await el.bounding_box()
            if nb:
                box = nb
    except Exception:
        pass
    png = await el.screenshot(timeout=15000)
    mode = "elem"
    vp = {"width": box["width"], "height": box["height"], "dx": box["x"], "dy": box["y"]}
    log(f"  gemini[{len(png)}b {mode} {round(box['width'])}x{round(box['height'])}]: {kind.splitlines()[0][:36] if kind else '?'}")
    drag = any(w in kind for w in ("Drag the letter", "drag the", "Drag each", "matching", "Matching"))
    if len(png) < 20000 and not drag:
        log("  gemini: 元素图过小，疑似空白，放弃")
        return False

    if "matching" in kind.lower():
        import hc_match
        return await hc_match.solve(page, _f, box, png, log=log, ask=_ask)
    if False:
        ans = _json(await _ask(png, MATCH_PROMPT))
        if not ans or "a" not in ans or "b" not in ans:
            log("  gemini: 配对坐标解析失败")
            return False
        grid = ans.get("grid") or [0, 0, 1000, 1000]
        gx0, gy0 = _to_page(vp, grid[:2])
        gx1, gy1 = _to_page(vp, grid[2:4])
        gw, gh = max(1.0, gx1 - gx0), max(1.0, gy1 - gy0)
        pts = []
        for k in ("a", "b"):
            c, rr = ans[k][0], ans[k][1]
            x = gx0 + (float(c) + 0.5) / 3.0 * gw
            y = gy0 + (float(rr) + 0.5) / 3.0 * gh
            pts.append((round(x), round(y)))
            await page.mouse.click(x, y)
            await asyncio.sleep(0.7)
        log(f"  gemini 点击 {pts} (mode={mode})")
        try:
            btn = await _f.evaluate("""()=>{const b=[...document.querySelectorAll('div,button')]
                .find(e=>/^\s*(Verify|Submit|Continue|Next|Check)\s*$/i.test(e.innerText||''));
                if(b){b.click();return b.innerText.trim()} return ''}""")
            if btn:
                log(f"  gemini: 点了 {btn}")
        except Exception:
            pass
    else:
        # 不让模型在整页截图上回归落点：直接取 hCaptcha 的原始背景 JPG + alpha 图标 PNG。
        # Gemini 只做模板匹配，返回背景原图坐标；显示矩形由 canvas 布局本地换算。
        import hc_raw_resources
        pair = await hc_raw_resources.fetch_pair(_f)
        if not pair:
            log("  raw: 未找到原始背景/图标资源")
            return False
        bg_jpg, icon_png = pair

        # 起点优先使用 hCaptcha 内部 draggables.items[0].x/y；无需看图猜，也无需把 iframe 强制固定到视口。
        internal = await _f.evaluate("""()=>{
          const v=window.__hc_view;
          if(!v||!v.draggables||!v.draggables.items||!v.draggables.items.length)return null;
          const it=v.draggables.items[0], a=v.area&&v.area.image&&v.area.image.bounding;
          return {x:it.x,y:it.y,area:a,scale:v.area&&v.area.image&&v.area.image.scale};}""")
        if internal:
            src = (box["x"] + float(internal["x"]), box["y"] + float(internal["y"]))
            visible_icon = None
        else:
            # fallback：仅在 hook 未生效时用元素图定位起点。
            hold = await _ask(png, "Find the ONE solid filled shape on the movable tile with the Move handle. "
                              'JSON only: {"from":[x,y]} normalized 0-1000 over this image.')
            h = _json(hold) or {}
            if "from" not in h:
                log("  raw: 找不到可拖物")
                return False
            src = _to_page(vp, h["from"])
            visible_icon = None
        target = await hc_raw_resources.locate(bg_jpg, icon_png, visible_icon)
        if not target:
            log("  raw: 模板匹配失败")
            return False

        # 从注入的 hCaptcha view 读取真实几何：起点、背景显示框、scale 都不再猜。
        internal = await _f.evaluate("""()=>{
          const v=window.__hc_view;if(!v||!v.draggables||!v.draggables.items.length)return null;
          const it=v.draggables.items[0], ib=v.area&&v.area.image&&v.area.image.bounding;
          return {src:[it.x,it.y], image:ib, scale:v.area&&v.area.image&&v.area.image.scale};}""")
        if internal and internal.get("src") and internal.get("image"):
            src = (box["x"] + float(internal["src"][0]),
                   box["y"] + float(internal["src"][1]))
            ib = internal["image"]
            scale = float(internal.get("scale") or 1)
            dst = (box["x"] + float(ib["left"]) + float(target["x"]) * scale,
                   box["y"] + float(ib["top"]) + float(target["y"]) * scale)
            geom = "internal"
        else:
            canvas = await _f.locator("canvas").bounding_box()
            if not canvas:
                log("  raw: 无 canvas bbox")
                return False
            bg_x = canvas["x"] + 10.0
            bg_y = canvas["y"] + 135.0
            bg_w, bg_h = 480.0, 320.0
            dst = (box["x"] + bg_x + float(target["x"]) / target["width"] * bg_w,
                   box["y"] + bg_y + float(target["y"]) / target["height"] * bg_h)
            geom = "fallback"
        log(f"  raw match {target.get('desc','')} bg=({target['x']},{target['y']}) geom={geom} "
            f"drag {tuple(round(v) for v in src)} -> {tuple(round(v) for v in dst)}")
        await _drag(page, src, dst)
        await asyncio.sleep(0.8)
        # 拖拽题不会自动提交，必须点击右下角 Verify。
        try:
            verify = _f.get_by_text("Verify", exact=True)
            if await verify.count():
                await verify.click(force=True, timeout=5000)
                log("  raw: 点了 Verify")
        except Exception as e:
            log("  raw: Verify 点击失败 " + type(e).__name__)
    await asyncio.sleep(3.5)
    return await challenge_passed(page)
