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


def load_avatar(cfg: dict) -> str:
    """Ảnh đại diện nhúng thẳng vào SVG (data URI)."""
    if cfg.get("avatar"):
        data = (ROOT / cfg["avatar"]).read_bytes()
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
    bg = ""
    if s.get("background"):
        data = (ROOT / s["background"]).read_bytes()
        bg = (f'<image width="{LW}" height="{H}" preserveAspectRatio="{s.get("background_position", "xMidYMid")} slice" '
              f'href="{data_uri(data, sniff_mime(data))}"/><rect width="{LW}" height="{H}" fill="url(#fade)"/>')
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
        cards.append(
            f'<rect x="{LW + 16.5}" y="{y + .5}" width="{WIDTH - LW - 17}" height="{ch - 1}" rx="14" fill="{c["card"]}" stroke="{c["card_border"]}"/>'
            f'<g transform="translate({cx - 14},{y + 24}) scale(1.17)"><g class="pulse" style="animation-delay:{i * 1.2}s" '
            f'fill="none" stroke="#fff" stroke-width="1.8" stroke-linejoin="round">{ICONS.get(card["icon"], ICONS["star"])}</g></g>'
            f'<text x="{cx}" y="{y + 76}" text-anchor="middle" font-size="11" font-weight="700" letter-spacing="2.5" fill="{c["muted"]}">{esc(card["text"])}</text>'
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


# ─────────────────────────── Box 4 + 5: địa cầu xoay + câu nói ───────────────────────────

def wrap(text: str, max_chars: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > max_chars:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    return lines + [cur] if cur else lines


def card_globe_quote(cfg: dict, today: dt.date) -> str:
    c, g = cfg["colors"], cfg["globe"]
    H = 280
    gx, gy, R = 140, 126, 72  # tâm và bán kính quả cầu
    col = g["color"]

    # Kinh tuyến: elip có rx thay đổi theo cos() để trông như đang xoay
    meridians = []
    N, T = 6, 14  # số kinh tuyến, số giây cho một vòng
    for k in range(N):
        vals = ";".join(f"{abs(R * math.cos(math.pi * (i / 24) + math.pi * k / N)):.1f}" for i in range(25))
        meridians.append(
            f'<ellipse cx="{gx}" cy="{gy}" rx="{R}" ry="{R}"><animate attributeName="rx" values="{vals}" '
            f'dur="{T}s" repeatCount="indefinite"/></ellipse>'
        )
    parallels = "".join(
        f'<ellipse cx="{gx}" cy="{gy + dy}" rx="{math.sqrt(R * R - dy * dy):.1f}" ry="{math.sqrt(R * R - dy * dy) * .22:.1f}"/>'
        for dy in (-48, -24, 0, 24, 48)
    )

    # Câu nói của ngày hôm nay
    q = cfg["quotes"][today.toordinal() % len(cfg["quotes"])]
    lines = wrap(f"“{q['text']}”", 44)
    qx0, qw = 304, WIDTH - 304
    ib_y, ib_h = 60, H - 60 - 14
    line_h = 21
    ty = ib_y + (ib_h - len(lines) * line_h - 26) / 2 + 15
    qlines = "".join(
        f'<text class="mono qline" style="animation-delay:{.3 + i * .25:.2f}s" x="{qx0 + 58}" y="{ty + i * line_h:.1f}" '
        f'font-size="13" font-style="italic" fill="{c["text"]}">{esc(line)}</text>'
        for i, line in enumerate(lines)
    )
    author_y = ty + len(lines) * line_h + 14

    defs = (
        f'<linearGradient id="gbg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#161b22"/><stop offset="1" stop-color="#0d1117"/></linearGradient>'
        f'<radialGradient id="halo"><stop offset=".7" stop-color="{col}" stop-opacity="0"/><stop offset=".9" stop-color="{col}" stop-opacity=".16"/>'
        f'<stop offset="1" stop-color="{col}" stop-opacity="0"/></radialGradient>'
        f'<radialGradient id="core" cx=".35" cy=".35"><stop offset="0" stop-color="{col}" stop-opacity=".16"/><stop offset="1" stop-color="{col}" stop-opacity=".02"/></radialGradient>'
        f'<clipPath id="ball"><circle cx="{gx}" cy="{gy}" r="{R}"/></clipPath>'
    )
    style = """
    text { font-family: %s }
    .mono { font-family: %s }
    @keyframes ping { 0%% { r: 3; opacity: .9 } 100%% { r: 12; opacity: 0 } }
    .ping { animation: ping 2s ease-out infinite }
    @keyframes dot { 50%% { opacity: .25 } }
    .dot { animation: dot 1.6s ease-in-out infinite }
    @keyframes fadein { from { opacity: 0; transform: translateX(-4px) } to { opacity: 1; transform: none } }
    .qline, .author { opacity: 0; animation: fadein .6s ease-out forwards }""" % (SANS, MONO)

    body = f"""
<rect x=".5" y=".5" width="279" height="{H - 1}" rx="14" fill="url(#gbg)" stroke="{c['card_border']}"/>
<circle cx="{gx}" cy="{gy}" r="{R + 14}" fill="url(#halo)"/>
<circle cx="{gx}" cy="{gy}" r="{R}" fill="url(#core)"/>
<g clip-path="url(#ball)" fill="none" stroke="{col}" stroke-opacity=".35" stroke-width="1">{parallels}{''.join(meridians)}</g>
<circle cx="{gx}" cy="{gy}" r="{R}" fill="none" stroke="{col}" stroke-opacity=".75" stroke-width="1.4"/>
<ellipse cx="{gx}" cy="{gy}" rx="{R + 30}" ry="20" fill="none" stroke="{col}" stroke-opacity=".3" stroke-dasharray="3 6" transform="rotate(-16 {gx} {gy})"/>
<circle r="3" fill="{col}"><animateMotion dur="9s" repeatCount="indefinite" path="M{gx - R - 30},{gy} a{R + 30},20 0 1,0 {2 * (R + 30)},0 a{R + 30},20 0 1,0 {-2 * (R + 30)},0" rotate="0"/></circle>
<circle class="ping" cx="{gx + 30}" cy="{gy + 10}" r="3" fill="none" stroke="{c['accent']}" stroke-width="1.5"/>
<circle cx="{gx + 30}" cy="{gy + 10}" r="3" fill="{c['accent']}"/>
<text x="140" y="{H - 22}" text-anchor="middle" font-size="9.5" font-weight="700" letter-spacing="1.5" fill="{c['muted']}">{esc(g['caption'])}</text>

<rect x="{qx0 + .5}" y="16.5" width="{qw - 1}" height="{H - 17}" fill="{c['card']}" stroke="#ffffff" stroke-opacity=".12"/>
<text class="mono" x="{qx0 + 24}" y="44" font-size="10" letter-spacing="3" fill="{c['muted']}">[ {esc(cfg['quote_title'])} ]</text>
<rect x="{qx0 + 12.5}" y="{ib_y + .5}" width="{qw - 25}" height="{ib_h}" rx="6" fill="#161b22" stroke="#ffffff" stroke-opacity=".08"/>
<circle class="dot" cx="{WIDTH - 30}" cy="{ib_y + 18}" r="3" fill="{c['accent']}"/>
<text x="{qx0 + 28}" y="{ty + 12:.1f}" font-size="34" font-weight="800" fill="{c['accent']}" font-family="Georgia, serif">❝</text>
{qlines}
<text class="mono author" style="animation-delay:{.4 + len(lines) * .25:.2f}s" x="{WIDTH - 32}" y="{author_y:.1f}" text-anchor="end" font-size="11" font-weight="700" fill="{c['muted']}">— {esc(q['author'])}</text>"""
    return svg_doc(WIDTH, H, f"Quote: {q['text']} ({q['author']})", body, style, defs)


# ─────────────────────────── Box 6: lưới commit + con rắn ───────────────────────────

def card_snake(cfg: dict, contrib: dict | None) -> str:
    c = cfg["colors"]
    levels = cfg["contrib_colors"]
    H = 214
    CELL, STEP = 11, 14
    if contrib is None:  # không có dữ liệu: 53 tuần trống
        contrib = {"total": 0, "weeks": [[{"count": 0, "level": 0, "date": ""}] * 7 for _ in range(53)]}
    weeks = contrib["weeks"]
    x0 = (WIDTH - (len(weeks) * STEP - (STEP - CELL))) / 2
    y0 = 56

    # Đường con rắn: đi dọc từng cột, cột chẵn đi xuống, cột lẻ đi lên
    order = []
    for wi, week in enumerate(weeks):
        days = list(enumerate(week))
        if wi % 2:
            days.reverse()
        order += [(wi, di, d) for di, d in days]
    pts = [(x0 + wi * STEP + CELL / 2, y0 + di * STEP + CELL / 2) for wi, di, _ in order]
    dist = [0.0]
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dist.append(dist[-1] + math.hypot(bx - ax, by - ay))
    speed = STEP / 0.055           # px mỗi giây
    run = dist[-1] / speed         # thời gian bò hết lưới
    T = run + 2.5                  # cả vòng lặp, gồm 2.5 giây nghỉ
    sx, sy = pts[0]
    path = "M0,0 " + " ".join(f"L{px - sx:.1f},{py - sy:.1f}" for px, py in pts[1:])

    cells = []
    for (wi, di, d), t in zip(order, dist):
        x, y = x0 + wi * STEP, y0 + di * STEP
        eat = ""
        if d["count"] > 0:  # ô có commit: bị "ăn" khi rắn đi qua, hiện lại khi vòng mới bắt đầu
            t_i = t / speed
            eat = (f'<set attributeName="fill" to="{levels[0]}" begin="m.begin+{t_i:.2f}s" dur="{T - t_i:.2f}s"/>')
        tip = f"<title>{d['date']}: {d['count']}</title>" if d["date"] else ""
        cells.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{CELL}" height="{CELL}" rx="2" fill="{levels[d["level"]]}">{tip}{eat}</rect>')

    snake = []
    for k in range(5):  # đầu rắn + 4 đốt thân
        snake.append(
            f'<rect x="{sx - CELL / 2:.1f}" y="{sy - CELL / 2:.1f}" width="{CELL}" height="{CELL}" rx="3" fill="{c["snake"]}" '
            f'opacity="{1 - k * .16:.2f}"><animateMotion path="{path}" begin="m.begin+{k * .055:.3f}s" dur="{run:.2f}s" fill="freeze"/></rect>'
        )

    bar_w = 140
    legend_x = WIDTH - 24 - (5 * 14 + 70)
    legend = "".join(
        f'<rect x="{legend_x + 34 + i * 14}" y="{H - 40}" width="{CELL}" height="{CELL}" rx="2" fill="{col}"/>'
        for i, col in enumerate(levels)
    )
    style = """
    text { font-family: %s }""" % MONO
    body = f"""
<rect x=".5" y=".5" width="{WIDTH - 1}" height="{H - 1}" rx="10" fill="{c['card']}" stroke="{c['card_border']}"/>
<rect width="0" height="0"><animate id="m" attributeName="x" from="0" to="0" begin="0s;m.end" dur="{T:.2f}s"/></rect>
<text x="24" y="34" font-size="10" letter-spacing="3" fill="{c['muted']}">[ {esc(cfg['contrib_title'])} ]</text>
{''.join(cells)}
{''.join(snake)}
<rect x="24" y="{H - 40}" width="{bar_w}" height="8" rx="2" fill="{levels[1]}" opacity=".5"/>
<rect x="24" y="{H - 40}" width="0" height="8" rx="2" fill="{levels[3]}"><animate attributeName="width" from="0" to="{bar_w}" begin="m.begin" dur="{run:.2f}s" fill="freeze"/></rect>
<text x="{24 + bar_w + 12}" y="{H - 32}" font-size="11" fill="{c['muted']}">{contrib['total']:,} contributions in the last year</text>
<text x="{legend_x}" y="{H - 31}" font-size="10" fill="{c['muted']}">Less</text>{legend}
<text x="{legend_x + 34 + 5 * 14 + 4}" y="{H - 31}" font-size="10" fill="{c['muted']}">More</text>"""
    return svg_doc(WIDTH, H, f"{contrib['total']} contributions in the last year", body, style)


# ─────────────────────────── trang xem thử ───────────────────────────

def preview_html(cfg: dict) -> str:
    badges = " ".join(f'<img src="social-{s["icon"]}.svg" height="40">' for s in cfg["socials"])
    return f"""<!doctype html><meta charset="utf-8"><title>Profile card preview</title>
<style>body{{margin:0;padding:24px;background:#0d1117;font-family:sans-serif}}
main{{max-width:830px;margin:auto}} p{{text-align:center;margin:0 0 16px}} img{{max-width:100%}}
label{{color:#7d8590;font-size:13px}}</style>
<main>
<label><input type="checkbox" onchange="document.body.style.background=this.checked?'#fff':'#0d1117'"> nền sáng</label>
<p><img src="header.svg" width="100%"></p>
<p><img src="showcase.svg" width="100%"></p>
<p>{badges}</p>
<p><img src="globe-quote.svg" width="100%"></p>
<p><img src="snake.svg" width="100%"></p>
</main>"""


def link(url: str) -> str:
    """Email viết trơn (ten@gmail.com) thì tự thêm mailto: để bấm vào mở thư."""
    url = (url or "").strip()
    if url and "@" in url and "://" not in url and not url.startswith("mailto:"):
        return "mailto:" + url
    return url


def update_readme(cfg: dict) -> None:
    """Viết lại hàng nút mạng xã hội trong README (giữa 2 dòng đánh dấu) theo config.yml."""
    readme = ROOT.parent / "README.md"
    start, end = "<!-- socials:start -->", "<!-- socials:end -->"
    text = readme.read_text(encoding="utf-8")
    if start not in text or end not in text:
        print("! README chưa có dòng đánh dấu socials:start / socials:end, bỏ qua.")
        return
    rows = []
    for s in cfg["socials"]:
        img = f'<img src="profile-card/dist/social-{s["icon"]}.svg" alt="{esc(s["label"])}" height="40" />'
        url = link(s.get("url"))
        rows.append(f'  <a href="{esc(url)}">{img}</a>' if url else f"  {img}")
    block = start + '\n<p align="center">\n' + "\n".join(rows) + "\n</p>\n" + end
    a, b = text.index(start), text.index(end) + len(end)
    new = text[:a] + block + text[b:]
    if new != text:
        readme.write_text(new, encoding="utf-8", newline="\n")
        print("  README.md              nút mạng xã hội đã cập nhật")


def main() -> None:
    cfg = load_config()
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=7))).date()  # theo giờ Việt Nam
    DIST.mkdir(exist_ok=True)
    out = {
        "header.svg": card_header(cfg, load_avatar(cfg)),
        "showcase.svg": card_showcase(cfg),
        "globe-quote.svg": card_globe_quote(cfg, today),
        "snake.svg": card_snake(cfg, load_contributions(cfg["username"])),
        "preview.html": preview_html(cfg),
    }
    for s in cfg["socials"]:
        out[f"social-{s['icon']}.svg"] = social_badge(s, cfg["colors"])
    update_readme(cfg)
    for old in DIST.glob("social-*.svg"):  # xóa nút cũ đã bỏ khỏi config
        if old.name not in out:
            old.unlink()
    for name, content in out.items():
        (DIST / name).write_text(content, encoding="utf-8", newline="\n")
        print(f"  {name:22} {len(content.encode()) / 1024:6.1f} KB")


if __name__ == "__main__":
    main()
