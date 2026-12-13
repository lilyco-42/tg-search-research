"""把已生成的缩略图重新压缩（幂等，可反复跑）。

为什么单独一个脚本：缩略图是边取边写的，如果 Pillow 中途才装好，
前面的图就是原尺寸。这个脚本对目录里所有图做一次统一压缩，
已经小于阈值的直接跳过，不动 mtime。

用法：
    python3 reshrink.py                # 压缩默认缓存目录
    python3 reshrink.py --dir <path>
    python3 reshrink.py --max 320      # 长边像素
"""

from __future__ import annotations

import argparse
import io
import os
import sys
import time
from pathlib import Path


def shrink_bytes(raw: bytes, max_edge: int, quality: int) -> bytes:
    from PIL import Image

    im = Image.open(io.BytesIO(raw))
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    w, h = im.size
    if max(w, h) > max_edge:
        scale = max_edge / max(w, h)
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                       Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
    got = out.getvalue()
    return got if len(got) < len(raw) else raw


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="~/.cache/tgsearch-thumbs")
    ap.add_argument("--max", type=int, default=320, help="长边像素上限")
    ap.add_argument("--quality", type=int, default=78)
    ap.add_argument("--skip-under", type=int, default=40_000,
                    help="小于此大小视为已压缩，跳过")
    a = ap.parse_args()

    d = Path(a.dir).expanduser()
    files = sorted(d.glob("*.jpg"))
    if not files:
        print("没有文件")
        return 0

    before = sum(f.stat().st_size for f in files)
    done = skipped = failed = 0
    t0 = time.time()
    for i, f in enumerate(files, 1):
        try:
            if f.stat().st_size <= a.skip_under:
                skipped += 1
                continue
            raw = f.read_bytes()
            out = shrink_bytes(raw, a.max, a.quality)
            if out is not raw and len(out) < len(raw):
                f.write_bytes(out)
                done += 1
            else:
                skipped += 1
        except Exception as e:
            failed += 1
            if failed <= 3:
                print(f"  失败 {f.name}: {e}")
        if i % 100 == 0:
            print(f"  {i}/{len(files)} …")

    after = sum(f.stat().st_size for f in files)
    print(f"\n压缩 {done} 张，跳过 {skipped} 张，失败 {failed} 张")
    print(f"体积 {before/2**20:.1f} MiB → {after/2**20:.1f} MiB "
          f"（省 {(1-after/before)*100:.0f}%），{time.time()-t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
