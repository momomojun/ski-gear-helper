"""命令行入口。

  python -m skideals serve [--open]        启动网页（默认 http://127.0.0.1:8765）
  python -m skideals crawl [id ...]        抓取全部（或指定）网站
  python -m skideals check-site <网址>     检测一个网站是否可信
  python -m skideals check-retailers       重新核验注册表里的全部网站
  python -m skideals stats                 查看数据库统计
  python -m skideals discover <店铺网址>   Shopify 店铺：自动找出各分类的 collection，生成 categories.toml 配置片段
  python -m skideals renormalize           标准化规则改进后，用新规则重算已有商品的型号/分组（不用重新抓取）
  python -m skideals audit [分类…]          数据质量自检：可能分错类、品牌写法乱、价格异常的商品
  python -m skideals specs                 双板规格补全：缺腰宽的型号去商品页规格表里读
  python -m skideals snapshot export       数据库 → snapshot/（仓库里的文本快照，不含关注/提醒/设置）
  python -m skideals snapshot import       snapshot/ → 数据库（新电脑 clone 下来后还原全部历史数据）
  python -m skideals build-site            生成在线只读版静态网站（默认从 snapshot/ 还原，输出到 public/）
  python -m skideals publish               导出快照并提交、推送到 GitHub（Vercel 收到后自动重新部署）
  python -m skideals release pack          数据库 → data/release/ 数据包（tar.gz + sha256 + manifest.json）
  python -m skideals release summary       显示数据包摘要（发布前确认用，不上传）
  python -m skideals release publish       用 gh 上传数据包到 GitHub Release（先确认，--yes 跳过）
  python -m skideals release pull          从 GitHub Release 下载最新数据包导入本地数据库
  python -m skideals push-turso [--full]   把本地数据库里有变化的数据推到 Turso（需要 TURSO_DATABASE_URL / TURSO_AUTH_TOKEN）
"""
from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows 控制台默认 GBK，避免中文/特殊字符报错
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="skideals", description="滑雪装备比价工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="启动网页")
    s.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    s.add_argument("--port", type=int, default=None)
    c = sub.add_parser("crawl", help="抓取价格")
    c.add_argument("ids", nargs="*", help="只抓这些零售商 id（默认全部）")
    c.add_argument("-c", "--category", action="append", help="只抓这些分类（可重复），如 -c jacket -c goggle")
    k = sub.add_parser("check-site", help="检测网站可信度")
    k.add_argument("url")
    sub.add_parser("check-retailers", help="核验注册表里的全部网站")
    sub.add_parser("stats", help="数据库统计")
    d = sub.add_parser("discover", help="Shopify 店铺分类自动发现")
    d.add_argument("url")
    rn = sub.add_parser("renormalize", help="用新规则重算已有商品的型号/分组")
    rn.add_argument("--brand", help="只整理一个品牌，适合局部规则修复")
    sub.add_parser("specs", help="双板规格补全（读商品页里的腰宽）")
    a = sub.add_parser("audit", help="数据质量自检")
    a.add_argument("categories", nargs="*")
    sn = sub.add_parser("snapshot", help="数据快照：导出 / 还原")
    sn.add_argument("action", choices=["export", "import"])
    sn.add_argument("--dir", help="快照目录（默认 snapshot/）")
    sn.add_argument("--db", help="数据库文件（默认 data/skideals.db）")
    sn.add_argument("--force", action="store_true", help="import 时覆盖已有数据（会先备份）")
    bs = sub.add_parser("build-site", help="生成在线只读版静态网站")
    bs.add_argument("--out", default="public", help="输出目录（默认 public/）")
    bs.add_argument("--snapshot", help="快照目录（默认 snapshot/）")
    bs.add_argument("--db", help="直接用这个数据库生成，不从快照还原（本地预览用）")
    bs.add_argument("--from-release", action="store_true", help="从 GitHub Release 的数据包生成（下载失败就报错退出）")
    bs.add_argument("--archive", help="从本地的数据包文件（release pack 生成的 tar.gz）生成")
    bs.add_argument("--repo", help="--from-release 用哪个仓库（默认 SKIDEALS_RELEASE_REPO 或 momomojun/ski-gear-helper）")
    bs.add_argument("--tag", default="data-latest", help="--from-release 用哪个 release（默认 data-latest）")
    rl = sub.add_parser("release", help="数据包：打包 / 发布到 GitHub Release / 下载导入")
    rl.add_argument("action", choices=["pack", "summary", "publish", "pull"])
    rl.add_argument("--repo", help="GitHub 仓库 拥有者/名称（publish 默认 git origin，pull 默认 momomojun/ski-gear-helper；"
                                   "都可以用环境变量 SKIDEALS_RELEASE_REPO 覆盖）")
    rl.add_argument("--tag", default="data-latest", help="pull 用哪个 release（默认 data-latest）")
    rl.add_argument("--db", help="数据库文件（默认 data/skideals.db）")
    rl.add_argument("--out", help="数据包目录（默认 data/release/）")
    rl.add_argument("--force", action="store_true", help="pack：抓取还在进行也打包；pull：本地数据不比它旧也覆盖（会先备份）")
    rl.add_argument("--yes", action="store_true", help="publish：不再询问，直接发布（给 CI 用）")
    rl.add_argument("--no-latest", action="store_true", help="publish：只发 data-<日期>，不更新 data-latest")
    rl.add_argument("--allow-suspicious", action="store_true",
                    help="publish --yes：健康检查发现商品数骤降时也发布（默认拒绝）")
    pt = sub.add_parser("push-turso", help="把本地数据推到 Turso 云端数据库")
    pt.add_argument("--full", action="store_true", help="忽略推送记录，所有行重推一遍")
    pb = sub.add_parser("publish", help="导出快照并提交、推送")
    pb.add_argument("--no-push", action="store_true", help="只提交，不推送")
    pb.add_argument("--force", action="store_true", help="抓取还在进行时也导出")
    args = ap.parse_args(argv)

    if args.cmd == "build-site":   # 必须在导入 db/config 之前设好环境变量
        return _build_site(args)

    if args.cmd in ("serve", "crawl"):  # 新 clone 下来第一次运行：先用仓库里的快照把数据库建起来
        from . import snapshot
        snapshot.bootstrap_if_empty()
    if args.cmd == "release":
        return _release(args)
    if args.cmd == "snapshot":
        # 必须在 db.init() 之前：init 会先建一个空库并占着连接，Windows 上 import 就删不掉、换不了这个文件
        from . import snapshot
        if args.action == "export":
            snapshot.export(args.db, args.dir)
        else:
            snapshot.import_(args.dir, args.db, force=args.force)
        return 0
    from . import db
    db.init()
    if args.cmd == "publish":
        return _publish(args)
    if args.cmd == "push-turso":
        from . import turso
        turso.push(full=args.full)
        return 0
    elif args.cmd == "serve":
        from .server import serve
        serve(open_browser=args.open, port=args.port)
    elif args.cmd == "crawl":
        from .crawl import run_crawl
        summary = run_crawl(args.ids or None, args.category or None)
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    elif args.cmd == "check-site":
        from .trust import check_site, format_report
        print(format_report(check_site(args.url)))
    elif args.cmd == "check-retailers":
        from .trust import check_all_retailers
        check_all_retailers(verbose=True)
    elif args.cmd == "discover":
        from .discover import discover
        print(discover(args.url))
    elif args.cmd == "renormalize":
        from .maintenance import renormalize
        renormalize(brand=args.brand)
    elif args.cmd == "specs":
        from .specs import backfill
        backfill()
    elif args.cmd == "audit":
        from .audit import run
        print(run(args.categories or None))
    elif args.cmd == "stats":
        with db.connect() as conn:
            for row in conn.execute("""SELECT r.id, r.last_status, COUNT(l.id) n,
                                        SUM(l.available) avail, SUM(l.compare_at IS NOT NULL) disc
                                       FROM retailers r LEFT JOIN listings l ON l.retailer_id=r.id AND l.active=1
                                       GROUP BY r.id ORDER BY n DESC"""):
                print(dict(row))
    return 0


def _release(args) -> int:
    from . import release
    try:
        if args.action == "pack":
            if not args.force and _crawl_running(args.db):
                return 1
            rel = release.pack(args.db, args.out)
            _print_summary(release, rel, args)
        elif args.action == "summary":
            _print_summary(release, release.latest_pack(args.out), args)
        elif args.action == "publish":
            r = release.publish(args.repo, args.out, latest=not args.no_latest, yes=args.yes,
                                allow_suspicious=args.allow_suspicious)
            return 0 if r["status"] == "published" else 1
        else:
            r = release.pull(args.repo, args.tag, args.db, force=args.force)
            print(json.dumps(r, ensure_ascii=False))
    except (release.ReleaseError, FileNotFoundError, ValueError) as e:   # ValueError 含快照校验失败
        print(f"✗ {e}", file=sys.stderr)
        return 1
    return 0


def _print_summary(release, rel: dict, args) -> None:
    """发布前摘要（含和上一版 data-latest 的健康检查）；只读，不上传。"""
    repo, prev = "（未指定仓库，用 --repo）", None
    try:
        repo = release.publish_repo(args.repo)
        prev = release.fetch_manifest(repo, release.LATEST_TAG, timeout=15)
    except release.ReleaseError:
        pass   # 第一次发布 / 断网：摘要里会写“这是第一版”
    print("\n" + release.summary(rel, repo, prev, latest=not args.no_latest))
    print(f"本地数据包：{rel['path']}")


def _crawl_running(db_path=None) -> bool:
    """数据库里有 6 小时内开始、还没结束的抓取：这时导出的数据只有一半。"""
    import sqlite3
    from pathlib import Path
    from .config import DB_PATH
    p = Path(db_path or DB_PATH)
    if not p.exists():
        return False
    from contextlib import closing
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as c:
        try:
            run = c.execute("SELECT started_at FROM crawl_runs WHERE status='running' "
                            "AND started_at > datetime('now', 'localtime', '-6 hours') ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            return False
    if run:
        print(f"抓取还在进行（{run[0]} 开始），等它结束再打包；确定要现在打包请加 --force")
    return bool(run)


def _build_site(args) -> int:
    import os
    import tarfile
    import tempfile
    from datetime import datetime
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    snap = Path(args.snapshot or root / "snapshot")
    os.environ["SKIDEALS_OFFLINE"] = "1"   # 汇率等只用快照里的，构建时不联网
    # SKIDEALS_DB 必须在导入 release / snapshot / db 之前设好：config.DB_PATH 在第一次导入时就定下来了
    if args.db:
        os.environ["SKIDEALS_DB"] = str(Path(args.db).resolve())
    else:
        os.environ["SKIDEALS_DB"] = str(Path(tempfile.mkdtemp(prefix="skideals-build-")) / "site.db")
    if args.from_release or args.archive:
        from . import release
        tmpdir = Path(tempfile.mkdtemp(prefix="skideals-release-"))
        try:
            if args.archive:
                snap = release.extract(args.archive, tmpdir)
            else:
                snap, _ = release.fetch_snapshot(tmpdir, args.repo, args.tag)
        except (release.ReleaseError, OSError, tarfile.TarError) as e:
            print(f"✗ 数据包不可用：{e}", file=sys.stderr)
            return 1
    if args.db:
        import sqlite3
        with sqlite3.connect(f"file:{Path(args.db).as_posix()}?mode=ro", uri=True) as c:
            day = (c.execute("SELECT MAX(last_seen) FROM listings").fetchone()[0] or "")[:10]
        info = {"data_day": day or None, "exported_at": None}
    else:
        manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
        info = {"data_day": manifest.get("data_day"), "exported_at": manifest.get("exported_at")}
    if info["data_day"]:
        os.environ["SKIDEALS_TODAY"] = info["data_day"]   # “几天前降价”按数据日期算，不按构建那天算
    info["built_at"] = datetime.now().isoformat(timespec="seconds")
    from . import snapshot
    if not args.db:
        snapshot.import_(snap, os.environ["SKIDEALS_DB"])
    from . import db, site
    db.init()
    site.build(args.out, info)
    return 0


def _publish(args) -> int:
    """导出快照 → git 只提交 snapshot/ → 推送。代码改动不会被顺带提交。"""
    import subprocess
    from pathlib import Path
    from . import db, snapshot
    root = Path(__file__).resolve().parent.parent
    with db.connect() as conn:
        run = conn.execute("SELECT id, started_at FROM crawl_runs WHERE status='running' "
                           "AND started_at > datetime('now', 'localtime', '-6 hours') ORDER BY id DESC LIMIT 1").fetchone()
    if run and not args.force:
        print(f"抓取还在进行（{run['started_at']} 开始），等它结束再发布；确定要现在发布请加 --force")
        return 1
    manifest = snapshot.export()

    def git(*a, check=True):
        return subprocess.run(["git", *a], cwd=root, check=check, text=True, encoding="utf-8",
                              capture_output=True)

    git("add", "-A", "--", "snapshot")
    if not git("diff", "--cached", "--quiet", "--", "snapshot", check=False).returncode:
        print("快照和上次一样，没有需要提交的变化")
        return 0
    msg = f"数据快照 {manifest.get('data_day') or ''}".strip()
    r = git("commit", "-m", msg, "--", "snapshot", check=False)
    if r.returncode:
        print(r.stdout + r.stderr)
        return r.returncode
    print(f"已提交：{msg}")
    if args.no_push:
        return 0
    r = git("push", check=False)
    print((r.stdout + r.stderr).strip() or "已推送")
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main())
