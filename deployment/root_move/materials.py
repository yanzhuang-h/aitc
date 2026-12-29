"""一次性迁根的离线输入。清单由可信交付端提供，不能在旧安装树生成。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess

OLD = "AITC-V3.0.1221.0"
NEXT = "AITC-V3.0.1228.1"
# 与 helper 的提交分离。此编号只用于隔离验收，正式版本必须独立核准后精确登记。
FIX = "AITC-V3.0.9999.71"
FIX_COMMIT = "95a80f2437fff12f38555bb973714644193ff20d"
# 正式原件使用独立双包绑定。核准来源不能由上传区或现场环境指定。
RELEASE = "AITC-V3.0.1229.0"
RELEASE_SHA256 = {
    OLD: "34e7d77cad76034c1a76007ebf7f6c9158054294eafd3226cae9595b231f0c2a",
    RELEASE: "e7477cf64228082964b9bd61b4fcfe89f620c93777fab0ff62d45e4413c8ed24",
}
REPAIRED = (FIX, RELEASE)
_FIX_FILES = {
    "tools/deploy.sh": "00ea4e05f33cbf7cf0355d89c02309f40a7d5bc6a07981aa8462bbd0f38ff7db",
    "tools/deployment_guard.py": "fa5a9d64a7ea637c4b4198e04f5908921d7eb28986c9e3cbd55eea80a4ba9b74",
    "tools/experience_review.py": "ba5a7bbbc2cd6ef13e830ee6afef3ef98eb75c37f2d1608e9919378daeffd7e3",
    "tools/daily_export.py": "2e1b5a2135cff6fcfb33948219a726c3ea7b2e7e3d63e51537ba345a8af96ac5",
}
RESERVE = OLD + "-recovery"
COMMITS = {
    OLD: "38ae026599f8bd91b5d458287850893705fc4ee3",
    NEXT: "88449a9746c1bd576bece1da62aa377cc2571fe4",
}


def require(known, message):
    if not known:
        raise ValueError(message)


def unique_fields(items):
    obj = dict(items)
    require(len(items) == len(obj), "交付依据有重复字段")
    return obj


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _node(path, folder):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    desc = (f"{str(path)!r}，实际 {info.st_uid}:{info.st_gid} {stat.S_IMODE(info.st_mode):04o}，"
            f"要求属主 root 或部署账户 {os.geteuid()}，无组写、其他写及特殊授权")
    if kind and not folder and path.name.endswith((".zip", ".tar.gz")) and stat.S_IMODE(info.st_mode) == 0o664:
        desc += "。核实属主与来源后仅对该文件执行 chmod 0600，再核对原件"
    require(kind and info.st_uid in {0, os.geteuid()} and not info.st_mode & 0o6022,
            f"安装来源、属主、类型或可写权限不可信 {desc}")
    require(not set(os.listxattr(path, follow_symlinks=False)).intersection(
        {"system.posix_acl_access", "system.posix_acl_default", "security.capability"}),
        f"需核实扩展权限或继承 ACL {desc}")


def trusted(path, *, folder=True):
    require(path.is_absolute() and ".." not in path.parts, "请提供绝对物理路径")
    for parent in reversed(path.parents):
        if parent == Path("/tmp") and parent.lstat().st_uid == 0 and parent.lstat().st_mode & stat.S_ISVTX:
            continue
        _node(parent, True)
    _node(path, folder)


def inventory(root):
    """禁止跟随链接或遗漏无权限子目录。只对交付材料使用，不能对现场程序建信任。"""
    result = {}

    def visit(parent):
        for child in parent.iterdir():
            folder = stat.S_ISDIR(child.lstat().st_mode)
            _node(child, folder)
            require(child.name not in {".venv", "__pycache__", ".git", ".aitc-backfill",
                                      ".aitc-config-plan.json", ".aitc-deploy-attempt"},
                    f"材料混有安装或运行状态 {str(child.relative_to(root))!r}")
            if folder:
                visit(child)
            else:
                result[str(child.relative_to(root))] = digest(child)

    trusted(root)
    visit(root)
    return result


def _disjoint(paths):
    for i, path in enumerate(paths):
        require(path.is_absolute() and ".." not in path.parts and path != Path("/"), "安装布局无效")
        for other in paths[:i]:
            require(not (path.is_relative_to(other) or other.is_relative_to(path)), "路径重叠")


@dataclass(frozen=True)
class Site:
    source: Path
    target: Path
    material: Path
    python: Path
    http: int
    tcp: int
    upgrade: str = NEXT  # 旧实例省略此项只对应 1228.1，禁止从材料目录猜测或自动升级。
    history: str = "all"

    @property
    def commits(self):
        return {OLD: COMMITS[OLD], self.upgrade: FIX_COMMIT if self.upgrade in REPAIRED else COMMITS[NEXT]}

    def rehearsal_identity(self, legacy_commit, target, business_commit, build_sha256):
        """仅供隔离演练核对调用方期望，不能替代 verify 的原件、版本及脚本校验。"""
        require(target == self.upgrade and self.commits == {OLD: legacy_commit, target: business_commit},
                "演练目标或业务提交与核准配对不符")
        if self.upgrade == RELEASE:
            require(build_sha256 == RELEASE_SHA256[RELEASE], "正式原件与该版核准摘要不符")
            return dict(profile="release_pair", target=RELEASE, legacy_commit=legacy_commit,
                        business_commit=business_commit, source="zip", zip_sha256=RELEASE_SHA256,
                        build_sha256=None)
        compiled = self.upgrade == FIX
        if compiled:
            require(len(build_sha256) == 64 and all(c in "0123456789abcdef" for c in build_sha256),
                    "编译候选缺少 build.tar 摘要")
        else:
            require(build_sha256 == "-", "历史对照不得使用编译候选")
        return dict(profile="compiled_candidate" if compiled else "historical_control",
                    target=self.upgrade, legacy_commit=legacy_commit, business_commit=business_commit,
                    source="build.tar" if compiled else "git_archive",
                    build_sha256=build_sha256 if compiled else None)

    def __post_init__(self):
        require(self.upgrade in (NEXT, *REPAIRED), "未核准的目标版本")
        require(self.history == "all" or (self.history == "essential-v1" and self.upgrade == RELEASE),
                "未核准的迁移范围")
        _disjoint([self.source, self.target, self.material, self.python])
        require(self.http != self.tcp and all(type(port) is int and 1 <= port <= 65535
                                             for port in (self.http, self.tcp)), "端口冲突或无效")

    @classmethod
    def load(cls, folder):
        trusted(folder)
        path = folder / "instance.json"
        trusted(path, folder=False)
        args = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
        # 交付时可把核准主机写入受信实例文件。旧交付仍由值守方外层核对。
        if isinstance(args, dict) and "expected_host" in args:
            require(args.pop("expected_host") == os.uname().nodename, "与核准主机不一致，禁止导入或迁移")
        fields = cls.__annotations__.keys()
        require(isinstance(args, dict) and fields - {"upgrade", "history"} <= args.keys() <= fields,
                "缺少已核定实例配置")
        for name in ("source", "target", "material", "python"):
            args[name] = Path(args[name])
        site = cls(**args)
        _disjoint([site.source, site.target, folder / "root_move"])
        return site


def capacity(site, needed):
    parent = site.target.parent
    trusted(parent)
    flags = os.statvfs(parent).f_flag
    require(not flags & (os.ST_RDONLY | os.ST_NOEXEC), "目标挂载只读或禁止执行")
    require(needed >= 0, "预计占用无效")
    require(shutil.disk_usage(parent).free >= needed, "目标可用空间不足，保留原实例")
    # 目标要求同一文件系统，可原子重命名。子挂载（含 bind）会破坏此约束。
    for row in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = row.split()
        mount = Path(fields[4].replace(r"\040", " ").replace(r"\134", "\\"))
        require(not mount.is_relative_to(site.target), "目标内存在独立挂载")
        if parent.is_relative_to(mount) and fields[fields.index("-")+1] in {"nfs", "nfs4", "cifs", "9p", "fuse.sshfs"}:
            raise ValueError("目标挂载未确认支持本地锁与原子改名")


def verify(site):
    """即使版本号相符也必须逐件匹配受信清单。调用前不创建任何目标。"""
    trusted(site.python, folder=False)
    trusted(site.material)
    manifest = site.material / "manifest.json"
    trusted(manifest, folder=False)
    expected = json.loads(manifest.read_bytes(), object_pairs_hook=unique_fields)
    require(isinstance(expected, dict) and expected.keys() == site.commits.keys(), "材料清单不完整")
    for name, commit in site.commits.items():
        root = site.material / name
        files = inventory(root)
        require(isinstance(expected[name], dict), "交付清单格式无效")
        if files != expected[name]:
            changed = sorted(k for k in files.keys() | expected[name].keys()
                             if files.get(k) != expected[name].get(k) or k not in files)
            raise ValueError(f"交付材料与可信清单不一致 {name}，前 8 项 {changed[:8]!r}")
        required = {"release-info.json", "Server_AITC.py", "tools/deploy.sh", "tools/start.sh",
                    "tools/update_env.sh", "tools/experience_review.py", ".env",
                    "offline_wheels/requirements.txt"}
        if name == site.upgrade:
            required.update({"tools/deployment_guard.py", "tools/config_upgrade.py", "tools/export_daily.sh"})
        if name in REPAIRED:
            # 业务版本不能靠改名或替换单个脚本冒充。扩展的完整性依赖独立核准 ZIP 摘要。
            require(all(files.get(k) == sha for k, sha in _FIX_FILES.items()), "权限修复脚本与核准提交不符")
            required.update({"tools/daily_export.py", "tools/daily_sources.py", "tools/daily_logs.py"})
            ext = list((root / "app").glob("run_history*.so"))
            require(len(ext) == 1 and ext[0].name in ("run_history.so", "run_history.cpython-311-x86_64-linux-gnu.so")
                    and "app/run_history.py" not in files, "缺少唯一匹配的已编译轮转模块")
        require(required <= files.keys() and any(root.glob("offline_wheels/*.whl")), "随包工具或离线依赖缺失")
        require(json.loads((root / "release-info.json").read_bytes()) ==
                {"version": name.removeprefix("AITC-V"), "commit": commit}, "版本来源不符")
    return expected


def clean_env(site):
    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
            "AITC_PYTHON": str(site.python), "TZ": "Asia/Shanghai"}


def install(site, name, files):
    """仅在最终路径创建私有环境，原 deploy.sh 留给同根正式升级。"""
    require(name in (*site.commits, RESERVE), "未知安装版本")
    original = OLD if name == RESERVE else name
    path = site.target / name
    require(not os.path.lexists(path), "目标版本已存在，禁止覆盖")
    trusted(site.target)
    shutil.copytree(site.material / original, path, copy_function=shutil.copyfile)
    require(inventory(path) == files[original], "安装副本与可信材料不一致")
    subprocess.run(["/bin/bash", "tools/update_env.sh", "--isolated"], cwd=path, env=clean_env(site),
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=True, timeout=900)
    binding(path, site.python)


def binding(path, python):
    trusted(path)
    marker = path / ".venv/.aitc-release"
    trusted(marker, folder=False)
    require(marker.read_text().strip() == str(path) and
            (path / ".venv/bin/python").resolve(strict=True) == python, "解释器或环境绑定不符")

    # 仅对新建的受信环境做全树检查。兼容 venv 自建的解释器与 lib64 两种链接。
    env = path / ".venv"

    def audit(parent):
        for item in parent.iterdir():
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode):
                allowed = (item == env / "lib64" and item.resolve(strict=True) == env / "lib"
                           or item.parent == env / "bin" and item.name.startswith("python")
                           and item.resolve(strict=True) == python)
                require(allowed and info.st_uid == os.geteuid(), f"未经授权的环境链接 {str(item)!r}")
            else:
                folder = stat.S_ISDIR(info.st_mode)
                _node(item, folder)
                if folder:
                    audit(item)

    audit(env)
