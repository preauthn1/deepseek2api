"""配对题（Click the TWO matching shapes）：裁 9 宫格 -> Gemini 判同 -> 点格心。

思路：坐标由本地算，模型只做"哪两张图一样"的内容判断。
"""
import asyncio
import base64
import io

import httpx

from hc_gemini import BASE, KEY, MODEL, SYS

GRID_PROMPT = (
    "This is an hCaptcha widget screenshot. It contains a grid of picture tiles "
    "(usually 3x3, sometimes 3x4) under a short instruction text, and buttons below.\n"
    "Return ONLY the bounding box of the tile grid itself: the area covering all picture tiles, "
    "excluding the instruction text above and the buttons/branding below.\n"
    'Strict JSON: {"grid":[x0,y0,x1,y1],"cols":3,"rows":3} normalized 0-1000 over the whole image.'
)

PAIR_PROMPT = (
    "These are {n} cropped cells of an hCaptcha picture grid, given in order (cell 1 .. cell {n}). "
    "Exactly two of them show the SAME picture. Identify them by cell number.\n"
    'Strict JSON only: {{"a":<cell number>,"b":<cell number>}}'
)


def crop_cells(png: bytes, grid, cols: int, rows: int, pad: float = 0.06, cell_px: int = 260):
    from PIL import Image

    im = Image.open(io.BytesIO(png)).convert("RGB")
    W, H = im.size
    x0 = grid[0] / 1000.0 * W
    y0 = grid[1] / 1000.0 * H
    x1 = grid[2] / 1000.0 * W
    y1 = grid[3] / 1000.0 * H
    gw, gh = max(8.0, x1 - x0), max(8.0, y1 - y0)
    cw, chh = gw / cols, gh / rows
    out = []
    for r in range(rows):
        for c in range(cols):
            mx, my = cw * pad, chh * pad
            box = (int(x0 + c * cw + mx), int(y0 + r * chh + my),
                   int(x0 + (c + 1) * cw - mx), int(y0 + (r + 1) * chh - my))
            cell = im.crop(box).resize((cell_px, cell_px))
            buf = io.BytesIO()
            cell.save(buf, "JPEG", quality=88)
            out.append(buf.getvalue())
    return out, (x0, y0, gw, gh, cw, chh)


async def ask_multi(images, prompt: str) -> str:
    content: list[dict] = [{"type": "text", "text": prompt}]
    for i, b in enumerate(images, 1):
        content.append({"type": "text", "text": f"cell {i}:"})
        content.append({"type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(b).decode()}})
    payload = {"model": MODEL, "temperature": 0,
               "messages": [{"role": "system", "content": SYS},
                            {"role": "user", "content": content}]}
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.post(BASE + "/chat/completions",
                         headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
                         json=payload)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


async def solve(page, frame, box, png, log=print, ask=None) -> bool:
    """返回是否通过本题。ask 为 hc_gemini._ask 的兼容函数（用于 bbox）。"""
    import json
    import re

    def js(txt):
        m = re.search(r"\{[^{}]*\}", txt or "", re.S)
        try:
            return json.loads(m.group(0)) if m else None
        except Exception:
            return None

    if ask is None:
        return False
    info = js(await ask(png, GRID_PROMPT)) or {}
    grid = info.get("grid") or [0, 0, 1000, 1000]
    cols = int(info.get("cols") or 3)
    rows = int(info.get("rows") or 3)
    if cols * rows > 16:
        cols, rows = 3, 3
    log(f"  match: grid={[round(v) for v in grid]} {cols}x{rows}")

    if cols * rows <= 1:
        # 全图题（"Click the THREE matching shapes"）：不是网格，直接让模型给 3 个落点
        prompt = ("This is an hCaptcha widget screenshot with a free-form picture area. "
                  "Find the THREE identical pictures and give their centers.\n"
                  'Strict JSON only: {"pts":[[x,y],[x,y],[x,y]]} normalized 0-1000 over the whole image.')
        pts_ans = js(await ask(png, prompt)) or {}
        raw = pts_ans.get("pts") or []
        if len(raw) < 3:
            log(f"  match: 直点解析失败 {str(pts_ans)[:60]}")
            return False
        for p in raw[:3]:
            px = box["x"] + float(p[0]) / 1000.0 * box["width"]
            py = box["y"] + float(p[1]) / 1000.0 * box["height"]
            await page.mouse.click(px, py, delay=40)
            await asyncio.sleep(0.7)
        try:
            btn = await frame.evaluate("""()=>{const b=[...document.querySelectorAll('div,button')]
                .find(e=>/^\\s*(Verify|Submit|Continue|Next|Check)\\s*$/i.test(e.innerText||''));
                if(b){b.click();return b.innerText.trim()} return ''}""")
            if btn:
                log(f"  match: 点了 {btn}")
        except Exception:
            pass
        await asyncio.sleep(4)
        return not any("challenge" in f.url for f in page.frames)

    cells, geo = crop_cells(png, grid, cols, rows)
    x0, y0, gw, gh, cw, chh = geo
    n = len(cells)
    ans = js(await ask_multi(cells, PAIR_PROMPT.format(n=n))) or {}
    a, b = ans.get("a"), ans.get("b")
    if not (isinstance(a, int) and isinstance(b, int) and 1 <= a <= n and 1 <= b <= n and a != b):
        log(f"  match: 解析失败 {str(ans)[:60]}")
        return False

    def center(idx):
        i = idx - 1
        c, r = i % cols, i // cols
        return (box["x"] + x0 + (c + 0.5) * cw, box["y"] + y0 + (r + 0.5) * chh)

    pts = [center(a), center(b)]
    log(f"  match: 选 {a},{b} -> {[(round(x), round(y)) for x, y in pts]}")
    for x, y in pts:
        await page.mouse.click(x, y, delay=40)
        await asyncio.sleep(0.7)
    try:
        btn = await frame.evaluate("""()=>{const b=[...document.querySelectorAll('div,button')]
            .find(e=>/^\\s*(Verify|Submit|Continue|Next|Check)\\s*$/i.test(e.innerText||''));
            if(b){b.click();return b.innerText.trim()} return ''}""")
        if btn:
            log(f"  match: 点了 {btn}")
    except Exception:
        pass
    await asyncio.sleep(4)
    return not any("challenge" in f.url for f in page.frames)
