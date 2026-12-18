"""数据包：pack → 本地“假 Release”（file:// 目录，结构同 GitHub）→ pull / 首次启动 / build-site。全部不联网。"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from skideals import config, db, release, snapshot

ROOT = Path(__file__).resolve().parent.parent
REPO = "someone/ski-data"
quiet = dict(log=lambda *a, **k: None)


def _make_db(path: Path, monkeypatch, day: str = "2026-10-20", title: str = "Atomic Bent 100 – 中文 ✓") -> Path:
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(db, "DATA_DIR", path.parent)
    db.init()
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO retailers(id,name,enabled,last_status) VALUES('evo','evo',1,'ok')")
        conn.execute("INSERT OR REPLACE INTO retailers(id,name,enabled,last_status,last_msg) "
                     "VALUES('rei','REI',1,'blocked','anti-bot')")
        conn.execute("INSERT INTO listings(retailer_id, external_id, title, price, last_seen, category, brand, model, "
                     "model_key, tokens, gender, condition, available, currency) "
                     "VALUES('evo',?,?,499.95,?,'ski','Atomic','Bent 100','ski|atomic|100 bent|a|f',"
                     "'100 bent','unisex','new',1,'USD')", (f"a-{day}", title, f"{day}T10:00:00"))
        lid = conn.execute("SELECT MAX(id) FROM listings").fetchone()[0]
        conn.execute("INSERT INTO price_history(listing_id, day, price) VALUES(?,?,?)", (lid, day, 549.95))
        conn.execute("INSERT INTO watchlist(model_key, label) VALUES('k','私人关注')")
        conn.execute("INSERT INTO settings(key, value) VALUES('notify_desktop','true')")
    import gc
    gc.collect()
    return path


def _fake_release(base: Path, rel: dict, repo: str = REPO, tag: str = release.LATEST_TAG) -> Path:
    """把 pack 的结果摆成 GitHub 的下载路径：<base>/<repo>/releases/download/<tag>/<文件>。"""
    d = base / repo / "releases" / "download" / tag
    d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(rel["path"], d / release.LATEST_ARCHIVE)
    m = {k: v for k, v in rel.items() if k != "path"}
    m["archive"] = release.LATEST_ARCHIVE
    (d / "manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    return d


@pytest.fixture
def packed(tmp_path, monkeypatch):
    src = _make_db(tmp_path / "src.db", monkeypatch)
    rel = release.pack(src, tmp_path / "out", **quiet)
    return src, rel


@pytest.fixture
def fake_base(tmp_path, monkeypatch):
    base = tmp_path / "gh"
    base.mkdir()
    monkeypatch.setenv("SKIDEALS_RELEASE_BASE", base.as_uri())
    monkeypatch.delenv("SKIDEALS_RELEASE_REPO", raising=False)
    return base


def test_pack_contains_snapshot_only_and_checksums(packed, tmp_path):
    _, rel = packed
    archive = Path(rel["path"])
    assert archive.name == "skideals-data-2026-10-20.tar.gz"
    assert rel["sha256"] == release.sha256_file(archive)
    assert (archive.parent / (archive.name + ".sha256")).read_text(encoding="utf-8").split()[0] == rel["sha256"]
    on_disk = json.loads((archive.parent / "manifest.json").read_text(encoding="utf-8"))
    assert on_disk["archive"] == archive.name and on_disk["data_day"] == "2026-10-20"
    assert rel["stats"]["active_listings"] == 1 and rel["stats"]["sites_with_data"] == 1
    assert [f["id"] for f in rel["stats"]["failed_sites"]] == ["rei"]
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        assert all(n == "snapshot" or n.startswith("snapshot/") for n in names)
        assert "snapshot/manifest.json" in names and "snapshot/listings/evo.jsonl" in names
        assert all(m.uname == "" for m in tar.getmembers())
        text = "".join(tar.extractfile(m).read().decode("utf-8") for m in tar.getmembers() if m.isfile())
    assert "私人关注" not in text and "notify_desktop" not in text
    assert release.latest_pack(tmp_path / "out")["sha256"] == rel["sha256"]


def test_pull_imports_backs_up_and_skips_when_up_to_date(packed, fake_base, tmp_path, monkeypatch):
    src, rel = packed
    _fake_release(fake_base, rel)
    dst = tmp_path / "local" / "skideals.db"
    r = release.pull(REPO, db_path=dst, **quiet)
    assert r["status"] == "imported" and r["data_day"] == "2026-10-20"
    a, b = sqlite3.connect(src), sqlite3.connect(dst)
    for t in ("listings", "price_history", "retailers"):
        assert a.execute(f"SELECT * FROM {t}").fetchall() == b.execute(f"SELECT * FROM {t}").fetchall()
    assert b.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0
    a.close()
    b.close()
    # 本地已经是这一天的数据：默认跳过
    assert release.pull(REPO, db_path=dst, **quiet)["status"] == "up_to_date"
    # --force：覆盖前先备份
    assert release.pull(REPO, db_path=dst, force=True, **quiet)["status"] == "imported"
    assert list(dst.parent.glob("skideals.before-import-*.db"))


def test_default_repo_is_configurable(packed, fake_base, tmp_path, monkeypatch):
    _, rel = packed
    assert release.default_repo() == "momomojun/ski-gear-helper"
    _fake_release(fake_base, rel, repo="fork/x")
    monkeypatch.setenv("SKIDEALS_RELEASE_REPO", "fork/x")
    assert release.fetch_manifest()["repo"] == "fork/x"


def test_pull_rejects_bad_checksum(packed, fake_base, tmp_path):
    _, rel = packed
    d = _fake_release(fake_base, rel)
    with open(d / release.LATEST_ARCHIVE, "ab") as f:
        f.write(b"tampered")
    dst = tmp_path / "local.db"
    with pytest.raises(release.ReleaseError, match="sha256"):
        release.pull(REPO, db_path=dst, **quiet)
    assert not dst.exists()


def test_missing_release_is_a_clear_error(fake_base):
    with pytest.raises(release.ReleaseError, match="拿不到"):
        release.fetch_manifest("nobody/nothing")


def test_extract_rejects_paths_outside_snapshot(tmp_path):
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        data = b"x"
        info = tarfile.TarInfo("snapshot/../../evil.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(release.ReleaseError):
        release.extract(bad, tmp_path / "x")
    assert not (tmp_path / "evil.txt").exists()


# ---- 首次启动：Release 优先，失败或比仓库快照旧时退回 snapshot/

@pytest.fixture
def empty_local(tmp_path, monkeypatch):
    target = tmp_path / "fresh" / "skideals.db"
    monkeypatch.setattr(config, "DB_PATH", target)
    monkeypatch.delenv("SKIDEALS_OFFLINE", raising=False)
    monkeypatch.delenv("SKIDEALS_NO_RELEASE", raising=False)
    return target


def _repo_snapshot(tmp_path, monkeypatch, day):
    src = _make_db(tmp_path / f"repo-{day}.db", monkeypatch, day=day, title=f"Repo snapshot {day}")
    snap = tmp_path / f"snapshot-{day}"
    snapshot.export(src, snap, **quiet)
    monkeypatch.setattr(snapshot, "SNAPSHOT_DIR", snap)


def _titles(path):
    with sqlite3.connect(path) as c:
        return [r[0] for r in c.execute("SELECT title FROM listings")]


def test_bootstrap_prefers_release(packed, fake_base, tmp_path, monkeypatch, empty_local):
    _, rel = packed
    _fake_release(fake_base, rel, repo=release.DEFAULT_REPO)
    _repo_snapshot(tmp_path, monkeypatch, "2026-10-01")
    assert snapshot.bootstrap_if_empty(**quiet)
    assert _titles(empty_local) == ["Atomic Bent 100 – 中文 ✓"]
    assert not snapshot.bootstrap_if_empty(**quiet)   # 已经有数据就不再动


def test_bootstrap_falls_back_to_snapshot_when_release_unreachable(fake_base, tmp_path, monkeypatch, empty_local):
    _repo_snapshot(tmp_path, monkeypatch, "2026-10-01")   # fake_base 里什么都没发布
    assert snapshot.bootstrap_if_empty(**quiet)
    assert _titles(empty_local) == ["Repo snapshot 2026-10-01"]


def test_bootstrap_uses_newer_repo_snapshot(packed, fake_base, tmp_path, monkeypatch, empty_local):
    _, rel = packed   # 数据包是 10-20
    _fake_release(fake_base, rel, repo=release.DEFAULT_REPO)
    _repo_snapshot(tmp_path, monkeypatch, "2026-11-05")
    assert snapshot.bootstrap_if_empty(**quiet)
    assert _titles(empty_local) == ["Repo snapshot 2026-11-05"]


def test_bootstrap_offline_skips_release(packed, fake_base, tmp_path, monkeypatch, empty_local):
    _, rel = packed
    _fake_release(fake_base, rel, repo=release.DEFAULT_REPO)
    _repo_snapshot(tmp_path, monkeypatch, "2026-10-01")
    monkeypatch.setenv("SKIDEALS_OFFLINE", "1")
    assert snapshot.bootstrap_if_empty(**quiet)
    assert _titles(empty_local) == ["Repo snapshot 2026-10-01"]


# ---- 发布：必须确认；gh 调用本身不在测试里真的执行

class _Stdin:
    def __init__(self, tty):
        self.tty = tty

    def isatty(self):
        return self.tty


def test_confirm_requires_tty_or_yes():
    with pytest.raises(release.ReleaseError, match="--yes"):
        release.confirm("摘要", stdin=_Stdin(False), ask=lambda p: "y")
    assert release.confirm("摘要", yes=True, stdin=_Stdin(False))
    assert release.confirm("摘要", stdin=_Stdin(True), ask=lambda p: "y")
    assert not release.confirm("摘要", stdin=_Stdin(True), ask=lambda p: "")
    assert not release.confirm("摘要", stdin=_Stdin(True), ask=lambda p: "n")


@pytest.fixture
def fake_gh(monkeypatch):
    calls = []
    old = "skideals-data-2026-10-01-aaaaaaaaaaaa.tar.gz"   # release 里更早的一版，发布后应被删掉

    def run(cmd, check=True):
        calls.append(cmd)
        out, rc = "", 0
        if cmd[1:3] == ["release", "view"]:
            if "--json" in cmd:
                out = "\n".join([old, old + ".sha256", "manifest.json", "skideals-data.tar.gz"])
            else:
                rc = 1   # release 还不存在 → 走 create
        return subprocess.CompletedProcess(cmd, rc, out, "")

    monkeypatch.setattr(release, "check_gh", lambda: "gh")
    monkeypatch.setattr(release, "_run", run)
    return calls


def test_publish_refuses_without_yes_when_not_interactive(packed, fake_base, fake_gh, tmp_path):
    with pytest.raises(release.ReleaseError, match="交互终端"):
        release.publish(REPO, tmp_path / "out", stdin=_Stdin(False), **quiet)
    assert not [c for c in fake_gh if c[1:3] in (["release", "upload"], ["release", "create"])]


def test_publish_cancelled_keeps_local_pack(packed, fake_base, fake_gh, tmp_path):
    r = release.publish(REPO, tmp_path / "out", stdin=_Stdin(True), ask=lambda p: "n", **quiet)
    assert r["status"] == "cancelled" and Path(r["path"]).exists()
    assert not [c for c in fake_gh if "upload" in c]


def test_publish_yes_uploads_dated_and_latest(packed, fake_base, fake_gh, tmp_path):
    _, rel = packed
    r = release.publish(REPO, tmp_path / "out", yes=True, **quiet)
    unique = f"skideals-data-2026-10-20-{rel['sha256'][:12]}.tar.gz"
    assert r["status"] == "published"
    assert r["urls"]["data-latest"] == f"https://github.com/{REPO}/releases/download/data-latest/skideals-data.tar.gz"
    assert r["urls"]["data-2026-10-20"].endswith("/data-2026-10-20/" + unique)
    creates = [c for c in fake_gh if c[1:3] == ["release", "create"]]
    assert [c[3] for c in creates] == ["data-2026-10-20", "data-latest"]
    assert all("--latest=false" in c for c in creates)
    uploads = [(c[3], {Path(p).name for p in c[7:]}) for c in fake_gh if c[1:3] == ["release", "upload"]]
    assert all(c[5] == REPO and c[6] == "--clobber" for c in fake_gh if c[1:3] == ["release", "upload"])
    # 每个 release：先传数据文件，最后单独传 manifest.json
    assert uploads == [
        ("data-2026-10-20", {unique, unique + ".sha256"}),
        ("data-2026-10-20", {"manifest.json"}),
        ("data-latest", {unique, unique + ".sha256", "skideals-data.tar.gz", "skideals-data.tar.gz.sha256",
                         release.SKILL_ZIP}),
        ("data-latest", {"manifest.json"}),
    ]
    deleted = [(c[3], c[4]) for c in fake_gh if c[1:3] == ["release", "delete-asset"]]
    old = "skideals-data-2026-10-01-aaaaaaaaaaaa.tar.gz"
    assert sorted(deleted) == sorted([(t, n) for t in ("data-2026-10-20", "data-latest") for n in (old, old + ".sha256")])


def test_pull_uses_manifest_archive_name(packed, fake_base, tmp_path):
    """manifest 指向按内容命名的压缩包；固定文件名那份过期（CDN 缓存）也不影响 pull。"""
    _, rel = packed
    d = _fake_release(fake_base, rel)
    unique = f"skideals-data-2026-10-20-{rel['sha256'][:12]}.tar.gz"
    shutil.copyfile(rel["path"], d / unique)
    (d / release.LATEST_ARCHIVE).write_bytes(b"stale")
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    m["archive"] = unique
    (d / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    assert release.pull(REPO, db_path=tmp_path / "x.db", **quiet)["status"] == "imported"


def test_summary_compares_with_previous_latest(packed):
    _, rel = packed
    assert rel["stats"]["by_site_cat"] == {"evo/ski": 1}
    prev = {"data_day": "2026-10-10", "stats": {"active_listings": 5, "by_site_cat": {"evo/ski": 2}}}
    text = release.summary(rel, REPO, prev)
    assert "-4（5 → 1）" in text and "rei(blocked)" in text and "data-2026-10-20 和 data-latest" in text
    assert "没有 网站/分类 的商品数骤降" in text and "可疑" not in text
    assert "第一版" in release.summary(rel, REPO, None)
    assert "无法逐项比较" in release.summary(rel, REPO, {"data_day": "2026-10-10", "stats": {}})


def test_health_check_flags_drops_below_half(packed):
    _, rel = packed
    prev = {"stats": {"by_site_cat": {"evo/ski": 40, "evo/boot": 25, "rei/ski": 19, "evo/jacket": 0}}}
    sus = release.suspects(rel, prev)
    # evo/ski 40→1、evo/boot 25→0 可疑；rei/ski 基线不足 20 不算
    assert [x["key"] for x in sus] == ["evo/ski", "evo/boot"]
    assert release.suspects(rel, {"stats": {"by_site_cat": {"evo/ski": 2}}}) == []
    assert release.suspects(rel, None) is None
    text = release.summary(rel, REPO, {"data_day": "x", **prev})
    assert "建议不发布" in text and "evo/ski: 40 → 1" in text


def _publish_prev(fake_base, prev_stats):
    d = fake_base / REPO / "releases" / "download" / release.LATEST_TAG
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"archive": "x", "sha256": "0", "data_day": "2026-10-01",
                                                 "stats": prev_stats}), encoding="utf-8")


def test_publish_yes_refuses_suspicious_unless_allowed(packed, fake_base, fake_gh, tmp_path):
    _publish_prev(fake_base, {"active_listings": 50, "by_site_cat": {"evo/ski": 50}})
    with pytest.raises(release.ReleaseError, match="--allow-suspicious"):
        release.publish(REPO, tmp_path / "out", yes=True, **quiet)
    assert not [c for c in fake_gh if "upload" in c]
    asked = []
    r = release.publish(REPO, tmp_path / "out", stdin=_Stdin(True), ask=lambda p: asked.append(p) or "", **quiet)
    assert r["status"] == "cancelled" and "建议不发布" in asked[0]
    r = release.publish(REPO, tmp_path / "out", yes=True, allow_suspicious=True, **quiet)
    assert r["status"] == "published"


# ---- manifest format 2：每个文件的 sha256 / 行数 / 列清单，导入前核对

def test_manifest_v2_lists_files_and_columns(packed, tmp_path):
    src, _ = packed
    m = snapshot.export(src, tmp_path / "snap", **quiet)
    assert m["format"] == 2
    assert m["files"]["listings/evo.jsonl"]["rows"] == 1 and len(m["files"]["listings/evo.jsonl"]["sha256"]) == 64
    assert "title" in m["tables"]["listings"] and m["files"]["retailers.jsonl"]["rows"] == 2


@pytest.mark.parametrize("damage", ["edit", "truncate", "extra", "missing", "columns"])
def test_import_refuses_snapshot_that_does_not_match_manifest(packed, tmp_path, damage):
    src, _ = packed
    snap = tmp_path / "snap"
    snapshot.export(src, snap, **quiet)
    f = snap / "listings" / "evo.jsonl"
    lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
    if damage == "edit":
        f.write_text("".join(lines).replace("499.95", "4.99"), encoding="utf-8", newline="")
    elif damage == "truncate":
        f.write_text(lines[0], encoding="utf-8", newline="")
    elif damage == "extra":
        (snap / "listings" / "fake.jsonl").write_text(lines[0], encoding="utf-8")
    elif damage == "missing":
        f.unlink()
    else:   # 文件本身没动、只改 manifest 里的列清单：也要被列检查拦下
        m = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
        m["tables"]["listings"] = m["tables"]["listings"][:-1]
        (snap / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    dst = tmp_path / "dst.db"
    with pytest.raises(snapshot.SnapshotIntegrityError):
        snapshot.import_(snap, dst, **quiet)
    assert not dst.exists()


def test_import_still_accepts_format_1_snapshot(packed, tmp_path):
    src, _ = packed
    snap = tmp_path / "snap"
    snapshot.export(src, snap, **quiet)
    m = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    for k in ("files", "tables"):
        m.pop(k)
    m["format"] = 1
    (snap / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    assert snapshot.import_(snap, tmp_path / "dst.db", **quiet)["listings"] == 1


def test_pull_refuses_archive_with_tampered_file(packed, fake_base, tmp_path):
    """压缩包本身的 sha256 对得上（发布方重新打过包），但里面的文件和内层 manifest 不一致：拒绝导入，本地数据不动。"""
    _, rel = packed
    work = tmp_path / "work"
    snap = release.extract(rel["path"], work)
    f = snap / "listings" / "evo.jsonl"
    f.write_text(f.read_text(encoding="utf-8").replace("499.95", "1.00"), encoding="utf-8", newline="")
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        tar.add(snap, arcname="snapshot")
    forged = {**rel, "path": str(bad), "sha256": release.sha256_file(bad)}
    _fake_release(fake_base, forged)
    dst = tmp_path / "local.db"
    with pytest.raises(snapshot.SnapshotIntegrityError):
        release.pull(REPO, db_path=dst, **quiet)
    assert not dst.exists()


def test_publish_repo_resolution(monkeypatch):
    assert release._parse_github_repo("https://github.com/Carry3/ski-gear-helper.git") == "Carry3/ski-gear-helper"
    assert release._parse_github_repo("git@github.com:momomojun/ski-gear-helper.git") == "momomojun/ski-gear-helper"
    assert release._parse_github_repo("https://gitlab.com/a/b") is None
    monkeypatch.setenv("SKIDEALS_RELEASE_REPO", "env/repo")
    assert release.publish_repo() == "env/repo"
    assert release.publish_repo("arg/repo") == "arg/repo"


def test_skill_zip_has_skill_md(tmp_path):
    import zipfile
    z = zipfile.ZipFile(release.build_skill_zip(tmp_path))
    assert "ski-gear-crawl/SKILL.md" in z.namelist()
    head = z.read("ski-gear-crawl/SKILL.md").decode("utf-8")
    assert head.startswith("---\nname: ski-gear-crawl\n") and "\ndescription: " in head


# ---- build-site --from-release（独立进程：build-site 要在导入 db/config 之前设环境变量）

def test_build_site_from_release(packed, fake_base, tmp_path):
    _, rel = packed
    _fake_release(fake_base, rel)
    out = tmp_path / "public"
    env = {**os.environ, "SKIDEALS_RELEASE_BASE": fake_base.as_uri(), "PYTHONIOENCODING": "utf-8"}
    env.pop("SKIDEALS_DB", None)
    r = subprocess.run([sys.executable, "-m", "skideals", "build-site", "--from-release", "--repo", REPO,
                        "--out", str(out)], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr
    meta = json.loads((out / "data" / "meta.json").read_text(encoding="utf-8"))
    assert meta["data_day"] == "2026-10-20"
    # 只用数据包里的数据（1 个型号），不能读到本机 data/skideals.db
    fams = [f for c in (out / "data" / "catalog").glob("*.json")
            for f in json.loads(c.read_text(encoding="utf-8"))["families"]]
    assert len(fams) == 1
    # 拿不到数据包时返回非零，vercel_build.sh 据此退回 snapshot/
    r = subprocess.run([sys.executable, "-m", "skideals", "build-site", "--from-release", "--repo", "nobody/none",
                        "--out", str(tmp_path / "p2")], cwd=ROOT, env=env, capture_output=True, text=True,
                       encoding="utf-8")
    assert r.returncode == 1 and "数据包不可用" in r.stderr
