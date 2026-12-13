# 浏览器认证与 token 管理

## 实际流程

1. 客户端以 `https://pan.buct.edu.cn/v1/roots/{user.rootId}?token=…` 验证缓存，验证成功才执行任务。时间/长度不是有效性判据；token 生命周期未知，不假设必须是 26 字符。
2. 缓存没有或被接口以 401 / 4010000 拒绝时，运行 `python -B scripts/pan.py auth`（默认业务命令也会自动做）。脚本查本机 CDP `http://127.0.0.1:9333`，已有则复用；否则以专用 profile 启动可见 Edge/Chrome。
3. 打开网盘首页；实测会跳到 `https://sidportal.buct.edu.cn/login`。告诉用户在刚打开的窗口完成学校统一身份认证，不收集学工号、密码、短信验证码或认证 ticket。等待认证期间继续做不依赖会话的工作。
4. 只在 `https://pan.buct.edu.cn` 同源页面读取 `localStorage.getItem('user')`，解析出 `token`、`rootId`、`userId`。这些字段缺失、JSON 损坏或跳转尚未完成时继续等待，不能打印整个 storage。
5. 使用读取到的 token 请求个人空间信息；被拒绝则清理网盘的 `user`、`logging`、`curRootId` 三个键，重新进入网盘首页让学校认证流程生成新会话。不要清空浏览器全部存储，不调用服务器注销或学校 CAS 登出。
6. token 验证成功后才保存并继续任务。脚本返回 `authenticated=true`、root/user ID 与缓存状态，不返回 token。默认等 600 秒；超时保留窗口，用户完成后重新运行原命令。可以用全局 `--auth-timeout 1200` 调整等待时间。

token 缺失只是脚本尚未绑定会话；若浏览器里已有有效网盘会话，直接读取并验证，不要求用户再登录一次。`auth --force` 才主动清除本地缓存和网盘登录标记以重新认证；通常先用 `auth --status` 或原业务命令。

## 缓存与浏览器

| 环境 | 位置与处理 |
|---|---|
| Windows | `%LOCALAPPDATA%\Codex\buct-pan\session.dpapi`，DPAPI 当前用户加密；父目录只授予当前用户及 SYSTEM 权限 |
| 专用浏览器 | 同一状态目录下 `browser-profile`，复用账号会话，与用户普通浏览器 profile 分开 |
| 非 Windows | `$XDG_STATE_HOME/codex/buct-pan/session.json`，未设置则 `~/.local/state/codex/buct-pan`；目录 0700、缓存文件 0600，**不宣称加密**；此平台本次未实测 |

浏览器 profile 自身包含网站会话，同样不能复制进项目或打包成 skill。`auth --clear-cache` 只删客户端缓存，既不注销服务器 token，也不删除浏览器会话。用户要求真正登出时使用网盘页面的退出功能；服务端 `/auth/sign_out` 本次未验证。

## 匿名分享凭据

`share-meta/share-ls/share-download/share-zip/share-preview` 不读取 SessionCache，也不触发学校账号登录。它们先按需要 POST 验证提取码，再 **GET** `/s/{sid}/access_token` 获取仅用于对应分享的凭据，保留在内存；下载里的 token 是分享 token。不要写回 localStorage.user 或账号缓存。

`share-transfer` 需要目标账号：分享凭据放 `share_access_token`，账号 token 由常规客户端放 query `token`。两者不能互换。提取码从标准输入读取，输出中的提取码和 token 均隐藏。匿名 401/403 应核对分享有效期/提取码，不触发学校账号重新认证。

## 环境检查和连接

脚本的 API 部分只用 Python 3.11 及以上的标准库；浏览器认证按需使用 Python Playwright。`--version` 显示随 skill 分发的版本，`doctor` 报告 Python 要求、版本来源、缓存保护方式及已有浏览器连接。缺失认证依赖时，从技能目录执行 `python -m pip install -r requirements-auth.txt`，安装已验证的版本。有本机 Edge/Chrome 无需另下载 Chromium。`BUCT_PAN_BROWSER_PATH` 可指定非默认浏览器可执行文件。

已有浏览器要由用户/agent 以本机 remote debugging 方式启动才能连接；不能假定普通已打开的 Chrome 自动有 CDP，也不能为连接而关闭用户浏览器。`--cdp` 只接受带端口的 loopback HTTP 地址，不连接远程调试端口。端口被占用或 profile 已在别的端口运行时，优先连接正确端口；没有明确依据不要杀用户浏览器进程。

本机真实页面可用 Playwright 连接；只读取任务必需的信息。不运行 `storage-state`、HAR/网络全量导出，不把 token、SSO 参数或含密码的表单截图写到输出。更换实现时维持“页面 → 同源 user → token 验证 → 加密缓存”这条流程。

Python 同步 Playwright 的循环需要协议调用来处理导航事件；脚本用 `page.wait_for_timeout(2000)` 驱动事件，单纯 `time.sleep()` 会导致 `page.url` / `context.pages` 在用户登录后仍停留在旧状态。这一点来自本次真实认证调试。

## 错误处理

| 情况 | 动作 |
|---|---|
| 401 或 4010000 | 清缓存，打开浏览器认证；同一命令操作中最多一次重新认证。新账号 ID/个人 root 改变则停止原操作 |
| 认证窗口关闭/等待超时 | 保留已获取的信息，告诉用户完成认证后重新执行；不把“打开登录页”当成成功 |
| `--no-browser` 且无有效 token | 返回 `AuthRequired`；适合无人值守操作，报告需要用户认证，不尝试密码 |
| DNS/连接失败 | 先检查校园网或学校 VPN；`pan.buct.edu.cn` 实测解析到 `10.10.95.8` |
| TLS/证书错误 | 检查系统证书、网络代理或校园 VPN；保持 HTTPS 验证，不用 `verify=False` / `-k` |
| 403/404 | 核对权限、空间和资源路径；不认为 token 过期，不扩展访问范围 |
| 写请求超时/连接重置/500 | 结果可能不确定，先核对服务器状态；不自动重复写入 |

文档里的 `/auth/sign_in` 密码登录未验证成功，且密码放 query、错误尝试可能锁号。本 skill 不使用它，也不模拟、重放或构造 CAS/MD5 SSO 交换参数。
