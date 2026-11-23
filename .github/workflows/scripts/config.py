from dataclasses import dataclass
from typing import Optional
from enum import Enum
import re
import urllib.request

# SUSFS 上游（simonpunk）。原来用的 GitHub 镜像 ShirkNeko/susfs4ksu 已随账号一起删除（2026-11），
# SukiSU（现名 SukiSU-Nova）的文档里 SUSFS 也指向这里。分支名与镜像相同（gki-android14-6.1 等）
SUSFS_REPO_URL = "https://gitlab.com/simonpunk/susfs4ksu"
SUSFS_HEADER_URL = SUSFS_REPO_URL + "/-/raw/{branch}/kernel_patches/include/linux/susfs.h"
# SukiSU-Ultra 于 2026-11 改名 SukiSU-Nova；旧地址目前还会跳转，但不能指望一直有效
KSU_REPO = "SukiSU-Nova/SukiSU-Nova"
# 固定 KernelSU 版本号的格式：<tag>:<提交数>，如 v4.3.0-r2:3965
KSU_VERSION_PIN_RE = r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-r[0-9]+)?:[0-9]+"


def get_susfs_version() -> str:
    """从 susfs 仓库获取版本号"""
    # 尝试多个分支获取版本号
    branches = ["gki-android15-6.6", "gki-android14-6.1", "gki-android13-5.15", "gki-android12-5.10"]
    version_pattern = re.compile(r'#define\s+SUSFS_VERSION\s+"([^"]+)"')

    for branch in branches:
        try:
            url = SUSFS_HEADER_URL.format(branch=branch)
            req = urllib.request.Request(url, headers={'User-Agent': 'Python'})
            with urllib.request.urlopen(req, timeout=10) as response:
                content = response.read().decode('utf-8')
                match = version_pattern.search(content)
                if match:
                    return match.group(1)
        except Exception:
            continue

    # 如果获取失败，返回默认值
    return "v2.1.0"


# 内核版本号 - 从 susfs 仓库自动获取
KERNEL_VERSION = get_susfs_version()
print(f"SUSFS Version: {KERNEL_VERSION}")


class AndroidVersion(Enum):
    ANDROID12 = "android12"
    ANDROID13 = "android13"
    ANDROID14 = "android14"
    ANDROID15 = "android15"


class KernelVersion(Enum):
    KERNEL_5_10 = "5.10"
    KERNEL_5_15 = "5.15"
    KERNEL_6_1 = "6.1"
    KERNEL_6_6 = "6.6"


class KSUVersion(Enum):
    STABLE = "Stable(标准)"
    DEV = "Dev(开发)"


ANDROID_KERNEL_MAP = {
    AndroidVersion.ANDROID12: [KernelVersion.KERNEL_5_10],
    AndroidVersion.ANDROID13: [KernelVersion.KERNEL_5_10, KernelVersion.KERNEL_5_15],
    AndroidVersion.ANDROID14: [KernelVersion.KERNEL_5_15, KernelVersion.KERNEL_6_1],
    AndroidVersion.ANDROID15: [KernelVersion.KERNEL_6_6],
}

# 仓库配置
KSU_REPO_CONFIG = {"repo_url": f"https://github.com/{KSU_REPO}.git",
                    "branch": "main",
                    # 用 builtin 分支的 setup.sh：main 分支的已改为从作者自建服务器克隆（2026-11-17 起）
                    "setup_script": f"https://raw.githubusercontent.com/{KSU_REPO}/builtin/kernel/setup.sh"}

# SUSFS 仓库配置
SUSFS_REPO_CONFIG = {"repo_url": f"{SUSFS_REPO_URL}.git"}

# SukiSU Patch 仓库配置（原 ShirkNeko/SukiSU_patch，已转到 SukiSU-Nova 组织下）
SUKISU_PATCH_REPO_CONFIG = {"repo_url": "https://github.com/SukiSU-Nova/SukiSU_patch.git"}

# AnyKernel3 仓库配置
ANYKERNEL_CONFIG = {"repo_url": "https://github.com/WildPlusKernel/AnyKernel3.git", "branch": "gki-2.0"}

# Kernel Patches 仓库配置
KERNEL_PATCHES_CONFIG = {"repo_url": "https://github.com/Tools-cx-app/kernel_patches.git"}

# Baseband-guard 配置
BBG_CONFIG = {"repo_url": "https://github.com/vc-teahouse/Baseband-guard.git",
              "setup_script": "https://github.com/vc-teahouse/Baseband-guard/raw/main/setup.sh"}

# 工具链配置
TOOLCHAIN_CONFIG = {"aosp_mirror": "https://android.googlesource.com",
                    "build_tools_branch": "main-kernel-build-2024",
                    "mkbootimg_branch": "main-kernel-build-2024"}
LEGACY_FIXES = {
    "android13-5.15-below-123": {"url": "https://github.com/zzh20188/GKI_KernelSU_SUSFS/raw/refs/heads/legacy/fix_5.15.legacy", "min_sub_level": 123},
    "android12-5.10-below-136": {"url": "https://github.com/zzh20188/GKI_KernelSU_SUSFS/raw/refs/heads/legacy/fdinfo.c.patch", "min_sub_level": 136},
}
OP8E_PATCH_URL = "https://github.com/zzh20188/GKI_KernelSU_SUSFS/raw/refs/heads/dev/hmbird_patch.c"
# SukiSU 官方 KernelPatch 发布：0.13.9 起 patch_linux 不再内置 kpimg，裸跑只会注入
# 一个 16 字节、版本号为 0 的空 kpimg，刷入后开机即死。改用 kptools + 同版本 kpimg 显式修补。
# 0.14.0 的 tag 源码是 ABI v1，但 release 里的 kpimg 是 10-26 按 d958d258 重编后覆盖上传的，
# 实际为 ABI v2，与 SukiSU builtin 的 ABI v2 桥接配套（需要内核端不早于 c02870ac）。
KPM_PATCH_REPO = "SukiSU-Nova/SukiSU_KernelPatch_patch"
KPM_PATCH_TAG = "0.14.0"
KPM_PATCH_BASE_URL = f"https://github.com/{KPM_PATCH_REPO}/releases/download/{KPM_PATCH_TAG}"
# 本地文件名 -> (release 里的文件名, sha256)。sha256 取自 GitHub release 公布的 digest；
# kpimg 这个值与本地工具 KNOWN_KPIMG_ABI 里核实过的 ABI v2 一致。换版本时两处一起改
KPM_ASSETS = {
    "kptools": ("kptools-linux", "a6b912ca964d35427d7fbcd87273abac604970e9746fa0613362be971f07259d"),
    "kpimg": ("kpimg", "ab020f31ca1c058603917e46d8a6691fbce0dd5cdc135a9cd8dc780e89472716"),
}


@dataclass
class BuildConfig:
    android_version: str
    kernel_version: str
    sub_level: str
    os_patch_level: str
    kernelsu_version: str = "Stable(标准)"
    kernelsu_commit: Optional[str] = None
    susfs_commit: Optional[str] = None
    use_zram: bool = False
    use_kpm: bool = True
    use_bbg: bool = False
    support_op8e: bool = False
    set_default_bbr: bool = False
    make_release: bool = True
    custom_version: Optional[str] = None
    revision: Optional[str] = None
    build_id: Optional[str] = None
    # 检出设备内核对应的 tag（如 android13-5.15-2024-11_r11）或完整提交，而不是分支最新提交
    kernel_ref: Optional[str] = None
    # 设备 uname -r 的完整值，需与 kernel_ref 一起使用，让编出的版本号与设备一致
    kernel_release: Optional[str] = None
    # 写进 uname -v 的编译时间（如 "Tue Jan 21 13:39:43 UTC 2025"），让编出的内核与原厂一致；默认用实际编译时间
    kernel_build_time: Optional[str] = None
    # 固定 KernelSU 版本号，格式 "<tag>:<提交数>"（如 v4.3.0-r2:3965）。SukiSU 改名 SukiSU-Nova 时删掉了
    # 旧版本 tag，复现旧版本时无法再从 git 算出当时的版本号，由调用方给出
    ksu_version_pin: Optional[str] = None

    def __post_init__(self):
        self._validate_android_version()
        self._validate_kernel_version()
        self._validate_kernel_android_compat()
        self._validate_sub_level()
        self._validate_kernel_pin()
        self._validate_ksu_pins()
        self._set_build_id()

    def _validate_ksu_pins(self):
        # 这几项会拼进 shell 命令（curl … | bash、git checkout）或写进 Makefile，只接受固定格式
        hash_re = r"[0-9a-f]{7,40}"
        if self.kernelsu_commit:
            self.kernelsu_commit = self.kernelsu_commit.lower()
            if not re.fullmatch(hash_re, self.kernelsu_commit):
                raise ValueError(f"无效的 kernelsu_commit: {self.kernelsu_commit}（应为 7-40 位提交哈希）")
        if self.susfs_commit and not self.susfs_commit.startswith("HEAD~"):
            self.susfs_commit = self.susfs_commit.lower()
        if self.susfs_commit and not re.fullmatch(rf"{hash_re}|HEAD~[0-9]+", self.susfs_commit):
            raise ValueError(f"无效的 susfs_commit: {self.susfs_commit}（应为提交哈希或 HEAD~N）")
        if self.ksu_version_pin:
            if not re.fullmatch(KSU_VERSION_PIN_RE, self.ksu_version_pin):
                raise ValueError(f"无效的 kernelsu_version_pin: {self.ksu_version_pin}（应形如 v4.3.0-r2:3965）")
            # 版本号只在检出指定的 KernelSU 提交后才写进去，单给 pin 会被悄悄忽略
            if not self.kernelsu_commit:
                raise ValueError("kernelsu_version_pin 需要和 kernelsu_commit 一起使用")

    def ksu_version(self) -> Optional[tuple[str, str]]:
        """固定的 (tag 不带 v, 提交数)；没固定时为 None。"""
        if not self.ksu_version_pin:
            return None
        tag, count = self.ksu_version_pin.split(":")
        return tag.lstrip("v"), count

    def _validate_kernel_pin(self):
        # 会被写进 mkcompile_h / init/Makefile，只接受 date 格式。日期可以是 "Jan  1"（date 默认补空格）
        # 也可以是 "Dec 4"（小米 5.10 等原厂内核，一位数前只有一个空格）
        time_re = r"[A-Z][a-z]{2} [A-Z][a-z]{2} [ 0-9]?[0-9] [0-9]{2}:[0-9]{2}:[0-9]{2} [A-Z]{2,5} [0-9]{4}"
        if self.kernel_build_time and not re.fullmatch(time_re, self.kernel_build_time):
            raise ValueError(f"无效的 kernel_build_time: {self.kernel_build_time}（应形如 Tue Jan 21 13:39:43 UTC 2025）")
        if self.kernel_ref and not re.fullmatch(r"[0-9a-f]{40}|android\d+-\d+\.\d+-\d{4}-\d{2}_r\d+", self.kernel_ref):
            raise ValueError(f"无效的 kernel_ref: {self.kernel_ref}（应为发布 tag 或 40 位提交）")
        if not self.kernel_release:
            return
        if not self.kernel_ref:
            raise ValueError("kernel_release 需要和 kernel_ref 一起使用")
        if not re.fullmatch(rf"{re.escape(self.kernel_version)}\.{self.sub_level}-[A-Za-z0-9._-]+", self.kernel_release):
            raise ValueError(f"无效的 kernel_release: {self.kernel_release}")

    def _validate_android_version(self):
        valid = [v.value for v in AndroidVersion]
        if self.android_version not in valid:
            raise ValueError(f"无效的 Android 版本: {self.android_version}. 支持: {', '.join(valid)}")

    def _validate_kernel_version(self):
        valid = [v.value for v in KernelVersion]
        if self.kernel_version not in valid:
            raise ValueError(f"无效的 Kernel 版本: {self.kernel_version}. 支持: {', '.join(valid)}")

    def _validate_kernel_android_compat(self):
        av = AndroidVersion(self.android_version)
        kv = KernelVersion(self.kernel_version)
        if kv not in ANDROID_KERNEL_MAP.get(av, []):
            raise ValueError(f"Android {self.android_version} 不支持 Kernel {self.kernel_version}")

    def _validate_sub_level(self):
        if self.sub_level != "X" and not self.sub_level.isdigit():
            raise ValueError(f"无效的 sub_level: {self.sub_level}")

    def _set_build_id(self):
        if self.build_id is None:
            self.build_id = f"{self.android_version}-{self.kernel_version}-{self.sub_level}-{self.os_patch_level}"

    @property
    def config_name(self) -> str:
        return f"{self.android_version}-{self.kernel_version}-{self.sub_level}"

    @property
    def formatted_branch(self) -> str:
        return f"{self.android_version}-{self.kernel_version}-{self.os_patch_level}"

    @property
    def kernel_branch(self) -> str:
        return f"gki-{self.android_version}-{self.kernel_version}"

    def get_susfs_patch_filename(self) -> str:
        return f"50_add_susfs_in_gki-{self.android_version}-{self.kernel_version}.patch"

    def is_lts(self) -> bool:
        return self.sub_level == "X"

    def get_sub_level_int(self) -> Optional[int]:
        return None if self.sub_level == "X" else int(self.sub_level)

    def to_dict(self) -> dict:
        return {
            "android_version": self.android_version,
            "kernel_version": self.kernel_version,
            "sub_level": self.sub_level,
            "os_patch_level": self.os_patch_level,
            "kernelsu_version": self.kernelsu_version,
            "kernelsu_commit": self.kernelsu_commit,
            "use_zram": self.use_zram,
            "use_kpm": self.use_kpm,
            "use_bbg": self.use_bbg,
            "support_op8e": self.support_op8e,
            "set_default_bbr": self.set_default_bbr,
            "make_release": self.make_release,
            "custom_version": self.custom_version,
            "revision": self.revision,
            "build_id": self.build_id,
            "kernel_ref": self.kernel_ref,
            "kernel_release": self.kernel_release,
            "kernel_build_time": self.kernel_build_time,
            "susfs_commit": self.susfs_commit,
            "ksu_version_pin": self.ksu_version_pin,
        }


def validate_commit_hash(commit_hash: str) -> bool:
    return bool(re.match(r'^[0-9a-f]{7,40}$', commit_hash, re.IGNORECASE))
