# KPM 修补工具（KernelPatch 0.14.0）

编译时直接用这里的文件，不联网下载：上游 release 直链曾整段时间返回 504，
编完十几分钟的内核卡在打 KPM 补丁这一步。

| 文件 | 来源（SukiSU-Ultra/SukiSU_KernelPatch_patch release 0.14.0） | sha256 |
|------|------|------|
| `kptools` | `kptools-linux` | `a6b912ca964d35427d7fbcd87273abac604970e9746fa0613362be971f07259d` |
| `kpimg` | `kpimg`（KPM ABI v2） | `ab020f31ca1c058603917e46d8a6691fbce0dd5cdc135a9cd8dc780e89472716` |

sha256 与 GitHub release 公布的 digest 一致，也写在 `scripts/config.py` 的 `KPM_ASSETS` 里，
`scripts/kpm_tools.py` 使用前会再核对一次；对不上时改为下载（先走 GitHub API，再走 release 直链）。

源码（GPL-3.0）：https://github.com/SukiSU-Ultra/SukiSU_KernelPatch_patch

换版本：改 `config.py` 的 `KPM_PATCH_TAG` 和 `KPM_ASSETS`，
用 `python3 scripts/kpm_tools.py kpm/<新版本>` 下载到新目录后一起提交。
