# 自动传输

正常文件任务使用 `pan.py upload/download`，管理逻辑集中在 `scripts/transfers.py`。本说明用于理解任务结果、特殊参数和恢复边界；使用者只需给出文件、目标路径和空间。

## 命令和路径

从 skill 目录运行；其他目录将脚本替换为绝对路径。

```powershell
python -B scripts/pan.py upload 'E:\work\数据.zip' '/资料/数据.zip'
python -B scripts/pan.py upload 'E:\work\实验目录' '/资料/实验目录'
python -B scripts/pan.py --group '项目资料' upload 'E:\work\数据.zip' '/共享资料/'
python -B scripts/pan.py download '/资料/实验目录' --output 'E:\work\实验目录'
python -B scripts/pan.py download-id FILE_ID --output 'E:\work\数据.zip'
python -B scripts/pan.py transfers --all
python -B scripts/pan.py transfer TASK_ID
python -B scripts/pan.py resume TASK_ID
python -B scripts/pan.py resume TASK_ID --workers 4
python -B scripts/pan.py resume TASK_ID --workers 1
python -B scripts/pan.py cancel TASK_ID
python -B scripts/pan.py verify '/资料/数据.zip' --source 'E:\work\数据.zip'
python -B scripts/pan.py doctor --online
```

上传目标是最终文件/目录路径。目标以 `/` 结尾或为 `/` 时，将本地源名称追加到该父目录；单文件目标已是目录时也追加文件名。目录上传 `/资料/实验目录` 将整个源目录映射到该路径，保留相对路径和空目录，不另套一层源目录。目录不跟随符号链接，不跳过无法读取的子目录。

下载单文件到已存在的本地目录时追加远端文件名；目录下载把内容映射到指定本地目录。目录操作预检查文件和空目录冲突；下载拒绝越界路径、Windows 无法原样保存的名字及多个远端文件映射到同一本地目标。

默认上传创建父目录，`--no-parents` 要求父目录已存在。`--overwrite` 仅在用户已经要求覆盖时使用。已验证完成的同一任务重复执行时会复用结果，避免产生新版本或重新下载；远端或本地已变化时继续执行同名保护和版本检查。

## 策略和确认

| 情况 | 自动处理 |
|---|---|
| 文件 ≤ 50 MiB | 流式 multipart POST，不把整包读入内存 |
| 文件 > 50 MiB | 建立新的空会话，普通 10 MiB、高并发 2 MiB 原始二进制分块，再提交 |
| 文件 ≥ 128 MiB | 自动并发；上传和读取分别选择策略 |
| 首个数据块连接中断 | 已在发送内容前保存 upload ID，按同 ID/offset 重传 |
| 已知会话部分写入或丢失响应 | 只重发相同字节范围；每片核对 ID/offset |
| 相同范围持续断连或返回 413 | 逐级细分原字节；每原始块共享 512 次请求预算 |
| multipart 明确返回 413 | 仅 `auto` 且目标版本未变化时切换分块 |
| 提交或 multipart 响应丢失 | 读取目标、证明新版本与内容，禁止重放不确定的提交 |
| 下载范围中断 | 丢弃该次未确认尾部，有限重试同版本/同范围 |
| 目录中部分文件失败 | 保存父任务和子任务；成功文件复用，失败文件继续处理 |

默认同块及下载范围最多重试 2 次；新空会话的响应丢失最多重试 2 次，只产生没有文件字节的空会话。**现有 upload ID 永远不使用空 POST 查询状态**：该操作会改变 offset。服务端 GET 上传状态实测 404。

细分后的子块遇到临时超时或 500/502/503/504 时，也使用已保存的重试次数，重发同 ID/offset 的相同字节；所有重试和细分仍计入原始块的 512 次请求预算。已经细分的子范围继续关闭连接时，直接进一步细分；单字节仍失败则有限重试后停止，保留确认进度。

403、非法参数、会话 ID/offset 异常、内容不一致和预算耗尽不会无限重试。`--chunk-retries 0` 关闭同块重试与细分；`--upload-mode chunked --chunk-mib 1` 可强制较小的块。目录的模式、块大小和重试参数传给每个子文件并保存以供恢复。显式 `multipart` 不自动切换策略。

传输不生成 Base64、远端分卷或需要使用者拼接的文件。`/chunked_upload` 使用 `application/octet-stream` 发送原始字节；multipart 包装会把边界写入文件。上传始终保存一个完整的原格式文件。

## 大包提速

正常命令自动选并发，目录按每个文件选择，不同时启动多组目录文件：

| 文件大小 | 上传 | 下载/完整读取核验 |
|---|---:|---:|
| < 128 MiB | 1 | 1 |
| 128 MiB–不足 256 MiB | 16 | 4 |
| 256 MiB–不足 2 GiB | 64 | 8 |
| ≥ 2 GiB | 128 | 8 |

`upload/download/download-id/verify --workers 1–128` 可指定；上传的块大小在 16 路及以上自动选择 2 MiB，其余为 10 MiB。显式 `--chunk-mib` 优先，恢复保持原任务的块大小。上传后读取使用不超过 8 路，降为单路上传时核验也降为单路；单独的 `verify/download --workers` 可显式调整读取并发。`resume TASK_ID --workers 1` 可降低恢复任务的并发，未给参数时沿用原任务设置。手动 `--upload-id/--offset` 的兼容入口只使用顺序上传。

上传工作线程只写同一已知会话中的不同原始范围，每个有效 HTTP 确认都交给单一协调者，每约 0.1 秒合并保存；正常结束、取消或异常时排空线程并保存剩余确认。硬退出后尚未落盘的确认范围会在恢复时原位重发。`uploaded_ranges` 记录已确认区间，`confirmed_offset` 只表示没有空洞的连续前缀；恢复时保留并跳过后面的已确认区间。全部工作线程结束、区间完整覆盖源文件并再次检查源文件后，确认相同的最后一字节，再提交一次。末尾是否已确认独立落盘；所有数据已完成、末尾尚未确认时，即使降为单路恢复也先确认末尾。相同 ID 的并发 offset 契约不一致时先结束工作线程，再从已确认前缀顺序重写其余内容；会话 ID 变化、明确权限拒绝及内容不一致仍停止。

已知会话遇到 RemoteDisconnected 时及时细分；其他连接关闭先保留一次相同范围重发，临时超时及 500/502/503/504 保留配置的有限重试。需要细分的范围回到原线程池，最多分为 16 个子任务，全部后代与原始块共享带锁的 512 次请求预算；不会为每个子块另开线程池或重置预算。HTTP 413 同样细分相同原字节，明确权限拒绝、ID/offset 异常及零次重试设置继续停止。

下载和上传后校验并行预取同一固定版本的 32 MiB 范围，按文件顺序核对和消费。每路预取超过 2 MiB 时暂存到系统临时文件，同时仅保留有界数量的任务；不会把整个 1–2 GiB 文件放入内存。只有完整范围顺序写入并 flush/fsync 后才保存下载前缀，进程退出后的未确认预取不用于拼接。某范围有限读取重试仍失败时，结束全部预取线程并从完整前缀切回顺序读取，提交操作不重放。

`scripts/transport.py` 保留 urllib 的系统代理、默认 HTTPS 证书验证和同源重定向限制，同一 opener 复用严格校验证书和主机名的 TLS context。完全消费的响应才返回连接池，部分读取、异常或服务端要求关闭的连接直接丢弃；空闲连接默认最多 128 条，20 秒未使用后在下次获取连接时丢弃。该上限匹配最大传输并发，用于减少健康连接反复丢弃和重新握手，并不增加任务的并发数。提交、multipart 和其他新写入建立新连接，已知会话数据块及读取可复用连接；传输层不自动重发任何请求。

常规任务使用自动设置，高并发任务反复连接失败时可先降到 4 路，持续失败再降到 1 路；单路可能显著降低发送与完整回读速度，更多并发也不保证更快。2026-12-13 同一 2 GiB 校验样本中，64/96/128 路、2 MiB 分块的发送平均约 36.0/37.6/44.8 MiB/s，完整发送、提交和回读约 89.3/87.7/81.5 秒；默认 128 路复测约 80.8 秒。10 MiB 分块的 32/64 路均约 135 秒，1 MiB 分块也未提高整文件发送平均。256 路复测中段更快，但启动和尾部恢复抵消了整文件收益，正式策略保留 128 路。第一次更高并发实验同时发生无线协商速率下降，不能单凭该次下降认定服务端硬上限。实际链路、文件内容和读取落盘都需要计入比较；完整性校验保持开启。

## 持久任务

Windows 状态目录是 `%LOCALAPPDATA%\Codex\buct-pan\transfers`，其他平台使用 `pan.state_dir()` 的当前用户私有目录。任务不保存 token；认证缓存仍单独由 DPAPI 保护。确认进度通过临时文件、flush/fsync 和原子替换落盘，并发上传按上述间隔合并确认。Windows 短暂占用引起的替换失败最多尝试 5 次、合计等待 0.3 秒，保留旧记录；磁盘满等真实 I/O 错误立即停止，持续写入失败也停止后续网络写入并报告 errno/winerror。操作系统锁防止同一目标被同时传输，进程退出自动释放锁。

任务按账号和空间隔离。上传任务标识包含源文件 SHA-256；下载任务固定版本及范围。记录包含原空间、源/目标、策略、并发数、确认范围/连续前缀、阶段、摘要和必要的子任务。阶段包括准备、分块、multipart、提交、核验、下载、发布和队列；状态包括运行、完成、中断、失败、取消及提交结果不确定。旧版本任务没有范围字段时仍可从原确认前缀恢复。

重新执行原命令即可自动恢复；`resume TASK_ID` 读取原空间和参数，不需要再选择群组。取消通过独立标记通知运行进程，读取、块间和发布前会检查；网络请求本身可能等待当前 socket 超时。确认进度和临时数据保留，下一次用户请求继续时清除取消标记。`transfers/transfer/cancel` 使用当前账号的本地缓存，离线时也可运行；缺少该账号缓存会明确报错。

上传源变化时，新的 `upload` 命令创建新内容任务；`resume` 旧任务拒绝接入变化后的源。目录恢复核对原清单，不能把消失的待传文件当作已完成。下载重跑原命令优先恢复未完成任务的原版本；目录也保留原版本清单。明确要下载新版本时传 `--version NEW_VERSION`，并按用户要求处理本地同名文件。

## 完整性和发布

上传先计算源 MD5/SHA-256，每块核对确认位置，提交后核对文件 ID、大小和 MD5。服务器 `md5` 字段是存储路径时，固定已提交版本、按 32 MiB 范围完整下载并比较源 MD5，通过后返回 `upload_verified_by=download`、`verified_md5/verified_sha256/verification_bytes`。这增加一次完整读取的流量；核验失败保留提交结果，不重新上传。

下载保留同目录 `.buct-pan-…part` 临时文件，核对已确认前缀 SHA-256，截去未确认的尾部，每个范围完整接收并落盘后才推进确认位置。完整文件有有效服务器 MD5 时核对摘要；全部确认后原子发布，默认保护现有目标。进程在发布后、最终记录前退出，可由本地大小和摘要识别已经完成的发布。

服务器只给存储定位符时，下载返回实际 MD5/SHA-256，并明确 `integrity=size_and_version`；这不等于证明与未知的原始源完全相同。`verify PATH --source LOCAL` 完整下载指定已提交版本，核对本地源大小、MD5 和 SHA-256。没有本地源时报告实际摘要，只有有效服务器摘要才能额外证明内容一致。

stdout 始终是最终 JSON；进度是 stderr 的节流 JSON，`--quiet` 可关闭，包含 `workers/speed_mib_s/eta_seconds`。分块上传的 `bytes` 是所有已确认范围的总量，未必等于连续前缀；完整校验阶段显示核验读取量。multipart 的 `sent_bytes` 是发送量，`bytes` 仍是已确认量；不能把已发送当作已提交。结果的 `upload_workers/download_workers/verification_workers` 说明实际使用的并发。错误保留脱敏原因、阶段、HTTP 状态、网络异常、任务 ID、保存进度和 `resume_command`。目录任何文件未完成都返回非零，同时报告成功与失败条目。

结果不确定时，`resume` 只尝试读取和验证；目标尚不存在、摘要不符或后续版本已变化时继续停止。重试次数或等待时间无法解决权限/命名限制，不能据此删除记录或覆盖目标。

## Python 调用

```python
from pan import Pan, SessionCache, ensure_session

client = Pan(ensure_session(SessionCache()))
# 如有需要，先 client.use_group("完整群组名")。
manager = client.transfers()
result = manager.upload(r"E:\work\数据.zip", "/资料/数据.zip")
manager.download("/资料/数据.zip", r"E:\work\下载的数据.zip")
manager.resume(result["task_id"])
# 需要降低恢复任务的并发时：manager.resume(result["task_id"], workers=1)
```

将 skill 的 `scripts` 目录加入 Python 模块路径后使用。`Pan` 保留小型 HTTP 客户端接口；应用调用 `Pan.transfers()` 使用持久任务。`store=TaskStore(...)` 可指定隔离状态目录，`progress=callable` 可接入界面进度。已有明确 `--upload-id/--offset` 的旧脚本仍走兼容的底层入口，新任务使用管理接口。

本次官方源码对照、真实进程恢复、完整摘要及目录验证见 [live-check.md](live-check.md)；精确端点契约见 [api.md](api.md)。
