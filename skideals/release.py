"""数据包：数据库 ⇄ GitHub Release 上的压缩包。

快照（snapshot/ 的 JSON Lines）原样打成一个 tar.gz，发布到 GitHub Release，谁都能直接下载：

    python -m skideals release pack                 数据库 → data/release/skideals-data-<数据日期>.tar.gz（+ .sha256、manifest.json）
    python -m skideals release publish [--repo o/r] 用 gh 上传到 Release：data-<数据日期>（按日期留档）+ data-latest（滚动、覆盖）
    python -m skideals release pull [--repo o/r]    下载最新数据包 → 校验 sha256 → 导入本地数据库（已有数据先备份）

Release 里的文件（<包> = skideals-data-<日期>-<sha256 前 12 位>.tar.gz，按内容命名，永不覆盖）：
    data-<日期>/   <包>、<包>.sha256、manifest.json
    data-latest/  同上，另加固定文件名的 skideals-data.tar.gz（+ .sha256，部署方可以写死下载链接）、
                  ski-gear-crawl-skill.zip（AI 抓价技能包）
manifest.json = 快照的 manifest（数据日期、各表行数、每个文件的 sha256…）+ archive（指向 <包>）/ sha256 / size / stats。
上传顺序：先传压缩包，最后传 manifest.json；之后删掉更早的 <包>（保留上一版）。

压缩包里只有一个 snapshot/ 目录，内容和 `snapshot export` 完全一样（不含关注 / 提醒 / 设置）。
下载只用标准库（urllib）；公开仓库的 Release 下载不需要 token。上传用 GitHub 官方的 gh 命令行。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR, ROOT

RELEASE_FORMAT = 1
DEFAULT_REPO = "momomojun/ski-gear-helper"   # 下载默认从原仓库拉；SKIDEALS_RELEASE_REPO 或 --repo 可以换
LATEST_TAG = "data-latest"
LATEST_ARCHIVE = "skideals-data.tar.gz"
SKILL_DIR = ROOT / "skills" / "ski-gear-crawl"
SKILL_ZIP = "ski-gear-crawl-skill.zip"
OUT_DIR = DATA_DIR / "release"
_TIMEOUT = 30


class ReleaseError(RuntimeError):
    """数据包相关的、可以直接给用户看的错误。"""


def default_repo() -> str:
    return os.environ.get("SKIDEALS_RELEASE_REPO") or DEFAULT_REPO


def _base_url() -> str:
    # 测试 / 镜像用：SKIDEALS_RELEASE_BASE=file:///某目录 时从本地“假 Release”读，目录结构同 GitHub
    return (os.environ.get("SKIDEALS_RELEASE_BASE") or "https://github.com").rstrip("/")


def asset_url(repo: str, tag: str, name: str) -> str:
    return f"{_base_url()}/{repo}/releases/download/{tag}/{name}"


def archive_name(data_day: str | None) -> str:
    return f"skideals-data-{data_day or 'unknown'}.tar.gz"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


# ---------------------------------------------------------------- pack

_FAILED = ("error", "blocked", "robots", "empty")
# 发布前健康检查：某个 网站×分类 的在架商品比上一版 data-latest 掉到一半以下（且上一版至少 20 个）就算可疑
SUSPECT_RATIO = 0.5
SUSPECT_MIN_BASE = 20


def data_stats(db_path: Path | str) -> dict:
    """发布前给人看的摘要：有数据的网站数、在架商品数、最近一次抓取失败的网站。"""
    # closing：sqlite3 的 with 只管事务不关连接；Windows 上连接不关，后面就没法替换 / 删除这个文件
    with closing(sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)) as c:
        # 和网页一致：只算启用网站的在架商品
        sites, active = c.execute("SELECT COUNT(DISTINCT l.retailer_id), COUNT(*) FROM listings l "
                                  "JOIN retailers r ON r.id=l.retailer_id WHERE l.active=1 AND r.enabled=1").fetchone()
        enabled = c.execute("SELECT COUNT(*) FROM retailers WHERE enabled=1").fetchone()[0]
        failed = [{"id": r[0], "status": r[1], "msg": (r[2] or "")[:160]} for r in c.execute(
            f"SELECT id, last_status, last_msg FROM retailers WHERE enabled=1 AND last_status IN "
            f"({','.join('?' * len(_FAILED))}) ORDER BY id", _FAILED)]
        by_site_cat = {f"{r[0]}/{r[1]}": r[2] for r in c.execute(
            "SELECT l.retailer_id, l.category, COUNT(*) FROM listings l JOIN retailers r ON r.id=l.retailer_id "
            "WHERE l.active=1 AND r.enabled=1 GROUP BY 1, 2 ORDER BY 1, 2")}
    return {"sites_with_data": sites, "enabled_sites": enabled, "active_listings": active, "failed_sites": failed,
            "by_site_cat": by_site_cat}


def suspects(rel: dict, previous: dict | None) -> list[dict] | None:
    """和上一版比，商品数骤降的 网站×分类。上一版没有分项统计时返回 None（无法比较）。"""
    before = ((previous or {}).get("stats") or {}).get("by_site_cat")
    if before is None:
        return None
    now = (rel.get("stats") or {}).get("by_site_cat") or {}
    out = [{"key": k, "before": b, "now": now.get(k, 0)} for k, b in before.items()
           if b >= SUSPECT_MIN_BASE and now.get(k, 0) < b * SUSPECT_RATIO]
    return sorted(out, key=lambda x: (x["now"] - x["before"], x["key"]))


def pack(db_path: Path | str | None = None, out_dir: Path | str | None = None, log=print) -> dict:
    """数据库 → 快照 → tar.gz。返回 release manifest（含 archive 文件路径 path）。"""
    from . import snapshot
    from .config import DB_PATH
    out = Path(out_dir or OUT_DIR)
    out.mkdir(parents=True, exist_ok=True)
    db_path = Path(db_path or DB_PATH)
    with tempfile.TemporaryDirectory(prefix="skideals-pack-") as tmp:
        snap = Path(tmp) / "snapshot"
        manifest = snapshot.export(db_path, snap, log=log)
        name = archive_name(manifest.get("data_day"))
        archive = out / name
        part = archive.with_name(name + ".part")
        with tarfile.open(part, "w:gz", compresslevel=9) as tar:
            # 固定顺序、去掉属主信息：同样的数据打出来的内容一样，也不泄露本机用户名
            for p in [snap, *sorted(snap.rglob("*"))]:
                info = tar.gettarinfo(p, arcname=p.relative_to(tmp).as_posix())
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                if p.is_file():
                    with open(p, "rb") as f:
                        tar.addfile(info, f)
                else:
                    tar.addfile(info)
        os.replace(part, archive)
    digest = sha256_file(archive)
    _write_text(archive.with_name(name + ".sha256"), f"{digest}  {name}\n")
    rel = {**manifest, "release_format": RELEASE_FORMAT, "archive": name, "sha256": digest,
           "size": archive.stat().st_size, "stats": data_stats(db_path), "packed_at": datetime.now().isoformat(timespec="seconds")}
    _write_text(out / "manifest.json", json.dumps(rel, ensure_ascii=False, indent=1) + "\n")
    log(f"数据包已生成：{archive}（{rel['size'] / 1e6:.1f} MB，sha256 {digest[:12]}…）")
    return {**rel, "path": str(archive)}


def latest_pack(out_dir: Path | str | None = None) -> dict:
    """data/release/ 里最近一次 pack 的结果（manifest.json 指向的那个包）。"""
    out = Path(out_dir or OUT_DIR)
    mf = out / "manifest.json"
    if not mf.exists():
        raise ReleaseError(f"{out} 里还没有数据包，先运行 python -m skideals release pack")
    rel = json.loads(mf.read_text(encoding="utf-8"))
    archive = out / rel["archive"]
    if not archive.exists() or sha256_file(archive) != rel["sha256"]:
        raise ReleaseError(f"{archive} 不存在或和 manifest.json 对不上，重新运行 release pack")
    return {**rel, "path": str(archive)}


def build_skill_zip(out_dir: Path | str, skill_dir: Path | str | None = None) -> Path:
    """skills/ski-gear-crawl/ → ski-gear-crawl-skill.zip（解压后是一个 ski-gear-crawl/ 目录）。"""
    src = Path(skill_dir or SKILL_DIR)
    if not (src / "SKILL.md").exists():
        raise ReleaseError(f"找不到技能 {src / 'SKILL.md'}")
    dest = Path(out_dir) / SKILL_ZIP
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(src.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                z.write(p, (Path(src.name) / p.relative_to(src)).as_posix())
    return dest


# ---------------------------------------------------------------- publish（gh）

def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", capture_output=True)
    if check and r.returncode:
        raise ReleaseError(f"命令失败：{' '.join(cmd)}\n{(r.stderr or r.stdout).strip()}")
    return r


def _parse_github_repo(url: str) -> str | None:
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url.strip())
    return f"{m[1]}/{m[2]}" if m else None


def origin_repo() -> str | None:
    try:
        r = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT, text=True, capture_output=True)
    except OSError:
        return None
    return _parse_github_repo(r.stdout) if r.returncode == 0 else None


def publish_repo(repo: str | None = None) -> str:
    """发布到哪：--repo > SKIDEALS_RELEASE_REPO > git 的 origin。"""
    repo = repo or os.environ.get("SKIDEALS_RELEASE_REPO") or origin_repo()
    if not repo:
        raise ReleaseError("不知道发布到哪个仓库：加 --repo 拥有者/仓库名，或设置环境变量 SKIDEALS_RELEASE_REPO")
    return repo


def check_gh() -> str:
    gh = shutil.which("gh")
    if not gh:
        raise ReleaseError("没找到 GitHub 命令行 gh。安装：https://cli.github.com/"
                           "（Windows：winget install GitHub.cli；macOS：brew install gh），然后运行 gh auth login")
    if _run([gh, "auth", "status"], check=False).returncode:
        raise ReleaseError("gh 还没登录 GitHub：先运行 gh auth login（需要对目标仓库有写权限）")
    return gh


def _notes(rel: dict, tag: str) -> str:
    counts = rel.get("counts") or {}
    lines = [f"滑雪装备价格数据包，数据日期 {rel.get('data_day')}（导出于 {rel.get('exported_at')}）。", "",
             f"商品 {counts.get('listings', 0):,} 条，价格历史 {counts.get('price_history', 0):,} 条，"
             f"网站 {counts.get('retailers', 0)} 家。不含任何个人数据（关注 / 提醒 / 设置）。", "",
             f"导入本地：`python -m skideals release pull`；sha256：`{rel.get('sha256')}`"]
    if tag == LATEST_TAG:
        lines += ["", "这个 release 会被每次发布覆盖，文件名固定，可以直接写死下载链接。"]
    return "\n".join(lines)


def _ensure_release(gh: str, repo: str, tag: str, title: str, notes: str) -> None:
    if _run([gh, "release", "view", tag, "-R", repo], check=False).returncode == 0:
        _run([gh, "release", "edit", tag, "-R", repo, "--title", title, "--notes", notes])
        return
    # --latest=false：数据 release 不抢仓库首页的“Latest”（那是给代码版本用的）
    _run([gh, "release", "create", tag, "-R", repo, "--title", title, "--notes", notes, "--latest=false"])


_ARCHIVE_RE = re.compile(r"^skideals-data-.+-[0-9a-f]{12}\.tar\.gz(\.sha256)?$")


def _upload(gh: str, repo: str, tag: str, files: list[Path], manifest: Path, keep: set) -> None:
    """先传数据文件，最后传 manifest.json；然后删掉这个 release 里更早的按内容命名的旧压缩包。"""
    _run([gh, "release", "upload", tag, "-R", repo, "--clobber", *map(str, files)])
    _run([gh, "release", "upload", tag, "-R", repo, "--clobber", str(manifest)])
    r = _run([gh, "release", "view", tag, "-R", repo, "--json", "assets", "-q", ".assets[].name"], check=False)
    keep_names = {n for k in keep if k for n in (k, k + ".sha256")}
    for name in (r.stdout or "").split():
        if _ARCHIVE_RE.match(name) and name not in keep_names:
            _run([gh, "release", "delete-asset", tag, name, "-R", repo, "-y"], check=False)


def summary(rel: dict, repo: str, previous: dict | None, latest: bool = True) -> str:
    """发布前的摘要：给人确认用（命令行和 AI 技能都展示这一段）。"""
    st = rel.get("stats") or {}
    n = st.get("active_listings")
    lines = [f"数据日期：{rel.get('data_day')}",
             f"网站：{st.get('sites_with_data', '?')} 家有在架商品（启用 {st.get('enabled_sites', '?')} 家）",
             f"在架商品：{n if n is not None else '?'}（快照里商品记录 {(rel.get('counts') or {}).get('listings', '?')} 条）"]
    if previous:
        pn = (previous.get("stats") or {}).get("active_listings")
        if n is not None and pn is not None:
            lines.append(f"和 {repo} 当前 {LATEST_TAG}（{previous.get('data_day')}）相比：在架商品 {n - pn:+d}（{pn} → {n}）")
        else:
            lines.append(f"{repo} 当前 {LATEST_TAG} 的数据日期 {previous.get('data_day')}（旧版数据包没有商品统计，无法对比）")
    else:
        lines.append(f"{repo} 还没有 {LATEST_TAG}（或拿不到），这是第一版")
    sus = suspects(rel, previous)
    if sus:
        lines.append(f"⚠⚠ 可疑：{len(sus)} 个 网站/分类 的在架商品比上一版掉到不足 {SUSPECT_RATIO:.0%}"
                     f"（上一版 ≥ {SUSPECT_MIN_BASE} 个）——建议不发布，先查原因：")
        lines += [f"     {x['key']}: {x['before']} → {x['now']}" for x in sus[:30]]
        if len(sus) > 30:
            lines.append(f"     …另有 {len(sus) - 30} 个")
    elif previous:
        lines.append("健康检查：" + ("上一版没有 网站×分类 统计，这次无法逐项比较" if sus is None
                                    else "没有 网站/分类 的商品数骤降"))
    failed = st.get("failed_sites") or []
    lines.append(f"最近一次抓取失败的网站：{len(failed)} 家" + (
        "：" + "，".join(f"{f['id']}({f['status']})" for f in failed[:20]) + ("…" if len(failed) > 20 else "")
        if failed else ""))
    lines.append(f"数据包：{rel.get('archive')}（{(rel.get('size') or 0) / 1e6:.1f} MB），sha256 {rel.get('sha256')}")
    tags = [f"data-{rel.get('data_day') or 'unknown'}"] + ([LATEST_TAG] if latest else [])
    lines.append(f"发布到：https://github.com/{repo}/releases 的 " + " 和 ".join(tags))
    return "\n".join(lines)


def confirm(text: str, yes: bool = False, stdin=None, ask=input, suspicious: bool = False) -> bool:
    """发布前必须有人明确同意：--yes 才跳过；不是交互终端又没 --yes 直接拒绝。"""
    if yes:
        return True
    stdin = stdin or sys.stdin
    if not (stdin and stdin.isatty()):
        raise ReleaseError("发布到 GitHub Release 需要确认，但当前不是交互终端；"
                           "确认无误后在终端里手动运行，或显式加 --yes")
    question = "有可疑的商品数骤降，建议不发布。仍然要发布？[y/N] " if suspicious else "确认发布？[y/N] "
    try:
        answer = ask(f"{text}\n\n{question}")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def publish(repo: str | None = None, out_dir: Path | str | None = None, latest: bool = True, yes: bool = False,
            allow_suspicious: bool = False, log=print, ask=input, stdin=None) -> dict:
    """把最近一次 pack 的数据包传到 GitHub Release（data-<日期> 和 data-latest）。默认先打印摘要并询问 y/N。"""
    rel = latest_pack(out_dir)
    repo = publish_repo(repo)
    gh = check_gh()
    try:
        previous = fetch_manifest(repo, LATEST_TAG, timeout=15)
    except ReleaseError:
        previous = None
    text = summary(rel, repo, previous, latest)
    suspicious = bool(suspects(rel, previous))
    if yes:
        log(text)
        if suspicious and not allow_suspicious:
            raise ReleaseError("有可疑的商品数骤降（见上面的摘要），默认不发布。查过原因、确认数据没问题后，"
                               "再加 --allow-suspicious 发布")
    if not confirm(text, yes=yes, stdin=stdin, ask=ask, suspicious=suspicious):
        log(f"没有发布。数据包留在本地：{rel['path']}")
        return {"status": "cancelled", "path": rel["path"]}
    day = rel.get("data_day") or "unknown"
    archive = Path(rel["path"])
    # manifest 指向的压缩包用“日期 + sha256 前 12 位”命名：内容不同名字就不同，不会被覆盖，
    # 刚发布时 CDN 还缓存着旧的同名文件也不会让 manifest 和压缩包对不上。manifest 最后上传。
    unique = f"skideals-data-{day}-{rel['sha256'][:12]}.tar.gz"
    manifest = {k: v for k, v in rel.items() if k != "path"}
    keep = {unique, (previous or {}).get("archive")}   # 再留上一版：缓存里的旧 manifest 还能下载到对应的包
    urls = {}
    with tempfile.TemporaryDirectory(prefix="skideals-publish-") as tmp:
        tmp = Path(tmp)
        shutil.copyfile(archive, tmp / unique)
        _write_text(tmp / (unique + ".sha256"), f"{rel['sha256']}  {unique}\n")
        _write_text(tmp / "manifest.json", json.dumps({**manifest, "archive": unique}, ensure_ascii=False, indent=1) + "\n")
        data = [tmp / unique, tmp / (unique + ".sha256")]
        tag = f"data-{day}"
        log(f"上传到 {repo} 的 {tag}…")
        _ensure_release(gh, repo, tag, f"数据 {day}", _notes(rel, tag))
        _upload(gh, repo, tag, data, tmp / "manifest.json", keep)
        urls[tag] = f"https://github.com/{repo}/releases/download/{tag}/{unique}"
        if latest:
            # 另外放一份固定文件名的，部署方可以写死下载链接（gh 的 #label 只改显示名，不改文件名，所以复制改名）
            d = tmp / "latest"
            d.mkdir()
            shutil.copyfile(archive, d / LATEST_ARCHIVE)
            _write_text(d / (LATEST_ARCHIVE + ".sha256"), f"{rel['sha256']}  {LATEST_ARCHIVE}\n")
            extra = [d / LATEST_ARCHIVE, d / (LATEST_ARCHIVE + ".sha256")]
            try:
                extra.append(build_skill_zip(d))
            except ReleaseError as e:
                log(f"⚠ 技能包没打进去：{e}")
            log(f"上传到 {repo} 的 {LATEST_TAG}…")
            _ensure_release(gh, repo, LATEST_TAG, "最新数据", _notes(rel, LATEST_TAG))
            _upload(gh, repo, LATEST_TAG, data + extra, tmp / "manifest.json", keep)
            urls[LATEST_TAG] = f"https://github.com/{repo}/releases/download/{LATEST_TAG}/{LATEST_ARCHIVE}"
    for t, u in urls.items():
        log(f"已发布 {t}：{u}")
    return {"status": "published", "repo": repo, "data_day": day, "urls": urls, "sha256": rel["sha256"]}


# ---------------------------------------------------------------- 下载 / 导入

def _open(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": "skideals-release"})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_manifest(repo: str | None = None, tag: str = LATEST_TAG, timeout: float = _TIMEOUT) -> dict:
    repo = repo or default_repo()
    url = asset_url(repo, tag, "manifest.json")
    try:
        with _open(url, timeout) as r:
            rel = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        hint = "这个仓库还没有发布过数据包" if e.code == 404 else f"HTTP {e.code}"
        raise ReleaseError(f"拿不到 {repo} 的数据包信息（{hint}）：{url}") from e
    except Exception as e:   # 断网 / 超时 / 本地假 Release 里没有文件
        raise ReleaseError(f"拿不到 {repo} 的数据包信息（{url}）：{type(e).__name__}: {e}") from e
    if not rel.get("archive") or not rel.get("sha256"):
        raise ReleaseError(f"{url} 不是有效的数据包 manifest")
    if int(rel.get("release_format", 1)) > RELEASE_FORMAT:
        raise ReleaseError("数据包格式比这份代码新，先 git pull 更新代码")
    return {**rel, "repo": repo, "tag": tag}


def download(rel: dict, dest_dir: Path | str, log=print) -> Path:
    """按 manifest 下载压缩包并校验 sha256，返回本地文件路径。"""
    name = Path(rel["archive"]).name   # 只取文件名，防止 manifest 里写 ../
    url = asset_url(rel["repo"], rel["tag"], name)
    dest = Path(dest_dir) / name
    h = hashlib.sha256()
    log(f"正在下载数据包 {rel.get('data_day')}（{(rel.get('size') or 0) / 1e6:.0f} MB）：{url}")
    try:
        with _open(url, _TIMEOUT) as r, open(dest, "wb") as f:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
                f.write(chunk)
    except Exception as e:
        raise ReleaseError(f"下载失败：{url}：{type(e).__name__}: {e}") from e
    if h.hexdigest() != rel["sha256"]:
        dest.unlink(missing_ok=True)
        raise ReleaseError(f"数据包校验失败（sha256 不一致），可能下载不完整：{url}")
    return dest


def extract(archive: Path | str, dest_dir: Path | str) -> Path:
    """解压数据包，返回里面的 snapshot/ 目录。只接受 snapshot/ 下的普通文件和目录。"""
    dest = Path(dest_dir).resolve()
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            p = Path(m.name)
            if (p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] != "snapshot"
                    or not (m.isfile() or m.isdir())):
                raise ReleaseError(f"数据包里有不该出现的文件：{m.name}")
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, members=members, filter="data")
        else:  # pragma: no cover  老版本 Python：上面已经逐个检查过路径
            tar.extractall(dest, members=members)
    snap = dest / "snapshot"
    if not (snap / "manifest.json").exists():
        raise ReleaseError("数据包里没有 snapshot/manifest.json")
    return snap


def fetch_snapshot(dest_dir: Path | str, repo: str | None = None, tag: str = LATEST_TAG,
                   rel: dict | None = None, log=print) -> tuple[Path, dict]:
    """下载 + 校验 + 解压到 dest_dir，返回 (snapshot 目录, manifest)。"""
    rel = rel or fetch_manifest(repo, tag)
    archive = download(rel, dest_dir, log=log)
    snap = extract(archive, dest_dir)
    archive.unlink(missing_ok=True)
    return snap, rel


def local_data_day(db_path: Path | str) -> str | None:
    p = Path(db_path)
    if not p.exists():
        return None
    try:
        with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as c:
            return (c.execute("SELECT MAX(last_seen) FROM listings").fetchone()[0] or "")[:10] or None
    except sqlite3.Error:
        return None


def pull(repo: str | None = None, tag: str = LATEST_TAG, db_path: Path | str | None = None,
         force: bool = False, log=print) -> dict:
    """下载最新数据包导入本地数据库。本地数据不比它旧时默认跳过；导入前已有数据会备份。"""
    from . import snapshot
    from .config import DB_PATH
    target = Path(db_path or DB_PATH)
    rel = fetch_manifest(repo, tag)
    mine = local_data_day(target)
    if mine and rel.get("data_day") and mine >= rel["data_day"] and not force:
        log(f"本地数据（{mine}）不比 {rel['repo']} 的数据包（{rel['data_day']}）旧，不用更新；确定要覆盖请加 --force")
        return {"status": "up_to_date", "local": mine, "release": rel.get("data_day")}
    tmp = Path(tempfile.mkdtemp(prefix="skideals-pull-"))
    try:
        snap, rel = fetch_snapshot(tmp, rel=rel, log=log)
        counts = snapshot.import_(snap, target, force=True, log=log)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"status": "imported", "data_day": rel.get("data_day"), "repo": rel["repo"], "counts": counts}
