"""环境检查：Python 版本、虚拟环境、依赖、gh 登录、git 状态、本地数据库。输出一段 JSON，ok=false 时看 problems。

    python <技能目录>/scripts/check_env.py        （在项目根目录运行；系统自带的 python3 / py 也能跑）
"""
import json
import os
import shutil
import sqlite3
from contextlib import closing
import subprocess
import sys
from pathlib import Path


def run(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)


def main():
    root = Path.cwd()
    out = {"ok": True, "problems": [], "root": str(root)}

    def problem(msg):
        out["ok"] = False
        out["problems"].append(msg)

    if not (root / "skideals").is_dir() or not (root / "config" / "retailers.toml").exists():
        problem("当前目录不是 ski-gear-helper 项目根目录（找不到 skideals/ 和 config/retailers.toml）")
    out["python"] = {"version": sys.version.split()[0], "ok": sys.version_info >= (3, 11)}
    win = os.name == "nt"
    venv_py = root / ".venv" / ("Scripts/python.exe" if win else "bin/python")
    out["venv"] = {"python": str(venv_py), "exists": venv_py.exists(),
                   "PY": ".venv\\Scripts\\python" if win else ".venv/bin/python"}
    if venv_py.exists():
        code, text = run([str(venv_py), "-c", "import sys; print(sys.version.split()[0])"])
        out["venv"]["version"] = text
        if code or tuple(int(x) for x in text.split(".")[:2]) < (3, 11):
            problem(f"虚拟环境里的 Python 是 {text}，需要 3.11+：删掉 .venv 用新版 Python 重建")
        code, text = run([str(venv_py), "-c", "import fastapi, uvicorn, curl_cffi, selectolax, pytest"])
        out["deps"] = {"ok": code == 0, "detail": text[-300:]}
        if code:
            problem(f"依赖不全：运行 {out['venv']['PY']} -m pip install -r requirements.txt")
    else:
        if not out["python"]["ok"]:
            problem(f"系统 Python 是 {out['python']['version']}，需要 3.11+")
        problem("没有 .venv：" + ("py -3 -m venv .venv" if win else "python3 -m venv .venv")
                + f"，然后 {out['venv']['PY']} -m pip install -r requirements.txt")
    gh = shutil.which("gh")
    out["gh"] = {"installed": bool(gh), "logged_in": False}
    if gh:
        code, text = run([gh, "auth", "status"])
        out["gh"]["logged_in"] = code == 0
    out["gh"]["note"] = "只有发布时需要" if out["gh"]["logged_in"] else (
        "发布前需要：" + ("gh auth login" if gh else ("winget install GitHub.cli" if win else "brew install gh")
                          + "，然后 gh auth login"))
    code, branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    _, status = run(["git", "status", "--porcelain"])
    out["git"] = {"branch": branch if code == 0 else None, "clean": code == 0 and not status,
                  "changed_files": len(status.splitlines()) if code == 0 else None}
    db = Path(os.environ.get("SKIDEALS_DB") or root / "data" / "skideals.db")
    out["db"] = {"path": str(db), "exists": db.exists()}
    if db.exists():
        try:
            with closing(sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True)) as c:
                n, last = c.execute("SELECT COUNT(*), MAX(last_seen) FROM listings WHERE active=1").fetchone()
                running = c.execute("SELECT COUNT(*) FROM crawl_runs WHERE status='running' AND "
                                    "started_at > datetime('now','localtime','-6 hours')").fetchone()[0]
            out["db"].update(active_listings=n, data_day=(last or "")[:10] or None, crawl_running=bool(running))
        except sqlite3.Error as e:
            out["db"]["error"] = str(e)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    sys.exit(main())
