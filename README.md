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

上传和下载默认保护同名目标；明确要覆盖时使用 `--overwrite`。写请求超时的结果可能不确定，脚本会停止自动重试。功能与实测范围见 [API 说明](skills/buct-pan/references/api.md) 和 [验证记录](skills/buct-pan/references/live-check.md)。

## 群组文件与约 2T 空间

群组空间与个人空间使用不同 root ID。先用 `groups --all` 查已加入群组，再用 `--group '完整群组名'` 选择目标；脚本精确匹配名称、群组 ID 或 root ID，遇到同名群组会要求明确选择。实际容量用该群组的 `space` 查询，约 2T 的配额由成员共享。

```powershell
python -B skills/buct-pan/scripts/pan.py --group '项目资料' space
python -B skills/buct-pan/scripts/pan.py --group '项目资料' upload 'E:\work\实验数据.zip' '/共享资料/实验数据.zip' --parents
python -B skills/buct-pan/scripts/pan.py --group '项目资料' download '/共享资料/实验数据.zip' --output 'E:\work\实验数据.zip'
python -B skills/buct-pan/scripts/pan.py --group '项目资料' find '实验数据' --path '/共享资料'
```

将示例群组名称替换为实际名称。目录、分享、回收站和历史版本命令同样可以使用 `--group`；也可通过 `--root-id` 显式选择，两种参数互斥。下载、上传、覆盖和删除各自需要对应权限，加入群组不等于拥有全部文件的写权限。

## 开发与发布

仓库中的 `skills/buct-pan/` 是 skill 源码，`site/` 是产品页源码；安装目录和 H5 仓库由这些源码同步。后续更新在本仓库进行。

```powershell
python -m pip install playwright
python -B skills/buct-pan/scripts/test_pan.py
python -B scripts/test_release.py
python -B scripts/build_release.py
```

构建生成 `dist/buct-pan.zip`、`dist/SHA256SUMS.txt`、`dist/release.json`、当前版本的发布说明和可独立预览的 `dist/site/`。发布包仅包含 skill 必需文件，排除本机会话、浏览器 profile 与构建缓存。

发布新版本：

1. 修改源码，更新 `VERSION` 和 `CHANGELOG.md`。
2. 运行上述本地检查，提交到 `main`。
3. 创建与 `VERSION` 相同的标签，如 `v0.1.1`，推送标签。GitHub Actions 在 Windows / Linux 上检查后，自动建立 GitHub Release 并上传 ZIP、校验文件和版本元数据。

```powershell
git push origin main
git tag -a v0.1.1 -m 'Release v0.1.1'
git push origin v0.1.1
```

产品页的主下载入口始终指向 GitHub 最新发布。更新 H5 镜像时，在 Actions 发布成功后下载该版本的实际资产，再同步并提交 `vg188/h5-release`：

```powershell
gh release download v0.1.1 --repo vg188/buct-pan --dir dist --clobber --pattern buct-pan.zip --pattern release.json --pattern SHA256SUMS.txt
python -B scripts/sync_h5.py --h5-root E:\codex\h5-release
```

同步脚本会核对包的 SHA-256，只更新 H5 仓库的 `/buct-pan/`。首次上架还需在 H5 根导航增加入口；本产品已经配置该入口。产品页展示镜像的具体版本，不将旧镜像标为最新。

## 验证

客户端测试覆盖认证拒绝后的有限重试、账号变化停止、token 遮蔽与缓存、浏览器认证后导航、分页、分块上传、下载保护、分享有效期和打包路径。发布测试检查包文件范围、元数据校验与静态页面生成。CI 使用测试账号数据，不连接学校账号或执行学校网盘写操作。
