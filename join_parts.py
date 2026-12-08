#!/usr/bin/env python3
"""
Ghép các phần file (xxx.part001of004, xxx.part002of004, ...) tải từ Telegram về file gốc.

Dùng:
  python join_parts.py <thư mục chứa các phần> [thư mục lưu kết quả]

Sau khi ghép, so 16 ký tự sha256 in ra với dòng 🔑 trong caption trên Telegram
để chắc chắn file nguyên vẹn.
"""
import hashlib
import re
import sys
from collections import defaultdict
from pathlib import Path

PART_RE = re.compile(r"^(?P<base>.+)\.part(?P<i>\d+)of(?P<n>\d+)$")


def main():
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    src = Path(sys.argv[1])
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else src
    out.mkdir(parents=True, exist_ok=True)

    groups = defaultdict(dict)
    totals = {}
    for p in src.iterdir():
        m = PART_RE.match(p.name)
        if m and p.is_file():
            groups[m["base"]][int(m["i"])] = p
            totals[m["base"]] = int(m["n"])

    if not groups:
        print("Không thấy file dạng *.partNNNofMMM nào trong", src)
        sys.exit(1)

    ok = True
    for base, parts in sorted(groups.items()):
        n = totals[base]
        missing = [i for i in range(1, n + 1) if i not in parts]
        if missing:
            print(f"[!] {base}: còn thiếu phần {missing} (cần đủ {n} phần)")
            ok = False
            continue
        dest = out / base
        h = hashlib.sha256()
        with open(dest, "wb") as w:
            for i in range(1, n + 1):
                with open(parts[i], "rb") as r:
                    for block in iter(lambda: r.read(1 << 20), b""):
                        w.write(block)
                        h.update(block)
        print(f"[OK] {dest}  ({n} phần)  sha256 {h.hexdigest()[:16]}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
