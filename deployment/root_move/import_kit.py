"""仅供交付方在受保护的 helper 中运行。上传区只提供字节，不提供信任依据。"""
from contextlib import ExitStack
from dataclasses import replace
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import zipfile

if __package__:
    from . import materials as m
else:
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit("需用可信解释器 -I -B -S 运行独立工具")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from root_move import materials as m


# 两个固定 SHA 的 requirements.txt 去掉注释和空行后的 SHA256。安装时仍由原脚本离线解依赖。
_REQUIREMENTS = "4dd5cf44c90b9748474e24fd838df4d987b85d54adfd93873daeed4b3f15a72c"
_MAX_ZIP = 4 << 30
_MAX_TREE = 8 << 30


def _approval(helper, site):
    # approval.json 由可信交付系统根据发布记录生成，不接受上传目录中的 .sha256。
    path = helper / "approval.json"
    m.trusted(path, folder=False)
    rows = json.loads(path.read_bytes(), object_pairs_hook=m.unique_fields)
    m.require(isinstance(rows, dict) and rows.keys() == site.commits.keys(), "需要两份已批准发布包")
    for row in rows.values():
        m.require(isinstance(row, dict) and row.keys() == {"path", "sha256"} and
                  isinstance(row["sha256"], str) and re.fullmatch("[0-9a-f]{64}", row["sha256"]),
                  "缺少已核定的发布包摘要或路径")
        src = Path(row["path"])
        m.require(src.anchor == "/" and str(src) == row["path"] and ".." not in src.parts
                  and src.suffix == ".zip", "上传位置须为绝对物理文件路径")
    if site.upgrade == m.RELEASE:
        m.require({name: row["sha256"] for name, row in rows.items()} == m.RELEASE_SHA256,
                  "旧版或新版 ZIP 与正式配对的独立核准摘要不一致")
    return rows


def _private(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _copy(row, dest):
    source = Path(row["path"])
    with ExitStack() as stack:
        # O_PATH 先定型，再从同一普通文件读，避免打开设备或阻塞在管道上。
        parent = None
        for part in source.parts:
            fd = os.open(part, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            parent = fd
        before = os.fstat(fd)
        m.require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                  and 0 < before.st_size <= _MAX_ZIP, "上传件必须是单链接、有界的普通 ZIP")
        m.require(not before.st_mode & 0o022,
                  f"上传件 {str(source)!r} 权限 {stat.S_IMODE(before.st_mode):04o}，"
                  "请上传账户核实文件后仅对该件执行 chmod 0600，再核验原件摘要")
        with open(f"/proc/self/fd/{fd}", "rb") as src, _private(dest) as out:
            m.require(os.path.samestat(before, os.fstat(src.fileno())), "上传件身份改变")
            left = before.st_size
            while left:
                chunk = src.read(min(left, 1 << 20))
                m.require(chunk, "上传件被截短")
                out.write(chunk)
                left -= len(chunk)
        after = os.fstat(fd)
        m.require((before.st_ctime_ns, before.st_mtime_ns, before.st_size, 1) ==
                  (after.st_ctime_ns, after.st_mtime_ns, after.st_size, after.st_nlink), "上传件读取期间变化")
    m.require(m.digest(dest) == row["sha256"], "发布包副本与核定摘要不符")


def _extract(archive, root):
    with zipfile.ZipFile(archive) as package:
        items = package.infolist()
        m.require(0 < len(items) <= 50000 and sum(i.file_size for i in items) <= _MAX_TREE,
                  "发布包体积或条目数异常")
        seen = set()
        for item in items:
            name = item.orig_filename
            parts = name.split("/")
            m.require(name == item.filename and name not in seen and 1 < len(parts) <= 64
                      and parts[0] == root.name and name.isprintable() and "\\" not in name
                      and ":" not in name and not {"", ".", ".."}.intersection(parts),
                      "发布包顶层、成员路径或唯一性异常")
            seen.add(name)
            # 两版 release.make_zip 都只写 0644 / 0755 权限位和普通文件，不写目录或链接。
            m.require(item.create_system == 3 and item.external_attr in (0o644 << 16, 0o755 << 16)
                      and item.compress_type == zipfile.ZIP_DEFLATED and not item.flag_bits & ~0x800
                      and not item.extra, "发布包包含特殊文件、链接或非标准扩展")
            path = root.joinpath(*parts[1:])
            path.parent.mkdir(parents=True, exist_ok=True)
            with package.open(item) as src, _private(path) as out:
                shutil.copyfileobj(src, out, length=1 << 20)
                m.require(out.tell() == item.file_size, "发布包条目不完整")


def _key(value):
    return re.sub("[-_.]+", "-", value).lower()


def _offline(root):
    folder = root / "offline_wheels"
    lines = (folder / "requirements.txt").read_text(encoding="utf-8").splitlines()
    specs = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    m.require(hashlib.sha256(("\n".join(specs) + "\n").encode()).hexdigest() == _REQUIREMENTS,
              "离线依赖清单不符")
    available = {}
    for path in folder.iterdir():
        if path.name == "requirements.txt":
            continue
        fields = path.name.split("-")
        m.require(path.suffix == ".whl" and len(fields) in (5, 6), "离线目录存在非标准依赖")
        with zipfile.ZipFile(path) as wheel:
            rows = [i for i in wheel.infolist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", i.filename)]
            m.require(len(rows) == 1 and rows[0].file_size <= 4 << 20, "wheel 元数据异常")
            meta = BytesParser().parsebytes(wheel.read(rows[0]), headersonly=True)
        key = _key(fields[0])
        m.require(key == _key(meta.get("Name", "")) and fields[1] == meta.get("Version")
                  and not any("@" in dep for dep in meta.get_all("Requires-Dist", [])),
                  "wheel 名称、版本或依赖来源异常")
        available.setdefault(key, set()).add(fields[1])
    for spec in specs:
        name, op, value = re.split("(==|>=)", spec, maxsplit=1)
        versions = available.get(_key(name), set())
        m.require(versions and (op != "==" or value in versions), "缺少直接依赖或指定版本的 wheel")


def prepare(helper):
    site = m.Site.load(helper)
    m.trusted(site.material.parent)
    m.trusted(site.python, folder=False)
    m.require(not os.path.lexists(site.material), "材料目录已存在，禁止覆盖")
    rows = _approval(helper, site)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=site.material.parent) as work:
        stage = Path(work) / "kit"
        stage.mkdir(mode=0o700)
        for name, row in rows.items():
            _copy(row, Path(work) / (name + ".zip"))
        files = {}
        for name in site.commits:
            root = stage / name
            _extract(Path(work) / (name + ".zip"), root)
            files[name] = m.inventory(root)
            extra = {"backfill.sh", "export_experience.sh", "backfill_experience.py"}
            if name == site.upgrade:
                extra.update({"daily_export.py", "daily_sources.py", "daily_logs.py"})
            m.require(all(files[name].get("tools/" + key) for key in extra), "缺少随包工具")
            _offline(root)
        with _private(stage / "manifest.json") as out:
            out.write(json.dumps(files, sort_keys=True).encode())
        m.verify(replace(site, material=stage))
        m.require(not os.path.lexists(site.material), "材料目录已存在，禁止覆盖")
        stage.rename(site.material)
    return site.material


def main():
    os.umask(0o077)
    try:
        m.require(os.geteuid() == os.getegid() == 0 and len(sys.argv) == 1
                  and sys.version_info[:2] == (3, 11) and sys.flags.isolated
                  and sys.flags.no_site and sys.dont_write_bytecode,
                  "请交付方用 root 和约定 Python 3.11 -I -B -S 执行，无需参数")
        helper = Path(__file__).resolve().parents[1]
        m.require(Path(sys.executable).resolve() == m.Site.load(helper).python, "工具解释器来源不符")
        prepare(helper)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile, EOFError) as exc:
        print("未导入，禁止停旧。", str(exc) if type(exc) is ValueError else type(exc).__name__, file=sys.stderr)
        return 1
    print("两份材料核验完成，尚未安装或启动。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
