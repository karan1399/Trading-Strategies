#!/usr/bin/env python3
"""
clear_cache_memory.py — Workspace Cache & Memory Cleaner
=========================================================
SOP v2.1.0 | Mandatory Pre-Wake & Timer-Expiration Maintenance Tool

Actions:
  1. Purges Python bytecode cache (__pycache__, *.pyc, *.pyo) across the workspace.
  2. Purges Next.js compilation / data cache (.next/cache) to prevent stale state.
  3. Trims process RAM working sets via Windows PSAPI (EmptyWorkingSet).
  4. Forces Python garbage collection (gc.collect).
"""

import os
import sys
import gc
import shutil
import ctypes
from pathlib import Path

WORKSPACE = Path(os.path.abspath(__file__)).parent.parent

def clear_python_cache():
    removed_dirs = 0
    removed_files = 0
    for root, dirs, files in os.walk(WORKSPACE):
        if "node_modules" in root or ".git" in root:
            continue
        for d in list(dirs):
            if d == "__pycache__":
                target = Path(root) / d
                try:
                    shutil.rmtree(target, ignore_errors=True)
                    removed_dirs += 1
                except Exception:
                    pass
        for f in files:
            if f.endswith((".pyc", ".pyo")):
                target = Path(root) / f
                try:
                    target.unlink(missing_ok=True)
                    removed_files += 1
                except Exception:
                    pass
    return removed_dirs, removed_files

def clear_nextjs_cache():
    cache_dir = WORKSPACE / ".next" / "cache"
    removed = False
    if cache_dir.exists():
        try:
            shutil.rmtree(cache_dir, ignore_errors=True)
            removed = True
        except Exception:
            pass
    return removed

def trim_memory():
    trimmed_processes = 0
    gc.collect()
    if sys.platform == "win32":
        try:
            # 1. EmptyWorkingSet for current process
            current_process = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.psapi.EmptyWorkingSet(current_process)
            trimmed_processes += 1
        except Exception:
            pass

        # 2. Iterate and trim working sets across userland memory-heavy processes
        try:
            import psutil
            psapi = ctypes.windll.psapi
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_INFORMATION = 0x0400
            PROCESS_SET_QUOTA = 0x0100

            for p in psutil.process_iter(['pid', 'name']):
                try:
                    name = p.info['name'].lower()
                    if any(target in name for target in ['node', 'chrome', 'python', 'language_server', 'antigravity']):
                        hProcess = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA, False, p.info['pid'])
                        if hProcess:
                            psapi.EmptyWorkingSet(hProcess)
                            kernel32.CloseHandle(hProcess)
                            trimmed_processes += 1
                except Exception:
                    pass
        except Exception:
            # Fallback to powershell if psutil fails
            try:
                import subprocess
                cmd = "Get-Process -Name python, node, chrome -ErrorAction SilentlyContinue | ForEach-Object { [System.GC]::Collect(); $_.EmptyWorkingSet() }"
                subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, timeout=5)
            except Exception:
                pass
    return trimmed_processes

def rotate_cloudflare_ip():
    """
    Rotates local public IP via Cloudflare WARP client.
    Ensures mode=warp, disconnects, reconnects, and verifies fresh Anycast egress IP.
    """
    import subprocess
    import time
    import requests

    warp_cli = r"C:\Program Files\Cloudflare\Cloudflare WARP\warp-cli.exe"
    if not os.path.exists(warp_cli):
        import shutil
        warp_cli = shutil.which("warp-cli") or warp_cli

    if not os.path.exists(warp_cli):
        return {"status": "skipped", "reason": "warp-cli not found"}

    def get_trace():
        try:
            t = requests.get("https://cloudflare.com/cdn-cgi/trace", timeout=5).text
            d = dict(line.split("=", 1) for line in t.splitlines() if "=" in line)
            v4 = ""
            try:
                v4 = requests.get("https://api4.ipify.org?format=json", timeout=3).json().get("ip", "")
            except Exception:
                pass
            return {
                "ip": d.get("ip"),
                "ipv4": v4,
                "warp": d.get("warp"),
                "colo": d.get("colo"),
                "loc": d.get("loc")
            }
        except Exception as e:
            return {"error": str(e)}

    before = get_trace()
    try:
        # Ensure mode is warp
        subprocess.run([warp_cli, "mode", "warp"], capture_output=True, timeout=10)
        # Disconnect & Reconnect to rotate Anycast egress route
        subprocess.run([warp_cli, "disconnect"], capture_output=True, timeout=10)
        time.sleep(1.5)
        subprocess.run([warp_cli, "connect"], capture_output=True, timeout=10)
        time.sleep(2.5)
        after = get_trace()

        rotated = before.get("ip") != after.get("ip") or (before.get("ipv4") and after.get("ipv4") and before.get("ipv4") != after.get("ipv4"))
        return {
            "status": "success" if after.get("warp") == "on" else "warning",
            "before": before,
            "after": after,
            "rotated": rotated
        }
    except Exception as e:
        return {"status": "error", "error": str(e), "before": before}

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Workspace Cache, RAM & Cloudflare IP Optimizer")
    parser.add_argument("--skip-ip", action="store_true", help="Skip Cloudflare IP rotation")
    parser.add_argument("--ip-only", action="store_true", help="Only rotate Cloudflare IP")
    args = parser.parse_args()

    print("═" * 70)
    print("  SYSTEM OPTIMIZER: RAM & CLOUDFLARE IP ROTATION")
    print("═" * 70)

    if not args.ip_only:
        import psutil
        mem_before = psutil.virtual_memory()
        py_dirs, py_files = clear_python_cache()
        next_cleared = clear_nextjs_cache()
        proc_trimmed = trim_memory()
        mem_after = psutil.virtual_memory()

        freed_mb = round((mem_before.used - mem_after.used) / (1024 * 1024), 1)
        print(f"  • Python Cache Cleared    : {py_dirs} __pycache__ dirs, {py_files} .pyc files")
        print(f"  • Next.js Cache Cleared   : {'.next/cache purged' if next_cleared else 'None / Already clean'}")
        print(f"  • Working Sets Trimmed    : {proc_trimmed} processes optimized")
        print(f"  • RAM Usage Before / After: {round(mem_before.used/(1024**3), 2)} GB ({mem_before.percent}%) -> {round(mem_after.used/(1024**3), 2)} GB ({mem_after.percent}%)")
        print(f"  • RAM Reclaimed           : {freed_mb} MB")

    if not args.skip_ip:
        print("  • Rotating Cloudflare IP  ...")
        ip_res = rotate_cloudflare_ip()
        if ip_res.get("status") == "success":
            before_ip = ip_res.get("before", {}).get("ipv4") or ip_res.get("before", {}).get("ip")
            after_ip = ip_res.get("after", {}).get("ipv4") or ip_res.get("after", {}).get("ip")
            colo = ip_res.get("after", {}).get("colo")
            loc = ip_res.get("after", {}).get("loc")
            print(f"  • Cloudflare IP Rotated   : {before_ip} -> {after_ip} (Colo: {colo}, Loc: {loc}) [WARP: ON]")
        else:
            print(f"  • Cloudflare IP Status    : {ip_res.get('status')} - {ip_res}")

    print("═" * 70)
    return 0

if __name__ == "__main__":
    sys.exit(main())
