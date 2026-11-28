"""从浏览器 performance resources 取 hCaptcha 原始背景/图标，Gemini 做模板匹配。"""
import asyncio, base64, io, json, re
import httpx
from PIL import Image

from hc_gemini import BASE, KEY, MODEL


async def resource_urls(frame):
    urls = await frame.evaluate("""()=>performance.getEntriesByType('resource').map(e=>e.name)
      .filter(u=>u.includes('imgs') && (u.includes('.jpeg')||u.includes('.jpg')||u.includes('.png')))""")
    jpg = next((u for u in reversed(urls) if re.search(r'\.jpe?g(?:$|\?)', u)), None)
    png = next((u for u in reversed(urls) if re.search(r'\.png(?:$|\?)', u)), None)
    return jpg, png


async def fetch_pair(frame):
    jpg_url, png_url = await resource_urls(frame)
    if not jpg_url or not png_url:
        return None
    async with httpx.AsyncClient(timeout=30) as c:
        bg, fg = await asyncio.gather(c.get(jpg_url), c.get(png_url))
        bg.raise_for_status(); fg.raise_for_status()
        return bg.content, fg.content


def icon_visual(alpha_png: bytes) -> bytes:
    fg = Image.open(io.BytesIO(alpha_png)).convert("RGBA")
    a = fg.getchannel("A")
    vis = Image.new("RGB", fg.size, "white")
    vis.paste(Image.new("RGB", fg.size, "black"), mask=a)
    vis = vis.resize((max(180, fg.width * 4), max(180, fg.height * 4)))
    b = io.BytesIO(); vis.save(b, "PNG")
    return b.getvalue()


async def locate(bg_jpg: bytes, icon_png: bytes, visible_icon: bytes | None = None):
    bg = Image.open(io.BytesIO(bg_jpg)); W, H = bg.size
    icon = visible_icon if visible_icon else icon_visual(icon_png)
    content = [
      {"type":"text","text":f"Image 1 is a black silhouette template. Image 2 is a {W}x{H} background with multiple hollow outlines. First describe the template topology: number of arms/corners/holes/components and symmetry. Then enumerate EVERY distinct hollow outline in Image 2 with center pixel coordinates and the same topology fields. Finally choose the exact topology match (rotation allowed). JSON only: {{\"template\":{{...}},\"candidates\":[{{\"x\":integer,\"y\":integer,\"shape\":\"...\",\"features\":\"...\"}}],\"answer\":{{\"x\":integer,\"y\":integer,\"why\":\"...\"}}}}"},
      {"type":"text","text":"Image 1 template:"},
      {"type":"image_url","image_url":{"url":"data:image/png;base64,"+base64.b64encode(icon).decode()}},
      {"type":"text","text":f"Image 2 background ({W}x{H}):"},
      {"type":"image_url","image_url":{"url":"data:image/jpeg;base64,"+base64.b64encode(bg_jpg).decode()}},
    ]
    payload={"model":MODEL,"temperature":0,"messages":[
      {"role":"system","content":"Precise shape matching. Output JSON only."},
      {"role":"user","content":content}]}
    async with httpx.AsyncClient(timeout=150) as c:
        r=await c.post(BASE+"/chat/completions",headers={"Authorization":"Bearer "+KEY},json=payload)
        r.raise_for_status()
    txt=r.json()["choices"][0]["message"]["content"]
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt.strip(), flags=re.I | re.S)
    try:
        d = json.loads(cleaned)
    except Exception:
        m = re.search(r"\{.*\}", cleaned, re.S)
        if not m: return None
        d = json.loads(m.group(0))
    answer = d.get("answer", d)
    if not (0 <= answer.get("x",-1) <= W and 0 <= answer.get("y",-1) <= H): return None
    answer["width"], answer["height"] = W, H
    answer["desc"] = answer.get("why") or answer.get("desc") or ""
    return answer
