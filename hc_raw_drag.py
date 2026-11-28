"""hCaptcha image_drag_drop: 原始背景 + alpha 图标模板的 OpenCV 匹配。"""
from __future__ import annotations
import cv2
import numpy as np


def decode(buf: bytes, flags):
    return cv2.imdecode(np.frombuffer(buf, np.uint8), flags)


def best_target(bg_jpg: bytes, icon_png: bytes):
    """返回背景原图坐标 (x,y,score,angle,scale)。"""
    bg = decode(bg_jpg, cv2.IMREAD_COLOR)
    icon = decode(icon_png, cv2.IMREAD_UNCHANGED)
    if bg is None or icon is None or icon.shape[2] < 4:
        return None
    alpha = icon[:, :, 3]
    _, mask = cv2.threshold(alpha, 60, 255, cv2.THRESH_BINARY)
    pts = cv2.findNonZero(mask)
    if pts is None:
        return None
    x, y, w, h = cv2.boundingRect(pts)
    tpl = mask[y:y+h, x:x+w]
    tpl = cv2.Canny(tpl, 50, 150)

    # 抑制横向扫描线：背景灰度做竖向 Sobel，保留字形的竖边/拐角
    gray = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY)
    gray = cv2.medianBlur(gray, 3)
    edges = cv2.Canny(gray, 60, 150)
    # 去掉极长的水平线
    horiz = cv2.morphologyEx(edges, cv2.MORPH_OPEN, np.ones((1, 25), np.uint8))
    edges = cv2.subtract(edges, horiz)

    best = None
    for angle in (0, 90, 180, 270):
        rot = np.rot90(tpl, angle // 90).copy()
        for scale in (0.55, 0.65, 0.75, 0.85, 0.95, 1.05, 1.15):
            tw = max(8, int(rot.shape[1] * scale))
            th = max(8, int(rot.shape[0] * scale))
            if tw >= edges.shape[1] or th >= edges.shape[0]:
                continue
            t = cv2.resize(rot, (tw, th), interpolation=cv2.INTER_NEAREST)
            res = cv2.matchTemplate(edges, t, cv2.TM_CCOEFF_NORMED)
            _, score, _, loc = cv2.minMaxLoc(res)
            cx, cy = loc[0] + tw / 2, loc[1] + th / 2
            cand = (float(score), float(cx), float(cy), angle, scale)
            if best is None or cand[0] > best[0]:
                best = cand
    return best
