# 发布说明

源码运行目录是 `skills/buct-pan/`，可直接从 GitHub 安装。该目录中的 VERSION 是唯一版本来源；标签、发布元数据、安装后的 `--version` 与产品页必须一致。

## 本地准备

更新技能和客户端，按改动运行有意义的检查；修改 `skills/buct-pan/VERSION` 并在 CHANGELOG.md 写明同一版本和日期。

```powershell
python -B -m unittest discover -s tests -p 'test_*.py'
git diff --check
python -B scripts/build_release.py --tag v1.0.3
```

构建器使用明确文件清单，拒绝缺失资源、错误版本及指向包外或不存在文件的本地引用。输出为 dist/buct-pan.zip、SHA256SUMS.txt、release.json、release-notes.md 和预览站点。

测试覆盖原协议、恢复、并发、包边界及解压后在仓库之外运行。认证依赖固定在 requirements-auth.txt；文件与 API 操作保持标准库实现。真实功能或性能验证只使用唯一自建资源，核验完整内容后软删除并检查，不改动用户原始数据。

## 标签与官方资产

推送经检查的源码和匹配版本的标签。工作流在 Windows/Linux 的 Python 3.11/3.13 上完成全部检查，只有标签检查成功才发布官方资产；带预发布后缀的版本不设为 latest。

安装或同步页面前，从对应 GitHub Release 获取真实资产，并核对：

- release.json 的 version/tag 与目标版本、标签相同。
- ZIP 的实际字节数及 SHA-256 与元数据和 SHA256SUMS.txt 相同。
- ZIP 中只有运行清单，源文件内容与对应标签一致。
- 解压后的 `pan.py --version`、`api-catalog` 及客户端导入可在仓库之外运行。

不使用仅本地构建的 ZIP 代替尚未验证的官方资产。更新已有安装时，仅移除明确属于旧官方包的废弃文件，保留用户修改或自行增加的内容。

## H5 发布

使用已验证官方资产同步到独立的 vg188/h5-release 仓库，仅提交 buct-pan/ 产品目录：

```powershell
python -B scripts/sync_h5.py --h5-root 'E:\codex\h5-release' --release-dir 'dist\official-v1.0.3'
```

跟进该确切提交的 Cloudflare Pages 检查。生产环境再核对页面版本、导航、release.json、下载 ZIP、SHA-256 和静态资源；成功后报告版本、测试结果及实际下载来源。
