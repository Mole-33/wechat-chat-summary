"""Pure-stdlib generator for the Whale Girl multi-size Windows .ico and PyInstaller version info."""

from __future__ import annotations

import argparse
import math
import struct
import zlib
from pathlib import Path
from typing import Dict, Optional, Tuple


WHALE_GIRL_ICO = Path(__file__).resolve().with_name("whale_girl.ico")


def _blend(dst: Tuple[float, float, float, float], src: Tuple[float, float, float, float]):
    sr, sg, sb, sa = src
    if sa <= 0.0:
        return dst
    dr, dg, db, da = dst
    out_a = sa + da * (1.0 - sa)
    if out_a <= 1e-6:
        return (0.0, 0.0, 0.0, 0.0)
    out_r = (sr * sa + dr * da * (1.0 - sa)) / out_a
    out_g = (sg * sa + dg * da * (1.0 - sa)) / out_a
    out_b = (sb * sa + db * da * (1.0 - sa)) / out_a
    return (out_r, out_g, out_b, out_a)


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _ellipse_cov(x: float, y: float, cx: float, cy: float, rx: float, ry: float, aa: float) -> float:
    dx = (x - cx) / rx
    dy = (y - cy) / ry
    d = math.hypot(dx, dy) - 1.0
    return _clamp01(0.5 - d / (aa / min(rx, ry)))


def _round_rect_cov(x: float, y: float, half: float, radius: float, aa: float) -> float:
    qx = abs(x) - (half - radius)
    qy = abs(y) - (half - radius)
    dist = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - radius
    return _clamp01(0.5 - dist / aa)


def _render_whale_rgba(size: int) -> bytes:
    """Render a crisp anti-aliased DeepSeek-style Q-Whale badge into RGBA bytes."""
    aa = 1.6 / max(size, 16)
    rows = bytearray()
    for py in range(size):
        rows.append(0)  # PNG filter type 0
        ny = (py + 0.5) / size * 2.0 - 1.0  # -1..1
        for px in range(size):
            nx = (px + 0.5) / size * 2.0 - 1.0  # -1..1
            col = (0.0, 0.0, 0.0, 0.0)

            # 1. Rounded deep-ocean cobalt squircle background
            bg_cov = _round_rect_cov(nx, ny, 0.94, 0.42, aa)
            if bg_cov > 0.0:
                t = _clamp01((nx + ny + 2.0) / 4.0)
                r = (14.0 * (1.0 - t) + 26.0 * t) / 255.0
                g = (25.0 * (1.0 - t) + 46.0 * t) / 255.0
                b = (58.0 * (1.0 - t) + 115.0 * t) / 255.0
                col = _blend(col, (r, g, b, bg_cov))

            # 2. Cute tail fluke on the right
            tail_top = _ellipse_cov(nx, ny, 0.58, -0.05, 0.16, 0.24, aa)
            tail_bot = _ellipse_cov(nx, ny, 0.56, 0.16, 0.22, 0.12, aa)
            tail_cov = max(tail_top, tail_bot)
            if tail_cov > 0.0:
                col = _blend(col, (77 / 255.0, 107 / 255.0, 254 / 255.0, tail_cov))

            # 3. Round Q-Whale body (gradient blue)
            body_cov = _ellipse_cov(nx, ny, -0.06, 0.12, 0.58, 0.44, aa)
            if body_cov > 0.0:
                bt = _clamp01((ny + 0.35) / 0.95)
                br = (118.0 * (1.0 - bt) + 54.0 * bt) / 255.0
                bg_c = (150.0 * (1.0 - bt) + 86.0 * bt) / 255.0
                bb = (255.0 * (1.0 - bt) + 240.0 * bt) / 255.0
                col = _blend(col, (br, bg_c, bb, body_cov))

                # 4. Soft light-blue belly clipped inside body
                belly_cov = _ellipse_cov(nx, ny, -0.10, 0.44, 0.46, 0.24, aa) * body_cov
                if belly_cov > 0.0:
                    col = _blend(col, (224 / 255.0, 240 / 255.0, 255 / 255.0, belly_cov * 0.92))

            # 5. Cute water spout droplets at the top
            drop_l = _ellipse_cov(nx, ny, -0.26, -0.54, 0.09, 0.09, aa)
            drop_r = _ellipse_cov(nx, ny, 0.08, -0.54, 0.09, 0.09, aa)
            drop_c = _ellipse_cov(nx, ny, -0.09, -0.66, 0.08, 0.08, aa)
            spout_stem = _ellipse_cov(nx, ny, -0.09, -0.40, 0.055, 0.15, aa)
            spout_cov = max(drop_l, drop_r, drop_c, spout_stem)
            if spout_cov > 0.0:
                col = _blend(col, (125 / 255.0, 211 / 255.0, 252 / 255.0, spout_cov))

            # 6. Cute glossy eye + highlight + pink blush
            eye_cov = _ellipse_cov(nx, ny, -0.32, 0.04, 0.09, 0.09, aa)
            if eye_cov > 0.0:
                col = _blend(col, (15 / 255.0, 23 / 255.0, 42 / 255.0, eye_cov))
            glint_cov = _ellipse_cov(nx, ny, -0.29, 0.01, 0.035, 0.035, aa)
            if glint_cov > 0.0:
                col = _blend(col, (1.0, 1.0, 1.0, glint_cov))
            blush_cov = _ellipse_cov(nx, ny, -0.46, 0.16, 0.085, 0.05, aa)
            if blush_cov > 0.0:
                col = _blend(col, (253 / 255.0, 164 / 255.0, 175 / 255.0, blush_cov * 0.78))

            rows.extend((
                int(round(_clamp01(col[0]) * 255)),
                int(round(_clamp01(col[1]) * 255)),
                int(round(_clamp01(col[2]) * 255)),
                int(round(_clamp01(col[3]) * 255)),
            ))

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=9)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _load_ico_frames(source_ico: Path) -> Dict[int, bytes]:
    """Read PNG-compressed RGBA frames keyed by pixel dimension from a prebaked .ico file."""
    if not source_ico.is_file():
        return {}
    raw = source_ico.read_bytes()
    if len(raw) < 6:
        return {}
    reserved, ico_type, count = struct.unpack_from("<HHH", raw, 0)
    if reserved != 0 or ico_type != 1 or count <= 0 or len(raw) < 6 + 16 * count:
        return {}
    frames: Dict[int, bytes] = {}
    for idx in range(count):
        w, h, _colors, _res, _planes, _bpp, size_bytes, offset = struct.unpack_from(
            "<BBBBHHII", raw, 6 + 16 * idx
        )
        dim = 256 if w == 0 else w
        if dim != (256 if h == 0 else h) or offset + size_bytes > len(raw):
            continue
        blob = raw[offset : offset + size_bytes]
        if blob.startswith(b"\x89PNG\r\n\x1a\n"):
            frames[dim] = blob
    return frames


def write_ico(
    path: Path,
    sizes: Tuple[int, ...] = (256, 128, 64, 48, 32, 16),
    *,
    source_ico: Optional[Path] = None,
) -> Path:
    """Write a multi-resolution Windows .ico file using the Whale Girl artwork (with procedural fallback)."""
    prebaked = _load_ico_frames(source_ico if source_ico is not None else WHALE_GIRL_ICO)
    images = [(sz, prebaked.get(sz) or _render_whale_rgba(sz)) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    entries = bytearray()
    offset = 6 + 16 * len(images)
    for sz, png_bytes in images:
        dim = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        offset += len(png_bytes)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + bytes(entries) + b"".join(png for _, png in images))
    return path


def write_version_info(path: Path, version: str, app_name: str = "微信群聊 AI 总结助手") -> Path:
    """Write a PyInstaller Windows version-resource script so EXE Properties display rich metadata."""
    parts = [int(p) for p in str(version or "1.0").split(".") if p.isdigit()]
    while len(parts) < 4:
        parts.append(0)
    v_tuple = tuple(parts[:4])
    v_str = ".".join(str(x) for x in v_tuple)
    content = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={v_tuple},
    prodvers={v_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '080404B0',
        [
          StringStruct('CompanyName', 'Mole-33'),
          StringStruct('FileDescription', '{app_name}（本地只读微信 4.x 群聊统计与 AI 总结）'),
          StringStruct('FileVersion', '{v_str}'),
          StringStruct('InternalName', 'WeChatAISummary'),
          StringStruct('LegalCopyright', 'MIT License'),
          StringStruct('OriginalFilename', 'WeChatAISummary.exe'),
          StringStruct('ProductName', '{app_name}'),
          StringStruct('ProductVersion', '{version}')
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate Q-Whale .ico and Windows version info.")
    parser.add_argument("--ico", type=Path, required=True)
    parser.add_argument("--version-file", type=Path, default=None)
    parser.add_argument("--version", default="1.7")
    args = parser.parse_args()
    write_ico(args.ico)
    if args.version_file is not None:
        write_version_info(args.version_file, args.version)


if __name__ == "__main__":
    main()
