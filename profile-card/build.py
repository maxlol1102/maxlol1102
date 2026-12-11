"""Vẽ các box của trang hồ sơ GitHub thành ảnh SVG có hiệu ứng.

Chạy:   python profile-card/build.py
Cần:    Python 3.9+ và PyYAML (pip install pyyaml)

- Nội dung (chữ, màu, icon, link) nằm trong config.yml. Thường chỉ cần sửa file đó.
- Muốn đổi bố cục hay hiệu ứng thì sửa các hàm card_*() bên dưới. Mỗi hàm vẽ một box.
- Số commit 12 tháng lấy từ GitHub GraphQL: dùng biến môi trường GITHUB_TOKEN nếu có
  (GitHub Action tự có), nếu không thì gọi `gh api graphql` (GitHub CLI đã đăng nhập).
  Không lấy được thì box con rắn vẽ lưới trống, các box khác vẫn vẽ bình thường.

Ảnh được nhúng trong README bằng thẻ <img>, nên mọi thứ (icon, ảnh đại diện) phải nằm
ngay trong file SVG và chỉ dùng font có sẵn trên máy người xem.
"""

from __future__ import annotations

import base64
import datetime as dt
import html
import json
import math
import os
import random
import shutil
import subprocess
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
WIDTH = 800  # bề ngang mọi box lớn, bằng bề ngang khung README

SANS = "'Segoe UI', -apple-system, BlinkMacSystemFont, 'Helvetica Neue', Arial, sans-serif"
MONO = "'JetBrains Mono', 'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace"

# Tắt hiệu ứng CSS cho người bật "giảm chuyển động" trong hệ điều hành
REDUCED_MOTION = "@media (prefers-reduced-motion: reduce) { * { animation: none !important; } }"


# ─────────────────────────── tiện ích ───────────────────────────

def esc(text) -> str:
    return html.escape(str(text), quote=True)


def text_width(text: str, size: float, mono: bool = False, spacing: float = 0) -> float:
    """Ước lượng bề rộng chữ (px). Đủ chính xác để căn các viên thuốc và nút."""
    if mono:
        return len(text) * size * 0.6 + len(text) * spacing
    w = 0.0
    for ch in text:
        if ch in "il.,:;'|!I ":
            w += 0.3
        elif ch in "mwMW":
            w += 0.88
        elif ch.isupper():
            w += 0.66
        elif ch.isdigit():
            w += 0.56
        else:
            w += 0.54
    return w * size + len(text) * spacing


def data_uri(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def sniff_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data.lstrip()[:1] == b"<":
        return "image/svg+xml"
    return "image/png"


def svg_doc(width: int, height: int, title: str, body: str, style: str = "", defs: str = "") -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img">\n'
        f"<title>{esc(title)}</title>\n"
        f"<defs>{defs}</defs>\n"
        f"<style>{style}\n{REDUCED_MOTION}</style>\n"
        f"{body}\n</svg>\n"
    )


def orbs(colors: list[str], spots: list[tuple[int, int, int]], prefix: str) -> tuple[str, str, str]:
    """Các đốm sáng mờ trôi chậm (nền của box). Trả về (defs, style, body)."""
    defs, body = [], []
    for i, ((cx, cy, r), color) in enumerate(zip(spots, colors)):
        defs.append(
            f'<radialGradient id="{prefix}g{i}"><stop offset="0" stop-color="{color}" stop-opacity=".45"/>'
            f'<stop offset="1" stop-color="{color}" stop-opacity="0"/></radialGradient>'
        )
        body.append(f'<circle class="orb orb{i}" cx="{cx}" cy="{cy}" r="{r}" fill="url(#{prefix}g{i})"/>')
    style = """
    @keyframes drift1 { 0%,100% { transform: translate(0,0); opacity:.55 } 50% { transform: translate(22px,-16px); opacity:.85 } }
    @keyframes drift2 { 0%,100% { transform: translate(0,0); opacity:.45 } 50% { transform: translate(-20px,14px); opacity:.75 } }
    .orb0 { animation: drift1 10s ease-in-out infinite }
    .orb1 { animation: drift2 12s ease-in-out infinite }
    .orb2 { animation: drift1 9s ease-in-out infinite 2s }"""
    return "".join(defs), style, "".join(body)


# ─────────────────────────── dữ liệu ───────────────────────────

def load_config() -> dict:
    with open(ROOT / "config.yml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def asset(path: str) -> bytes:
    """Đọc ảnh theo đường dẫn tính từ thư mục gốc repo (vd. Images/avatar.jpg)."""
    for base in (ROOT.parent, ROOT):
        if (base / path).exists():
            return (base / path).read_bytes()
    raise FileNotFoundError(path)


def shrink_gif(data: bytes, box: tuple[int, int] | None = None) -> tuple[bytes, str]:
    """GIF động rất nặng: cắt đúng tỉ lệ khung (box = rộng, cao), thu nhỏ còn tối đa gấp đôi
    khung, rồi đổi sang WebP động. File nhẹ hơn khoảng 5-10 lần. Cần Pillow."""
    try:
        from io import BytesIO
        from PIL import Image, ImageSequence
    except ImportError:
        print("! Chưa có Pillow (pip install pillow): nhúng GIF nguyên bản, file sẽ nặng.")
        return data, "image/gif"
    im = Image.open(BytesIO(data))
    frames = [f.convert("RGB") for f in ImageSequence.Iterator(im)]
    if box:
        bw, bh = box
        w, h = frames[0].size
        if w / h > bw / bh:                     # ảnh rộng hơn khung: cắt bớt hai bên
            cw, ch = round(h * bw / bh), h
        else:                                   # ảnh cao hơn khung: cắt bớt trên dưới
            cw, ch = w, round(w * bh / bw)
        left, top = (w - cw) // 2, (h - ch) // 2
        scale = min(1.0, 1.4 * bw / cw)
        size = (max(1, round(cw * scale)), max(1, round(ch * scale)))
        frames = [f.crop((left, top, left + cw, top + ch)).resize(size, Image.LANCZOS) for f in frames]
    durations = []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        durations.append(im.info.get("duration", 70))
    buf = BytesIO()
    frames[0].save(buf, "WEBP", save_all=True, append_images=frames[1:], duration=durations,
                   loop=0, quality=60, method=6)
    return buf.getvalue(), "image/webp"


def load_avatar(cfg: dict) -> str:
    """Ảnh đại diện nhúng thẳng vào SVG (data URI)."""
    if cfg.get("avatar"):
        data = asset(cfg["avatar"])
    else:
        url = f"https://github.com/{cfg['username']}.png?size=260"
        with urllib.request.urlopen(url, timeout=30) as r:
            data = r.read()
    return data_uri(data, sniff_mime(data))


GRAPHQL_QUERY = """query($login: String!) { user(login: $login) { contributionsCollection {
  contributionCalendar { totalContributions weeks { contributionDays {
    date contributionCount contributionLevel } } } } } }"""

LEVELS = {"NONE": 0, "FIRST_QUARTILE": 1, "SECOND_QUARTILE": 2, "THIRD_QUARTILE": 3, "FOURTH_QUARTILE": 4}


def load_contributions(login: str) -> dict | None:
    """Lịch commit 12 tháng: {'total': n, 'weeks': [[{'count','level','date'}...]...]}."""
    raw = None
    token = os.environ.get("GITHUB_TOKEN")
    try:
        if token:
            req = urllib.request.Request(
                "https://api.github.com/graphql",
                data=json.dumps({"query": GRAPHQL_QUERY, "variables": {"login": login}}).encode(),
                headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = json.load(r)
        elif shutil.which("gh"):
            out = subprocess.run(
                ["gh", "api", "graphql", "-f", f"query={GRAPHQL_QUERY}", "-f", f"login={login}"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            ).stdout
            raw = json.loads(out)
        cal = raw["data"]["user"]["contributionsCollection"]["contributionCalendar"]
    except Exception as e:  # không có mạng / token: vẫn vẽ lưới trống
        print(f"! Không lấy được số commit ({e}). Box con rắn sẽ vẽ lưới trống.")
        return None
    weeks = [
        [{"date": d["date"], "count": d["contributionCount"], "level": LEVELS.get(d["contributionLevel"], 0)}
         for d in w["contributionDays"]]
        for w in cal["weeks"]
    ]
    return {"total": cal["totalContributions"], "weeks": weeks}


# ─────────────────────────── Box 0: giới thiệu (kiểu cửa sổ terminal) ───────────────────────────

def wrap_px(text: str, size: float, max_px: float) -> list[str]:
    """Ngắt dòng theo bề rộng chữ ước lượng (px)."""
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if cur and text_width(trial, size) > max_px:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    return lines + [cur] if cur else lines


RIPPLE_DEFS = """
<radialGradient id="wvh" cx=".5" cy=".5" r=".5">
  <stop offset="0" stop-color="#fff" stop-opacity="0"/><stop offset=".44" stop-color="#fff" stop-opacity="0"/>
  <stop offset=".53" stop-color="#fff" stop-opacity=".22"/><stop offset=".6" stop-color="#fff" stop-opacity=".02"/>
  <stop offset=".7" stop-color="#fff" stop-opacity=".5"/><stop offset=".78" stop-color="#fff" stop-opacity=".04"/>
  <stop offset=".9" stop-color="#fff" stop-opacity="1"/><stop offset="1" stop-color="#fff" stop-opacity="0"/>
</radialGradient>
<radialGradient id="bump" cx=".5" cy=".5" r=".5">
  <stop offset="0" stop-color="#fff" stop-opacity="1"/><stop offset=".6" stop-color="#fff" stop-opacity=".45"/>
  <stop offset="1" stop-color="#fff" stop-opacity="0"/>
</radialGradient>
<filter id="lake" filterUnits="userSpaceOnUse" x="-62" y="-62" width="124" height="124" color-interpolation-filters="sRGB">
  <feTurbulence type="fractalNoise" baseFrequency=".05" numOctaves="2" seed="9" result="n"/>
  <feDisplacementMap in="SourceAlpha" in2="n" scale="3.5" xChannelSelector="R" yChannelSelector="G" result="wob"/>
  <feGaussianBlur in="wob" stdDeviation="1.1" result="h"/>
  <feMorphology in="h" operator="dilate" radius="2" result="hm"/>
  <feSpecularLighting in="h" surfaceScale="7" specularConstant="2.1" specularExponent="16" lighting-color="#e4f5ff" result="s">
    <feDistantLight azimuth="235" elevation="30"/></feSpecularLighting>
  <feComposite in="s" in2="hm" operator="in" result="hi"/>
  <feSpecularLighting in="h" surfaceScale="7" specularConstant=".9" specularExponent="8" lighting-color="#5fa8ff" result="s2">
    <feDistantLight azimuth="20" elevation="34"/></feSpecularLighting>
  <feComposite in="s2" in2="hm" operator="in" result="rim"/>
  <feDiffuseLighting in="h" surfaceScale="7" diffuseConstant="1" lighting-color="#fff" result="df">
    <feDistantLight azimuth="55" elevation="30"/></feDiffuseLighting>
  <feColorMatrix in="df" values="0 0 0 0 0  0 0 0 0 .02  0 0 0 0 .05  2.2 0 0 0 -1.1" result="sh0"/>
  <feComposite in="sh0" in2="hm" operator="in" result="sh"/>
  <feMerge><feMergeNode in="sh"/><feMergeNode in="rim"/><feMergeNode in="hi"/></feMerge>
</filter>"""


def ripple_layer(boxes: list[tuple[float, float, float, float]], H: int, seed: str) -> tuple[str, str, str]:
    """Giọt nước rơi ngẫu nhiên xuống "mặt hồ" ở chỗ không có chữ (kiểu jquery.ripples, không cần chuột).

    Sóng là bản đồ độ cao (alpha) được chiếu sáng bằng feSpecularLighting/feDiffuseLighting nên có khối.
    Có vài "nguồn giọt", mỗi nguồn có chu kỳ là số nguyên tố khác nhau; mỗi lần rơi nguồn đó nhảy sang
    một chỗ trống khác (cỡ, độ mạnh, hướng bắn khác nhau, thỉnh thoảng có giọt thứ hai rơi kèm).
    boxes: khung (x, y, w, h) của chữ và nút, sóng luôn cách chúng ít nhất MARGIN px.
    Chỉ dùng CSS animation + filter tĩnh vì README nhúng SVG bằng <img> (không chạy JS).
    Trả về (defs, style, body)."""
    rnd = random.Random(seed)
    R0, GROW, MARGIN = 40, 3.8, 16
    EASE = "cubic-bezier(.16,.62,.3,1)"
    PERIODS, SLOTS = [23, 29, 31, 37, 41, 47], [7, 6, 5, 6, 5, 4]   # trung bình ~5,5 giây một giọt
    D = R0 * 0.62  # quãng bay của giọt bắn

    def free(cx, cy, r):
        if cy - r < 40 or cx - r < 6 or cx + r > WIDTH - 6 or cy + r > H + 4:
            return False
        return all(math.hypot(max(x - cx, 0, cx - x - w), max(y - cy, 0, cy - y - h)) >= r + MARGIN
                   for x, y, w, h in boxes)

    def pick(used):
        for _ in range(20000):
            r = rnd.uniform(16, 40)
            cx, cy = rnd.uniform(0, WIDTH), rnd.uniform(36, H)
            if free(cx, cy, r) and all(math.hypot(cx - a, cy - b) > 30 for a, b, _ in used):
                return round(cx, 1), round(cy, 1), round(r, 1)
        return None

    def kf(name, T, pts):
        out = []
        for i, (t, decl, ease) in enumerate(pts):
            pct = f"{t / T * 100:.3f}%" + (",100%" if i == len(pts) - 1 else "")
            out.append(f"{pct} {{ {decl};{f' animation-timing-function: {ease};' if ease else ''} }}")
        return f"@keyframes {name} {{ {' '.join(out)} }}"

    def steps(name, values):  # giữ mỗi giá trị trọn một lần rơi rồi nhảy sang giá trị kế
        n = len(values)
        return (f"@keyframes {name} {{ " + " ".join(f"{k / n * 100:.4f}% {{ {v} }}" for k, v in enumerate(values))
                + f" 100% {{ {values[-1]} }} }}")

    def drop_css(tag, T):
        return [
            kf(f"gr{tag}", T, [(0, "transform: scale(.06)", EASE), (GROW, "transform: scale(1)", None)]),
            kf(f"fd{tag}", T, [(0, "opacity: 0", None), (0.15, "opacity: 1", "ease-in-out"), (GROW, "opacity: 0", None)]),
            kf(f"hit{tag}", T, [(0, "transform: scale(.3); opacity: 0", None), (0.08, "transform: scale(1); opacity: 1", "ease-out"),
                                (0.45, "transform: scale(1.4); opacity: 0", None)]),
            kf(f"reb{tag}", T, [(0, "transform: scale(.2); opacity: 0", None), (0.5, "transform: scale(.2); opacity: 0", "ease-out"),
                                (0.68, "transform: scale(1); opacity: 1", "ease-in"), (1.0, "transform: scale(.3); opacity: 0", None)]),
            kf(f"dr{tag}", T, [(0, "transform: translateX(0) scale(.6); opacity: 0", None),
                               (0.06, "transform: translateX(1px) scale(1); opacity: 1", "cubic-bezier(.25,.7,.45,1)"),
                               (0.6, f"transform: translateX({D:.1f}px) scale(.75); opacity: 1", None),
                               (0.66, f"transform: translateX({D:.1f}px) scale(.3); opacity: 0", None)]),
            kf(f"lr{tag}", T, [(0, "transform: scale(.1); opacity: 0", None), (0.6, "transform: scale(.1); opacity: 0", None),
                               (0.66, "transform: scale(.3); opacity: .9", EASE), (1.7, "transform: scale(1); opacity: 0", None)]),
        ] + [f".{nm}{tag} {{ animation: {nm}{tag} {T}s linear infinite }}" for nm in ("gr", "fd", "hit", "reb", "dr", "lr")]

    def drop_svg(tag, delay, packets, n_drops, r_hit):
        g = [f'<circle class="c hit{tag}" r="{r_hit:.1f}" fill="url(#bump)" style="animation-delay:{delay:.2f}s"/>',
             f'<circle class="c reb{tag}" r="{r_hit * 0.6:.1f}" fill="url(#bump)" style="animation-delay:{delay:.2f}s"/>']
        for sc, lag, amp in packets:  # chuỗi gợn chính + chuỗi gợn phụ yếu hơn
            dl = f"{delay + lag:.2f}s"
            g.append(f'<g opacity="{amp}"><g class="f fd{tag}" style="animation-delay:{dl}"><circle class="w gr{tag}" '
                     f'r="{R0 * sc:.1f}" fill="url(#wvh)" style="animation-delay:{dl}"/></g></g>')
        base = rnd.uniform(0, 360)
        for j in range(n_drops):  # giọt bắn ra rồi rơi lại tạo gợn nhỏ
            ang = base + j * 360 / n_drops + rnd.uniform(-28, 28)
            dl = f"{delay + rnd.uniform(0, 0.07):.2f}s"
            g.append(f'<g transform="rotate({ang:.0f}) scale({rnd.uniform(0.65, 1.08):.2f})">'
                     f'<circle class="c dr{tag}" r="{rnd.uniform(1.8, 2.7):.1f}" fill="url(#bump)" style="animation-delay:{dl}"/>'
                     f'<circle class="c lr{tag}" cx="{D:.1f}" r="{rnd.uniform(4, 6.5):.1f}" fill="none" stroke="#fff" '
                     f'stroke-width="1.6" vector-effect="non-scaling-stroke" style="animation-delay:{dl}"/></g>')
        return "".join(g)

    css, body = [], []
    for i, (T, n) in enumerate(zip(PERIODS, SLOTS)):
        d = round(0.6 + rnd.uniform(0, 14), 2)
        spots = []
        for _ in range(n):
            s = pick(spots)
            if s:
                spots.append(s)
        if not spots:
            continue
        poss, rots, amps, twins = [], [], [], []
        for cx, cy, r in spots:
            poss.append(f"transform: translate({cx}px,{cy}px) scale({r / R0:.3f})")
            rots.append(f"transform: rotate({rnd.uniform(0, 360):.0f}deg)")
            amps.append(f"opacity: {rnd.uniform(0.6, 1):.2f}")
            twins.append(f"opacity: {rnd.choice([0, 0, 0, 0.7, 0.9]):.2f}")
        css += [steps(f"pos{i}", poss), steps(f"rot{i}", rots), steps(f"amp{i}", amps), steps(f"tw{i}", twins)]
        css += [f".{nm}{i} {{ animation: {nm}{i} {T * len(spots)}s step-end infinite; animation-delay: {d}s }}"
                for nm in ("pos", "rot", "amp", "tw")]
        twin_lag = rnd.uniform(0.35, 0.9)
        css += drop_css(f"{i}", T) + drop_css(f"{i}b", T)
        a = rnd.uniform(0, 2 * math.pi)
        ox, oy = R0 * 0.5 * math.cos(a), R0 * 0.5 * math.sin(a)
        body.append(
            f'<g class="pos{i}"><g filter="url(#lake)"><rect x="-62" y="-62" width="124" height="124" fill="none"/>'
            f'<g class="rot{i}"><g class="amp{i}">'
            + drop_svg(f"{i}", d, [(1.0, 0.0, 1.0), (0.8, 0.55, 0.55)], 5, 8)
            + f'</g><g class="tw{i}"><g transform="translate({ox:.1f},{oy:.1f}) scale(.42)">'
            + drop_svg(f"{i}b", d + twin_lag, [(1.0, 0.0, 1.0)], 3, 9)
            + "</g></g></g></g></g>")
    if not body:
        return "", "", ""
    style = ("\n    .c, .w { transform-box: fill-box; transform-origin: center }\n    .c, .f { opacity: 0 }\n    "
             + "\n    ".join(css))
    layer = ('<!-- ripple:start -->\n<g class="ripples" clip-path="url(#box)">' + "".join(body)
             + "</g>\n<!-- ripple:end -->\n")
    return RIPPLE_DEFS, style, layer


def card_intro(cfg: dict, today: dt.date | None = None) -> str:
    c, it = cfg["colors"], cfg["intro"]
    boxes = []  # khung chữ/nút (x, y, w, h), để gợn nước tránh ra
    X, TEXT_X, MAX_PX = 32, 66, WIDTH - 66 - 40
    y = 104  # dòng chào ở y=78, dòng phụ ở y=104

    rows, n = [], 0
    y += 50
    for item in it["bio"]:
        lines = wrap_px(item["text"], 16, MAX_PX)
        delay = 1.6 + n * 0.25
        rows.append(f'<g class="row" style="animation-delay:{delay:.2f}s">'
                    f'<text x="{X + 2}" y="{y}" font-size="17">{esc(item["icon"])}</text>'
                    + "".join(f'<text x="{TEXT_X}" y="{y + i * 24}" font-size="16" fill="{c["text"]}" fill-opacity=".88">{esc(l)}</text>'
                              for i, l in enumerate(lines))
                    + "</g>")
        boxes.append((X + 2, y - 18, 23, 22))
        boxes += [(TEXT_X, y + i * 24 - 17, text_width(l, 16) * 1.08, 21) for i, l in enumerate(lines)]
        y += 24 * len(lines) + 14
        n += 1
    H = y + 18

    greet = it["greeting"]
    greet_w = text_width(greet, 30) * 0.97
    status = it.get("status", "")
    status_w = text_width(status, 11.5, mono=True) + 34
    o_defs, o_style, o_body = orbs(c["orbs"], [(90, H - 20, 170), (WIDTH - 120, 40, 170), (WIDTH - 60, H - 30, 140)], "i")
    title_w = text_width(it.get("window_title", "~/about.md"), 11.5, mono=True)
    boxes += [(WIDTH / 2 - title_w / 2, 11, title_w, 14), (WIDTH - 20 - status_w, 6, status_w, 24),
              (X, 48, greet_w, 40), (X + greet_w + 8, 50, 38, 37),
              (X, 96, text_width(it["subtitle"], 13, mono=True), 15)]
    r_defs = r_style = r_body = ""
    if it.get("ripple", True):  # gợn nước; đổi chỗ rơi mỗi ngày
        r_defs, r_style, r_body = ripple_layer(boxes, H, f"ripple-{today or dt.date.today()}")
    defs = o_defs + f'<clipPath id="box"><rect width="{WIDTH}" height="{H}" rx="16"/></clipPath>' + r_defs
    style = o_style + r_style + """
    text { font-family: %s }
    .mono { font-family: %s }
    @keyframes type { from { clip-path: inset(0 100%% 0 0) } to { clip-path: inset(0 0 0 0) } }
    .typed { animation: type 1.2s steps(%d) .3s both }
    @keyframes blink { 50%% { opacity: 0 } }
    .cursor { animation: blink 1s steps(1) infinite }
    @keyframes wave { 0%%,60%%,100%% { transform: rotate(0) } 10%%,30%% { transform: rotate(14deg) } 20%%,40%% { transform: rotate(-8deg) } }
    .wave { transform-box: fill-box; transform-origin: 70%% 80%%; animation: wave 2.5s ease-in-out infinite 1.5s }
    @keyframes rise { from { opacity: 0; transform: translateY(6px) } to { opacity: 1; transform: none } }
    .row, .sub { opacity: 0; animation: rise .6s ease-out forwards }
    @keyframes pulse { 0%%,100%% { opacity: 1 } 50%% { opacity: .35 } }
    .live { animation: pulse 1.6s ease-in-out infinite }""" % (SANS, MONO, len(greet))

    body = f"""
<rect width="{WIDTH}" height="{H}" rx="16" fill="{c['card']}"/>
<g clip-path="url(#box)">{o_body}</g>
{r_body}<rect x=".5" y=".5" width="{WIDTH - 1}" height="{H - 1}" rx="16" fill="none" stroke="{c['card_border']}"/>
<line x1="0" y1="36" x2="{WIDTH}" y2="36" stroke="{c['card_border']}"/>
<circle cx="22" cy="18" r="5.5" fill="#ff5f57"/><circle cx="40" cy="18" r="5.5" fill="#febc2e"/><circle cx="58" cy="18" r="5.5" fill="#28c840"/>
<text class="mono" x="{WIDTH / 2}" y="22" text-anchor="middle" font-size="11.5" fill="{c['muted']}">{esc(it.get('window_title', '~/about.md'))}</text>
<g transform="translate({WIDTH - 20 - status_w},8)">
  <rect width="{status_w}" height="20" rx="10" fill="{c['accent']}" fill-opacity=".12" stroke="{c['accent']}" stroke-opacity=".4"/>
  <circle class="live" cx="12" cy="10" r="3.5" fill="{c['accent']}"/>
  <text class="mono" x="22" y="14" font-size="11.5" fill="{c['accent']}">{esc(status)}</text>
</g>
<text class="typed" x="{X}" y="80" font-size="30" font-weight="700" fill="#ffffff">{esc(greet)}</text>
<text class="wave" x="{X + greet_w + 8}" y="80" font-size="28">👋</text>
<text class="mono sub" style="animation-delay:1.2s" x="{X}" y="108" font-size="13" fill="{c['muted']}">{esc(it['subtitle'])}</text>
<line x1="{X}" y1="126" x2="{WIDTH - X}" y2="126" stroke="#ffffff" stroke-opacity=".07"/>
{''.join(rows)}"""
    return svg_doc(WIDTH, H, f"{greet} {it['subtitle']}", body, style, defs)


# ─────────────────────────── Box 1: ảnh đại diện + tech stack ───────────────────────────

def card_header(cfg: dict, avatar: str) -> str:
    c = cfg["colors"]
    AW = cfg.get("avatar_width", 260)          # bề rộng thẻ ảnh đại diện
    H = cfg.get("header_height", 260)          # chiều cao cả box
    px, pw = AW + 16, WIDTH - AW - 16          # khung tech stack bên phải

    # Xếp các viên thuốc thành hàng, mỗi hàng tối đa 450px, căn giữa
    pills, row, row_w, rows = [], [], 0.0, []
    for t in cfg["tech"]:
        w = 10 + 16 + 6 + text_width(t["label"], 12) + 12
        if row and row_w + 8 + w > 450:
            rows.append((row, row_w))
            row, row_w = [], 0.0
        row_w += (8 if row else 0) + w
        row.append((t, w))
    if row:
        rows.append((row, row_w))

    icon_cache: dict[str, str] = {}
    def icon(name: str) -> str:
        if name not in icon_cache:
            icon_cache[name] = data_uri((ROOT / "icons" / f"{name}.svg").read_bytes(), "image/svg+xml")
        return icon_cache[name]

    block_h = len(rows) * 28 + (len(rows) - 1) * 8
    y = 70 + (H - 70 - 20 - block_h) / 2
    n = 0
    for r, rw in rows:
        x = px + (pw - rw) / 2
        for t, w in r:
            inv = ' filter="url(#invert)"' if t.get("invert") else ""
            pills.append(
                f'<g transform="translate({x:.1f},{y:.1f})"><g class="pill" style="animation-delay:{n * 0.06:.2f}s">'
                f'<rect width="{w:.1f}" height="28" rx="14" fill="#ffffff" fill-opacity=".045" stroke="#ffffff" stroke-opacity=".09"/>'
                f'<image x="10" y="6" width="16" height="16" href="{icon(t["icon"])}"{inv}/>'
                f'<text x="32" y="18.5" font-size="12" fill="{c["text"]}" fill-opacity=".85">{esc(t["label"])}</text>'
                f"</g></g>"
            )
            x += w + 8
            n += 1
        y += 36

    o_defs, o_style, o_body = orbs(c["orbs"], [(px + 110, 210, 150), (px + pw - 40, 30, 140), (px + pw - 30, 220, 120)], "h")
    defs = (
        o_defs
        + f'<clipPath id="avclip"><rect width="{AW}" height="{H}" rx="14"/></clipPath>'
        + f'<clipPath id="panel"><rect x="{px}" width="{pw}" height="{H}" rx="20"/></clipPath>'
        + '<linearGradient id="shade" x1="0" y1="0" x2="0" y2="1"><stop offset=".5" stop-color="#08080d" stop-opacity="0"/>'
          '<stop offset="1" stop-color="#08080d" stop-opacity=".92"/></linearGradient>'
        + '<linearGradient id="shine" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#fff" stop-opacity="0"/>'
          '<stop offset=".5" stop-color="#fff" stop-opacity=".22"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>'
        + '<filter id="invert"><feColorMatrix type="matrix" values="-1 0 0 0 1 0 -1 0 0 1 0 0 -1 0 1 0 0 0 1 0"/></filter>'
    )
    style = o_style + """
    text { font-family: %s }
    @keyframes rise { from { opacity:0; transform: translateY(6px) } to { opacity:1; transform: none } }
    .pill { opacity:0; animation: rise .5s ease-out forwards }
    @keyframes sweep { 0%% { transform: translateX(-220px) skewX(-20deg) } 60%%,100%% { transform: translateX(520px) skewX(-20deg) } }
    .shine { animation: sweep 6s ease-in-out infinite 1s }""" % SANS

    body = f"""
<g clip-path="url(#avclip)">
  <rect width="{AW}" height="{H}" fill="{c['card']}"/>
  <image width="{AW}" height="{H}" preserveAspectRatio="{cfg.get('avatar_position', 'xMidYMid')} slice" href="{avatar}"/>
  <rect width="{AW}" height="{H}" fill="url(#shade)"/>
  <rect class="shine" x="0" y="-20" width="90" height="{H + 40}" fill="url(#shine)"/>
</g>
<text x="16" y="{H - 38}" font-size="17" font-weight="700" fill="#fff">{esc(cfg['name'])}</text>
<text x="16" y="{H - 20}" font-size="11" font-weight="600" fill="#fff" fill-opacity=".6">@{esc(cfg['username'])}</text>
<rect x="{px}" width="{pw}" height="{H}" rx="20" fill="{c['card']}"/>
<g clip-path="url(#panel)">{o_body}</g>
<rect x="{px + .5}" y=".5" width="{pw - 1}" height="{H - 1}" rx="20" fill="none" stroke="{c['card_border']}"/>
<text x="{px + pw / 2}" y="46" text-anchor="middle" font-size="11" font-weight="600" letter-spacing="4" fill="{c['muted']}">{esc(cfg['tech_title'])}</text>
{''.join(pills)}"""
    return svg_doc(WIDTH, H, f"{cfg['name']}: tech stack", body, style, defs)


# ─────────────────────────── Box 2: khẩu hiệu ───────────────────────────

ICONS = {  # icon nét 24x24 cho 2 thẻ nhỏ bên phải
    "target": '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/>',
    "star": '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
    "bolt": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    "heart": '<path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/>',
}


def card_showcase(cfg: dict) -> str:
    c, s = cfg["colors"], cfg["showcase"]
    H, LW = 220, 564  # chiều cao, bề rộng box trái
    o_defs, o_style, o_body = orbs(
        [c["orbs"][0], c["orbs"][1], "#8a6cff"], [(40, 200, 150), (330, 30, 150), (290, 230, 120)], "s")
    defs = o_defs + f'<clipPath id="left"><rect width="{LW}" height="{H}" rx="14"/></clipPath>'
    # Ảnh nền (tùy chọn): GIF/WebP động vẫn chạy được. Lớp phủ tối bên trái giúp chữ dễ đọc.
    def background(path: str, w: float, h: float) -> str:
        data = asset(path)
        mime = sniff_mime(data)
        if mime == "image/gif":
            data, mime = shrink_gif(data, (round(w), round(h)))
        return data_uri(data, mime)

    bg = ""
    if s.get("background"):
        bg = (f'<image width="{LW}" height="{H}" preserveAspectRatio="{s.get("background_position", "xMidYMid")} slice" '
              f'href="{background(s["background"], LW, H)}"/><rect width="{LW}" height="{H}" fill="url(#fade)"/>')
        o_body = ""  # có ảnh nền thì bỏ các đốm sáng
        dim = s.get("background_dim", 0.85)
        defs += (f'<linearGradient id="fade" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="{c["card"]}" stop-opacity="{dim}"/>'
                 f'<stop offset=".55" stop-color="{c["card"]}" stop-opacity="{dim * .45:.2f}"/><stop offset="1" stop-color="{c["card"]}" stop-opacity=".1"/></linearGradient>')

    prompt = f"> {s['prompt']}"
    cursor_x = 28 + text_width(prompt, 12, mono=True) + 4
    titles = "".join(
        f'<text x="28" y="{104 + i * 30}" font-size="24" font-weight="700" fill="#fff">{esc(line)}</text>'
        for i, line in enumerate(s["title"])
    )
    y_prompt = 104 + len(s["title"]) * 30 + 14

    cards = []
    ch = (H - 16) / 2
    for i, card in enumerate(s["cards"][:2]):
        y = i * (ch + 16)
        cx = LW + 16 + (WIDTH - LW - 16) / 2
        cw = WIDTH - LW - 16
        text_fill = c["muted"]
        if card.get("background"):  # ảnh nền của thẻ nhỏ, phủ tối để chữ và icon nổi lên
            defs += f'<clipPath id="card{i}"><rect x="{LW + 16}" y="{y}" width="{cw}" height="{ch}" rx="14"/></clipPath>'
            cards.append(
                f'<g clip-path="url(#card{i})"><image x="{LW + 16}" y="{y}" width="{cw}" height="{ch}" preserveAspectRatio="xMidYMid slice" '
                f'href="{background(card["background"], cw, ch)}"/>'
                f'<rect x="{LW + 16}" y="{y}" width="{cw}" height="{ch}" fill="{c["card"]}" fill-opacity="{card.get("dim", 0.5)}"/></g>')
            text_fill = "#ffffff"
        cards.append(
            f'<rect x="{LW + 16.5}" y="{y + .5}" width="{WIDTH - LW - 17}" height="{ch - 1}" rx="14" fill="{"none" if card.get("background") else c["card"]}" stroke="{c["card_border"]}"/>'
            f'<g transform="translate({cx - 14},{y + 24}) scale(1.17)"><g class="pulse" style="animation-delay:{i * 1.2}s" '
            f'fill="none" stroke="#fff" stroke-width="1.8" stroke-linejoin="round">{ICONS.get(card["icon"], ICONS["star"])}</g></g>'
            f'<text x="{cx}" y="{y + 76}" text-anchor="middle" font-size="11" font-weight="700" letter-spacing="2.5" fill="{text_fill}">{esc(card["text"])}</text>'
        )

    style = o_style + """
    text { font-family: %s }
    .mono { font-family: %s }
    @keyframes spin { to { transform: rotate(360deg) } }
    .ring { transform-origin: 170px 110px; animation: spin 40s linear infinite }
    @keyframes blink { 50%% { opacity: 0 } }
    .cursor { animation: blink 1s steps(1) infinite }
    @keyframes pulse { 0%%,100%% { transform: scale(1) } 50%% { transform: scale(1.12) } }
    .pulse { transform-box: fill-box; transform-origin: center; animation: pulse 2.4s ease-in-out infinite }
    @keyframes type { from { clip-path: inset(0 100%% 0 0) } to { clip-path: inset(0 0 0 0) } }
    .typed { animation: type 1.6s steps(%d) .4s both }""" % (SANS, MONO, len(prompt))

    body = f"""
<rect width="{LW}" height="{H}" rx="14" fill="{c['card']}"/>
<g clip-path="url(#left)">
  {bg}{o_body}
  <g fill="none" stroke="#fff" stroke-opacity=".08">
    <circle cx="170" cy="110" r="45"/><circle cx="170" cy="110" r="90"/>
    <circle class="ring" cx="170" cy="110" r="135" stroke-dasharray="4 10" stroke-opacity=".14"/>
  </g>
</g>
<text class="mono" x="28" y="62" font-size="11" letter-spacing="3" fill="{c['muted']}">{esc(s['tag'])}</text>
{titles}
<text class="mono typed" x="28" y="{y_prompt}" font-size="12" fill="{c['muted']}">{esc(prompt)}</text>
<rect class="cursor" x="{cursor_x:.1f}" y="{y_prompt - 11}" width="7" height="14" fill="{c['accent']}"/>
{''.join(cards)}"""
    return svg_doc(WIDTH, H, " ".join(s["title"]), body, style, defs)


# ─────────────────────────── Box 3: nút mạng xã hội (mỗi nút 1 file) ───────────────────────────

def social_badge(item: dict, c: dict) -> str:
    raw = (ROOT / "icons" / "social" / f"{item['icon']}.svg").read_text(encoding="utf-8")
    view = raw.split('viewBox="', 1)[1].split('"', 1)[0]
    inner = raw.split(">", 1)[1].rsplit("</svg>", 1)[0]
    inner = inner.split("</title>", 1)[-1]  # bỏ thẻ <title> có sẵn trong icon
    label = item["label"]
    w = round(16 + 16 + 8 + text_width(label, 12.5) * 1.06 + 18)  # chữ đậm nên rộng hơn chút
    color = item["color"]
    defs = (
        f'<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{color}" stop-opacity=".28"/>'
        f'<stop offset=".6" stop-color="#0d1117"/></linearGradient>'
        f'<linearGradient id="edge" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="{color}"/>'
        f'<stop offset=".5" stop-color="{color}" stop-opacity=".15"/><stop offset="1" stop-color="{color}"/></linearGradient>'
    )
    style = """
    text { font-family: %s }
    @keyframes glow { 0%%,100%% { stroke-opacity: .45 } 50%% { stroke-opacity: 1 } }
    .edge { animation: glow 3s ease-in-out infinite }""" % SANS
    body = f"""
<rect x="1" y="1" width="{w - 2}" height="38" rx="19" fill="url(#bg)"/>
<rect class="edge" x="1" y="1" width="{w - 2}" height="38" rx="19" fill="none" stroke="url(#edge)" stroke-width="1.5"/>
<svg x="16" y="12" width="16" height="16" viewBox="{view}" fill="{color}">{inner}</svg>
<text x="40" y="24.5" font-size="12.5" font-weight="700" fill="#fff">{esc(label)}</text>"""
    return svg_doc(w, 40, label, body, style, defs)


# ─────────────────────────── Box 4: Trái Đất dạng lưới, tự xoay ───────────────────────────
#
# Bờ biển lấy từ data/land.json (Natural Earth, 1:110m). Mỗi khung hình chiếu quả cầu theo
# kinh độ khác nhau (phép chiếu trực giao), rồi SVG đổi lần lượt các khung hình nên trông như xoay.

def _project(lon, lat, lon0, lat0, R, cx, cy):
    """Chiếu (kinh độ, vĩ độ) lên mặt phẳng. Trả về (x, y, nhìn_thấy)."""
    lam, phi = math.radians(lon - lon0), math.radians(lat)
    p0 = math.radians(lat0)
    cos_c = math.sin(p0) * math.sin(phi) + math.cos(p0) * math.cos(phi) * math.cos(lam)
    x = R * math.cos(phi) * math.sin(lam)
    y = R * (math.cos(p0) * math.sin(phi) - math.sin(p0) * math.cos(phi) * math.cos(lam))
    return cx + x, cy - y, cos_c >= 0


def _lines_to_path(lines, lon0, lat0, R, cx, cy, tol):
    """Chiếu các đường (kinh/vĩ tuyến, bờ biển), bỏ phần khuất sau quả cầu, bỏ bớt điểm sát nhau."""
    out = []
    for line in lines:
        seg, last = [], None
        for lon, lat in line:
            x, y, vis = _project(lon, lat, lon0, lat0, R, cx, cy)
            if not vis:
                if len(seg) > 1:
                    out.append(seg)
                seg, last = [], None
                continue
            if last is None or abs(x - last[0]) + abs(y - last[1]) >= tol:
                seg.append((x, y))
                last = (x, y)
        if len(seg) > 1:
            out.append(seg)
    # Ghi gọn: số nguyên, điểm sau tính tương đối so với điểm trước (file nhẹ hơn nhiều)
    parts = []
    for s in out:
        pts = [(round(x), round(y)) for x, y in s]
        d = [f"M{pts[0][0]} {pts[0][1]}l"]
        d += [f"{bx - ax} {by - ay}" for (ax, ay), (bx, by) in zip(pts, pts[1:]) if (ax, ay) != (bx, by)]
        parts.append(d[0] + " ".join(d[1:]) if len(d) > 1 else "")
    return "".join(parts) or "M0 0"


def _simplify(rings, min_deg):
    """Bỏ điểm bờ biển cách điểm trước dưới min_deg độ (tính trên kinh/vĩ độ), bỏ đảo quá nhỏ."""
    out = []
    for ring in rings:
        kept = [ring[0]]
        for lon, lat in ring[1:]:
            if abs(lon - kept[-1][0]) + abs(lat - kept[-1][1]) >= min_deg:
                kept.append((lon, lat))
        if len(kept) >= 4:
            out.append(kept)
    return out


def _fixed_path(lines, lon0, lat0, R, cx, cy):
    """Như _lines_to_path nhưng giữ ĐÚNG số điểm ở mọi khung hình: điểm khuất phía sau được
    kéo ra mép quả cầu (nằm dưới vành ngoài nên không thấy). Nhờ số điểm không đổi, trình duyệt
    tự nội suy giữa các khung hình, quả cầu xoay liên tục thay vì nhảy từng bước."""
    parts = []
    for line in lines:
        pts = []
        for lon, lat in line:
            x, y, vis = _project(lon, lat, lon0, lat0, R, cx, cy)
            if not vis:
                dx, dy = x - cx, y - cy
                k = R / (math.hypot(dx, dy) or 1)
                x, y = cx + dx * k, cy + dy * k
            pts.append((round(x), round(y)))
        parts.append(f"M{pts[0][0]} {pts[0][1]}l" + " ".join(
            f"{bx - ax} {by - ay}" for (ax, ay), (bx, by) in zip(pts, pts[1:])))
    return "".join(parts)


def _graticule(step=30):
    lines = [[(lon, lat) for lat in range(-90, 91, 5)] for lon in range(-180, 180, step)]
    lines += [[(lon, lat) for lon in range(-180, 181, 5)] for lat in range(-60, 61, step)]
    return lines


def globe_svg(cfg: dict, size: int, big: bool) -> str:
    """Quả địa cầu. big=False: box 280x280 trong README. big=True: bản to mở ra khi bấm vào."""
    c, g = cfg["colors"], cfg["globe"]
    col = g["color"]
    land = json.loads((ROOT / "data" / "land.json").read_text(encoding="utf-8"))["rings"]
    R = size * (0.3 if big else 0.26)
    cx, cy = size / 2, size * (0.5 if big else 0.45)
    lat0 = g.get("tilt", 15)                       # nghiêng để thấy rõ bán cầu Bắc
    frames = g.get("frames_big", 90) if big else g.get("frames", 60)
    T = g.get("seconds_per_turn", 18)              # số giây cho một vòng
    tol = 2.6 if big else 2.4                      # bỏ điểm cách nhau dưới bấy nhiêu px
    home_lon, home_lat = g.get("home", [106, 16])  # chấm nhấp nháy (mặc định: Việt Nam)

    land = _simplify(land, g.get("detail_deg", 1.6))   # nhỏ hơn = bờ biển chi tiết hơn, file nặng hơn
    meridians = [[(lon, lat) for lat in range(-90, 91, 10)] for lon in range(-180, 180, 30)]
    parallels = _graticule()[len(range(-180, 180, 30)):]  # vĩ tuyến không đổi khi xoay

    grid_d, land_d, hx, hy, hv = [], [], [], [], []
    for i in range(frames + 1):  # thêm khung cuối = khung đầu để vòng lặp nối liền
        lon0 = home_lon - 180 + 360 * i / frames  # bắt đầu từ phía sau, xoay về Việt Nam
        grid_d.append(_fixed_path(meridians, lon0, lat0, R, cx, cy))
        land_d.append(_fixed_path(land, lon0, lat0, R, cx, cy))
        x, y, vis = _project(home_lon, home_lat, lon0, lat0, R, cx, cy)
        hx.append(f"{x:.1f}"); hy.append(f"{y:.1f}"); hv.append("1" if vis else "0")
    para_d = _lines_to_path(parallels, home_lon, lat0, R, cx, cy, tol * 2)

    def anim(attr, values, mode="linear"):
        return (f'<animate attributeName="{attr}" values="{";".join(values)}" dur="{T}s" '
                f'calcMode="{mode}" repeatCount="indefinite"/>')

    defs = (
        f'<linearGradient id="gbg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#161b22"/><stop offset="1" stop-color="#0d1117"/></linearGradient>'
        f'<radialGradient id="halo"><stop offset=".72" stop-color="{col}" stop-opacity="0"/><stop offset=".86" stop-color="{col}" stop-opacity=".18"/>'
        f'<stop offset="1" stop-color="{col}" stop-opacity="0"/></radialGradient>'
        f'<radialGradient id="core" cx=".38" cy=".35"><stop offset="0" stop-color="{col}" stop-opacity=".18"/><stop offset="1" stop-color="{col}" stop-opacity=".02"/></radialGradient>'
    )
    style = """
    text { font-family: %s }
    @keyframes ping { 0%% { r: 3; opacity: .9 } 100%% { r: 14; opacity: 0 } }
    .ping { animation: ping 2s ease-out infinite }""" % SANS
    sw = 1.1 if big else 0.8
    ring_rx = R * 1.42
    title = (f'<text x="{size / 2}" y="40" text-anchor="middle" font-size="13" font-weight="700" letter-spacing="4" '
             f'fill="{c["muted"]}">{esc(g.get("title", "EARTH"))}</text>') if big else ""
    body = f"""
<rect x=".5" y=".5" width="{size - 1}" height="{size - 1}" rx="{20 if big else 14}" fill="url(#gbg)" stroke="{c['card_border']}"/>
{title}
<circle cx="{cx}" cy="{cy}" r="{R * 1.18:.1f}" fill="url(#halo)"/>
<circle cx="{cx}" cy="{cy}" r="{R:.1f}" fill="url(#core)"/>
<path fill="none" stroke="{col}" stroke-opacity=".22" stroke-width="{sw * .8}" d="{para_d}"/>
<path fill="none" stroke="{col}" stroke-opacity=".22" stroke-width="{sw * .8}" d="{grid_d[0]}">{anim("d", grid_d)}</path>
<path fill="none" stroke="{col}" stroke-opacity=".9" stroke-width="{sw}" stroke-linejoin="round" d="{land_d[0]}">{anim("d", land_d)}</path>
<circle cx="{cx}" cy="{cy}" r="{R:.1f}" fill="none" stroke="{col}" stroke-opacity=".75" stroke-width="{sw * 1.4}"/>
<ellipse cx="{cx}" cy="{cy}" rx="{ring_rx:.1f}" ry="{R * .28:.1f}" fill="none" stroke="{col}" stroke-opacity=".3" stroke-dasharray="3 6" transform="rotate(-16 {cx} {cy})"/>
<g transform="rotate(-16 {cx} {cy})"><circle r="{3 if not big else 5}" fill="{col}"><animateMotion dur="9s" repeatCount="indefinite"
  path="M{cx - ring_rx:.1f},{cy} a{ring_rx:.1f},{R * .28:.1f} 0 1,0 {2 * ring_rx:.1f},0 a{ring_rx:.1f},{R * .28:.1f} 0 1,0 {-2 * ring_rx:.1f},0"/></circle></g>
<g opacity="0">{anim("opacity", hv, "discrete")}
  <circle class="ping" cx="{hx[0]}" cy="{hy[0]}" r="3" fill="none" stroke="{c['accent']}" stroke-width="1.5">{anim("cx", hx)}{anim("cy", hy)}</circle>
  <circle cx="{hx[0]}" cy="{hy[0]}" r="{3 if not big else 4}" fill="{c['accent']}">{anim("cx", hx)}{anim("cy", hy)}</circle>
</g>
<text x="{size / 2}" y="{size - (34 if big else 22)}" text-anchor="middle" font-size="{13 if big else 9.5}" font-weight="700" letter-spacing="1.5" fill="{c['muted']}">{esc(g['caption'])}</text>"""
    return svg_doc(size, size, "Earth wireframe globe", body, style, defs)


# ─────────────────────────── Box 5: câu nói mỗi ngày ───────────────────────────

def wrap(text: str, max_chars: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > max_chars:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    return lines + [cur] if cur else lines


def card_quote(cfg: dict, today: dt.date) -> str:
    """Box câu nói, rộng 520 (gồm khoảng cách 24px bên trái) để đặt cạnh quả địa cầu."""
    c = cfg["colors"]
    W, H, X = 520, 280, 24
    qw = W - X
    q = cfg["quotes"][today.toordinal() % len(cfg["quotes"])]
    lines = wrap(f"“{q['text']}”", 44)
    ib_y, ib_h = 60, H - 60 - 14
    line_h = 21
    ty = ib_y + (ib_h - len(lines) * line_h - 26) / 2 + 15
    qlines = "".join(
        f'<text class="mono qline" style="animation-delay:{.3 + i * .25:.2f}s" x="{X + 58}" y="{ty + i * line_h:.1f}" '
        f'font-size="13" font-style="italic" fill="{c["text"]}">{esc(line)}</text>'
        for i, line in enumerate(lines)
    )
    author_y = ty + len(lines) * line_h + 14
    style = """
    text { font-family: %s }
    .mono { font-family: %s }
    @keyframes dot { 50%% { opacity: .25 } }
    .dot { animation: dot 1.6s ease-in-out infinite }
    @keyframes fadein { from { opacity: 0; transform: translateX(-4px) } to { opacity: 1; transform: none } }
    .qline, .author { opacity: 0; animation: fadein .6s ease-out forwards }""" % (SANS, MONO)
    body = f"""
<rect x="{X + .5}" y="16.5" width="{qw - 1}" height="{H - 17}" fill="{c['card']}" stroke="#ffffff" stroke-opacity=".12"/>
<text class="mono" x="{X + 24}" y="44" font-size="10" letter-spacing="3" fill="{c['muted']}">[ {esc(cfg['quote_title'])} ]</text>
<rect x="{X + 12.5}" y="{ib_y + .5}" width="{qw - 25}" height="{ib_h}" rx="6" fill="#161b22" stroke="#ffffff" stroke-opacity=".08"/>
<circle class="dot" cx="{W - 30}" cy="{ib_y + 18}" r="3" fill="{c['accent']}"/>
<text x="{X + 28}" y="{ty + 12:.1f}" font-size="34" font-weight="800" fill="{c['accent']}" font-family="Georgia, serif">❝</text>
{qlines}
<text class="mono author" style="animation-delay:{.4 + len(lines) * .25:.2f}s" x="{W - 32}" y="{author_y:.1f}" text-anchor="end" font-size="11" font-weight="700" fill="{c['muted']}">— {esc(q['author'])}</text>"""
    return svg_doc(W, H, f"Quote: {q['text']} ({q['author']})", body, style)


# ─────────────────────────── Box 6: lưới commit + con rắn ───────────────────────────

def card_snake(cfg: dict, contrib: dict | None) -> str:
    """Lịch đóng góp kiểu GitHub (tháng ở trên, Mon/Wed/Fri bên trái, Less/More bên dưới)
    và con rắn bò qua lưới, "ăn" các ô có commit."""
    c = cfg["colors"]
    levels = cfg["contrib_colors"]
    CELL, STEP = 10, 13                       # cỡ ô và khoảng cách giữa các ô
    x0, y0 = 72, 92                           # góc trên trái của lưới
    H = y0 + 7 * STEP + 50                    # chiều cao cả ảnh
    if contrib is None:  # không có dữ liệu: 53 tuần trống
        contrib = {"total": 0, "weeks": [[{"count": 0, "level": 0, "date": ""}] * 7 for _ in range(53)]}
    weeks = contrib["weeks"]

    def row_of(d, fallback):  # hàng theo thứ trong tuần: Chủ nhật = 0 ... Thứ bảy = 6 (như GitHub)
        return (dt.date.fromisoformat(d["date"]).weekday() + 1) % 7 if d["date"] else fallback

    grid = {}  # (cột, hàng) -> ngày
    for wi, week in enumerate(weeks):
        for i, d in enumerate(week):
            grid[(wi, row_of(d, i))] = d

    # Đường con rắn: bò ngẫu nhiên. Từ một ô bất kỳ, chọn ngẫu nhiên một trong vài ô có commit
    # gần nhất chưa ăn (thỉnh thoảng đi lang thang), bò tới đó theo đường ngắn nhất, lặp tới khi ăn hết.
    # Luật như trò rắn săn mồi: chỉ đi thẳng hoặc rẽ (không quay đầu), mỗi lần ăn dài thêm một đốt,
    # đầu không bao giờ đâm vào thân. Ăn hết thì rắn bò tiếp về chỗ xuất phát, thân thu ngắn dần,
    # rồi mồi hiện lại và vòng mới nối liền (không dừng). Mỗi ngày (hoặc khi số commit đổi) đi đường khác.
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=7))).date()
    rnd = random.Random(f"snake-{today}-{contrib['total']}")
    INIT = cfg.get("snake_length", 3)        # số đốt lúc đầu (gồm cả đầu)
    MAXL = max(cfg.get("snake_max_length", 30), INIT)  # dài tối đa (lưới chỉ 7 hàng, dài quá sẽ tự kẹt)
    MOVES = [(1, 0), (-1, 0), (0, 1), (0, -1)]

    def turns(heading):  # chỉ đi thẳng hoặc rẽ, không quay đầu
        return [m for m in MOVES if heading is None or m != (-heading[0], -heading[1])]

    def step(p, m):
        return (p[0] + m[0], p[1] + m[1])

    def can_leave(p, heading):  # vào ô p theo hướng này rồi có đi tiếp được không (tránh ngõ cụt)
        return any(step(p, m) in grid for m in turns(heading))

    def body_at(r, n, length):  # các ô thân (không gồm đầu) ở bước n; trước khi bò, thân nằm chồng ở ô đầu
        return {r[max(n - j, 0)] for j in range(1, length)}

    route, eats, food = [], [], {p for p, d in grid.items() if d["count"] > 0}

    def bfs(heading, goal, length):
        """Đường ngắn nhất tới trạng thái goal(ô, hướng), không quay đầu, né thân (thân cũ rút dần)."""
        n0 = len(route) - 1
        last = {}
        for i in range(max(n0 - length - 3, 0), n0 + 1):
            last[route[i]] = i
        reach = length + 2  # dè chừng: thân có thể dài thêm khi ăn dọc đường

        def blocked(c, d):  # ô c còn bị thân chiếm ở bước thứ d tính từ bây giờ?
            return c in last and d <= reach - 1 - (n0 - last[c])

        start = (route[-1], heading)
        prev, queue, dist = {start: None}, [start], {start: 0}
        for state in queue:
            if state != start and goal(*state):
                out = [state]
                while prev[out[-1]] is not None:
                    out.append(prev[out[-1]])
                return out[::-1]
            p, h = state
            ms = turns(h)
            rnd.shuffle(ms)
            for m in ms:
                q = (step(p, m), m)
                if q[0] in grid and q not in prev and can_leave(*q) and not blocked(q[0], dist[state] + 1):
                    prev[q], dist[q] = state, dist[state] + 1
                    queue.append(q)
        return None

    def try_append(path, length):
        """Thử bò theo path (mô phỏng từng bước); nếu đầu đâm vào thân thì bỏ, không ghi gì."""
        r, eaten, new_eats = route + [p for p, _ in path[1:]], set(), []
        for n in range(len(route), len(r)):
            if r[n] in food and r[n] not in eaten:
                eaten.add(r[n])
                new_eats.append(n)
                length = min(length + 1, MAXL)
            if r[n] in body_at(r, n, length):
                return None
        # không chui vào chỗ hẹp: phía trước đầu phải còn đủ ô trống cho cả thân (như AI chơi rắn)
        body, head = body_at(r, len(r) - 1, length), r[-1]
        seen, queue = {head}, [head]
        for p in queue:
            for m in MOVES:
                q = step(p, m)
                if q in grid and q not in seen and q not in body:
                    seen.add(q)
                    queue.append(q)
            if len(seen) > length + 4:
                return r, eaten, new_eats, length
        return None

    def commit(path, res):
        nonlocal cur, heading, length
        route[:], eaten, new_eats, length = res
        food.difference_update(eaten)
        eats.extend(new_eats)
        cur, heading = path[-1]

    cur, heading, length = rnd.choice(sorted(set(grid) - food) or sorted(grid)), None, INIT
    route.append(cur)
    cols = max(p[0] for p in grid) + 1
    fails = 0
    while (food or len(route) < 120) and fails < 200 and len(route) < 3000:
        if not food or rnd.random() < 0.4:  # đi lang thang tới một ô ngẫu nhiên
            target = rnd.choice([p for p in grid if abs(p[0] - cur[0]) <= cols // 4 and p != cur])
        else:
            near = sorted(food, key=lambda p: abs(p[0] - cur[0]) + abs(p[1] - cur[1]) + rnd.random())[:4]
            target = rnd.choices(near, weights=[5, 3, 2, 1][:len(near)])[0]
        path = bfs(heading, lambda p, h: p == target, length)
        res = try_append(path, length) if path else None
        if res:
            commit(path, res)
            fails = 0
            continue
        fails += 1
        # bị thân chắn: bò một bước an toàn sang chỗ khác rồi tìm lại
        for m in rnd.sample(turns(heading), len(turns(heading))):
            q = step(cur, m)
            if q in grid and can_leave(q, m):
                res = try_append([(cur, heading), (q, m)], length)
                if res:
                    commit([(cur, heading), (q, m)], res)
                    break
        if fails % 25 == 0 and target in food and path is None:
            food.discard(target)  # ngõ cụt (vd. cột cuối chỉ có 1 ngày): không tới được mà không quay đầu

    # Về chỗ xuất phát để vòng sau nối liền: tới ô đầu tiên với hướng không ngược bước đầu tiên
    shrink_from = len(route) - 1
    if len(route) > 1:
        first = (route[1][0] - route[0][0], route[1][1] - route[0][1])
        home = route[0]
        for _ in range(40):
            path = bfs(heading, lambda p, h: p == home and h != (-first[0], -first[1]) and step(p, first) in grid, length)
            res = try_append(path, length) if path else None
            if res and len(path) > 1:
                commit(path, res)
                break
            # chưa về được: bò thêm một bước an toàn rồi thử lại
            for m in rnd.sample(turns(heading), len(turns(heading))):
                q = step(cur, m)
                if q in grid and can_leave(q, m) and try_append([(cur, heading), (q, m)], length):
                    commit([(cur, heading), (q, m)], try_append([(cur, heading), (q, m)], length))
                    break
        if route[-1] != home:
            shrink_from = None  # hiếm: không về được thì vòng sau bắt đầu lại như cũ

    pts = [(x0 + wi * STEP + CELL / 2, y0 + di * STEP + CELL / 2) for wi, di in route]
    step_time = cfg.get("snake_step", 0.1)  # số giây rắn bò qua một ô (lớn hơn = chậm hơn)
    N = len(route) - 1
    run = N * step_time                  # thời gian bò hết đường
    T = run if shrink_from is not None else run + 2.5   # nối liền: vòng mới bắt đầu ngay
    sx, sy = pts[0]
    eat_time = {route[n]: n * step_time for n in eats}

    cells = []
    for (wi, di), d in sorted(grid.items()):
        x, y = x0 + wi * STEP, y0 + di * STEP
        eat = ""
        if (wi, di) in eat_time:  # ô có commit: bị "ăn" khi đầu rắn tới, hiện lại khi vòng mới bắt đầu
            t_i = eat_time[(wi, di)]
            eat = f'<set attributeName="fill" to="{levels[0]}" begin="m.begin+{t_i:.2f}s" dur="{T - t_i:.2f}s"/>'
        tip = f"<title>{d['date']}: {d['count']}</title>" if d["date"] else ""
        cells.append(f'<rect x="{x}" y="{y}" width="{CELL}" height="{CELL}" rx="2" fill="{levels[d["level"]]}" '
                     f'stroke="#ffffff" stroke-opacity=".05">{tip}{eat}</rect>')

    # Đốt thứ k luôn ở ô mà đầu đã đi qua k bước trước. Đốt mới mọc ra ở đuôi đúng lúc đầu ăn mồi;
    # trên đường về, đuôi thu dần cho tới khi chỉ còn cái đầu đúng ở ô xuất phát (khớp với đầu vòng sau).
    total_len = min(INIT + len(eats), MAXL)
    hide = {}
    if shrink_from is not None and total_len > 1:
        span = N - shrink_from
        for i, k in enumerate(range(total_len - 1, 0, -1)):
            hide[k] = (shrink_from + span * (i + 1) / total_len) * step_time
    snake = []
    for k in range(total_len):
        op = 1 - 0.55 * k / max(total_len - 1, 1)
        seg_path = "M0,0 " + " ".join(f"L{px - sx:.1f},{py - sy:.1f}" for px, py in pts[1:N - k + 1])
        motion = (f'<animateMotion path="{seg_path}" begin="m.begin+{k * step_time:.3f}s" '
                  f'dur="{(N - k) * step_time:.2f}s" fill="freeze"/>' if N - k > 0 else "")
        anim = ""
        if k >= INIT:
            t_g = eats[k - INIT] * step_time
            anim += f'<set attributeName="opacity" to="{op:.2f}" begin="m.begin+{t_g:.2f}s" dur="{T - t_g:.2f}s"/>'
        if k in hide:
            anim += f'<set attributeName="opacity" to="0" begin="m.begin+{hide[k]:.2f}s" dur="{max(T - hide[k], 0.01):.2f}s"/>'
        snake.append(
            f'<rect x="{sx - CELL / 2:.1f}" y="{sy - CELL / 2:.1f}" width="{CELL}" height="{CELL}" rx="3" fill="{c["snake"]}" '
            f'opacity="{op if k < INIT else 0:.2f}">{motion}{anim}</rect>')
    snake.reverse()  # vẽ đuôi trước, đầu sau cùng (đầu nằm trên)

    # Tên tháng: đặt ở cột đầu tiên của mỗi tháng, bỏ nhãn nếu sát nhãn trước (giống GitHub)
    months, last_col, last_month = [], -9, None
    for wi, week in enumerate(weeks):
        first = next((d["date"] for d in week if d["date"]), "")
        if not first:
            continue
        m = dt.date.fromisoformat(first).month
        if m != last_month:
            if wi - last_col >= 3:
                months.append((wi, dt.date(2000, m, 1).strftime("%b")))
                last_col = wi
            last_month = m
    month_labels = "".join(
        f'<text x="{x0 + wi * STEP}" y="{y0 - 10}" font-size="12" fill="{c["text"]}">{name}</text>' for wi, name in months)
    day_labels = "".join(
        f'<text x="{x0 - 46}" y="{y0 + r * STEP + 9}" font-size="12" fill="{c["text"]}">{name}</text>'
        for r, name in ((1, "Mon"), (3, "Wed"), (5, "Fri")))

    grid_right = x0 + len(weeks) * STEP - (STEP - CELL)
    foot_y = y0 + 7 * STEP + 26
    legend_x = grid_right - (5 * STEP) - 34
    legend = "".join(
        f'<rect x="{legend_x + i * STEP}" y="{foot_y - 9}" width="{CELL}" height="{CELL}" rx="2" fill="{col}" '
        f'stroke="#ffffff" stroke-opacity=".05"/>' for i, col in enumerate(levels))
    footer = cfg.get("contrib_footer", "")
    style = "text { font-family: %s }" % SANS
    body = f"""
<rect width="0" height="0"><animate id="m" attributeName="x" from="0" to="0" begin="0s;m.end" dur="{T:.2f}s"/></rect>
<rect x=".5" y=".5" width="{WIDTH - 1}" height="{H - 1}" rx="10" fill="{c['card']}" stroke="#3d444d"/>
<text x="24" y="38" font-size="19" fill="{c['text']}">{contrib['total']:,} contributions in the last year</text>
{month_labels}
{day_labels}
{''.join(cells)}
{''.join(snake)}
{f'<text x="{x0 - 20}" y="{foot_y}" font-size="13" fill="{c["muted"]}">{esc(footer)}</text>' if footer else ''}
<text x="{legend_x - 8}" y="{foot_y}" text-anchor="end" font-size="13" fill="{c['muted']}">Less</text>{legend}
<text x="{legend_x + 5 * STEP + 3}" y="{foot_y}" font-size="13" fill="{c['muted']}">More</text>"""
    return svg_doc(WIDTH, H, f"{contrib['total']} contributions in the last year", body, style)


# ─────────────────────────── README + trang xem thử ───────────────────────────

def link(url: str) -> str:
    """Email viết trơn (ten@gmail.com) thì tự thêm mailto: để bấm vào mở thư."""
    url = (url or "").strip()
    if url and "@" in url and "://" not in url and not url.startswith("mailto:"):
        return "mailto:" + url
    return url


def wrap_link(img: str, url: str, name: str) -> str:
    """Bọc ảnh trong link. Không có link thì dùng <a name> để GitHub không mở ảnh khi bấm."""
    return f'<a href="{esc(url)}">{img}</a>' if url else f'<a name="{name}">{img}</a>'


def zoomable(summary: str, big_src: str, name: str, width: str) -> str:
    """Bấm vào ảnh thì ảnh to mở ra ngay bên dưới, bấm lần nữa thì thu lại (thẻ <details>)."""
    big = f'<a name="{name}-big"><img src="{big_src}" alt="{name}" width="{width}" /></a>'
    return f"<details>\n<summary>{summary}</summary>\n<p align=\"center\">{big}</p>\n</details>"


def readme_block(cfg: dict, base: str = "profile-card/dist/") -> str:
    """Toàn bộ phần box trong README. Mục zoom: bấm vào mở to tại chỗ. Mục clicks: bấm vào mở link."""
    k = cfg.get("clicks", {})
    z = cfg.get("zoom", {})
    def img(file, alt, extra=""):
        return f'<img src="{base}{file}" alt="{esc(alt)}"{extra} />'
    socials = "\n".join(
        "  " + wrap_link(img(f"social-{s['icon']}.svg", s["label"], ' height="40"'), link(s.get("url")), f"social-{s['icon']}")
        for s in cfg["socials"]
    )
    # Hai ảnh địa cầu + câu nói nằm sát nhau (không xuống dòng) để vừa một hàng 35% + 65%
    row = (wrap_link(img("globe.svg", "Earth globe", ' width="35%"'), k.get("globe", ""), "globe")
           + wrap_link(img("quote.svg", "Developer quote of the day", ' width="65%"'), k.get("quote", ""), "quote"))
    header = wrap_link(img("header.svg", f"{cfg['name']}, tech stack", ' width="100%"'), k.get("header", ""), "header")
    if z.get("header"):
        header = zoomable(wrap_link(img("header.svg", f"{cfg['name']}, tech stack", ' width="100%"'), "", "header"),
                          z["header"], "header", z.get("header_width", "60%"))
    else:
        header = f'<p align="center">\n  {header}\n</p>'
    row = f'<p align="center">{row}</p>'
    if z.get("globe"):  # cả hàng địa cầu + câu nói là phần bấm được, mở quả cầu to bên dưới
        # 32% + 61%: chừa chỗ cho mũi tên ▸ của thẻ <details> để hai ảnh vẫn nằm cùng hàng
        row = zoomable(wrap_link(img("globe.svg", "Earth globe", ' width="32%"'), "", "globe")
                       + wrap_link(img("quote.svg", "Developer quote of the day", ' width="61%"'), "", "quote"),
                       z["globe"], "globe", z.get("globe_width", "80%"))
    intro = wrap_link(img("intro.svg", cfg["intro"]["greeting"], ' width="100%"'), k.get("intro", ""), "intro")
    return f"""<p align="center">
  {intro}
</p>
{header}
<p align="center">
  {wrap_link(img("showcase.svg", " ".join(cfg["showcase"]["title"]), ' width="100%"'), k.get("showcase", ""), "showcase")}
</p>
<p align="center">
{socials}
</p>
{row}
<p align="center">
  {wrap_link(img("snake.svg", "Contribution snake", ' width="100%"'), k.get("snake", ""), "snake")}
</p>"""


def update_readme(cfg: dict) -> None:
    """Viết lại phần box trong README (giữa 2 dòng đánh dấu cards:start / cards:end)."""
    readme = ROOT.parent / "README.md"
    start = "<!-- cards:start: phần này do profile-card/build.py viết, sửa trong profile-card/config.yml -->"
    end = "<!-- cards:end -->"
    text = readme.read_text(encoding="utf-8")
    if "<!-- cards:start" not in text or end not in text:
        print("! README chưa có dòng đánh dấu cards:start / cards:end, bỏ qua.")
        return
    a, b = text.index("<!-- cards:start"), text.index(end) + len(end)
    new = text[:a] + start + "\n" + readme_block(cfg) + "\n" + end + text[b:]
    if new != text:
        readme.write_text(new, encoding="utf-8", newline="\n")
        print("  README.md              phần box đã cập nhật")


def preview_html(cfg: dict) -> str:
    """Trang xem thử dist/preview.html, bố cục giống README."""
    block = readme_block(cfg, base="").replace('href="Images/', 'href="../../Images/').replace(
        'href="profile-card/dist/', 'href="')
    return f"""<!doctype html><meta charset="utf-8"><title>Profile card preview</title>
<style>body{{margin:0;padding:24px;background:#0d1117;font-family:sans-serif}}
main{{max-width:830px;margin:auto}} p{{text-align:center;margin:0 0 16px}} img{{max-width:100%;vertical-align:top}}
label{{color:#7d8590;font-size:13px}}</style>
<main>
<label><input type="checkbox" onchange="document.body.style.background=this.checked?'#fff':'#0d1117'"> nền sáng</label>
{block}
</main>"""


def main() -> None:
    """python build.py            vẽ tất cả
    python build.py snake      chỉ vẽ lại box commit (nhanh, dùng cho lần chạy mỗi giờ)"""
    import sys
    if sys.argv[1:] == ["snake"]:
        cfg = load_config()
        (DIST / "snake.svg").write_text(card_snake(cfg, load_contributions(cfg["username"])), encoding="utf-8", newline="\n")
        print("  snake.svg              đã vẽ lại")
        return
    cfg = load_config()
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=7))).date()  # theo giờ Việt Nam
    DIST.mkdir(exist_ok=True)
    out = {
        "intro.svg": card_intro(cfg, today),
        "header.svg": card_header(cfg, load_avatar(cfg)),
        "showcase.svg": card_showcase(cfg),
        "globe.svg": globe_svg(cfg, 280, big=False),
        "quote.svg": card_quote(cfg, today),
        "snake.svg": card_snake(cfg, load_contributions(cfg["username"])),
        "preview.html": preview_html(cfg),
    }
    for s in cfg["socials"]:
        out[f"social-{s['icon']}.svg"] = social_badge(s, cfg["colors"])
    update_readme(cfg)
    keep = set(out)
    for old in DIST.iterdir():  # xóa file cũ không còn dùng
        if old.name not in keep:
            old.unlink()
    for name, content in out.items():
        (DIST / name).write_text(content, encoding="utf-8", newline="\n")
        print(f"  {name:22} {len(content.encode()) / 1024:6.1f} KB")


if __name__ == "__main__":
    main()
