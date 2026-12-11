"""Chèn GIF cá koi vào intro.svg: sau lớp nền/orb, trước lớp gợn nước (nếu có), khung viền và chữ.

Dùng: python koi_inject.py intro.svg koi.gif out.svg [opacity]
Chạy lại nhiều lần vẫn an toàn: khối cá cũ (giữa hai dấu koi:start/end) được thay.
"""
import base64, re, sys

src, gif, out = sys.argv[1:4]
opacity = sys.argv[4] if len(sys.argv) > 4 else "0.7"
svg = open(src, encoding="utf-8").read()
svg = re.sub(r"<!-- koi:start -->.*?<!-- koi:end -->\n?", "", svg, flags=re.S)
data = base64.b64encode(open(gif, "rb").read()).decode()
block = ('<!-- koi:start -->\n'
         f'<g clip-path="url(#box)"><image x="0" y="36" width="800" height="374" opacity="{opacity}" '
         f'style="image-rendering:pixelated" href="data:image/gif;base64,{data}"/></g>\n'
         '<!-- koi:end -->\n')
anchor = '<rect x=".5" y=".5" width="799"'
if "<!-- ripple:start -->" in svg:  # cá bơi dưới mặt nước: đặt trước lớp gợn nước
    anchor = "<!-- ripple:start -->"
assert svg.count(anchor) == 1, "không tìm thấy khung viền của intro.svg"
svg = svg.replace(anchor, block + anchor)
open(out, "w", encoding="utf-8").write(svg)
print("wrote", out, len(svg) // 1024, "KB")
