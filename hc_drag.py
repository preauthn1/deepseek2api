"""在 hCaptcha 拖拽题截图里找可拖方块和空心轮廓候选。"""
import io
from PIL import Image, ImageFilter


def load(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png)).convert("RGB")


def puzzle_top(im: Image.Image) -> int:
    """标题栏下面第一段接近纯白的分隔，拼图从它之后开始。"""
    W, H = im.size
    px = im.load()
    white = []
    for y in range(40, min(H, 260)):
        s = n = 0
        for x in range(0, W, 3):
            s += sum(px[x, y])
            n += 1
        white.append(s / n / 3 > 230)
    # 找一段连续白行（分隔条），取它的结束行
    best = None
    run = 0
    for i, w in enumerate(white):
        run = run + 1 if w else 0
        if run >= 4:
            best = 40 + i + 1
    return best or int(H * 0.28)


def movable_tile(im: Image.Image, top: int):
    """可拖方块是拼图里最亮的一块矩形（半透明白底）。返回 (x0,y0,x1,y1)。"""
    W, H = im.size
    g = im.convert("L")
    px = g.load()
    # 亮度阈值：方块内部明显比条纹背景亮
    mask = [[1 if px[x, y] > 150 else 0 for x in range(W)] for y in range(top, H)]
    seen = [[0] * W for _ in range(H - top)]
    best = None
    from collections import deque
    for y in range(H - top):
        for x in range(W):
            if not mask[y][x] or seen[y][x]:
                continue
            q = deque([(x, y)])
            seen[y][x] = 1
            xs, ys, n = [], [], 0
            while q:
                a, b = q.popleft()
                n += 1
                xs.append(a)
                ys.append(b)
                for da in (-1, 0, 1):
                    for db in (-1, 0, 1):
                        na, nb = a + da, b + db
                        if 0 <= na < W and 0 <= nb < H - top and mask[nb][na] and not seen[nb][na]:
                            seen[nb][na] = 1
                            q.append((na, nb))
            w, h = max(xs) - min(xs), max(ys) - min(ys)
            if n > 1500 and 40 < w < 220 and 40 < h < 220 and 0.6 < w / h < 1.6:
                if best is None or n > best[0]:
                    best = (n, min(xs), top + min(ys), max(xs), top + max(ys))
    if not best:
        return None
    return best[1:]


def glyph(tile: Image.Image):
    """从方块里抽出实心字形的二值模板（字形是最饱和的像素）。"""
    im = tile.convert("RGB")
    W, H = im.size
    px = im.load()
    sat = Image.new("L", (W, H))
    sp = sat.load()
    for y in range(H):
        for x in range(W):
            r, g, b = px[x, y]
            sp[x, y] = max(r, g, b) - min(r, g, b)
    # 只留高饱和核心
    bw = sat.point(lambda v: 255 if v > 60 else 0)
    bb = bw.getbbox()
    if not bb:
        return None
    return bw.crop(bb)


def match_outline(im: Image.Image, template: Image.Image, tile_box, top: int):
    """用字形模板在拼图区做相关性搜索，排除方块自身，返回最佳中心 (x, y)。"""
    W, H = im.size
    x0, y0, x1, y1 = tile_box
    # 搜索区：拼图区，去掉方块
    region = im.crop((0, top, W, H)).convert("L")
    edges = region.filter(ImageFilter.FIND_EDGES)
    # 模板缩到边缘域
    tw, th = template.size
    scale = min(1.0, 70 / max(tw, th))
    t = template.resize((max(8, int(tw * scale)), max(8, int(th * scale))))
    te = t.filter(ImageFilter.FIND_EDGES)
    ew, eh = edges.size
    rw, rh = te.size
    ep = edges.load()
    tp = te.load()
    # 模板能量
    tnorm = sum(tp[x, y] ** 2 for y in range(rh) for x in range(rw)) or 1
    best = None
    step = 4
    for y in range(0, eh - rh, step):
        for x in range(0, ew - rw, step):
            # 跳过方块区域（相对 top）
            cx, cy = x + rw / 2, top + y + rh / 2
            if x0 - 10 <= cx <= x1 + 10 and y0 - 10 <= cy <= y1 + 10:
                continue
            acc = 0
            for yy in range(0, rh, 2):
                for xx in range(0, rw, 2):
                    acc += ep[x + xx, y + yy] * tp[xx, yy]
            score = acc / tnorm
            if best is None or score > best[0]:
                best = (score, cx, cy)
    return best
