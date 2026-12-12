# 验证记录

日期：2026-12-12（Asia/Shanghai）。资料来源是用户提供的 `PAN_API.md`、本机浏览器实际页面、页面加载的公开前端 bundle，以及本机访问网盘的接口结果。公开网络抓取无法代替校园/VPN内网连接。

## 本次真实检查

- `pan.buct.edu.cn` 本机解析到 `10.10.95.8`，HTTPS 首页可达。
- 首次专用 Edge 浏览器没有会话；学校统一身份认证页面提供用户名密码、短信、通行密钥选项。用户亲自完成认证后回到网盘。
- 网盘页面显示版本 `v4.0.1`，个人空间、群组、回收站、分享、统计入口可见。
- 网盘 `localStorage.user` 实际包含 `userId/token/deviceId/name/nickname/personal/time/rootId/role`；token 已通过个人空间接口验证，缓存为 Windows DPAPI 加密文件。验证记录和 skill 均不包含 token、账号姓名或实际空间/文件 ID。
- 同步 Playwright 的轮询需要派发浏览器事件；已修复单纯 sleep 导致登录后导航状态不更新的问题，重新读取会话成功。

| 本机读取接口 | 结果与边界 |
|---|---|
| GET `/v1/clients/list_distinct_clients` | 200，6 个客户端条目，不需要认证 |
| GET `/v1/roots/{当前个人root}` | 正常 JSON，个人空间读取有效 |
| POST `/v1/fileops/list_folder_by_page` | 正常分页 JSON；当前个人根为空，因此未用个人文件验证下载 |
| GET `/v1/users/{当前用户}/groups` | 正常分页 JSON，3 个已加入群组 |
| GET `/v1/users/{当前用户}` | 当前用户资料字段正常；验证输出不记录具体姓名、学工号、邮件 |
| GET `/v1/groups/list_group_roots` | 正常分页 JSON；属于可见目录，不作为访问权限证据 |
| 已加入群组的空间、根目录列表与 `POST /fileops/get_meta` | 正常 JSON；目录 meta 包含当前账号 insertable/readable/writable/deletable 权限字段 |
| GET `/v1/search/files`（给 root/path/query） | 正常分页 JSON；测试关键词无结果，不用于判断索引完整性 |
| POST `/v1/delta` | cursor_id/reset/entries 正常；当前空间为空仍可有历史变更，不能当作当前文件列表 |
| GET `/v1/roots/{当前个人root}/trashes` | 正常分页 JSON |
| GET `/v1/notices`、GET `/v1/statistics/{当前个人root}/top_tags` | 正常分页 JSON |
| 以一个明确无效的测试 token 调用个人空间信息 | 401 / 4010000，符合过期处理契约；没有修改真实缓存或进行密码登录 |

发布前客户端的 41 项本地测试全部通过，包括群组名称/ID 精确选择、同名冲突停止、未匹配不切换空间、文件命令使用群组 root、空间参数互斥，以及空群组/空间 ID 不回退到个人文件操作；真实 CLI 的目录、已加入群组、回收站、搜索、delta、当前用户、公告和标签统计命令均返回成功。

已加入的 3 个群组空间读取成功：配额分别为 `2199023255552` 字节（2 TiB）和两份 `2147483648000` 字节（各约 1.95 TiB），因此使用说明写“约 2T”。容量由群组成员共用，实际配额和用量以目标群组的 `space` 为准。这里不记录群组名称、ID 或实际已用量。

## 从实际前端补充

- 前端 SDK 明确打包下载地址为 `/v1/roots/{rid}/files/zip_download`，多个文件重复传 query `meta_id`；原文档的省略写法容易误解成 `{meta_id}/zip_download`。
- token 无效时前端清理 `logging`、`user`、`curRootId` 后回到首页；缓存只清 token 而保留 logging 会使网页认证状态不一致。
- 前端按 10485760 字节（10 MiB）发送上传块，使用返回的 upload ID 和 offset。

## 验证边界

本次创建 skill 没有为了测试而新建、修改、删除或分享用户网盘文件。写入/删除/分享/恢复、下载/预览/版本等真实服务端行为沿用原文档标注的验证情况，并用隔离的本地协议测试检查客户端实现。零字节上传只有本地测试；非 Windows 缓存及校外无 VPN 分享可达性未实测。

skill 校验与客户端本地测试的运行方式：

```powershell
python -B scripts/test_pan.py
python -B scripts/pan.py --help
```

本地测试覆盖 URL/参数编码、分页、认证拒绝后的有限重试、账号变化停止、token 遮蔽与加密缓存、浏览器导航后捕获、分块上传/空文件/offset 校验、模糊失败停止、流式下载与同名保护、打包路径及分享有效期。它们不代表在学校服务器上执行过相同写操作。
