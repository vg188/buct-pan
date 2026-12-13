# 命令速查

以下命令从技能目录运行。其他目录使用 `scripts/pan.py` 的绝对路径；全局选项放在命令前。具体参数以 `python -B scripts/pan.py COMMAND --help` 为准。

## 环境与空间

```powershell
python -B scripts/pan.py --version
python -B scripts/pan.py doctor
python -B scripts/pan.py doctor --online
python -B scripts/pan.py auth
python -B scripts/pan.py auth --status
python -B scripts/pan.py groups --all
python -B scripts/pan.py --group '项目资料' space --real-time
```

`--version`、命令帮助和 `api-catalog` 不读取账号。`doctor` 检查本机环境、缓存和已有本机调试连接；`--online` 另检查学校接口，但不打开登录窗口。`auth --status` 实际验证缓存，未认证返回非零。`auth --clear-cache` 只清客户端缓存，保留浏览器及服务器会话。

默认个人空间；`--group` 精确选择已加入群组，与 `--root-id` 互斥。群组共享容量以 `space` 为准。`--no-browser` 适合已有会话的无人值守任务，会话无效时返回认证错误。`--quiet` 隐藏进度，stdout 仍是最终 JSON。

## 查找与元数据

```powershell
python -B scripts/pan.py ls '/资料' --all
python -B scripts/pan.py meta '/资料/报告.pdf'
python -B scripts/pan.py files '/资料' --suffix pdf --suffix docx --all
python -B scripts/pan.py search '实验报告' --path '/资料' --full-text --all
python -B scripts/pan.py find '实验报告' --path '/资料' --max-folders 100
python -B scripts/pan.py permissions '/资料'
```

`ls/files/search` 使用 offset/limit 分页，完整结果用 `--all`。索引有延迟，空搜索不能证明文件不存在。`find` 只在给定目录内遍历，`truncated=true` 表示未搜完。`permissions` 返回目录树；文件当前账号权限用 `meta` 的 readable/insertable/writable/deletable。

## 文件、目录与恢复

```powershell
python -B scripts/pan.py upload 'E:\work\报告.pdf' '/资料/报告.pdf'
python -B scripts/pan.py upload 'E:\work\实验目录' '/资料/实验目录'
python -B scripts/pan.py download '/资料/实验目录' --output 'E:\work\下载目录'
python -B scripts/pan.py download-id META_ID --output 'E:\work\报告.pdf'
python -B scripts/pan.py transfers
python -B scripts/pan.py transfer TASK_ID
python -B scripts/pan.py cancel TASK_ID
python -B scripts/pan.py resume TASK_ID
python -B scripts/pan.py resume TASK_ID --workers 1
python -B scripts/pan.py verify '/资料/报告.pdf' --source 'E:\work\报告.pdf'
```

上传目标以 `/` 结尾时追加本地源名称；下载用显式本地输出路径。默认自动创建上传父目录并保护同名目标；明确覆盖才加 `--overwrite`。中断后重跑原命令即可恢复。`transfers/transfer/cancel` 只读本机任务，无网盘连接也可运行，但需要该账号的缓存。

常规任务使用自动块大小及并发。`--workers 1–128` 可显式调整，`1` 为顺序；`upload --chunk-mib` 只在需要明确分块时设置。目录保留空目录、零字节文件及相对路径。任务记录、错误及校验含义见 [传输说明](transfers.md)。

## 路径、跨空间复制与版本

```powershell
python -B scripts/pan.py mkdir '/资料/实验'
python -B scripts/pan.py mv '/资料/旧名.pdf' '/资料/新名.pdf'
python -B scripts/pan.py cp '/资料/报告.pdf' '/共享资料/报告.pdf' --to-group '项目资料'
python -B scripts/pan.py versions '/资料/报告.pdf' --all
python -B scripts/pan.py rollback '/资料/报告.pdf' --version VERSION_FROM_LIST
```

`mv/cp` 的目标包含最终文件名。跨空间复制使用 `cp --to-group` 或 `--to-root-id`；来源空间由全局选项选择，目标父目录应存在。跨空间移动没有已验证端点。`version` 是服务端编号，使用实际版本列表值，不从列表位置推算。

## 分享

```powershell
python -B scripts/pan.py share '/资料/报告.pdf' --ttl-seconds 3600
python -B scripts/pan.py shares '/资料/报告.pdf' --all
python -B scripts/pan.py unshare '/资料/报告.pdf' --share-id SHARE_ID
python -B scripts/pan.py share-meta SHARE_ID
python -B scripts/pan.py share-ls SHARE_ID
python -B scripts/pan.py share-download SHARE_ID --output 'E:\work\分享文件.pdf' --password-stdin
python -B scripts/pan.py --group '项目资料' share-transfer SHARE_ID '/资料/报告.pdf' --password-stdin
```

创建分享默认一小时，客户端核验实际到期时间；错误到期结果会尝试撤销刚创建的分享。匿名命令使用独立凭据，无需账号认证；`share-ls` 返回目录数组，不使用分页选项。提取码通过工具的标准输入传入，不放进命令参数。目录分享下载单项时使用 `--meta-id`；`share-zip` 至少选择两项，详情见 [API 说明](api.md)。

## 回收站

```powershell
python -B scripts/pan.py rm '/资料/旧报告.pdf'
python -B scripts/pan.py trash --all
python -B scripts/pan.py restore TRASH_ID
python -B scripts/pan.py purge TRASH_ID --confirm-permanent
```

`rm` 是软删除，`restore` 使用回收站条目的 trash ID。只在用户明确要求永久删除相应条目时运行 `purge`；不清空无关回收站内容。替代路径恢复曾返回 409，默认原路径恢复已验证。

## 增强功能与输出

评论用 `comments/comment-add/comment-get/comment-rm`，新增评论从标准输入读取全文。`set-tags` 修改标签，`publish/unpublish` 修改文件发布状态。预览用 `preview`，多文件打包用 `zip`。特定格式、参数和失败边界见 API 说明。

`api-catalog --all` 返回网页 SDK 定义与状态；可用 `--category` 或 `--status` 筛选。available/conditional 是有证据的可用范围，unavailable/restricted/stub 不能当作自动后备接口。

成功业务命令退出码为 0，stdout 是 JSON；帮助和 `--version` 输出文本。传输成功含 task_id、transfer_status 和实际校验字段；失败为非零并给出脱敏 error/message/code/details，已保存传输还提供恢复命令。进度写到 stderr，不能把进度 100% 或 HTTP 200 单独当作最终成功。
