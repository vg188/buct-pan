# 学校网盘 Token API

根据用户提供的 `PAN_API.md`（文档标注 2026-12-12、v4.0.1）整理，并用本次真实浏览器/接口检查补充。不要把文档的原账号样例作为当前用户身份。详细实测边界见 [live-check.md](live-check.md)。

## 通用约定

- Base：`https://pan.buct.edu.cn/v1`。认证是 **query 参数 token**，不是 Authorization Bearer；`locale=zh_CN` 可选。参数原则上放 query，上传二进制块放 body。
- `root_id` 是空间 ID，个人空间取会话 `user.rootId`；`user_id` 取 `user.userId`。群组条目自身 `id` 与 `root_id` 不是一回事。
- root 内路径必须以 `/` 开头。query 用 `urlencode`；URL path 的 `/roots/{rid}/files/p` 后直接接 `quote(absolute_path, safe='/')`，如 `/files/p/资料/a.txt`，不是 `/p//资料/a.txt`。
- 文件 ID `meta.id` 用于预览、版本、分享；文件路径用于下载、目录、移动等；回收站的 `trash.id` 用于恢复/彻底删除。
- 列表一般是 `{total, offset, entries}`，按 offset/limit 翻页。meta 包括 `id/root_id/path/name/is_dir/version/md5/size` 等；本次群组目录元数据另返回 `insertable/readable/writable/deletable`，可核对当前账号的具体操作权限。`size.bytes` 是字节，时间通常为 `{millis, display_value}`。
- 400 缺参数/非法参数；401 + 4010000 token 无效；403 权限；404 常是 HTML `Sorry, Page Not Found`，可表示资源不存在；500 可是纯文本。先检查 HTTP 状态，再按响应类型处理，不能无条件 JSON 解析。

## 空间、用户和目录（本次已检查核心读取接口）

| 方法与 /v1 后的路径 | query 参数/说明 | CLI |
|---|---|---|
| GET `/roots/{rid}` | 空间 quota/used/权限摘要 | `space` |
| GET `/users/{uid}` | 当前用户资料 | `user` |
| GET `/users/{uid}/groups` | `offset,limit,is_activated=true,is_blocked=false`；已加入群组 | `groups --all` |
| GET `/groups/list_group_roots` | `offset,limit`；可见群组目录，不能由可见推断权限 | `group-roots` |
| POST `/fileops/list_folder_by_page` | `root_id,path,offset,limit`；无 body 也可 | `ls PATH --all` |
| POST `/fileops/get_meta` | `root_id,path,list=false` | `meta PATH` |
| POST `/fileops/create_folder` | `root_id,path` | `mkdir PATH` |
| GET `/search/files` | `query,root_id,path,offset,limit` 均应给出；索引可能延迟 | `search QUERY --path PATH --all` |

`/users/list_user_roots` 在原文档部署返回 404，不能拿它获取个人 root。普通文件查找不使用用户目录搜索来猜他人 ID。

## 下载、预览与版本

| 方法与路径 | 参数/返回 | CLI |
|---|---|---|
| GET `/roots/{rid}/files/p/…` | `version,offset,bytes` 可选；二进制内容 | `download PATH --output LOCAL` |
| GET `/roots/{rid}/files/{mid}/preview` | 原内容/图片 | `preview PATH --kind preview --output LOCAL` |
| GET `…/{mid}/thumbnail` | 图片可能转换成 JPEG | `preview PATH --kind thumbnail --output LOCAL` |
| GET `…/{mid}/pdf_preview` | 可能仍是原内容；原文档 txt 返回 txt，不保证一定是 PDF | `preview PATH --kind pdf_preview --output LOCAL` |
| GET `/roots/{rid}/files/zip_download` | **没有 meta ID 路径段**；重复 query `meta_id=M1&meta_id=M2`，返回 ZIP | `zip --meta-id M1 --meta-id M2 --output LOCAL` |
| GET `/roots/{rid}/files/{mid}/revisions` | 版本分页，历史下载传条目的 version | `versions PATH --all` |
| GET `…/{mid}/comments` | 只验证/提供读取；写评论未验证 | `comments PATH --all` |
| GET `…/{mid}/shares/count` | 整数 | `share-count PATH` |

下载 `offset=5&bytes=5` 是取第 5–9 字节，`bytes` 不是结束偏移，也不能传 `2-5` 范围字符串。脚本把下载保存为临时文件，核对 Content-Length 后原子发布；默认不覆盖本地文件。原文档 `/previews` 预览集返回 500，不使用。

## 上传（原文档实测成功，本次使用本地协议测试）

1. POST `/chunked_upload?offset=0&token=…`，`Content-Type: application/octet-stream`，body 为第一块；响应 `{id,offset,size,expires_at}`。
2. 后续 POST 同端点，query 加 `upload_id=上一步id&offset=已确认总字节数`，body 下一块。每次必须核对响应 id 和 `offset == 之前offset + 本块长度`。
3. POST `/fileops/commit_chunked_upload`：必需 `root_id,path,upload_id,modified_at_millis`，可选 `parents=true`、`overwrite=true`。响应为文件 meta。

原文档会话有效期约 23 小时，前端代码块大小 10485760 字节（10 MiB）。直接 PUT `/roots/{rid}/files/p/…` 原文档测试为连接重置，禁止以 PUT 作为自动后备。

CLI `upload LOCAL PATH --parents` 可创建父目录；显式 `--overwrite` 覆盖同名文件并生成新版本。需续传时只能用服务器 **已确认当前状态**的 `--upload-id ID --offset N`；本部署未验证查询上传会话状态的 GET 接口，不能虚构或通过重发未知块来猜 offset。

零字节文件：客户端会 POST 一个空二进制块建立会话再 commit，已有本地协议测试；原文档及本次没有真实服务端验证。服务端若拒绝则报告限制，不改走 PUT，也不声称已上传。

写请求超时后不自动重复。chunk 结果不确定不能断言服务器仍处于最后确认 offset；可在用户原任务范围内建立新上传会话重新传，但提交前核对目标同名文件。commit 结果不确定时，读取目标 meta，与预先记录的版本、源大小/MD5 比较；若已提交则直接验证结果，不再提交一次。

## 移动、复制、删除与回收站（原文档实测）

| 方法与路径 | 参数 | CLI |
|---|---|---|
| POST `/fileops/move` | `root_id,path,to_path`；to_path 含最终文件名，同目录就是改名 | `mv SOURCE DESTINATION` |
| POST `/fileops/copy` | `root_id,path,to_path` | `cp SOURCE DESTINATION` |
| DELETE `/roots/{rid}/files/p/…` | 删除到回收站，目录连同内容 | `rm PATH` |
| GET `/roots/{rid}/trashes` | `offset,limit`，条目含 `id,meta_id,meta` | `trash --all` |
| POST `/roots/{rid}/trashes/{trash_id}/restore` | 按回收站 ID 恢复 | `restore TRASH_ID` |
| DELETE `/roots/{rid}/trashes/{trash_id}` | 永久删除；只在用户明确要求时用 | `purge TRASH_ID --confirm-permanent` |

## 分享（原文档实测）

| 方法与路径 | 参数/说明 |
|---|---|
| POST `/roots/{rid}/files/{mid}/shares` | 必须 `expires_at_millis=未来毫秒时间戳`，可选 `password`；不能传 timeout 字符串 |
| GET 同一 `/shares` | `offset,limit` 分享列表 |
| GET `…/shares/{share_id}` | 单个分享 |
| DELETE `…/shares/{share_id}` | 撤销对应分享 |
| DELETE 同一 `/shares` | 撤销该文件全部分享，范围需用户明确 |
| GET `/s/{share_id}/meta` | 匿名分享元数据，无账号 token；只在用户提供/授权对应分享时访问 |

`share PATH --ttl-seconds N` 自动转成 `expires_at_millis`，默认 3600 秒。分享密码从标准输入读入，API 返回的明文 password 对输出遮蔽。分享 URL 若为 `http://10.10.95.8/share?id=…`，替换 scheme/host 为 `https://pan.buct.edu.cn`，保留分享 ID；不要把账号 token 拼进链接。对外连接仍受校园网/VPN限制，未验证校外直达。

## 增量与杂项

| 方法与路径 | 参数/说明 | CLI |
|---|---|---|
| POST `/delta` | `root_id,cursor_id`，初始为 `0`；GET 原文档 404；返回 cursor_id/reset/entries | `delta --cursor CURSOR` |
| GET `/notices` | 公告列表 | `notices --all` |
| GET `/clients/list_distinct_clients` | 无需 token，客户端数组 | `clients` |
| GET `/statistics/{rid}/top_tags` | 标签统计分页 | `tags --all` |

`reset=true` 要重建完整同步基线，不能只处理当前 entries 就宣称同步完成。delta 可含过去操作/删除事件；entries 数量与当前文件数量不等价。脚本没有实现双向同步、自动删除或冲突解决。

## 未验证或部署不可用

以下只作为范围边界，不自动探测/试写：`/fileops/copy_across_group`、写评论、权限管理、SSO/改密、分享匿名内容取 token/密码交换、全文/用户搜索、群组管理。`/s/{id}/access_token`、权限端点、WebDAV 在原文档部署返回 404；`/previews` 返回 500；账号密码 `/auth/sign_in` 被拒绝。需要这些功能时，在用户有权访问的真实界面确认可用性，再按当前任务执行。
