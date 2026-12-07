# YesCaptcha 批量注册机（本地邮箱清单）

用导入的 iCloud 隐私邮箱和取件地址完成 YesCaptcha 注册：Playwright 自动通过 Capcat 人机验证，从取件地址读取验证码，注册、ClientKey、体验点等状态都会绑定回对应的邮箱记录。

不再从浏览器或 iCloud 管理台同步邮箱，也不需要 `ICLOUD_API_TOKEN`。

## 准备

1. 安装依赖（任选其一）：

```bash
python -m pip install -r requirements.txt
python -m playwright install chromium
```

2. 准备邮箱清单 `mailboxes.csv`，至少包含两列：

```csv
email,pickup_url,label
01_demo@icloud.com,https://icloud.22y.uk/api/pickup/<token>,自动创建 1
02_demo@icloud.com,https://icloud.22y.uk/api/pickup/<token>,
```

`label`、`active` 可选；`active=False` 的邮箱不会被注册。也可以用 JSON（顶层数组或 `{"mailboxes": [...]}`）导入。

## 使用

### 可视化控制台（推荐）

```bash
python web_app.py
```

浏览器自动打开 `http://127.0.0.1:8765`。

- **导入邮箱 CSV**：选择本地 CSV / JSON，按邮箱去重合并；已注册状态不会被导入文件覆盖。
- **邮箱 / 取件地址**：每个邮箱显示取件地址和注册状态（未注册 / 注册中 / 注册成功 / 失败）以及体验点。失败或卡住的邮箱可在卡片上点「重试」恢复为未注册。
- **开始注册**：按清单顺序取用启用、未注册且有取件地址的邮箱；实际数量受可用邮箱限制。注册结果会立即绑定到邮箱并写入 `accounts.csv`。
- **账号操作栏**：每个注册成功的账号都有「领 500」「领 1000」两个按钮。领取 500 成功后才会解锁 1000；结果实时绑定回邮箱并写回 `accounts.csv`。
- **导出**：`mailboxes.csv` 是完整邮箱清单；`accounts.csv` 是注册账号汇总（含 ClientKey 与体验点）。
- **代理出口**：YesCaptcha 与取件接口可分别配置固定代理。
- **动态提取出口**：填写「提取 / 切换出口 API」后，每个账号注册或领取前都会调用一次，拿到新代理并先检测出口 IP；同一批内出口重复或代理不可用会自动重试。Novproxy 白名单提取示例：`https://white.novproxy.com/white/api?region=Rand&num=1&time=30&format=1&type=txt&protocol=socks5`（`time` 单位为分钟，建议 ≥ 注册耗时）。SOCKS5 会自动给 Chromium 加 DoH 参数，避免本机 Clash/Surge 的 fake-ip 导致 HTTPS 失败。
- **带账号密码的代理**：Chromium 不支持带认证的 SOCKS5（会报 `ERR_SOCKS_CONNECTION_FAILED`）。请把用户名 / 密码填到独立的「代理用户名 / 代理密码」，并使用同一网关的 HTTP 代理端口（如 `http://gate.example.com:1080`）；程序检测到「SOCKS5 + 认证」会直接给出提示，而不是等浏览器启动失败。
- **分步日志**：运行日志会记录每个账号的关键步骤——打开注册页、页面加载、Capcat 组件加载、人机验证通过（含耗时）/ 失败原因、发送验证码、收件等待进度、提交注册、登录与人机验证、读取 ClientKey、体验点领取，并给出单账号总耗时。命令行与 Web 控制台使用同一套步骤日志。

旧版从 iCloud 同步下来的邮箱、取件地址和账号状态已备份在 `backup/icloud-sync-*/`，并已迁移到新的邮箱清单中。

### 命令行

```bash
# 从邮箱清单取 1 个未注册邮箱，注册并领取体验点
python register.py -n 1

# 连续注册 5 个，间隔 8 秒
python register.py -n 5 --interval 8

# 只检查前 3 个邮箱的取件地址是否可用，不触发注册
python register.py -n 3 --dry-run

# 不领取体验点
python register.py -n 1 --no-claim-trial
```

可用参数：`--mail-timeout`、`--captcha-timeout`、`--trial-wait`、`--fetch-key`、`--headless`、`--yescaptcha-proxy`、`--proxy-api`（动态提取 API）、`--proxy-scheme`（默认 `socks5`）、`--icloud-proxy`（取件代理）、`--output`。

## 流程与限制

- 取件地址返回邮件摘要（主题、时间、预览）。YesCaptcha 验证码在邮件主题中（如 `215908 是你的 YesCaptcha 验证码`），因此不需要 iCloud API Token。
- 注册与登录都复用同一浏览器会话；登录若触发邮件二次验证，同样从取件地址读取新验证码，并跳过发码前的旧邮件。
- 体验点接口：`GET /api/v1/trial` 返回 `stage`（`first` / `second` / `contact`）；`POST /api/v1/trial/claim` 领取。首次领取要求注册满 10 分钟并通过 Capcat，第二次领取要求账户已有一次成功任务；`contact` 表示需联系客服，程序记录原因后跳过。
- 初始化调用使用 `ImageToTextTaskOcrBase`（同步，2 点/次）：程序生成白底黑字图片提交，任务成功后领取剩余的 1000 点。API 节点用 `YESCAPTCHA_API_URL` 配置；也可用 `YESCAPTCHA_INIT_IMAGE` 指定本地图片。
- 注册提交带同源 Cookie 和 `X-CSRF-Token`，注册参数为 `email/code/username/password/captcha_token/lang`。
- Capcat 使用真实 Chromium 完成挑战；若提示 `instr_blocked`，请使用有头模式、更换出口网络或稍后重试。
- 默认串行执行，避免 Capcat 和取件接口限流。

## 已知问题

- **账号环境问题尚未完全解决**：即使使用代理轮换，Capcat 仍可能按出口 IP、ASN 或浏览器环境触发 `rate_limited` / `instr_blocked`。程序会记录失败原因并允许重试，但不能保证每个账号都能通过。
- **领取试用金取决于自身网络环境**：500 / 1000 点能否领取，取决于本机网络、代理出口质量以及 Capcat 当前的风控状态；代理被限流、节点失效或出口重复时，领取可能失败。
- 代理提取 API 只负责更换出口 IP，不能绕过 YesCaptcha / Capcat 的账号侧限制；遇到持续失败时，请更换网络、代理地区或稍后再试。

## 测试

```bash
python -m unittest -v
python -m py_compile register.py web_app.py mailbox_store.py trial.py
```
