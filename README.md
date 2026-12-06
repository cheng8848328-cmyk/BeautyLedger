# BeautyLedger 第一阶段基础工程

Phase 1.1 的合成 MySQL 记工环境、员工与店长验收流程及回滚操作见 [Phase 1.1 交付报告](docs/phase1.1-delivery.md)。以下章节适用于原 V2 `TEST_ONLY` 演示。

当前的隔离 MySQL 自动化测试、迁移状态和中断恢复步骤见 [WP10a 开发指南](docs/wp10a-database-development.md)。

本地可操作测试版 · 2026 年 11 月 25 日 · `TEST_ONLY`

本工程提供登录验证、门店及员工目录、日期筛选、个人月表和每日详情。业务查询只读取 Web Trial v2 的三店六人合成样例。测试账号、授权范围、会话期限和年份范围用于本轮验证。2026 年 12 月 14 日和 12 月 21–30 日分别保留为阶段测试版与完整验收的计划目标。

## 本地启动

从本项目根目录在 PowerShell 建立独立的 Python 环境。

~~~powershell
py -3.12 -m venv .venv
$bl1Python = '.\.venv\Scripts\python.exe'
& $bl1Python -m pip install -r requirements-test.txt
~~~

启动前显式设置模式，并在隐藏输入提示中提供临时合成测试口令。

~~~powershell
$env:BL1_ENV = 'development'
$bl1Credential = Read-Host '请输入临时 TEST_ONLY 口令' -AsSecureString
$env:BL1_TEST_PASSWORD = [System.Net.NetworkCredential]::new('', $bl1Credential).Password
try {
    & $bl1Python -B -m app
} finally {
    Remove-Item Env:BL1_TEST_PASSWORD, Env:BL1_ENV -ErrorAction SilentlyContinue
    Remove-Variable bl1Credential -ErrorAction SilentlyContinue
}
~~~

在 Edge 或 Chrome 打开 **http://127.0.0.1:8000/**。端口已占用时，启动命令加 `--port 8765`，地址同步改为对应端口。用 `Ctrl+C` 停止服务。启动器仅监听本机回环地址，适合在同一电脑用浏览器切换设备视口验收。

| TEST_ONLY 账号 | 合成访问示例 |
| --- | --- |
| `owner` | 三家门店、六位员工和老板目录 |
| `manager` | Joo Chiat 的 JC-01 和 JC-02 |
| `employee` | Joo Chiat 的 JC-01 |

三个合成账号使用此次启动时显式提供的测试口令。模式必须设为 `development` 或 `test`，其中 `test` 额外允许测试主机名。缺少模式或口令时启动会报错，`production` 始终拒绝。会话仅在内存中保存，测试有效期一小时，重启后重新登录。本机 HTTP 使用 `HttpOnly` 和 `SameSite=Strict` Cookie。

## 项目结构

~~~text
BeautyLedger_Phase1/
  app/
    __main__.py              本机启动器
    config.py                development/test 配置
    auth.py                  TEST_ONLY 账号、范围和会话
    main.py                  FastAPI、中间件、只读查询
    fixtures/v2-ledgers.json  V2 合成记工样例
    static/                  V2 页面、样式和同源 API 接入
  tests/
    test_api.py              API 与权限自动化测试
    browser_smoke.cjs        Windows Edge/Chrome 浏览器联调
  requirements.txt          应用依赖
  requirements-test.txt     测试依赖
~~~

## 已完成及接口

保留 V2 的字体、颜色、绿色导航、桌面双栏、独立员工月表、每日详情、三店卡片和年/月选择。平板与手机沿用窄屏堆叠，表格在自身容器内横向滚动。合成金额、独立充值、待核记录、明确零、空白和 OFF 保留 V2 的展示语义；每日人数及业绩展示仅复用合成示例的原有口径。当前界面沿用 V2 中文。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /api/health` | 健康状态、环境及 TEST_ONLY 标记 |
| `POST /api/auth/login` | 发送 JSON `username`、`password`，验证并签发测试会话 |
| `GET /api/auth/session` | 返回当前测试账号、角色和老板目录能力 |
| `POST /api/auth/logout` | 撤销服务端会话并删除 Cookie |
| `GET /api/stores` | 当前账号可见的合成门店及可见人数 |
| `GET /api/stores/{store_id}/employees` | 当前账号可见的该店员工目录 |
| `GET /api/stores/{store_id}/employees/{employee_id}/periods` | 合成年份范围、默认月份和有记录的月份 |
| `GET /api/stores/{store_id}/employees/{employee_id}/ledger?year=2026&month=11` | 校验访问范围后返回指定员工年月的天数、业务日、充值与待核样例 |

查询范围由会话和服务端合成授权配置判定。业务查询在未登录时返回 401，超出数据范围和不存在的记录统一返回 404。API 错误含稳定错误码和请求 ID。响应和日志用同一 ID 核对。日志不载密码、Cookie、原始请求或业务记录。服务端保留同源资源策略。应用当前由 JSON 夹具供数，未连接数据库，也未提供写入、迁移、财务或审批动作。

## 自动化验证

在项目目录运行 API 回归。测试进程临时生成并显式注入合成凭据，外部环境无需提供口令。

~~~powershell
.\.venv\Scripts\python.exe -B -W error -m unittest discover -s tests -p test_api.py -v
~~~

浏览器测试需先启动本机服务。在第二个 PowerShell 窗口，通过隐藏输入提供与服务启动时相同的临时口令。

~~~powershell
$bl1Credential = Read-Host '请输入同一临时 TEST_ONLY 口令' -AsSecureString
$env:BL1_TEST_PASSWORD = [System.Net.NetworkCredential]::new('', $bl1Credential).Password
try {
    node tests/browser_smoke.cjs http://127.0.0.1:8000/
} finally {
    Remove-Item Env:BL1_TEST_PASSWORD -ErrorAction SilentlyContinue
    Remove-Variable bl1Credential -ErrorAction SilentlyContinue
}
~~~

脚本使用 Node 自带的 WebSocket 和已安装的 Edge、Chrome。可用 `BL1_TEST_EDGE`、`BL1_TEST_CHROME` 指定浏览器位置。使用不同端口时，向脚本传入相应的回环地址。缺少测试口令时脚本会在启动浏览器前报错。

API 回归保留原有 22 项用例，并增加凭据与模式的启动校验，覆盖健康与静态入口、登录、退出与失效、三种角色范围、月份及空表、合成数据隔离、只读业务接口和错误脱敏。

前后端联调于本机 `127.0.0.1:8765` 实跑，浏览器通过 HTTP 加载页面并读取 API，页面请求均在本机同源。三个场景都完成三种测试账号登录、跨店范围检查、月份选择、JC-02 数据隔离、绿色菜单开合及三张门店卡片跳转。修复了窄屏切换员工后固定表头可能遮住日期按钮的问题，回归确认表格从顶部开始，JC-02 的 11 月 3 日可直接点开。

| 浏览器与视口 | 验收结果 |
| --- | --- |
| Edge 158.0.4370.33 · 1440 × 900 电脑 | 通过。月表和详情左右分栏，原字体、绿色及八列表头一致。 |
| Edge 158.0.4370.33 · 768 × 1024 平板触控模拟 | 通过。上下布局、表格内部滚动和触控导航正常。 |
| Chrome 158.0.8127.38 · 390 × 844 手机触控模拟 | 通过。无页面横向溢出、表格内部滚动、切换员工、点击日期和退出正常。 |

手机和平板结果来自浏览器模拟，门店实机验收仍在完整验收阶段。

## 历史验收证据

历史迁移提案、受保护材料的指纹及完整本机验收记录保存在本地审计文件。独立项目的启动与测试使用项目内的合成数据。

## 实际费用和下一轮阻断

本轮新增外部服务、软件、服务器、数据库和证书支出 **S$0**。使用已安装的 Python、FastAPI、Uvicorn、httpx、Edge、Chrome 和 Node，未另行安装依赖。人工投入无外部计费记录。

正式写入及审核功能仍等待负责人确认四项口径。

1. 逐笔和批量公用的防重凭证，以及无凭证补录流程。
2. 每日实际人数的计数单位、重叠情形和月表金额口径。
3. 三店及员工正式权限，含人员变动后的历史范围。
4. 审核后谁可以发起、批准、执行更正及保留何种证据。

本地基础工程已交付，等待四项业务确认和下一轮开发授权。
