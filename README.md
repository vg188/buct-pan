# 北化云盘 Skill

让 agent 管理北京化工大学网盘中的个人与群组文件：查找资料、上传下载文件或目录、恢复中断传输、核验内容、分享、处理版本和回收站。

- 产品页：<https://h.yourba.top/buct-pan/>
- 官方下载与更新：<https://github.com/vg188/buct-pan/releases>
- Skill 入口：[skills/buct-pan/SKILL.md](skills/buct-pan/SKILL.md)

项目由个人维护；学校网盘服务由学校提供。业务接口需要校园网或学校 VPN。

## 安装

在 Codex 中发送：

```text
从 GitHub 仓库 vg188/buct-pan 安装 skills/buct-pan，并告诉我如何调用 $buct-pan。
```

也可以下载官方 `buct-pan.zip`，核对同一发布中的 `SHA256SUMS.txt` 和 `release.json`，将完整的 `buct-pan` 文件夹放到 `$CODEX_HOME/skills`；未设置时，Windows 默认是 `%USERPROFILE%\.codex\skills`。GitHub 目录安装和 ZIP 安装都包含独立版本文件及全部运行资源。

文件与 API 操作使用 Python 3.11 及以上的标准库。浏览器认证另需本机 Edge/Chrome 和已验证的 Playwright；从技能目录安装可选认证依赖：

```powershell
python -m pip install -r requirements-auth.txt
python -B scripts/pan.py --version
python -B scripts/pan.py doctor
```

已有本机浏览器无需另下载 Chromium。安装后可在下一轮对话使用 `$buct-pan`。版本、帮助和接口清单可离线读取。

## 使用

```text
用 $buct-pan 列出我的学校网盘文件。
用 $buct-pan 在 /资料 中查找实验报告。
用 $buct-pan 把这个实验目录上传到项目资料群组的 /资料/实验目录。
用 $buct-pan 恢复刚才中断的传输，并核验结果。
```

认证缺失或过期时，脚本打开可见的学校页面，由用户完成认证，再验证会话并继续。账号、密码、验证码和 token 不需要发到聊天。Windows 会话缓存由当前用户的 DPAPI 保护，浏览器使用专用 profile；其他平台的边界见 [认证说明](skills/buct-pan/references/auth.md)。

从仓库根目录直接调用客户端：

```powershell
python -B skills/buct-pan/scripts/pan.py --version
python -B skills/buct-pan/scripts/pan.py groups --all
python -B skills/buct-pan/scripts/pan.py --group '项目资料' space
python -B skills/buct-pan/scripts/pan.py upload 'E:\work\实验目录' '/资料/实验目录'
python -B skills/buct-pan/scripts/pan.py download '/资料/实验目录' --output 'E:\work\下载目录'
python -B skills/buct-pan/scripts/pan.py transfers
python -B skills/buct-pan/scripts/pan.py resume TASK_ID
python -B skills/buct-pan/scripts/pan.py verify '/资料/数据.zip' --source 'E:\work\数据.zip'
```

默认个人空间。群组用全局 `--group` 从已加入群组中精确选择；目录可见不代表有写权限。列表用 `--all` 获取完整分页，容量以目标空间的实时结果为准；已加入群组实测约 2T，由成员共用。

上传和下载保留目录结构、空目录与零字节文件，自动保存确认进度。中断后重跑原命令或 `resume TASK_ID`，无需提供上传 ID 或 offset。上传默认创建父目录，两者保护同名目标；明确需要覆盖才加 `--overwrite`。结果不确定时只读核对，内容与版本不一致会停止。

## 能力与边界

| 任务 | 用法与说明 |
|---|---|
| 查找、筛选、权限 | `ls/files/search/find/meta`，索引延迟后在指定目录核实 |
| 文件与目录传输 | `upload/download/download-id`，自动策略、版本固定、恢复及内容核验 |
| 空间与群组 | `space/groups`、全局 `--group`，按当前账号权限操作 |
| 路径、复制、版本 | `mkdir/mv/cp/versions/rollback`，支持复制到可写群组 |
| 分享与匿名读取 | `share/unshare/share-*`，有效期核验和独立分享凭据 |
| 回收站 | `rm/trash/restore`，永久删除只按明确要求的条目执行 |
| 增强功能 | 评论、标签、文件发布状态、预览和多文件打包 |

常用参数见 [命令速查](skills/buct-pan/references/commands.md)，特殊协议见 [API 说明](skills/buct-pan/references/api.md)。完整网页 SDK 清单含 167 个定义，逐项标注 available/conditional/unavailable/restricted/stub；源码中存在不等于当前账号可用。未验证的密码、SSO、成员管理和整空间写接口不会作为自动后备。

业务 stdout 为最终 JSON，进度写到 stderr；`--quiet` 可隐藏进度。`--help/--version` 输出文本。传输只有完成实际校验才报告成功：有效服务端 MD5 与源比较，存储定位符则固定版本全量回读。未知源摘要的下载只报告实际摘要、大小与版本。

## 大包性能

默认按大小分别选择上传与读取并发：128 MiB 上传 16 路、256 MiB 起 64 路、2 GiB 起 128 路，高并发使用 2 MiB 原始块；失败范围在同一个有界线程池中细分恢复，并复用有界数量的健康连接，完整读取自动最多 8 路。显式参数与已有恢复记录优先。

2026-12-13 的 v0.5 传输实现，在校园网和学校域名 DIRECT 条件下，同一 2 GiB 有效 ZIP 的自动上传约 80.8 秒，包含约 45.8 秒发送及提交和 30.9 秒完整回读；完整下载约 27.4 秒。所有成功样本的 MD5/SHA-256 一致。正式版保留该传输策略。

无线速率、服务端负载、内容与尾部恢复会影响结果；这些是实测工作点，不能当作全校或服务端硬上限。自动参数、恢复状态和核验含义见 [传输说明](skills/buct-pan/references/transfers.md)，证据范围见 [验证说明](skills/buct-pan/references/live-check.md)。

## 开发与发布

`skills/buct-pan/` 是可独立安装的运行目录；`tests/` 保存隔离测试，`scripts/` 构建正式包及同步 H5，`site/` 保存产品页源码。版本只维护在 `skills/buct-pan/VERSION`，发布记录在 `CHANGELOG.md`。

```powershell
python -B -m unittest discover -s tests -p 'test_*.py'
python -B scripts/build_release.py --tag v1.0.3
```

发布流程、官方资产校验和部署核对见 [发布说明](docs/RELEASING.md)。GitHub Actions 在 Windows/Linux 的 Python 3.11/3.13 上验证客户端、恢复、并发及解压运行；标签全部通过后才发布 ZIP、摘要及元数据。H5 使用实际官方资产，并核对对应提交的部署和下载摘要。

历史验证与测速保留在 [验证历史](docs/validation-history.md)。认证缓存、浏览器 profile、真实测试数据和开发测试不会进入正式运行包。
