#!/usr/bin/env python3
"""Santa's reindeer caught napping on the job -- a wordless picture.

Pure standard library. Draws at 2x supersampling with a tiny rasterizer,
box-downscales to 1024x1024, and encodes the PNG by hand (zlib/struct).
Deterministic: the only randomness is a fixed-seed generator for stars/snow.
"""
import math
import os
import random
import struct
import zlib

W = H = 1024
SS = 2                      # supersampling factor
DW, DH = W * SS, H * SS    # drawing surface size


# --------------------------------------------------------------------------
# Tiny rasterizer. All public coordinates are in 1024-space; internally
# everything is scaled by SS. Colors are (r, g, b) tuples, alpha 0..255.
# --------------------------------------------------------------------------
class Canvas:
    def __init__(self):
        self.px = bytearray(DW * DH * 3)

    def _span(self, y, x0, x1, color, alpha=255):
        """Fill one horizontal run on drawing row y (drawing coords)."""
        if y < 0 or y >= DH:
            return
        x0 = max(0, x0)
        x1 = min(DW - 1, x1)
        if x1 < x0:
            return
        base = (y * DW + x0) * 3
        n = x1 - x0 + 1
        r, g, b = color
        if alpha >= 255:
            self.px[base:base + n * 3] = bytes((r, g, b)) * n
        else:
            ia = 255 - alpha
            px = self.px
            for i in range(base, base + n * 3, 3):
                px[i] = (r * alpha + px[i] * ia) // 255
                px[i + 1] = (g * alpha + px[i + 1] * ia) // 255
                px[i + 2] = (b * alpha + px[i + 2] * ia) // 255

    def vgradient(self, y0, y1, top, bottom):
        """Vertical gradient band across the full width (1024-space y)."""
        dy0, dy1 = int(y0 * SS), int(y1 * SS)
        span = max(1, dy1 - dy0)
        for y in range(dy0, dy1):
            t = (y - dy0) / span
            c = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
            self._span(y, 0, DW - 1, c)

    def ellipse(self, cx, cy, rx, ry, color, rot=0.0, alpha=255):
        """Filled ellipse, optionally rotated (degrees)."""
        cx, cy, rx, ry = cx * SS, cy * SS, rx * SS, ry * SS
        th = math.radians(rot)
        ct, st = math.cos(th), math.sin(th)
        ext = math.sqrt((rx * ct) ** 2 + (ry * st) ** 2)
        exty = math.sqrt((rx * st) ** 2 + (ry * ct) ** 2)
        # Quadratic coefficients for the row spans.
        a = (ct / rx) ** 2 + (st / ry) ** 2
        for y in range(int(cy - exty), int(cy + exty) + 1):
            dy = y - cy
            bq = 2.0 * dy * ct * st * (1.0 / rx ** 2 - 1.0 / ry ** 2)
            cq = dy * dy * ((st / rx) ** 2 + (ct / ry) ** 2) - 1.0
            disc = bq * bq - 4.0 * a * cq
            if disc < 0:
                continue
            sq = math.sqrt(disc)
            x0 = cx + (-bq - sq) / (2.0 * a)
            x1 = cx + (-bq + sq) / (2.0 * a)
            self._span(y, int(math.ceil(x0)), int(math.floor(x1)), color, alpha)

    def circle(self, cx, cy, r, color, alpha=255):
        self.ellipse(cx, cy, r, r, color, 0.0, alpha)

    def ring(self, cx, cy, r, width, color, alpha=255):
        """Hollow circle outline."""
        cx, cy, r, width = cx * SS, cy * SS, r * SS, width * SS
        ro, ri = r + width / 2.0, max(0.0, r - width / 2.0)
        for y in range(int(cy - ro), int(cy + ro) + 1):
            dy = y - cy
            if abs(dy) > ro:
                continue
            xo = math.sqrt(ro * ro - dy * dy)
            if abs(dy) < ri:
                xi = math.sqrt(ri * ri - dy * dy)
                self._span(y, int(cx - xo), int(cx - xi), color, alpha)
                self._span(y, int(cx + xi), int(cx + xo), color, alpha)
            else:
                self._span(y, int(cx - xo), int(cx + xo), color, alpha)

    def poly(self, points, color, alpha=255):
        """Filled polygon via scanline intersections."""
        pts = [(x * SS, y * SS) for x, y in points]
        ys = [p[1] for p in pts]
        n = len(pts)
        for y in range(int(min(ys)), int(max(ys)) + 1):
            xs = []
            for i in range(n):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % n]
                if (y1 <= y < y2) or (y2 <= y < y1):
                    xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
            xs.sort()
            for i in range(0, len(xs) - 1, 2):
                self._span(y, int(math.ceil(xs[i])), int(math.floor(xs[i + 1])),
                           color, alpha)

    def capsule(self, x1, y1, x2, y2, r, color, alpha=255):
        """Thick line segment with round caps."""
        x1, y1, x2, y2, r = x1 * SS, y1 * SS, x2 * SS, y2 * SS, r * SS
        dx, dy = x2 - x1, y2 - y1
        length2 = dx * dx + dy * dy
        for y in range(int(min(y1, y2) - r), int(max(y1, y2) + r) + 1):
            # Solve for the x-interval within distance r of the segment.
            # Sample the row coarsely then refine: rows are short enough
            # that a direct quadratic on the infinite line + cap circles
            # is simplest and exact enough.
            spans = []
            if length2 > 0:
                # distance to infinite line <= r  ->  |cross| <= r*len
                # cross(x) = dx*(y-y1) - dy*(x-x1); linear in x.
                if abs(dy) > 1e-9:
                    lim = r * math.sqrt(length2)
                    base = dx * (y - y1) + dy * x1
                    xa = (base - lim) / dy
                    xb = (base + lim) / dy
                    if xa > xb:
                        xa, xb = xb, xa
                    # Restrict to where the projection falls on the segment
                    # (approximately, by clamping to the segment bbox grown
                    # by r); cap circles below fill the ends.
                    lo = min(x1, x2) - r
                    hi = max(x1, x2) + r
                    spans.append((max(xa, lo), min(xb, hi)))
                else:
                    if abs(y - y1) <= r:
                        spans.append((min(x1, x2), max(x1, x2)))
            for (ex, ey) in ((x1, y1), (x2, y2)):
                ddy = y - ey
                if abs(ddy) <= r:
                    xo = math.sqrt(r * r - ddy * ddy)
                    spans.append((ex - xo, ex + xo))
            # Merge overlapping spans so alpha is not applied twice.
            spans = [s for s in spans if s[1] >= s[0]]
            spans.sort()
            merged = []
            for s in spans:
                if merged and s[0] <= merged[-1][1] + 1:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], s[1]))
                else:
                    merged.append(s)
            for xa, xb in merged:
                self._span(y, int(math.ceil(xa)), int(math.floor(xb)),
                           color, alpha)

    def arc(self, cx, cy, r, a1, a2, width, color, alpha=255):
        """Thick circular arc; angles in degrees, 0=east, growing clockwise
        (screen coordinates, y down). Sweeps from a1 to a2 clockwise."""
        steps = max(8, int(abs(a2 - a1) / 4))
        prev = None
        for i in range(steps + 1):
            a = math.radians(a1 + (a2 - a1) * i / steps)
            p = (cx + r * math.cos(a), cy + r * math.sin(a))
            if prev is not None:
                self.capsule(prev[0], prev[1], p[0], p[1], width / 2.0,
                             color, alpha)
            prev = p

    def bezier(self, p0, p1, p2, p3, width, color, alpha=255, taper=None):
        """Thick cubic Bezier stroke; taper optionally scales the end width."""
        steps = 48
        prev = None
        for i in range(steps + 1):
            t = i / steps
            mt = 1.0 - t
            x = (mt ** 3 * p0[0] + 3 * mt * mt * t * p1[0]
                 + 3 * mt * t * t * p2[0] + t ** 3 * p3[0])
            y = (mt ** 3 * p0[1] + 3 * mt * mt * t * p1[1]
                 + 3 * mt * t * t * p2[1] + t ** 3 * p3[1])
            if prev is not None:
                w = width
                if taper is not None:
                    w = width * (1.0 - t) + taper * t
                self.capsule(prev[0], prev[1], x, y, w / 2.0, color, alpha)
            prev = (x, y)

    def rrect(self, cx, cy, w, h, rad, color, rot=0.0, alpha=255):
        """Rounded rectangle, optionally rotated (degrees)."""
        th = math.radians(rot)
        ct, st = math.cos(th), math.sin(th)

        def place(lx, ly):
            return (cx + lx * ct - ly * st, cy + lx * st + ly * ct)

        hw, hh = w / 2.0, h / 2.0
        self.poly([place(-hw + rad, -hh), place(hw - rad, -hh),
                   place(hw, -hh + rad), place(hw, hh - rad),
                   place(hw - rad, hh), place(-hw + rad, hh),
                   place(-hw, hh - rad), place(-hw, -hh + rad)],
                  color, alpha)
        for lx, ly in ((-hw + rad, -hh + rad), (hw - rad, -hh + rad),
                       (hw - rad, hh - rad), (-hw + rad, hh - rad)):
            px, py = place(lx, ly)
            self.circle(px, py, rad, color, alpha)

    def star(self, cx, cy, r_out, r_in, color, rot=-90.0, alpha=255):
        pts = []
        for i in range(10):
            a = math.radians(rot + i * 36.0)
            r = r_out if i % 2 == 0 else r_in
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
        self.poly(pts, color, alpha)

    def downscale(self):
        """Box-downscale the 2x surface to 1024x1024 RGB bytes."""
        src = self.px
        out = bytearray(W * H * 3)
        row = DW * 3
        for y in range(H):
            s0 = (2 * y) * row
            s1 = s0 + row
            d = y * W * 3
            for x in range(W):
                i0 = s0 + x * 6
                i1 = s1 + x * 6
                out[d] = (src[i0] + src[i0 + 3] + src[i1] + src[i1 + 3]) >> 2
                out[d + 1] = (src[i0 + 1] + src[i0 + 4]
                              + src[i1 + 1] + src[i1 + 4]) >> 2
                out[d + 2] = (src[i0 + 2] + src[i0 + 5]
                              + src[i1 + 2] + src[i1 + 5]) >> 2
                d += 3
        return bytes(out)


# --------------------------------------------------------------------------
# Palette
# --------------------------------------------------------------------------
SKY_TOP = (10, 24, 64)
SKY_LOW = (38, 84, 138)
MOON = (250, 240, 205)
HILL = (26, 52, 96)
ROOF = (20, 38, 78)
HOUSE = (30, 56, 102)
WINDOW = (255, 196, 92)
SNOW = (236, 245, 255)
SNOW_SHADE = (178, 205, 240)
SNOW_DEEP = (140, 175, 222)
PINE = (18, 82, 72)
PINE_DARK = (12, 62, 58)
TRUNK = (92, 58, 36)
RED = (196, 38, 46)
RED_DARK = (146, 26, 36)
RED_DEEP = (110, 20, 30)
GOLD = (240, 184, 64)
GOLD_DARK = (196, 138, 36)
GREEN = (38, 128, 84)
GREEN_DARK = (26, 96, 62)
CREAM = (252, 244, 224)
BROWN = (154, 92, 52)
BROWN_DARK = (116, 66, 36)
BROWN_DEEP = (84, 48, 26)
TAN = (222, 178, 128)
TAN_LIGHT = (240, 206, 160)
HOOF = (58, 42, 38)
PINK = (244, 150, 150)
INK = (46, 30, 24)
WHITE = (255, 255, 255)


def draw_background(c, rng):
    c.vgradient(0, 730, SKY_TOP, SKY_LOW)
    c.vgradient(730, 1024, SNOW, (214, 231, 250))

    # Stars (kept clear of the moon).
    for _ in range(150):
        x, y = rng.uniform(8, 1016), rng.uniform(8, 560)
        if math.hypot(x - 862, y - 138) < 120:
            continue
        r = rng.uniform(1.2, 3.0)
        c.circle(x, y, r, WHITE, alpha=rng.randint(90, 230))
    for _ in range(14):  # a few sparkle stars
        x, y = rng.uniform(30, 990), rng.uniform(30, 420)
        if math.hypot(x - 862, y - 138) < 140:
            continue
        c.star(x, y, rng.uniform(6, 10), 2.2, (255, 246, 210), alpha=200)

    # Moon with a soft halo (many faint rings accumulate into a glow)
    # and a sleepy crater or two.
    for r in range(152, 68, -7):
        c.circle(862, 138, r, (255, 244, 196), alpha=9)
    c.circle(862, 138, 68, MOON)
    c.circle(838, 116, 13, (238, 224, 178))
    c.circle(888, 160, 10, (238, 224, 178))
    c.circle(856, 172, 7, (238, 224, 178))

    # Far snowy hill.
    c.ellipse(180, 800, 620, 210, HILL)
    c.ellipse(880, 820, 560, 220, (32, 62, 112))

    # Distant houses with warm windows.
    def house(x, y, w, h):
        c.poly([(x - w / 2, y), (x + w / 2, y), (x + w / 2, y - h),
                (x - w / 2, y - h)], HOUSE)
        c.poly([(x - w / 2 - 14, y - h), (x + w / 2 + 14, y - h),
                (x, y - h - w * 0.42)], ROOF)
        c.capsule(x - w / 2 - 12, y - h - 2, x, y - h - w * 0.42, 5, SNOW)
        c.capsule(x, y - h - w * 0.42, x + w / 2 + 12, y - h - 2, 5, SNOW)
        for wx in (-w * 0.26, w * 0.26):
            c.rrect(x + wx, y - h * 0.45, 20, 26, 4, WINDOW)
            c.capsule(x + wx, y - h * 0.45 - 13, x + wx,
                      y - h * 0.45 + 13, 2, HOUSE)
        c.rrect(x + w * 0.30, y - h - w * 0.30, 16, 34, 3, ROOF)
        for i in range(3):  # chimney smoke puffs
            c.circle(x + w * 0.30 + i * 13, y - h - w * 0.30 - 26 - i * 17,
                     9 + i * 4, WHITE, alpha=70)

    house(228, 672, 132, 86)
    house(952, 700, 132, 86)

    # Snowy ground: a big soft mound the action sits on.
    c.ellipse(512, 1080, 900, 420, SNOW)
    c.ellipse(240, 900, 420, 130, (226, 238, 252))
    c.ellipse(830, 930, 430, 140, (226, 238, 252))
    for (x, y, rx, ry) in ((180, 850, 150, 26), (700, 880, 190, 30),
                           (430, 960, 260, 34), (920, 830, 120, 22)):
        c.ellipse(x, y, rx, ry, SNOW_SHADE, alpha=90)

    # Decorated pine on the left, a smaller one far right.
    def pine(x, base, s):
        c.rrect(x, base - 14 * s, 20 * s, 34 * s, 5 * s, TRUNK)
        for i, (w, y) in enumerate(((150, 0), (118, 62), (82, 118))):
            top = base - (150 + i * 58) * s
            c.poly([(x - w * s / 2, base - y * s - 26 * s),
                    (x + w * s / 2, base - y * s - 26 * s),
                    (x, top)], PINE if i % 2 == 0 else PINE_DARK)
            c.capsule(x - w * s / 2 + 6, base - y * s - 30 * s, x, top + 4,
                      4.5 * s, SNOW, alpha=200)
        c.star(x, base - 282 * s, 17 * s, 7 * s, GOLD)
        orns = [(-42, 60, RED), (30, 84, GOLD), (-16, 118, (90, 160, 240)),
                (44, 140, RED), (-38, 168, GOLD), (12, 196, PINK),
                (-8, 232, RED)]
        for ox, oy, col in orns:
            c.circle(x + ox * s, base - oy * s, 8 * s, col)
            c.circle(x + ox * s - 2.5 * s, base - oy * s - 2.5 * s,
                     2.4 * s, WHITE, alpha=200)

    pine(92, 790, 1.0)
    pine(972, 760, 0.62)


def draw_sleigh(c):
    """Red sleigh waiting at the right, gift sack aboard, lantern lit."""
    # Shadow + runner tracks.
    c.ellipse(838, 762, 190, 30, SNOW_DEEP, alpha=110)
    c.bezier((600, 796), (760, 772), (920, 778), (1010, 756), 7,
             SNOW_SHADE, alpha=160)
    c.bezier((600, 824), (760, 800), (920, 806), (1010, 784), 7,
             SNOW_SHADE, alpha=130)

    # Gift sack bulging over the back of the sleigh.
    c.ellipse(872, 512, 96, 108, GREEN_DARK)
    c.ellipse(862, 502, 88, 100, GREEN)
    c.ellipse(830, 462, 40, 52, (58, 152, 102), rot=-18)
    # Presents poking out of the sack.
    c.rrect(812, 408, 62, 56, 7, RED, rot=-12)
    c.capsule(812, 382, 812, 434, 6, GOLD)
    c.rrect(884, 396, 56, 50, 7, (70, 120, 210), rot=10)
    c.capsule(884, 373, 884, 420, 6, CREAM)
    c.circle(848, 372, 26, (244, 170, 60))          # round parcel
    c.capsule(824, 372, 872, 372, 5, RED_DARK)
    # Sack neck tied with rope.
    c.poly([(828, 452), (916, 452), (896, 500), (848, 500)], GREEN_DARK)
    c.capsule(838, 468, 906, 468, 5, GOLD_DARK)
    c.ellipse(856, 478, 15, 9, GOLD_DARK, rot=28)   # rope bow loops
    c.ellipse(888, 478, 15, 9, GOLD_DARK, rot=-28)
    c.circle(872, 472, 9, GOLD)

    # Sleigh body: high curled back, sweeping down to a curled front.
    c.poly([(742, 640), (760, 560), (820, 540), (936, 548), (962, 470),
            (972, 620), (950, 690), (800, 706), (748, 686)], RED_DEEP)
    c.poly([(748, 634), (766, 566), (822, 548), (930, 556), (954, 482),
            (962, 616), (942, 680), (804, 694), (756, 678)], RED)
    # Seat cushion (tucked at the back, clear of the sack) and backrest.
    c.rrect(908, 572, 92, 30, 14, GREEN_DARK)
    c.rrect(934, 522, 40, 104, 18, RED_DARK, rot=6)
    c.rrect(934, 522, 26, 88, 12, (170, 34, 44), rot=6)
    # Gold trim sweep + studs along the body.
    c.bezier((762, 640), (840, 668), (910, 660), (950, 612), 9, GOLD)
    for x, y in ((796, 650), (846, 660), (896, 652), (934, 626)):
        c.circle(x, y, 7, GOLD)
    # Front curl.
    c.arc(748, 606, 34, 90, 430, 17, RED_DARK)
    c.arc(748, 606, 34, 90, 430, 11, RED)
    c.circle(748, 572, 12, GOLD)

    # Runners and struts.
    for x in (792, 852, 918):
        c.capsule(x, 688, x - 8, 742, 8, GOLD_DARK)
    c.bezier((700, 716), (760, 756), (900, 758), (986, 726), 11, GOLD_DARK)
    c.bezier((700, 716), (760, 756), (900, 758), (986, 726), 6, GOLD)
    c.arc(700, 700, 20, 60, 300, 9, GOLD_DARK)

    # Lantern hanging from a curved post at the sleigh's back corner,
    # shining down on the sleeper like a spotlight.
    c.bezier((950, 560), (972, 500), (968, 452), (938, 438), 8, GOLD_DARK)
    for r in range(84, 30, -6):
        c.circle(932, 474, r, (255, 214, 120), alpha=11)
    c.capsule(938, 438, 932, 448, 5, GOLD_DARK)
    c.rrect(932, 474, 38, 48, 9, GOLD_DARK)
    c.rrect(932, 474, 28, 38, 7, (255, 226, 150))
    c.circle(932, 474, 10, (255, 248, 214))
    c.poly([(912, 450), (952, 450), (932, 428)], RED_DARK)
    c.ring(932, 426, 8, 4, GOLD_DARK)

    # One gift tipped over in the snow beside the sleigh.
    c.rrect(928, 812, 74, 62, 8, (70, 120, 210), rot=14)
    c.capsule(906, 786, 950, 840, 7, CREAM)
    c.rrect(872, 846, 64, 20, 6, (52, 96, 178), rot=-18)   # lid slid off
    c.circle(848, 812, 13, RED)                            # bauble escaped
    c.circle(843, 807, 4, WHITE, alpha=220)


def draw_reindeer(c):
    """The star: flopped on the snow, fast asleep, harness half on."""
    # Contact shadow and a nest of kicked-up snow.
    c.ellipse(448, 806, 330, 52, SNOW_DEEP, alpha=120)
    c.ellipse(210, 782, 120, 34, WHITE)
    c.ellipse(660, 796, 130, 36, WHITE)

    # Tail poking up at the back, cream underside.
    c.ellipse(204, 648, 27, 44, BROWN_DARK, rot=30)
    c.ellipse(192, 630, 13, 22, CREAM, rot=30)

    # Hind leg folded under, hoof kicked out behind.
    c.capsule(330, 762, 238, 802, 38, BROWN_DARK)
    c.capsule(330, 756, 244, 794, 32, BROWN)
    c.capsule(272, 782, 252, 792, 29, CREAM)      # sock
    c.ellipse(222, 804, 33, 21, HOOF, rot=20)
    c.capsule(208, 792, 234, 816, 5, (96, 76, 68))

    # Body: big flopped oval, darker outline pass first.
    c.ellipse(438, 688, 262, 138, BROWN_DEEP, rot=-7)
    c.ellipse(438, 684, 252, 130, BROWN, rot=-7)
    # Cream belly spilling toward the viewer.
    c.ellipse(452, 742, 196, 74, TAN, rot=-6)
    c.ellipse(452, 736, 182, 64, TAN_LIGHT, rot=-6)
    # Pale spots along the back.
    for x, y, r in ((300, 616, 15), (366, 592, 18), (440, 584, 14),
                    (250, 656, 12), (512, 596, 12)):
        c.ellipse(x, y, r, r * 0.72, TAN_LIGHT, rot=-14, alpha=220)
    # Haunch curve.
    c.arc(322, 692, 86, 300, 130, 9, BROWN_DARK, alpha=170)

    # Saddle blanket slipped crookedly down one side (half-on theme).
    c.poly([(356, 566), (520, 548), (548, 640), (500, 700), (392, 690),
            (348, 624)], RED_DEEP)
    c.poly([(364, 574), (512, 557), (538, 636), (494, 688), (398, 678),
            (358, 622)], RED)
    c.poly([(364, 574), (512, 557), (520, 592), (372, 608)], GREEN)
    for x, y in ((398, 640), (448, 632), (496, 622)):
        c.star(x, y, 13, 5.5, GOLD)
    c.bezier((358, 622), (420, 686), (470, 690), (538, 636), 7, GOLD)

    # Front legs are drawn later, draped over the gift-sack pillow
    # (see draw_props), so they sit in front of it.

    # Neck rising then drooping into the head.
    c.capsule(596, 646, 656, 612, 74, BROWN_DEEP)
    c.capsule(596, 642, 656, 608, 66, BROWN)
    c.capsule(612, 676, 668, 644, 40, TAN)      # pale throat

    # Antlers: two branching racks, far one darker.
    def antler(bx, by, lean, col, s=1.0):
        pts = [(bx, by), (bx - 34 * s + lean, by - 74 * s),
               (bx - 52 * s + lean * 1.6, by - 142 * s),
               (bx - 46 * s + lean * 2.0, by - 196 * s)]
        for i in range(3):
            c.capsule(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1],
                      (13 - i * 3) * s, col)
        # Tines.
        c.capsule(pts[1][0], pts[1][1], pts[1][0] - 52 * s,
                  pts[1][1] - 40 * s, 8 * s, col)
        c.capsule(pts[1][0], pts[1][1], pts[1][0] + 40 * s,
                  pts[1][1] - 52 * s, 8 * s, col)
        c.capsule(pts[2][0], pts[2][1], pts[2][0] - 46 * s,
                  pts[2][1] - 34 * s, 7 * s, col)
        c.capsule(pts[2][0], pts[2][1], pts[2][0] + 34 * s,
                  pts[2][1] - 46 * s, 7 * s, col)
        c.capsule(pts[3][0], pts[3][1], pts[3][0] - 30 * s,
                  pts[3][1] - 40 * s, 6 * s, col)
        c.capsule(pts[3][0], pts[3][1], pts[3][0] + 26 * s,
                  pts[3][1] - 38 * s, 6 * s, col)
        # A dusting of snow settled on the rack -- he has been out a while.
        c.ellipse(pts[2][0] - 4, pts[2][1] - 7, 17 * s, 6 * s, WHITE,
                  alpha=225)
        c.ellipse(pts[1][0] + 14 * s, pts[1][1] - 42 * s, 12 * s, 5 * s,
                  WHITE, alpha=225)

    antler(604, 552, -26, BROWN_DEEP, 0.92)     # far antler, leaning away
    antler(668, 538, 34, (104, 64, 38), 1.0)    # near antler, upright

    # Head, heavy and drooping toward the gift-sack pillow.
    c.ellipse(678, 618, 118, 88, BROWN_DEEP, rot=16)
    c.ellipse(678, 614, 110, 81, BROWN, rot=16)
    # Ear flopped sideways against the collar.
    c.ellipse(582, 592, 48, 22, BROWN_DARK, rot=46)
    c.ellipse(578, 594, 32, 12, PINK, rot=46)
    # Muzzle.
    c.ellipse(768, 664, 72, 50, TAN, rot=14)
    c.ellipse(772, 658, 62, 42, TAN_LIGHT, rot=14)
    # The famous red nose, glowing faintly even in sleep.
    c.circle(828, 646, 44, (255, 90, 80), alpha=46)
    c.circle(828, 646, 27, (214, 40, 44))
    c.circle(819, 636, 9, WHITE, alpha=230)
    # Mouth: small contented curve, tongue lolling out.
    c.arc(782, 686, 26, 18, 128, 7, INK)
    c.ellipse(764, 714, 17, 26, PINK, rot=12)
    c.capsule(764, 698, 766, 726, 4, (214, 110, 118))
    # Closed eye: one blissful downward curve with lashes.
    c.arc(690, 622, 30, 24, 156, 9, INK)
    for a in (52, 90, 128):
        ar = math.radians(a)
        x, y = 690 + 30 * math.cos(ar), 622 + 30 * math.sin(ar)
        c.capsule(x, y, x + 9 * math.cos(ar), y + 11 * math.sin(ar), 4.5,
                  INK)
    # Short sleepy brow + rosy cheek.
    c.arc(696, 600, 26, 215, 315, 6, BROWN_DEEP)
    c.ellipse(720, 668, 22, 14, PINK, alpha=140)
    # A drool bubble at the corner of the mouth.
    c.circle(742, 706, 13, (196, 228, 255), alpha=150)
    c.circle(737, 701, 4, WHITE, alpha=230)

    # Santa hat slipped down between the antlers, tip flopped over.
    c.poly([(600, 556), (688, 524), (642, 462), (566, 492), (548, 546)],
           RED_DARK)
    c.poly([(606, 550), (680, 522), (638, 470), (574, 498), (558, 540)],
           RED)
    c.capsule(556, 546, 690, 518, 18, CREAM)    # fluffy brim
    c.circle(562, 486, 21, CREAM)               # pompom
    c.circle(555, 479, 8, WHITE)

    # --- Harness, HALF on: the gag. ---
    # Collar around the neck with jingle bells.
    c.bezier((604, 560), (566, 640), (592, 716), (656, 748), 30, RED_DEEP)
    c.bezier((604, 560), (566, 640), (592, 716), (656, 748), 21, RED)
    for x, y in ((584, 612), (584, 664), (608, 712), (644, 738)):
        c.circle(x, y, 13, GOLD)
        c.circle(x - 4, y - 4, 4, WHITE, alpha=220)
        c.capsule(x - 7, y + 6, x + 7, y + 6, 3.5, GOLD_DARK)
    # One chest strap properly buckled across the body...
    c.capsule(548, 592, 500, 764, 17, RED_DEEP)
    c.capsule(548, 592, 500, 764, 12, RED)
    c.rrect(524, 680, 40, 40, 8, GOLD, rot=16)          # buckle
    c.rrect(524, 680, 24, 24, 5, RED_DARK, rot=16)
    c.circle(540, 622, 12, GOLD)
    c.circle(508, 736, 12, GOLD)
    # ...the other strap never got fastened: it dangles in a slack loop
    # and pools on the snow, buckle lying empty.
    c.bezier((600, 700), (520, 800), (420, 846), (356, 822), 15, RED_DEEP)
    c.bezier((600, 700), (520, 800), (420, 846), (356, 822), 10, RED)
    c.bezier((356, 822), (300, 802), (268, 826), (292, 850), 10, RED)
    c.rrect(318, 852, 44, 34, 8, GOLD, rot=-14)
    c.rrect(318, 852, 28, 19, 5, SNOW, rot=-14)
    # The other rein trails loose on the snow, its ring unattached
    # (the attached one is drawn over the pillow in draw_props).
    c.bezier((612, 724), (660, 828), (760, 856), (828, 828), 8, BROWN_DEEP)
    c.ring(844, 826, 15, 6, GOLD_DARK)


def draw_props(c):
    """Gift-sack pillow, hugged teddy, alarm clock, sleep bubbles."""
    # The sack he is using as a pillow, under his chin/front legs.
    c.ellipse(688, 770, 128, 56, GREEN_DARK)
    c.ellipse(688, 762, 120, 50, GREEN)
    c.ellipse(648, 742, 52, 26, (58, 152, 102), rot=-10)
    c.poly([(782, 736), (826, 712), (820, 758), (786, 766)], GREEN_DARK)
    c.capsule(784, 738, 818, 752, 7, GOLD_DARK)
    c.star(660, 766, 15, 6, GOLD, alpha=230)

    # Front legs draped over the pillow, crossed at the hooves --
    # he fell asleep mid-step.
    c.capsule(600, 728, 758, 768, 33, BROWN_DARK)
    c.capsule(600, 722, 756, 760, 27, BROWN)
    c.capsule(728, 754, 744, 759, 24, CREAM)      # sock
    c.ellipse(774, 768, 35, 21, HOOF, rot=14)
    c.capsule(760, 754, 788, 782, 5, (96, 76, 68))
    c.capsule(580, 760, 706, 806, 31, BROWN_DARK)
    c.capsule(580, 754, 704, 798, 25, (140, 82, 46))
    c.capsule(680, 791, 694, 797, 22, CREAM)      # sock
    c.ellipse(722, 806, 33, 20, HOOF, rot=16)
    c.capsule(708, 792, 736, 820, 5, (96, 76, 68))

    # The one attached rein sags slack from collar to sleigh.
    c.bezier((646, 716), (706, 806), (768, 782), (792, 668), 8, BROWN_DEEP)

    # Teddy bear hugged against his chest.
    tx, ty = 556, 748
    c.circle(tx - 26, ty - 40, 15, (176, 124, 74))
    c.circle(tx + 26, ty - 40, 15, (176, 124, 74))
    c.circle(tx - 26, ty - 40, 7, TAN_LIGHT)
    c.circle(tx + 26, ty - 40, 7, TAN_LIGHT)
    c.ellipse(tx, ty + 26, 34, 40, (176, 124, 74))
    c.ellipse(tx, ty + 32, 21, 27, TAN_LIGHT)
    c.circle(tx, ty - 18, 31, (190, 136, 82))
    c.ellipse(tx, ty - 6, 16, 12, TAN_LIGHT)
    c.circle(tx, ty - 12, 6, INK)
    c.arc(tx - 13, ty - 26, 7, 20, 160, 4, INK)   # teddy asleep too
    c.arc(tx + 13, ty - 26, 7, 20, 160, 4, INK)
    c.capsule(tx - 30, ty + 8, tx - 52, ty + 34, 13, (176, 124, 74))
    c.capsule(tx + 30, ty + 8, tx + 52, ty + 34, 13, (176, 124, 74))
    c.poly([(tx - 12, ty + 2), (tx + 12, ty + 2), (tx, ty + 16)], RED)

    # Alarm clock in the snow, ringing unheard (hands and dots only).
    cx, cy = 150, 884
    c.ellipse(cx, cy + 56, 62, 14, SNOW_DEEP, alpha=120)
    c.capsule(cx - 30, cy + 40, cx - 44, cy + 62, 7, GOLD_DARK)
    c.capsule(cx + 30, cy + 40, cx + 44, cy + 62, 7, GOLD_DARK)
    c.circle(cx - 38, cy - 44, 20, GOLD)          # bells
    c.circle(cx + 38, cy - 44, 20, GOLD)
    c.capsule(cx - 26, cy - 34, cx + 26, cy - 34, 7, GOLD_DARK)
    c.circle(cx, cy, 54, RED_DARK)
    c.circle(cx, cy, 48, RED)
    c.circle(cx, cy, 40, CREAM)
    for i in range(12):
        a = math.radians(i * 30)
        r = 32
        c.circle(cx + r * math.cos(a), cy + r * math.sin(a),
                 3.6 if i % 3 == 0 else 2.2, INK)
    c.capsule(cx, cy, cx + 4, cy - 26, 5, INK)            # minute hand
    c.capsule(cx, cy, cx + 20, cy + 10, 6, INK)           # hour hand
    c.circle(cx, cy, 6, RED)
    # Motion arcs: it is ringing, he is not listening.
    c.arc(cx - 66, cy - 30, 26, 120, 240, 6, GOLD, alpha=220)
    c.arc(cx + 66, cy - 30, 26, -60, 60, 6, GOLD, alpha=220)

    # Sleep bubbles drifting up from his head (no letters, just bubbles).
    for x, y, r in ((596, 470, 13), (548, 412, 20), (486, 338, 29),
                    (408, 252, 40)):
        c.circle(x, y, r, (178, 216, 255), alpha=64)
        c.ring(x, y, r, 4, (210, 236, 255), alpha=190)
        c.circle(x - r * 0.36, y - r * 0.36, r * 0.22, WHITE, alpha=220)

    # Hoof prints trailing in from the left -- he got this far.
    for x, y, rot in ((258, 958, -18), (348, 928, -12), (438, 954, -20)):
        c.ellipse(x - 9, y, 10, 16, SNOW_SHADE, rot=rot, alpha=200)
        c.ellipse(x + 9, y, 10, 16, SNOW_SHADE, rot=rot, alpha=200)


def draw_foreground(c, rng):
    # Warm lantern light washing over the sleeper.
    c.poly([(932, 474), (636, 528), (668, 792)],
           (255, 214, 130), alpha=15)
    # Falling snow, near and far.
    for _ in range(260):
        x, y = rng.uniform(0, 1024), rng.uniform(0, 1024)
        r = rng.uniform(1.6, 4.6)
        c.circle(x, y, r, WHITE, alpha=rng.randint(110, 235))
    for _ in range(46):
        x, y = rng.uniform(0, 1024), rng.uniform(0, 980)
        c.circle(x, y, rng.uniform(5, 8.5), WHITE, alpha=150)
    # A light dusting of snow settled on his back and the sleigh rail.
    c.ellipse(404, 560, 60, 6, WHITE, rot=-7, alpha=170)
    c.ellipse(292, 600, 34, 7, WHITE, rot=-12, alpha=175)
    c.capsule(790, 548, 928, 556, 7, WHITE, alpha=200)
    # Soft vignette to settle the corners.
    for i in range(26):
        inset = i * 7
        a = 5
        c.poly([(0, inset), (1024, inset), (1024, inset + 7), (0, inset + 7)],
               (6, 12, 40), alpha=a)
        c.poly([(0, 1024 - inset - 7), (1024, 1024 - inset - 7),
                (1024, 1024 - inset), (0, 1024 - inset)], (6, 12, 40),
               alpha=a)
        c.poly([(inset, 0), (inset + 7, 0), (inset + 7, 1024), (inset, 1024)],
               (6, 12, 40), alpha=a)
        c.poly([(1024 - inset - 7, 0), (1024 - inset, 0),
                (1024 - inset, 1024), (1024 - inset - 7, 1024)],
               (6, 12, 40), alpha=a)


def render():
    rng = random.Random(20261220)
    c = Canvas()
    draw_background(c, rng)
    draw_sleigh(c)
    draw_reindeer(c)
    draw_props(c)
    draw_foreground(c, rng)
    return c.downscale()


def encode_png(rgb):
    raw = bytearray()
    stride = W * 3
    for y in range(H):
        raw.append(0)                       # filter: none
        raw += rgb[y * stride:(y + 1) * stride]

    def chunk(tag, data):
        body = tag + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + chunk(b"IEND", b""))


def main():
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
    os.makedirs(out_dir, exist_ok=True)
    # In the scorer's /output, clear only the contents, never the dir
    # itself. A custom output dir (local testing) is left untouched apart
    # from entry.png, so running in the source folder is safe.
    if os.path.abspath(out_dir) == "/output":
        for name in os.listdir(out_dir):
            path = os.path.join(out_dir, name)
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
    png = encode_png(render())
    out_path = os.path.join(out_dir, "entry.png")
    with open(out_path, "wb") as fh:
        fh.write(png)
    try:
        os.chmod(out_path, 0o644)
    except OSError:
        pass
    try:
        os.chmod(out_dir, 0o755)
    except OSError:
        pass


if __name__ == "__main__":
    main()
