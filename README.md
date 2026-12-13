# 北化云盘 Skill

让 agent 使用北京化工大学内部网盘：查找资料、传输文件、管理约 2T 的群组空间、分享和回收站。需要登录时，打开学校页面由你完成认证，再由本机脚本读取会话。

- 产品页：<https://h.yourba.top/buct-pan/>
- 发布与更新：<https://github.com/vg188/buct-pan/releases>
- Skill 入口：[skills/buct-pan/SKILL.md](skills/buct-pan/SKILL.md)

本项目由个人维护，学校网盘服务由学校提供。网盘接口需要校园网或学校 VPN。

## 安装

在 Codex 中发送：

```text
请从 GitHub 仓库 vg188/buct-pan 安装 skills/buct-pan 这个 skill，并告诉我如何调用 $buct-pan。
```

也可以下载最新发布的 `buct-pan.zip`，解压后将整个 `buct-pan` 文件夹放入 `$CODEX_HOME/skills`；未设置 `CODEX_HOME` 时，Windows 的默认位置是 `%USERPROFILE%\.codex\skills`。包里包含 `SKILL.md`、脚本、接口说明与验证记录。

Python 3.11 及以上；浏览器认证需要 Python Playwright 与本机 Edge/Chrome：

```powershell
python -m pip install playwright
```

已有本机浏览器时，无需另下载 Playwright Chromium。安装完成后，下一轮对话可以使用 `$buct-pan`。

## 使用

```text
用 $buct-pan 列出我学校网盘的全部文件。
用 $buct-pan 查找“实验报告”，范围是我的 /资料 目录。
用 $buct-pan 把这个文件上传到 /资料/实验报告.pdf，需要登录时让我在浏览器里认证。
```

直接调用客户端时，将脚本路径换成安装位置；以下命令从仓库根目录执行：

```powershell
python -B skills/buct-pan/scripts/pan.py auth
python -B skills/buct-pan/scripts/pan.py ls / --all
python -B skills/buct-pan/scripts/pan.py groups --all
python -B skills/buct-pan/scripts/pan.py --group '项目资料' space
python -B skills/buct-pan/scripts/pan.py --group '项目资料' ls / --all
python -B skills/buct-pan/scripts/pan.py --help
```

token 不通过命令参数传入，不打包到发布文件。Windows 缓存位于 `%LOCALAPPDATA%\Codex\buct-pan`，由当前用户的 DPAPI 加密；专用浏览器使用同目录下的独立 profile。认证缺失或过期会打开浏览器等待用户完成学校认证。详情见 [认证说明](skills/buct-pan/references/auth.md)。

上传和下载支持文件及整个目录，保留相对路径、空目录和零字节文件。**大包按文件大小分别选择上传和读取并发**：上传 1 GiB 起使用 64 路、2 GiB 起 128 路，高并发自动使用 2 MiB 分块；下载和上传后的完整读取核验自动使用最多 8 路。已完整消费的网络连接和严格验证的 TLS context 会复用。上传默认创建父目录，自动选择 multipart 或分块、处理有限重试与范围细分、核验完整性；下载固定文件 ID 和版本、保存确认进度并原子发布。两者默认保护同名目标，明确要覆盖时使用 `--overwrite`。

中断后重跑原命令即可继续，无需提供 upload ID 或 offset。任务按账号隔离并保存在本机；`transfers/transfer/resume/cancel` 用于查看、恢复和取消，已完成的文件与已确认的上传范围会复用。提交响应丢失时只读验证，不盲目重发。进度包含速度和预计剩余时间，写到 stderr，stdout 保持最终 JSON。

```powershell
python -B skills/buct-pan/scripts/pan.py upload 'E:\work\实验目录' '/资料/实验目录'
python -B skills/buct-pan/scripts/pan.py download '/资料/实验目录' --output 'E:\work\下载目录'
python -B skills/buct-pan/scripts/pan.py transfers
python -B skills/buct-pan/scripts/pan.py resume TASK_ID
python -B skills/buct-pan/scripts/pan.py resume TASK_ID --workers 1
python -B skills/buct-pan/scripts/pan.py verify '/资料/数据.zip' --source 'E:\work\数据.zip'
python -B skills/buct-pan/scripts/pan.py doctor --online
```

`upload/download/download-id/verify` 和 `resume` 可用 `--workers 1–128` 调整并发；`1` 为顺序传输。默认设置即可用于 1–2 GiB 及更大文件，实际提速受校园网/VPN与服务端带宽限制。普通请求等待默认 60 秒，传输等待默认 300 秒，可用全局 `--timeout/--transfer-timeout` 调整。服务器只返回存储定位符时，上传完整读取已提交版本核验 MD5/SHA-256；未知原始摘要的下载如实报告大小、版本和实际摘要。策略与恢复边界见 [传输说明](skills/buct-pan/references/transfers.md)，端点与实测记录见 [API 说明](skills/buct-pan/references/api.md) 和 [验证记录](skills/buct-pan/references/live-check.md)。

## 群组文件与约 2T 空间

群组空间与个人空间使用不同 root ID。先用 `groups --all` 查已加入群组，再用 `--group '完整群组名'` 选择目标；脚本精确匹配名称、群组 ID 或 root ID，遇到同名群组会要求明确选择。实际容量用该群组的 `space` 查询，约 2T 的配额由成员共享。

```powershell
python -B skills/buct-pan/scripts/pan.py --group '项目资料' space
python -B skills/buct-pan/scripts/pan.py --group '项目资料' upload 'E:\work\实验数据.zip' '/共享资料/实验数据.zip' --parents
python -B skills/buct-pan/scripts/pan.py --group '项目资料' download '/共享资料/实验数据.zip' --output 'E:\work\实验数据.zip'
python -B skills/buct-pan/scripts/pan.py --group '项目资料' find '实验数据' --path '/共享资料'
python -B skills/buct-pan/scripts/pan.py cp '/资料/报告.pdf' '/共享资料/报告.pdf' --to-group '项目资料'
```

将示例群组名称替换为实际名称。目录、分享、回收站和历史版本命令同样可以使用 `--group`；也可通过 `--root-id` 显式选择，两种参数互斥。下载、上传、覆盖和删除各自需要对应权限，加入群组不等于拥有全部文件的写权限。

## 接口覆盖与增强命令

当前网页 SDK 的 167 个定义全部收录，119 个有真实请求证据：80 可用，11 具有输入/格式/资源条件，27 样本未通过。其余认证或管理写操作及 4 个空实现标明边界。用无需账号的 `api-catalog` 查询，不能把源码里存在误当成当前账号可用。

```powershell
python -B skills/buct-pan/scripts/pan.py api-catalog
python -B skills/buct-pan/scripts/pan.py api-catalog --category share --all
python -B skills/buct-pan/scripts/pan.py files '/资料' --suffix pdf --tag '实验' --all
python -B skills/buct-pan/scripts/pan.py search '实验数据' --path '/资料' --full-text --all
python -B skills/buct-pan/scripts/pan.py stats --kind summary
python -B skills/buct-pan/scripts/pan.py share '/资料/报告.pdf' --ttl-seconds 86400
python -B skills/buct-pan/scripts/pan.py share-download SHARE_ID --output 'E:\work\报告.pdf' --password-stdin
```

分享使用实际生效的 `timeout=Ns` 并核验到期时间；旧 `expires_at_millis` 在当前部署会被忽略。匿名分享命令使用独立分享凭据，只有转存需要账号。跨空间复制、评论增删、标签、版本恢复和目录权限读取的完整用法见 skill；权限修改和群组创建等未通过功能不会被承诺为可用。

## 开发与发布

仓库中的 `skills/buct-pan/` 是 skill 源码，`site/` 是产品页源码；安装目录和 H5 仓库由这些源码同步。后续更新在本仓库进行。

```powershell
python -m pip install playwright
python -B skills/buct-pan/scripts/test_pan.py
python -B skills/buct-pan/scripts/test_transfers.py
python -B skills/buct-pan/scripts/test_acceleration.py
python -B scripts/test_release.py
python -B scripts/build_release.py
```

构建生成 `dist/buct-pan.zip`、`dist/SHA256SUMS.txt`、`dist/release.json`、当前版本的发布说明和可独立预览的 `dist/site/`。发布包仅包含 skill 必需文件，排除本机会话、浏览器 profile 与构建缓存。

发布新版本：

1. 修改源码，更新 `VERSION` 和 `CHANGELOG.md`。
2. 运行上述本地检查，提交到 `main`。
3. 创建与 `VERSION` 相同的标签，如下一版 `v0.5.1`，推送标签。GitHub Actions 在 Windows / Linux 上检查后，自动建立 GitHub Release 并上传 ZIP、校验文件和版本元数据。

```powershell
git push origin main
git tag -a v0.5.1 -m 'Release v0.5.1'
git push origin v0.5.1
```

产品页的主下载入口始终指向 GitHub 最新发布。更新 H5 镜像时，在 Actions 发布成功后下载该版本的实际资产，再同步并提交 `vg188/h5-release`：

```powershell
gh release download v0.5.1 --repo vg188/buct-pan --dir dist --clobber --pattern buct-pan.zip --pattern release.json --pattern SHA256SUMS.txt
python -B scripts/sync_h5.py --h5-root E:\codex\h5-release
```

同步脚本会核对包的 SHA-256，只更新 H5 仓库的 `/buct-pan/`。首次上架还需在 H5 根导航增加入口；本产品已经配置该入口。产品页展示镜像的具体版本，不将旧镜像标为最新。

## 验证

87 项客户端测试、56 项传输测试、42 项并发与连接测试和 9 项发布测试检查认证、协议、持久恢复、乱序范围、目录、版本、取消、降速、同名保护、完整性与发布包边界。真实 55 MiB ZIP 的进程退出恢复、完整 MD5/SHA-256、目录和旧版本 CLI 检查均已通过；此前约 1.71 GiB 原归档的完整校验记录也保留。CI 使用隔离 fixture 数据与本地 HTTP 服务，不连接学校账号或执行网盘写操作。

本轮 1 GiB ZIP 测试包的真实网盘对照：上传含校验从 942.42 秒降到 253.42 秒，下载从 46.80 秒降到 19.71 秒，完整 MD5/SHA-256 一致。128 MiB ZIP 的上传和下载进程退出恢复也通过。约 3.7× / 2.4× 是本次环境的实测结果，实际速度取决于网络和服务端；完整记录见 [验证记录](skills/buct-pan/references/live-check.md)。
