#!/usr/bin/env python3
"""
ansi2png.py - render ANSI text (e.g. `tmux capture-pane -e -p`) to a PNG that looks like the
Linux VGA text console (16-colour VGA palette, bold = bright, 80x25 grid).

    ansi2png.py capture.ansi out.png [--cols 80] [--rows 25] [--scale 1]
"""
import argparse
import re

from PIL import Image, ImageDraw, ImageFont

VGA = [(0, 0, 0), (170, 0, 0), (0, 170, 0), (170, 85, 0), (0, 0, 170), (170, 0, 170), (0, 170, 170), (170, 170, 170),
       (85, 85, 85), (255, 85, 85), (85, 255, 85), (255, 255, 85), (85, 85, 255), (255, 85, 255), (85, 255, 255),
       (255, 255, 255)]
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"]
FONTS_B = ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf"]


def pick(paths, size):
    for p in paths:
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def c256(n):
    if n < 16:
        return n
    if n >= 232:
        v = 8 + (n - 232) * 10
        return (v, v, v)
    n -= 16
    return tuple(55 + 40 * x if x else 0 for x in (n // 36, (n // 6) % 6, n % 6))


def parse(text, cols, rows):
    grid = [[(" ", None, None, False, False)] * cols for _ in range(rows)]
    fg = bg = None
    bold = rev = False
    y = 0
    for line in text.split("\n")[:rows]:
        x = 0
        pos = 0
        for m in re.finditer(r"\x1b\[([0-9;:]*)m|([^\x1b])", line):
            if m.group(2) is not None:
                if x < cols:
                    grid[y][x] = (m.group(2), fg, bg, bold, rev)
                x += 1
                continue
            codes = [int(c) if c else 0 for c in re.split(r"[;:]", m.group(1))] or [0]
            i = 0
            while i < len(codes):
                c = codes[i]
                if c == 0:
                    fg = bg = None; bold = rev = False
                elif c == 1:
                    bold = True
                elif c == 22:
                    bold = False
                elif c == 7:
                    rev = True
                elif c == 27:
                    rev = False
                elif 30 <= c <= 37:
                    fg = c - 30
                elif 40 <= c <= 47:
                    bg = c - 40
                elif 90 <= c <= 97:
                    fg = c - 90 + 8
                elif 100 <= c <= 107:
                    bg = c - 100 + 8
                elif c == 39:
                    fg = None
                elif c == 49:
                    bg = None
                elif c in (38, 48) and i + 1 < len(codes):
                    if codes[i + 1] == 5 and i + 2 < len(codes):
                        v = c256(codes[i + 2]); i += 2
                    elif codes[i + 1] == 2 and i + 4 < len(codes):
                        v = tuple(codes[i + 2:i + 5]); i += 4
                    else:
                        v = None
                    if c == 38:
                        fg = v
                    else:
                        bg = v
                i += 1
        y += 1
    return grid


def render(text, out, cols=80, rows=25, scale=1.0):
    cw, ch = 10, 20
    font, fontb = pick(FONTS, 17), pick(FONTS_B, 17)
    img = Image.new("RGB", (cols * cw + 16, rows * ch + 16), (0, 0, 0))
    d = ImageDraw.Draw(img)
    grid = parse(text, cols, rows)
    for y, row in enumerate(grid):
        for x, (chr_, fg, bg, bold, rev) in enumerate(row):
            def col(v, default):
                if v is None:
                    return default
                if isinstance(v, int):
                    return VGA[v + 8] if (bold and v < 8 and False) else VGA[v]
                return v
            f = col(fg, VGA[7])
            if bold and isinstance(fg, int) and fg < 8:
                f = VGA[fg + 8]
            elif bold and fg is None:
                f = VGA[15]
            b = col(bg, VGA[0])
            if rev:
                f, b = b, f
            px, py = 8 + x * cw, 8 + y * ch
            if b != VGA[0]:
                d.rectangle([px, py, px + cw - 1, py + ch - 1], fill=b)
            if chr_ != " ":
                d.text((px, py), chr_, font=fontb if bold else font, fill=f)
    if scale != 1:
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    img.save(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--cols", type=int, default=80)
    ap.add_argument("--rows", type=int, default=25)
    ap.add_argument("--scale", type=float, default=1.0)
    a = ap.parse_args()
    render(open(a.src, encoding="utf-8").read(), a.out, a.cols, a.rows, a.scale)
