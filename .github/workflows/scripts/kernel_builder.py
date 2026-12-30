import os
import subprocess
import logging
import re
import secrets
import shutil
from pathlib import Path
from typing import Optional, Callable
from dataclasses import dataclass, field

from config import (BuildConfig, KSU_REPO, KSU_REPO_CONFIG, SUSFS_REPO_CONFIG, SUKISU_PATCH_REPO_CONFIG,
                   ANYKERNEL_CONFIG, KERNEL_PATCHES_CONFIG, BBG_CONFIG, TOOLCHAIN_CONFIG,
                   LEGACY_FIXES, OP8E_PATCH_URL)
from kpm_tools import ensure_kpm_tools

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# scripts/setlocalversion 输出版本号的那一行（只认顶格的，函数体里缩进的 echo 不算）：
# 6.3 起直接输出完整版本号 echo "${KERNELVERSION}${file_localversion}${config_localversion}...${scm_version}"；
# 更早的只输出 x.y.z 之后的部分 echo "$res"，由 Makefile 拼上 KERNELVERSION
SETLOCALVERSION_FULL_RE = re.compile(r'^echo "\$\{KERNELVERSION\}[^\n]*"$', re.M)
SETLOCALVERSION_SUFFIX_RE = re.compile(r'^echo "\$res"$', re.M)


def pin_setlocalversion(content: str, suffix: str) -> str:
    """让 setlocalversion 输出固定的版本号：suffix 是设备 uname -r 在 x.y.z 之后的部分（含 -4k 等）。"""
    for pattern, replacement in ((SETLOCALVERSION_FULL_RE, f'echo "${{KERNELVERSION}}{suffix}"'),
                                 (SETLOCALVERSION_SUFFIX_RE, f'echo "{suffix}"')):
        matches = list(pattern.finditer(content))
        if matches:
            last = matches[-1]
            return content[:last.start()] + replacement + content[last.end():]
    # 不认识的写法宁可停下：改错位置会编出版本号不对、vendor 模块加载不了的内核
    raise RuntimeError("setlocalversion 里找不到输出版本号的那行 echo，不知道怎么固定版本号")


@dataclass
class BuildResult:
    success: bool
    config: BuildConfig
    message: str = ""
    artifacts: list = field(default_factory=list)
    build_time: Optional[float] = None


class ShellCommand:
    def __init__(self, cwd: Optional[str] = None, env: Optional[dict] = None):
        self.cwd = cwd
        self.env = env or os.environ.copy()

    def run(self, cmd: str, check: bool = True, capture_output: bool = False,
            shell: bool = True, timeout: Optional[int] = None) -> subprocess.CompletedProcess:
        logger.info(f"执行命令: {cmd}")
        try:
            return subprocess.run(cmd, shell=shell, cwd=self.cwd, env=self.env,
                                capture_output=capture_output, text=True, timeout=timeout, check=check)
        except subprocess.CalledProcessError as e:
            logger.error(f"命令执行失败: {e.stderr or str(e)}")
            raise
        except subprocess.TimeoutExpired:
            logger.error(f"命令执行超时: {cmd}")
            raise

    def run_with_callback(self, cmd: str, callback: Optional[Callable] = None) -> str:
        logger.info(f"执行命令: {cmd}")
        process = subprocess.Popen(cmd, shell=True, cwd=self.cwd, env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        output_lines = []
        for line in process.stdout:
            line = line.rstrip()
            output_lines.append(line)
            if callback:
                callback(line)
        process.wait()
        if process.returncode != 0:
            raise RuntimeError(f"命令执行失败")
        return "\n".join(output_lines)


class KernelBuilder:
    KERNEL_CONFIG_TEMPLATE = """
# === KernelSU Config ===
CONFIG_KSU=y
CONFIG_KPM=y
CONFIG_KSU_SUSFS_SUS_SU=n

# === TMPFS Config ===
CONFIG_TMPFS_XATTR=y
CONFIG_TMPFS_POSIX_ACL=y

# === Network Config ===
CONFIG_IP_NF_TARGET_TTL=y
CONFIG_IP6_NF_TARGET_HL=y
CONFIG_IP6_NF_MATCH_HL=y

# === BBR Config ===
CONFIG_TCP_CONG_ADVANCED=y
CONFIG_TCP_CONG_BBR=y
CONFIG_NET_SCH_FQ=y
CONFIG_TCP_CONG_BIC=n
CONFIG_TCP_CONG_WESTWOOD=n
CONFIG_TCP_CONG_HTCP=n

# === SUSFS Config ===
CONFIG_KSU_SUSFS=y
CONFIG_KSU_SUSFS_SUS_MAP=y
CONFIG_KSU_SUSFS_SUS_MOUNT=y
CONFIG_KSU_SUSFS_AUTO_ADD_SUS_KSU_DEFAULT_MOUNT=y
CONFIG_KSU_SUSFS_AUTO_ADD_SUS_BIND_MOUNT=y
CONFIG_KSU_SUSFS_SUS_KSTAT=y
CONFIG_KSU_SUSFS_TRY_UMOUNT=y
CONFIG_KSU_SUSFS_AUTO_ADD_TRY_UMOUNT_FOR_BIND_MOUNT=y
CONFIG_KSU_SUSFS_SPOOF_UNAME=y
CONFIG_KSU_SUSFS_ENABLE_LOG=y
CONFIG_KSU_SUSFS_HIDE_KSU_SUSFS_SYMBOLS=y
CONFIG_KSU_SUSFS_SPOOF_CMDLINE_OR_BOOTCONFIG=y
CONFIG_KSU_SUSFS_OPEN_REDIRECT=y
CONFIG_KSU_SUSFS_PRIORITY_UID_FILTER=y
"""

    ZRAM_CONFIG_5_10 = "CONFIG_ZSMALLOC=y\nCONFIG_ZRAM=y\nCONFIG_MODULE_SIG=n\nCONFIG_CRYPTO_LZO=y\nCONFIG_ZRAM_DEF_COMP_LZ4KD=y\n"
    ZRAM_CONFIG_COMMON = "CONFIG_CRYPTO_LZ4HC=y\nCONFIG_CRYPTO_LZ4K=y\nCONFIG_CRYPTO_LZ4KD=y\nCONFIG_CRYPTO_842=y\nCONFIG_CRYPTO_LZ4K_OPLUS=y\nCONFIG_ZRAM_WRITEBACK=y\n"

    def __init__(self, config: BuildConfig, workspace: str):
        self.config = config
        self.workspace = Path(workspace)
        self.shell = ShellCommand(cwd=workspace)
        self.env = os.environ.copy()
        self.work_dir = self.workspace / config.config_name
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.susfs_dir = self.workspace / "susfs4ksu"
        self.sukisu_patch_dir = self.workspace / "SukiSU_patch"
        self.anykernel_dir = self.workspace / "AnyKernel3"
        self.kernel_patches_dir = self.workspace / "kernel_patches"
        self.toolchain_dir = self.workspace / "toolchain"
        self.mkbootimg_dir = self.workspace / "mkbootimg"
        self.kpm_tools: Optional[dict] = None
        self._setup_env()

    def _setup_env(self):
        self.env["CONFIG"] = self.config.config_name
        self.env["CCACHE_COMPILERCHECK"] = "%compiler% -dumpmachine; %compiler% -dumpversion"
        self.env["CCACHE_NOHASHDIR"] = "true"
        self.env["CCACHE_HARDLINK"] = "true"
        self.shell.env = self.env

    def _run_cmd(self, cmd: str, **kwargs) -> subprocess.CompletedProcess:
        return self.shell.run(cmd, **kwargs)

    def _chdir(self, path: Path):
        os.chdir(path)
        self.shell.cwd = str(path)

    def _apply_susfs_commit(self):
        if not self.config.susfs_commit or not self.susfs_dir.exists():
            return
        self._chdir(self.susfs_dir)
        # 明确指定了 SUSFS 提交，切不过去就停下，不能悄悄用分支最新代码编译
        # （例如从已删除的 ShirkNeko 镜像抄来的提交号，上游 GitLab 上不一定有）
        self._run_cmd("git fetch origin", check=False)
        if self.config.susfs_commit.startswith("HEAD~"):
            self._run_cmd(f"git reset --hard {self.config.susfs_commit}", check=True)
        else:
            self._run_cmd(f"git checkout {self.config.susfs_commit}", check=True)
        self._chdir(self.workspace)

    def clone_repositories(self):
        logger.info("=== 开始克隆仓库 ===")
        for name, repo_dir, url, branch, required in [
            ("SUSFS", self.susfs_dir, SUSFS_REPO_CONFIG['repo_url'], self.config.kernel_branch, True),
            ("SukiSU Patch", self.sukisu_patch_dir, SUKISU_PATCH_REPO_CONFIG['repo_url'], None, True),
            ("AnyKernel3", self.anykernel_dir, ANYKERNEL_CONFIG['repo_url'], ANYKERNEL_CONFIG['branch'], True),
            # 目前没有步骤用到它，克隆失败不影响编译
            ("Kernel Patches", self.kernel_patches_dir, KERNEL_PATCHES_CONFIG['repo_url'], None, False),
        ]:
            if repo_dir.exists():
                logger.info(f"{name} 已存在，跳过")
                continue
            self._clone_repo(name, url, branch, required)
        self._apply_susfs_commit()
        logger.info("=== 仓库克隆完成 ===")

    def _clone_repo(self, name: str, url: str, branch: Optional[str], required: bool):
        # 第三方仓库删除或改名后 git clone 会失败；必需的仓库不在就立即停下，
        # 不能带着缺失的源码继续编译（曾因 SUSFS 仓库消失而跑到打补丁阶段才报一个难懂的错）
        cmd = f"git clone {url}" + (f" -b {branch}" if branch else "")
        logger.info(f"克隆 {name}...")
        if self._run_cmd(cmd, check=False).returncode == 0:
            return
        message = (f"克隆 {name} 失败: {url}" + (f"（分支 {branch}）" if branch else "")
                   + "。仓库可能已删除、改名，或网络不通")
        if required:
            raise RuntimeError(message)
        logger.warning(message)

    def clone_toolchain(self):
        logger.info("=== 克隆工具链 ===")
        if not self.toolchain_dir.exists():
            self._run_cmd(f"git clone {TOOLCHAIN_CONFIG['aosp_mirror']}/kernel/prebuilts/build-tools "
                         f"-b {TOOLCHAIN_CONFIG['build_tools_branch']} --depth 1 {self.toolchain_dir}", check=False)
        if not self.mkbootimg_dir.exists():
            self._run_cmd(f"git clone {TOOLCHAIN_CONFIG['aosp_mirror']}/platform/system/tools/mkbootimg "
                         f"-b {TOOLCHAIN_CONFIG['mkbootimg_branch']} --depth 1 {self.mkbootimg_dir}", check=False)
        self.env["AVBTOOL"] = str(self.toolchain_dir / "linux-x86/bin/avbtool")
        self.env["MKBOOTIMG"] = str(self.mkbootimg_dir / "mkbootimg.py")
        self.env["UNPACK_BOOTIMG"] = str(self.mkbootimg_dir / "unpack_bootimg.py")
        if "BOOT_SIGN_KEY_PATH" in os.environ:
            self.env["BOOT_SIGN_KEY_PATH"] = os.environ["BOOT_SIGN_KEY_PATH"]
        self.shell.env = self.env
        logger.info("=== 工具链准备完成 ===")

    def setup_repo_tool(self):
        logger.info("=== 安装 repo 工具 ===")
        repo_dir = self.workspace / "git-repo"
        repo_dir.mkdir(exist_ok=True)
        repo_path = repo_dir / "repo"
        if not repo_path.exists():
            self._run_cmd(f"curl https://storage.googleapis.com/git-repo-downloads/repo > {repo_path}", check=False)
            self._run_cmd(f"chmod a+rx {repo_path}", check=False)
        self.env["REPO"] = str(repo_path)
        self.shell.env = self.env

    def init_and_sync_kernel(self):
        logger.info("=== 初始化和同步内核源代码 ===")
        self._chdir(self.work_dir)
        formatted_branch = self.config.formatted_branch

        self._run_cmd(f"$REPO init --depth=1 -u https://android.googlesource.com/kernel/manifest "
                     f"-b common-{formatted_branch} --repo-rev=v2.16", check=False)

        remote = subprocess.run(f"git ls-remote https://android.googlesource.com/kernel/common {formatted_branch}",
                               shell=True, capture_output=True, text=True).stdout.strip()
        if "deprecated" in remote:
            manifest_path = self.work_dir / ".repo/manifests/default.xml"
            with open(manifest_path, "r") as f:
                content = f.read()
            content = content.replace(f'"{formatted_branch}"', f'"deprecated/{formatted_branch}"')
            with open(manifest_path, "w") as f:
                f.write(content)

        self.env["REMOTE_BRANCH"] = remote
        logger.info("同步内核源代码...")
        self._run_cmd("$REPO --trace sync -c -j$(nproc --all) --no-tags --fail-fast", check=False)

        common_dir = self.work_dir / "common"
        if not common_dir.exists():
            raise RuntimeError("repo sync 失败，common 目录不存在")
        if self.config.kernel_ref:
            self._checkout_kernel_ref(common_dir)
        self._apply_legacy_fixes(remote)
        logger.info("=== 内核源代码同步完成 ===")

    def _checkout_kernel_ref(self, common_dir: Path):
        # 分支最新提交可能和设备内核不同，甚至编译不过（android13-5.15-2024-11 末尾的
        # 16K 补丁用了 5.15 里不存在的 vm_flags_clear），改为检出设备内核对应的 tag 或提交
        ref = self.config.kernel_ref
        fetch_ref = ref if re.fullmatch(r"[0-9a-f]{40}", ref) else f"refs/tags/{ref}"
        self._chdir(common_dir)
        remote = self._run_cmd("git remote", capture_output=True).stdout.split()[0]
        self._run_cmd(f"git fetch --depth=1 {remote} {fetch_ref}", check=True)
        self._run_cmd("git checkout -q --detach FETCH_HEAD", check=True)
        head = self._run_cmd("git rev-parse HEAD", capture_output=True).stdout.strip()
        sublevel = re.search(r"^SUBLEVEL\s*=\s*(\d+)", (common_dir / "Makefile").read_text(), re.M).group(1)
        self._chdir(self.work_dir)
        if sublevel != self.config.sub_level:
            raise RuntimeError(f"{ref} 的 SUBLEVEL 是 {sublevel}，和 sub_level {self.config.sub_level} 不一致")
        logger.info(f"内核源码已检出 {ref} ({head[:12]})")

    def _apply_legacy_fixes(self, remote_branch: str = ""):
        av, kv = self.config.android_version, self.config.kernel_version
        sub = self.config.get_sub_level_int()
        is_deprecated = "deprecated" in remote_branch

        if is_deprecated and av == "android13" and kv == "5.15" and sub and sub < 123:
            common_dir = self.work_dir / "common"
            self._chdir(common_dir)
            self._run_cmd(f"curl -LSs {LEGACY_FIXES['android13-5.15-below-123']['url']} -o fix.patch && patch -p1 < fix.patch", check=False)
            self._chdir(self.work_dir)

        if av == "android12" and kv == "5.10" and sub and sub < 136:
            common_dir = self.work_dir / "common"
            self._chdir(common_dir)
            self._run_cmd(f"curl -LSs {LEGACY_FIXES['android12-5.10-below-136']['url']} | patch -p1", check=False)
            self._chdir(self.work_dir)

    def add_kernel_supatch(self):
        if not self.config.support_op8e:
            return
        logger.info("=== 添加 OnePlus 8E 支持补丁 ===")
        drivers_dir = self.work_dir / "common/drivers"
        if not drivers_dir.exists():
            return
        self._chdir(drivers_dir)
        self._run_cmd(f"curl -LSs {OP8E_PATCH_URL} -o hmbird_patch.c", check=False)
        if (drivers_dir / "hmbird_patch.c").exists():
            with open(drivers_dir / "Makefile", "a") as f:
                f.write("obj-y += hmbird_patch.o\n")

    def add_kernelsu(self):
        logger.info("=== 添加 KernelSU ===")
        self._chdir(self.work_dir)
        setup_url = (f"https://raw.githubusercontent.com/{KSU_REPO}/{self.config.kernelsu_commit}/kernel/setup.sh"
                    if self.config.kernelsu_commit else KSU_REPO_CONFIG["setup_script"])
        self._run_cmd(f"curl -LSs {setup_url} | bash -s builtin", check=False)
        ksu_dir = self.work_dir / "KernelSU"
        if not ksu_dir.exists():
            # setup.sh 下载或克隆失败时以前会继续编译，得到一个不带 KernelSU 的内核
            raise RuntimeError(f"KernelSU 安装失败: {setup_url} 执行后没有 KernelSU 目录")
        if self.config.kernelsu_commit:
            self._chdir(ksu_dir)
            self._run_cmd(f"git checkout {self.config.kernelsu_commit}", check=True)
            self._pin_ksu_version(ksu_dir)
            self._chdir(self.work_dir)
        self._annotate_ksu_fallthrough(ksu_dir)
        self._backfill_susfs_kconfig(ksu_dir)

    def _backfill_susfs_kconfig(self, ksu_dir: Path):
        # SUSFS 11-01 起把 priority_uid_filter 改成编译开关 KSU_SUSFS_PRIORITY_UID_FILTER，开关定义在它给
        # 上游 KernelSU 的补丁里。SukiSU builtin 自带 SUSFS 集成，Kconfig 里还没有这个开关，却无条件调用
        # susfs_set_priority_uid_filter 等函数，开关未定义就编不过。照 SUSFS 原文补上（默认开启）
        symbol = "KSU_SUSFS_PRIORITY_UID_FILTER"
        header = self.susfs_dir / "kernel_patches/include/linux/susfs.h"
        kconfig = ksu_dir / "kernel/Kconfig"
        if not header.exists() or not kconfig.exists():
            return
        if f"CONFIG_{symbol}" not in header.read_text(encoding="utf-8"):
            return
        content = kconfig.read_text(encoding="utf-8")
        if re.search(rf"^config {symbol}\s*$", content, re.M):
            return
        menu = re.search(r'^menu "KernelSU - SUSFS"\s*$.*?(?=^endmenu)', content, re.M | re.S)
        if not menu:
            raise RuntimeError(f"KernelSU Kconfig 里找不到 SUSFS 菜单，无法补上 {symbol}")
        entry = (f"config {symbol}\n"
                 '\tbool "Enable to allow adding user-defined uids that will be hidden from '
                 'getpriority/setpriority/ioprio_get/ioprio_set syscall"\n'
                 "\tdepends on KSU_SUSFS\n"
                 "\tdefault y\n"
                 "\thelp\n"
                 "\t  - Allow hiding user-defined uids from syscalls like getpriority/setpriority/ioprio_get/ioprio_set.\n"
                 "\t  - Effective on all processes with uid >= 10000.\n\n")
        kconfig.write_text(content[:menu.end()] + entry + content[menu.end():], encoding="utf-8")
        logger.info(f"已在 KernelSU Kconfig 的 SUSFS 菜单里补上 {symbol}（SUSFS 需要，SukiSU 还没有）")

    def _annotate_ksu_fallthrough(self, ksu_dir: Path):
        # SukiSU 0b666cad 为兼容 4.14 把 fallthrough; 改成了 /* fall through */ 注释，
        # clang 不认注释，6.1 起 GKI 以 -Werror 编译会报 -Wimplicit-fallthrough。
        # GKI 内核(5.10+)都有 fallthrough 宏，只改紧挨 case/default 标签前的注释
        comment = re.compile(r'^([ \t]*)/\*\s*fall[\s-]*through\s*\*/[ \t]*\n(?=(?:[ \t]*\n)*[ \t]*(?:case\b|default\s*:))',
                             re.M | re.I)
        total = 0
        for src in sorted((ksu_dir / "kernel").rglob("*.[ch]")):
            content = src.read_text(encoding="utf-8")
            content, n = comment.subn(r'\1fallthrough;\n', content)
            if n:
                src.write_text(content, encoding="utf-8")
                total += n
                logger.info(f"已把 {src.relative_to(ksu_dir)} 里 {n} 处 fall through 注释改为 fallthrough;")
        if total == 0:
            logger.info("KernelSU 源码里没有需要改的 fall through 注释")

    def _pin_ksu_version(self, ksu_dir: Path):
        # 内核构建文件默认按 GitHub 上 main 分支的实时提交数/最新 tag 计算版本，改为固定值：
        # main 上的提交取其自身的提交数和 tag，使内核版本号与同提交的官方管理器一致；
        # builtin 等分支沿用作者惯例，取 main 上最近 release tag 处的提交数和 tag
        pinned = self.config.ksu_version()
        if pinned:
            # 调用方直接给出版本号：复现旧版本时，对应的 tag 已被官方删除，git 里算不出来
            (tag, count), ref = pinned, "kernelsu_version_pin"
        else:
            tag, count, ref = self._ksu_version_from_git()
        candidates = [ksu_dir / "kernel" / name for name in ("Kbuild", "Makefile")]
        build_file = next((f for f in candidates
                           if f.exists() and re.search(r'^LOCAL_COUNT\s*:=', f.read_text(encoding="utf-8"), re.M)), None)
        if build_file is None:
            raise RuntimeError("未找到包含 LOCAL_COUNT 的 KernelSU 构建文件")
        content = build_file.read_text(encoding="utf-8")
        content, n_count = re.subn(r'^LOCAL_COUNT\s*:=.*$', f'LOCAL_COUNT     := {count}', content, flags=re.M)
        content, n_tag = re.subn(r'^VERSION_TAG\s*:=.*$', f'VERSION_TAG     := {tag}', content, flags=re.M)
        if n_count != 1 or n_tag != 1:
            raise RuntimeError(f"无法固定 KernelSU 版本: LOCAL_COUNT={n_count}, VERSION_TAG={n_tag}")
        build_file.write_text(content, encoding="utf-8")
        logger.info(f"KernelSU 版本已固定: 提交数 {count}, tag v{tag} (来源 {ref}, 文件 {build_file.name})")

    def _ksu_version_from_git(self) -> tuple[str, str, str]:
        """(tag 不带 v, 提交数, 来源 ref)。"""
        on_main = self._run_cmd("git merge-base --is-ancestor HEAD origin/main", check=False).returncode == 0
        # main 上还有 manager-ci 等非版本 tag，只匹配 v 开头的版本 tag
        describe = "git describe --tags --abbrev=0 --match 'v[0-9]*'"
        ref = "HEAD" if on_main else self._run_cmd(
            f"{describe} origin/main", capture_output=True).stdout.strip()
        count = self._run_cmd(f"git rev-list --count {ref}", capture_output=True).stdout.strip()
        tag = self._run_cmd(f"{describe} {ref}", capture_output=True).stdout.strip().lstrip("v")
        return tag, count, ref

    def add_bbg(self):
        if not self.config.use_bbg:
            return
        logger.info("=== 添加 Baseband-guard ===")
        common_dir = self.work_dir / "common"
        if not common_dir.exists():
            return
        self._chdir(common_dir)
        self._run_cmd(f"wget -O- {BBG_CONFIG['setup_script']} | bash", check=False)
        config_file = common_dir / "arch/arm64/configs/gki_defconfig"
        if config_file.exists():
            with open(config_file, "a") as f:
                f.write("CONFIG_BBG=y\n")
        kconfig_file = common_dir / "security/Kconfig"
        if kconfig_file.exists():
            with open(kconfig_file, "r") as f:
                content = f.read()
            content = re.sub(r'(config LSM.*?)(default .*)(\n.*?help)',
                           lambda m: m.group(1) + ('lockdown,baseband_guard' if 'lockdown' in m.group(2) and 'baseband_guard' not in m.group(2) else m.group(2)) + m.group(3),
                           content, flags=re.DOTALL)
            with open(kconfig_file, "w") as f:
                f.write(content)

    def apply_susfs_patches(self):
        logger.info("=== 应用 SUSFS 补丁 ===")
        self._chdir(self.work_dir)
        common_dir = self.work_dir / "common"
        susfs_patch = self.susfs_dir / "kernel_patches" / self.config.get_susfs_patch_filename()
        if not susfs_patch.exists():
            # 以前这里静默跳过，编出来的内核没有 SUSFS，后面的补丁步骤才报错
            raise RuntimeError(f"SUSFS 仓库里没有 {susfs_patch.name}（分支 {self.config.kernel_branch}），"
                               "没有 SUSFS 不能继续编译")
        for src, dst in [
            (self.susfs_dir / "kernel_patches/fs", common_dir / "fs/"),
            (self.susfs_dir / "kernel_patches/include/linux", common_dir / "include/linux/"),
        ]:
            if src.exists():
                self._run_cmd(f"cp -r {src}/* {dst}", check=False)
        self._chdir(common_dir)
        # 个别 hunk 在某些内核版本上打不上是已知情况，由后面的兜底步骤补齐，所以不检查返回码
        self._run_cmd(f"patch -p1 --fuzz=3 < {susfs_patch}", check=False)
        self._chdir(self.work_dir)
        self._ensure_namespace_susfs_includes()

    def _ensure_namespace_susfs_includes(self):
        # SUSFS 补丁 fs/namespace.c 的 Hunk #1(加 susfs_def.h include 等)在某些内核版本上
        # 因上下文不含 <trace/hooks/blk.h> 而打不上(如 android13-5.15.148)，导致后续 hunk 引用
        # 的 VFSMOUNT_MNT_FLAGS_KSU_UNSHARED_MNT / DEFAULT_KSU_MNT_ID / CL_COPY_MNT_NS /
        # susfs_is_sdcard_android_data_not_decrypted 全部未定义。此处兜底补上 Hunk #1 的内容。
        f = self.work_dir / "common/fs/namespace.c"
        if not f.exists():
            return
        content = f.read_text(encoding="utf-8")
        if "CONFIG_KSU_SUSFS" not in content:
            return  # 没有 SUSFS 代码，无需处理
        if "#include <linux/susfs_def.h>" in content:
            return  # Hunk #1 已应用，跳过
        anchor = '#include "internal.h"\n'
        if content.count(anchor) != 1:
            raise RuntimeError(f"namespace.c SUSFS include 兜底: 锚点匹配数={content.count(anchor)}")
        blocks = (
            '#include "internal.h"\n'
            "\n"
            "#ifdef CONFIG_KSU_SUSFS\n"
            "#include <linux/susfs_def.h>\n"
            "#endif // #ifdef CONFIG_KSU_SUSFS\n"
            "\n"
            "#ifdef CONFIG_KSU_SUSFS_SUS_MOUNT\n"
            "extern bool susfs_is_current_ksu_domain(void);\n"
            "extern struct static_key_true susfs_is_sdcard_android_data_not_decrypted;\n"
            "\n"
            "#define CL_COPY_MNT_NS BIT(25) /* used by copy_mnt_ns() */\n"
            "#endif // #ifdef CONFIG_KSU_SUSFS_SUS_MOUNT\n"
        )
        content = content.replace(anchor, blocks, 1)
        f.write_text(content, encoding="utf-8")
        logger.info("已兜底补上 fs/namespace.c 的 SUSFS include(Hunk #1)")

    def apply_sukisu_patches(self):
        logger.info("=== 应用 SukiSU 补丁 ===")
        self._chdir(self.work_dir / "common")
        hooks_patch = self.sukisu_patch_dir / "69_hide_stuff.patch"
        if hooks_patch.exists():
            self._run_cmd(f"cp {hooks_patch} . && patch -p1 -F 3 < 69_hide_stuff.patch", check=False)
            self._relocate_hide_stuff_block()

    def _relocate_hide_stuff_block(self):
        # 69_hide_stuff.patch 以旧版 SUSFS 的 bypass_orig_flow: 为锚点；SUSFS v2.3+ 去掉了该标签，
        # 隐藏代码会以 fuzz 3 插进 OPEN_REDIRECT 块中间。将其移回 if (file) 块末尾（SUS_KSTAT 之后）
        task_mmu = Path("fs/proc/task_mmu.c")
        if not task_mmu.exists():
            return
        content = task_mmu.read_text(encoding="utf-8")
        block_start = content.find("\t\tdentry = file->f_path.dentry;\n")
        if block_start < 0:
            return
        block_end_marker = "goto bypass;\n            }\n        }\n"
        block_end = content.find(block_end_marker, block_start)
        anchor = ("\t\tsusfs_sus_kstat_spoof_show_map_vma(inode, &dev, &ino);\n"
                  "#endif // #ifdef CONFIG_KSU_SUSFS_SUS_KSTAT\n")
        if block_end < 0 or anchor not in content:
            raise RuntimeError("无法定位 69_hide_stuff 隐藏代码块或 SUSFS 锚点")
        block = content[block_start:block_end + len(block_end_marker)]
        if content.find(anchor + block) >= 0:
            return
        content = content[:block_start] + content[block_start + len(block):]
        content = content.replace(anchor, anchor + block, 1)
        task_mmu.write_text(content, encoding="utf-8")
        logger.info("已将 69_hide_stuff 隐藏代码移至 show_map_vma 的 SUS_KSTAT 处理之后")

    def apply_zram_patches(self):
        if not self.config.use_zram:
            return
        logger.info("=== 应用 ZRAM (LZ4KD) 补丁 ===")
        self._chdir(self.work_dir / "common")
        for src in [
            (self.sukisu_patch_dir / "other/zram/lz4k/include/linux", "include/linux/"),
            (self.sukisu_patch_dir / "other/zram/lz4k/lib", "lib/"),
            (self.sukisu_patch_dir / "other/zram/lz4k/crypto", "crypto/"),
            (self.sukisu_patch_dir / "other/zram/lz4k_oplus", "lib/"),
        ]:
            if src[0].exists():
                self._run_cmd(f"cp -r {src[0]}/* {src[1]}", check=False)
        zram_patch_dir = self.sukisu_patch_dir / f"other/zram/zram_patch/{self.config.kernel_version}"
        for patch in ["lz4kd.patch", "lz4k_oplus.patch"]:
            p = zram_patch_dir / patch
            if p.exists():
                self._run_cmd(f"patch -p1 -F 3 < {p}", check=False)

    def apply_task_mmu_fixes(self):
        logger.info("=== 应用 task_mmu.c 修复 ===")
        self._chdir(self.work_dir / "common")
        task_mmu = Path("fs/proc/task_mmu.c")
        if not task_mmu.exists():
            return

        # 读取文件内容
        with open(task_mmu, "r") as f:
            content = f.read()

        # ===== 修复 VMA_PAD_START 未定义 =====
        if "VMA_PAD_START" in content and "#define VMA_PAD_START" not in content:
            logger.info("检测到 VMA_PAD_START 未定义，正在添加宏定义...")
            # 在 #include <linux/pkeys.h> 之后添加定义
            lines = content.split('\n')
            new_lines = []
            inserted = False
            for line in lines:
                new_lines.append(line)
                if not inserted and line.strip().startswith('#include <linux/pkeys.h>'):
                    new_lines.append('')
                    new_lines.append('// VMA_PAD_START fix for SUSFS')
                    new_lines.append('#ifndef VMA_PAD_START')
                    new_lines.append('#define VMA_PAD_START(vma) ((vma)->vm_end)')
                    new_lines.append('#endif')
                    inserted = True
            if inserted:
                content = '\n'.join(new_lines)
                logger.info("已添加 VMA_PAD_START 宏定义")

        # ===== 修复 dentry 未初始化（如果还存在） =====
        if "struct dentry *dentry;" in content:
            content = content.replace("struct dentry *dentry;", "struct dentry *dentry = NULL;")
            logger.info("已修复 dentry 未初始化问题")

        # ===== 写入修改 =====
        with open(task_mmu, "w") as f:
            f.write(content)

        # ===== 原有的修复逻辑 =====
        fb = f"{self.config.android_version}-{self.config.kernel_version}"
        
        if fb == "android15-6.6" and "unsigned int nr_subpages" not in content:
            self._fix_base_c_header()
        elif fb == "android14-6.1" and "if (!vma_pages(vma))" not in content:
            self._fix_base_c_header()
            # 重新读取内容，因为可能已被修改
            with open(task_mmu, "r") as f:
                content = f.read()
            if "goto show_pad;" in content:
                content = content.replace("goto show_pad;", "return 0;")
                with open(task_mmu, "w") as f:
                    f.write(content)
        elif fb in ["android12-5.10", "android13-5.10", "android13-5.15"] and "if (!vma_pages(vma))" not in content:
            with open(task_mmu, "r") as f:
                content = f.read()
            if "goto show_pad;" in content:
                content = content.replace("goto show_pad;", "return 0;")
                with open(task_mmu, "w") as f:
                    f.write(content)

    def _fix_base_c_header(self):
        base_c = self.work_dir / "common/fs/proc/base.c"
        if not base_c.exists():
            return
        with open(base_c, "r") as f:
            content = f.read()
        if "#include <linux/dma-buf.h>" not in content:
            content = content.replace("#include <linux/cpufreq_times.h>",
                                    "#include <linux/cpufreq_times.h>\n#include <linux/dma-buf.h>")
            with open(base_c, "w") as f:
                f.write(content)

    def configure_kernel(self):
        logger.info("=== 配置内核 ===")
        self._chdir(self.work_dir)
        config_file = self.work_dir / "common/arch/arm64/configs/gki_defconfig"
        if not config_file.exists():
            logger.warning(f"配置文件不存在: {config_file}")
            return

        with open(config_file, "a") as f:
            f.write(self.KERNEL_CONFIG_TEMPLATE)
            if self.config.kernel_version != "6.6":
                f.write("CONFIG_KSU_SUSFS_SUS_PATH=y\n")
            else:
                f.write("CONFIG_KSU_SUSFS_SUS_PATH=n\n")

        if self.config.use_zram:
            self._configure_zram()
            self._configure_bazel()

        if self.config.set_default_bbr:
            with open(config_file, "a") as f:
                f.write("CONFIG_DEFAULT_BBR=y\n")

        build_config = self.work_dir / "common/build.config.gki"
        if build_config.exists():
            with open(build_config, "r") as f:
                content = f.read()
            content = content.replace("check_defconfig", "")
            with open(build_config, "w") as f:
                f.write(content)

    def _configure_zram(self):
        config_file = self.work_dir / "common/arch/arm64/configs/gki_defconfig"
        with open(config_file, "r") as f:
            content = f.read()
        kv = self.config.kernel_version
        if kv == "5.10":
            with open(config_file, "a") as f:
                f.write(self.ZRAM_CONFIG_5_10)
        else:
            content = content.replace("CONFIG_ZRAM=m", "CONFIG_ZRAM=y")
            with open(config_file, "w") as f:
                f.write(content)
            with open(config_file, "a") as f:
                f.write("CONFIG_ZSMALLOC=y\n")
        with open(config_file, "a") as f:
            f.write(self.ZRAM_CONFIG_COMMON)

    def _configure_bazel(self):
        modules_bzl = self.work_dir / "common/modules.bzl"
        if modules_bzl.exists():
            with open(modules_bzl, "r") as f:
                content = f.read()
            modified = False
            for old in ['"drivers/block/zram/zram.ko",\n', '"drivers/block/zram/zram.ko",',
                       '"mm/zsmalloc.ko",\n', '"mm/zsmalloc.ko",']:
                if old in content:
                    content = content.replace(old, '')
                    modified = True
            if modified:
                with open(modules_bzl, "w") as f:
                    f.write(content)
        config_file = self.work_dir / "common/arch/arm64/configs/gki_defconfig"
        with open(config_file, "a") as f:
            f.write("CONFIG_MODULE_SIG_FORCE=n\n")

    def _pin_kernel_release(self, setlocalversion: Path):
        # 设备版本号里的 -00014-g<hash>-ab<build> 来自 Google 构建系统（完整 git 历史 + BUILD_NUMBER），
        # 浅克隆编不出来；让 setlocalversion 最后直接输出设备版本号在 x.y.z 之后的部分
        makefile = (self.work_dir / "common/Makefile").read_text()
        base = ".".join(re.search(rf"^{key}\s*=\s*(\d+)", makefile, re.M).group(1)
                        for key in ("VERSION", "PATCHLEVEL", "SUBLEVEL"))
        release = self.config.kernel_release
        if not release.startswith(base + "-"):
            raise RuntimeError(f"kernel_release {release} 和源码版本 {base} 不一致")
        setlocalversion.write_text(pin_setlocalversion(setlocalversion.read_text(), release[len(base):]))
        logger.info(f"内核版本号固定为 {release}")

    def configure_kernel_name(self):
        logger.info("=== 配置内核名称 ===")
        self._chdir(self.work_dir)
        MAX_CUSTOM_LEN = 48
        safe_custom_version = ""
        if self.config.custom_version:
            safe_custom_version = self.config.custom_version.rstrip('-')[:MAX_CUSTOM_LEN]

        setlocalversion = self.work_dir / "common/scripts/setlocalversion"
        if setlocalversion.exists():
            with open(setlocalversion, "r") as f:
                content = f.read()
            if safe_custom_version:
                lines = content.split('\n')
                for i, line in enumerate(lines):
                    if 'echo "$res"' in line and not line.strip().startswith('#'):
                        lines[i] = f'\techo "{safe_custom_version}$res"'
                        break
                with open(setlocalversion, "w") as f:
                    f.write('\n'.join(lines))
            if "-dirty" in content:
                content = content.replace("-dirty", "")
                with open(setlocalversion, "w") as f:
                    f.write(content)
            if self.config.kernel_release:
                self._pin_kernel_release(setlocalversion)

        import datetime
        current_time = self.config.kernel_build_time or datetime.datetime.utcnow().strftime("%a %b %d %H:%M:%S UTC %Y")
        logger.info(f"uname -v 编译时间{'固定' if self.config.kernel_build_time else ''}为 {current_time}")
        time_written = False
        mkcompile_h = self.work_dir / "common/scripts/mkcompile_h"
        if mkcompile_h.exists():
            with open(mkcompile_h, "r") as f:
                content = f.read()
            anchor = 'UTS_VERSION="$(echo $UTS_VERSION $CONFIG_FLAGS $TIMESTAMP | cut -b -$UTS_LEN)"'
            time_written |= anchor in content
            content = content.replace(anchor, f'UTS_VERSION="#1 SMP PREEMPT {current_time}"')
            with open(mkcompile_h, "w") as f:
                f.write(content)

        if self.config.kernel_version in ["6.1", "6.6"]:
            init_makefile = self.work_dir / "common/init/Makefile"
            if init_makefile.exists():
                with open(init_makefile, "r") as f:
                    content = f.read()
                anchor = '$(preempt-flag-y) "$(build-timestamp)"'
                time_written |= anchor in content
                content = content.replace(anchor, f'$(preempt-flag-y) "{current_time}"')
                with open(init_makefile, "w") as f:
                    f.write(content)
        # 要求固定编译时间却没找到写入位置时直接失败，免得编完才发现 uname -v 不对
        if self.config.kernel_build_time and not time_written:
            raise RuntimeError("找不到写入编译时间的位置(mkcompile_h / init/Makefile)，kernel_build_time 无法生效")

        if not (self.work_dir / "build/build.sh").exists():
            bazel_build = self.work_dir / "common/BUILD.bazel"
            if bazel_build.exists():
                with open(bazel_build, "r") as f:
                    content = f.read()
                lines = [l for l in content.split('\n') if '"protected_exports_list"' not in l or 'android/abi_gki_protected_exports_aarch64' not in l]
                with open(bazel_build, "w") as f:
                    f.write('\n'.join(lines))

            abi_path = self.work_dir / "common/android/abi_gki_protected_exports_aarch64"
            if abi_path.exists():
                import shutil
                try:
                    if abi_path.is_dir():
                        shutil.rmtree(abi_path)
                    else:
                        abi_path.unlink()
                except Exception:
                    pass

            stamp_bzl = self.work_dir / "build/kernel/kleaf/impl/stamp.bzl"
            if stamp_bzl.exists():
                with open(stamp_bzl, "r") as f:
                    content = f.read()
                content = content.replace("-maybe-dirty", "")
                with open(stamp_bzl, "w") as f:
                    f.write(content)

            if self.config.custom_version:
                config_file = self.work_dir / "common/arch/arm64/configs/gki_defconfig"
                if config_file.exists():
                    with open(config_file, "r") as f:
                        content = f.read()
                    content = re.sub(r'^CONFIG_LOCALVERSION=".*"$', f'CONFIG_LOCALVERSION="{self.config.custom_version}"', content, flags=re.MULTILINE)
                    with open(config_file, "w") as f:
                        f.write(content)
                else:
                    logger.warning(f"配置文件不存在，跳过 custom_version 设置: {config_file}")

    def show_kernel_config(self):
        logger.info("=== 显示内核配置列表 ===")
        self._chdir(self.work_dir)
        config_file = self.work_dir / "common/arch/arm64/configs/gki_defconfig"
        
        if not config_file.exists():
            logger.warning(f"配置文件不存在: {config_file}")
            return
        
        with open(config_file, "r") as f:
            lines = f.readlines()
        
        config_lines = [line.strip() for line in lines if line.strip().startswith("CONFIG_")]
        
        key_configs = {
            "CONFIG_KSU": "KernelSU",
            "CONFIG_KPM": "KPM",
            "CONFIG_KSU_SUSFS": "SUSFS",
            "CONFIG_BBG": "Baseband-guard",
            "CONFIG_BBR": "BBR",
            "CONFIG_ZRAM": "ZRAM",
        }
        
        logger.info("关键配置状态:")
        for prefix, name in key_configs.items():
            found = [c for c in config_lines if c.startswith(prefix)]
            if found:
                status = "已启用"
            else:
                status = "未配置"
            logger.info(f"  [{status}] {name}")
            if found:
                for f in sorted(found):
                    logger.info(f"      -> {f}")
        
        # 显示 ZRAM 相关配置
        if self.config.use_zram:
            zram_configs = [c for c in config_lines if any(x in c for x in ["ZRAM", "ZSMALLOC", "LZ4", "LZ4KD", "CRYPTO_LZ4", "MODULE_SIG"])]
            if zram_configs:
                logger.info("ZRAM 相关配置:")
                for zc in sorted(zram_configs):
                    logger.info(f"  -> {zc}")
        
        logger.info("-" * 60)

    def build_kernel(self) -> bool:
        logger.info("=== 开始编译内核 ===")
        self._chdir(self.work_dir)

        build_config = self.work_dir / "common/build.config.gki.aarch64"
        if build_config.exists():
            with open(build_config, "r") as f:
                content = f.read()
            content = content.replace("BUILD_SYSTEM_DLKM=1", "BUILD_SYSTEM_DLKM=0")
            lines = [l for l in content.split('\n') if 'MODULES_ORDER=android/gki_aarch64_modules' not in l and 'KMI_SYMBOL_LIST_STRICT_MODE' not in l]
            with open(build_config, "w") as f:
                f.write('\n'.join(lines))

        try:
            if (self.work_dir / "build/build.sh").exists():
                logger.info("使用旧版构建方式...")
                result = self._run_cmd("LTO=thin BUILD_CONFIG=common/build.config.gki.aarch64 build/build.sh CC=\"/usr/bin/ccache clang\"", check=False)
            else:
                logger.info("使用 Bazel 构建方式...")
                result = self._run_cmd("tools/bazel build --disk_cache=/home/runner/.cache/bazel --config=fast --lto=thin //common:kernel_aarch64_dist", check=False)

            if result.returncode == 0:
                logger.info("=== 内核编译成功 ===")
                return True
            logger.error(f"内核编译失败: {result.stderr if result.stderr else 'Unknown error'}")
            return False
        except Exception as e:
            logger.error(f"编译过程出错: {e}")
            return False

    def _needs_kpm(self) -> bool:
        # 6.6 不注入 kpimg（同上游）：SukiSU 作者说明 6.6 暂不支持 KPM（有兼容性问题），
        # 2026-11 在 gold 6.6.58 上实测注入后卡在开机画面
        return self.config.use_kpm and self.config.kernel_version != "6.6"

    def prepare_kpm_tools(self):
        """编译前就备好 kptools / kpimg：要下载且下载失败时立刻结束，不白编十几分钟。"""
        if self._needs_kpm() and self.kpm_tools is None:
            # 有令牌就带上（匿名访问 API 每小时只有 60 次）；工作流默认不给这一步令牌，通常为空
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            self.kpm_tools = ensure_kpm_tools(self.workspace / "kpm-tools", token=token)

    def patch_kpm_image(self):
        if not self._needs_kpm():
            return
        logger.info("=== 修补 Image 文件 (KPM) ===")
        self._chdir(self.work_dir)

        if self.config.android_version in ["android12", "android13"]:
            image_dir = self.work_dir / f"out/{self.config.android_version}-{self.config.kernel_version}/dist"
        else:
            image_dir = self.work_dir / "bazel-bin/common/kernel_aarch64"

        if not (image_dir / "Image").exists():
            # 以前这里静默跳过，编出来的包没有 KPM 却照样产出
            raise RuntimeError(f"找不到要注入 KPM 的 Image: {image_dir / 'Image'}")
        self._chdir(image_dir)
        # kptools 显式指定 kpimg 修补当前目录的 Image，输出 oImage。
        # 注入空 kpimg 的镜像刷入后开机即死，因此检查 oImage 里确实带有 KernelPatch。
        # superkey 每次构建随机生成且不写日志：公开仓库的日志里不能留下固定口令
        self.prepare_kpm_tools()
        # 复制一份再加执行权限：仓库里的文件在 Windows 上提交时不一定带 x 位
        shutil.copyfile(self.kpm_tools["kptools"], image_dir / "kptools")
        os.chmod(image_dir / "kptools", 0o755)
        skey = secrets.token_hex(16)
        subprocess.run(["./kptools", "-p", "-i", "Image", "-k", str(self.kpm_tools["kpimg"]),
                        "-s", skey, "-o", "oImage"], cwd=image_dir, check=False)
        patched = image_dir / "oImage"
        if not patched.exists() or b"KernelPatch" not in patched.read_bytes():
            raise RuntimeError("KPM 修补后的 Image 中没有 KernelPatch，kpimg 未注入")
        self._run_cmd("mv oImage Image")

    def prepare_boot_images(self) -> list:
        logger.info("=== 准备启动镜像 ===")
        self._chdir(self.work_dir)
        bootimgs_dir = self.work_dir / "bootimgs"
        bootimgs_dir.mkdir(exist_ok=True)
        artifacts = []

        if self.config.android_version in ["android12", "android13"]:
            image_source = self.work_dir / f"out/{self.config.android_version}-{self.config.kernel_version}/dist"
        else:
            image_source = self.work_dir / "bazel-bin/common/kernel_aarch64"

        for image_name in ["Image", "Image.lz4"]:
            src = image_source / image_name
            if src.exists():
                self._run_cmd(f"cp {src} {bootimgs_dir}/ && cp {src} {self.work_dir}/", check=False)

        if (self.work_dir / "Image").exists():
            self._run_cmd("gzip -n -k -f -9 Image", check=False)

        if self.config.android_version == "android12":
            self._prepare_android12_boot_images(bootimgs_dir, artifacts)
        else:
            self._prepare_boot_images_generic(bootimgs_dir, artifacts)
        return artifacts

    def _prepare_android12_boot_images(self, bootimgs_dir: Path, artifacts: list):
        self._chdir(bootimgs_dir)
        gki_url = f"https://dl.google.com/android/gki/gki-certified-boot-android12-5.10-{self.config.os_patch_level}_{self.config.revision}.zip"
        fallback_url = "https://dl.google.com/android/gki/gki-certified-boot-android12-5.10-2023-01_r1.zip"
        result = subprocess.run(f"curl -sL -w '%{{http_code}}' {gki_url} -o /dev/null", shell=True, capture_output=True, text=True)
        url = gki_url if "200" in result.stdout else fallback_url
        self._run_cmd(f"curl -Lo gki-kernel.zip {url} && unzip -o gki-kernel.zip && rm gki-kernel.zip", check=False)
        boot_img_path = bootimgs_dir / "boot-5.10.img"
        if boot_img_path.exists():
            self._run_cmd(f"$UNPACK_BOOTIMG --boot_img={boot_img_path}", check=False)
        self._create_boot_image_variants(bootimgs_dir, artifacts, has_ramdisk=True)

    def _prepare_boot_images_generic(self, bootimgs_dir: Path, artifacts: list):
        self._chdir(bootimgs_dir)
        self._create_boot_image_variants(bootimgs_dir, artifacts, has_ramdisk=False)

    def _create_boot_image_variants(self, bootimgs_dir: Path, artifacts: list, has_ramdisk: bool = False):
        self._chdir(bootimgs_dir)
        if (bootimgs_dir / "Image").exists():
            self._run_cmd("gzip -n -k -f -9 Image", check=False)

        for kernel_file, output_file in [("Image", "boot.img"), ("Image.gz", "boot-gz.img"), ("Image.lz4", "boot-lz4.img")]:
            kernel_path = bootimgs_dir / kernel_file
            if not kernel_path.exists():
                continue
            cmd = f"$MKBOOTIMG --header_version 4 --kernel {kernel_file} --output {output_file}"
            if has_ramdisk:
                cmd += f" --ramdisk out/ramdisk --os_version 12.0.0 --os_patch_level {self.config.os_patch_level}"
            self._run_cmd(cmd, check=False)
            self._run_cmd(f"$AVBTOOL add_hash_footer --partition_name boot --partition_size $((64 * 1024 * 1024)) --image {output_file} --algorithm SHA256_RSA2048 --key $BOOT_SIGN_KEY_PATH", check=False)
            dest = self.work_dir / f"{self.config.android_version}-{self.config.kernel_version}.{self.config.sub_level}-{self.config.os_patch_level}-{output_file}"
            self._run_cmd(f"cp {output_file} {dest}", check=False)
            artifacts.append(str(dest))

    def create_anykernel_zips(self) -> list:
        logger.info("=== 创建 AnyKernel3 ZIP 文件 ===")
        self._chdir(self.work_dir)
        artifacts = []
        ak3_dir = self.anykernel_dir

        for suffix in ["", "-lz4", "-gz"]:
            image_file = f"Image{suffix}"
            image_path = self.work_dir / image_file
            if not image_path.exists():
                continue
            zip_name = f"{self.config.android_version}-{self.config.kernel_version}.{self.config.sub_level}-{self.config.os_patch_level}-AnyKernel3{suffix}.zip"
            self._run_cmd(f"cp {image_path} {ak3_dir}/", check=False)
            self._chdir(ak3_dir)
            self._run_cmd(f"zip -r ../{zip_name} ./*", check=False)
            self._run_cmd(f"rm {ak3_dir}/{image_file}", check=False)
            artifacts.append(str(self.work_dir / zip_name))
            self._chdir(self.work_dir)
        return artifacts

    def build(self) -> BuildResult:
        import time
        start_time = time.time()
        logger.info("=" * 50)
        logger.info(f"开始 GKI Kernel 构建 - {self.config.config_name}")
        logger.info("=" * 50)

        try:
            self.prepare_kpm_tools()
            self.clone_repositories()
            self.clone_toolchain()
            self.setup_repo_tool()
            self.init_and_sync_kernel()
            self.add_kernel_supatch()
            self.add_kernelsu()
            self.add_bbg()
            self.apply_susfs_patches()
            self.apply_sukisu_patches()
            self.apply_zram_patches()
            self.apply_task_mmu_fixes()
            self.configure_kernel()
            self.configure_kernel_name()
            self.show_kernel_config()

            if not self.build_kernel():
                return BuildResult(success=False, config=self.config, message="内核编译失败", build_time=time.time() - start_time)

            self.patch_kpm_image()
            artifacts = []
            artifacts.extend(self.prepare_boot_images())
            artifacts.extend(self.create_anykernel_zips())

            build_time = time.time() - start_time
            logger.info(f"构建成功! 耗时: {build_time:.2f} 秒, 生成 {len(artifacts)} 个产物")
            return BuildResult(success=True, config=self.config, message="构建成功", artifacts=artifacts, build_time=build_time)
        except Exception as e:
            logger.error(f"构建过程出错: {e}")
            return BuildResult(success=False, config=self.config, message=str(e), build_time=time.time() - start_time)
