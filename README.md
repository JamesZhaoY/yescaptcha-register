# YesCaptcha 批量注册机

通过 `icloud.22y.uk` 的 iCloud Hide My Email 创建真实隐私邮箱，用 Playwright 完成 YesCaptcha 注册页的 Capcat 人机验证，再自动读取邮件验证码完成注册。

## 准备

1. 在 [iCloud HME 管理台](https://icloud.22y.uk/)添加并登录 Apple 账号。
2. 在管理台「设置 → API 访问配置」复制 **Bearer Token**（不是 Apple 密码）。Token 和账号 ID 只会发往所配置的 `ICLOUD_BASE_URL`。
3. 安装依赖：

```powershell
cd D:\workspace\yescaptcha-register
python -m pip install -r requirements.txt
python -m playwright install chromium
Copy-Item .env.example .env
```

4. 编辑 `.env`，填入 `ICLOUD_API_TOKEN`；`ICLOUD_ACCOUNT_ID` 可留空，程序会使用第一个 Apple 账号。

## 使用

### 可视化控制台（推荐）

```powershell
cd D:\workspace\yescaptcha-register
python web_app.py
```

浏览器自动打开 `http://127.0.0.1:8765`。控制台会只读扫描本机 Chrome / Edge 的 localStorage，找到 `icloud-prime.api-token`，再调用 iCloud 管理台接口读取 Apple 账号和隐私邮箱别名。

- **从浏览器同步邮箱**：重新读取浏览器 Token、账号和邮箱列表。
- **Apple 账号**：切换账号时自动加载对应隐私邮箱。
- **邮箱 / 取件地址**：完整导入到 `mailboxes.json` 和 `mailboxes.csv`，可搜索、复制取件地址、导出 CSV；不需要单独管理 Token。
- **代理出口**：YesCaptcha 浏览器和 iCloud API 可分别设置 HTTP / HTTPS / SOCKS5 代理，支持用户名、密码及可选切换出口 API。保存后可测试连通性。
- **开始注册**：在独立 Chromium 中完成 Capcat，实时显示日志和注册结果。
- **导出 CSV**：下载所有已保存的注册结果。

浏览器数据库只读，不需要关闭正在使用的 Chrome。Token 写入本地 `.env` 后仍可由命令行复用；网页服务只监听 `127.0.0.1`。

代理配置示例：

```env
YESCAPTCHA_PROXY=http://127.0.0.1:7897
ICLOUD_PROXY=
PROXY_USERNAME=
PROXY_PASSWORD=
PROXY_ROTATE_URL=
```

`PROXY_USERNAME` / `PROXY_PASSWORD` 同时应用于两个有认证需求的代理。留空代理地址即为直连。已实测 YesCaptcha 通过本机 `7897` 代理返回 HTTP 200，iCloud 直连返回 HTTP 200。

若控制台未读到配置，先在本机 Chrome 打开并登录 `https://icloud.22y.uk/`，再点击“从浏览器同步邮箱”。

### 命令行

```powershell
# 先注册 1 个；浏览器窗口中会自动点击 Capcat
python register.py -n 1

# 批量注册 5 个，每批间隔 8 秒，并尝试读取 ClientKey
python register.py -n 5 --interval 8 --fetch-key

# 只测试 Token 和隐私邮箱创建，不触发 YesCaptcha 注册
python register.py --dry-run

# 无头模式（若 Capcat 拦截，改回有头模式）
python register.py -n 3 --headless
```

结果追加到 `accounts.csv`：邮箱、随机密码、昵称、状态、ClientKey（成功读取时）、失败原因。每个账号结束后立即保存，中断不丢已完成结果。

## 实际流程与限制

- REA 对 2026-12-04 的站点 bundle 还原出以下接口：`/api/create`、`/api/inbox`、`/api/messages`，以及 `/api/v1/auth/send-code`、`/api/v1/auth/register`。
- YesCaptcha 的 POST 请求带同源 Cookie 和 `X-CSRF-Token`；注册参数为 `email/code/username/password/captcha_token/lang`。
- Capcat 的 token 由真实 Chromium 完成挑战后取得。若提示 `instr_blocked`，请用默认的有头模式、更换出口网络或稍后重试；本机无头浏览器实测会遇到此拦截，有头模式能完成挑战。
- 注册提交时与官网一致复用 Capcat token；若服务端要求重新验证，重试该账号即可。
- `--fetch-key` 会额外登录；若 YesCaptcha 要求首次登录邮件二次验证，CSV 会保留 `registered`，不会伪报已获取 ClientKey。
- 默认串行创建及注册，避免 Capcat 和邮箱接口限流。不要在同一 Apple 账号上同时跑多个实例。
- 未提供 Token 时，无法在本机替你创建真实账号；`--dry-run` 也会真实创建一个隐私别名。

## 测试

```powershell
python -m unittest -v
python -m py_compile register.py
```
