"""全量离线测试入口：依次运行 tests/ 下所有 selftest* 与契约测试，以及 main.py selftest / verify。

用法：python -X utf8 tests\\run_all.py
"""
from __future__ import annotations

import io
import subprocess
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent


def main() -> int:
    scripts: list[tuple[str, list[str]]] = []
    for p in sorted(TESTS_DIR.glob("selftest*.py")):
        if p.name == "selftest.py":
            continue  # 由 main.py selftest 覆盖
        scripts.append((p.name, [sys.executable, "-X", "utf8", str(p)]))
    for p in sorted(TESTS_DIR.glob("test_*.py")):
        scripts.append((p.name, [sys.executable, "-X", "utf8", str(p)]))
    scripts.append(("main.py selftest", [sys.executable, "-X", "utf8", str(ROOT / "src" / "main.py"), "selftest"]))
    scripts.append(("main.py verify", [sys.executable, "-X", "utf8", str(ROOT / "src" / "main.py"), "verify"]))

    failed: list[tuple[str, int, str]] = []
    t0 = time.monotonic()
    for name, cmd in scripts:
        st = time.monotonic()
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        dt = time.monotonic() - st
        status = "PASS" if res.returncode == 0 else f"FAIL({res.returncode})"
        tail = (res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "")
        print(f"[{status:7s}] {name:<32s} ({dt:4.1f}s) {tail}")
        if res.returncode != 0:
            failed.append((name, res.returncode, (res.stdout + "\n" + res.stderr)[-1200:]))

    print("=" * 72)
    print(f"总计 {len(scripts)} 套测试，通过 {len(scripts) - len(failed)}，失败 {len(failed)}（耗时 {time.monotonic() - t0:.1f}s）")
    if failed:
        for name, code, out in failed:
            print(f"\n--- 失败详情: {name} (exit={code}) ---\n{out}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
