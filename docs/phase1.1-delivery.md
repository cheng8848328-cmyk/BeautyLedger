# BeautyLedger Phase 1.1 — 单笔记工交付与验收

2026 年 11 月 30 日，新加坡。开发分支 `feature/phase1-work-ledger`，正式基线 `ac93f1c30df80e77119b79b89912e0669dde32d3`。

## 一、交付范围

员工用个人账号登录，选择营业日期和服务，保存或修改草稿，然后提交。页面显示「已成功提交 1 条服务记录，等待审核。」刷新后可按营业日期读回。Manager 可在授权门店按日期查看已提交记录及异常标记，打开详情查看创建人和提交时间。Owner 可切换三个合成门店，并附理由停用或恢复已登记的门店访问权限。

本轮的角色和业务边界如下。

| 操作 | Employee | Manager | Owner |
| --- | --- | --- | --- |
| 读取记录 | 当前单一授权门店、本人及当前授权关系下的记录 | 授权门店中当前员工已提交的记录 | 授权三店的已提交记录 |
| 新增、修改草稿、提交 | 本人 | 无 | 无 |
| 查看异常及提交详情 | 本人记录 | 授权门店 | 授权门店 |
| 停用或恢复已登记的门店权限 | 无 | 无 | 授权门店，要求填写原因 |
| 审核通过、退回、财务更正 | 本轮未开放 | 本轮未开放 | 本轮未开放 |

所有业务 API 从服务端 Cookie 识别登录人，并读取当前账号状态及门店授权。权限变更立即影响后续请求。业务模式用独立加盐 scrypt 密码哈希、HTTPS Cookie、服务器端会话、同源写入验证和登录限速。原 V2 演示使用独立配置；两种本机模式都有显式环境设置，生产模式继续拒绝启动。详见[复用矩阵](phase1.1-reuse-matrix.md)。

## 二、数据库变更

本机隔离 MySQL Community 8.4.13。`beautyledger_dev` 用于人工试用，`beautyledger_test` 用于自动化。数据库仅监听 `127.0.0.1:3384`，连接验证 TLS 证书和主机名。数据目录、账号、权限和隔离标记与现有 MySQL 实例分开。配置从环境变量读取，口令、私钥和实例文件保存在仓库外。

- 版本 001 使用 InnoDB。`roles`、`users`、`stores`、`employees`、`store_memberships` 管理身份及授权。`staff_sessions` 和 `login_limits` 保存会话及限速状态。
- `work_services` 保存按门店选择的合成服务和目录原价。`service_records` 用独立记录保存营业日期、实际员工、服务、原价和金额快照、状态及操作者。金额以 SGD 整数分保存。次要字段为可选。
- `record_requests` 按登录账号和请求键保存请求摘要及原回执。相同内容重试返回原回执，键相同但内容不同返回 409。`record_audit_logs` 保存操作者、角色、门店、类型、前后值、时间及原因。业务账号对审计表只有读和追加权限。
- 保存或提交与回执、审计写入属于同一事务。独立的 `phase1_scope` 和 `phase1_schema_versions` 记录数据库标记、迁移版本及校验值。MySQL 初始 DDL 逐条提交，失败后保持版本未发布，应用拒绝使用该库；同一迁移可重试。

## 三、自动化及隔离数据库验收

Windows，CPython 3.12.15，MySQL 8.4.13。测试使用合成数据。

| 检查 | 实际结果 |
| --- | --- |
| 原 V2 API 回归 | 26/26 通过，0 失败、0 错误、0 跳过。 |
| 新增 MySQL API 集成 | 16/16 通过，0 失败、0 错误、0 跳过。覆盖个人会话、停用账号、伪造员工及门店、同源写入、金额及日期校验、重复请求、并发、回滚、外键、审计权限和生产模式保护。 |
| Edge 桌面 1440×900 | 通过。登录、保存、刷新、修改、提交、Manager 查阅走完。 |
| Edge 平板 768×1024 | 通过。含触控。 |
| Edge 手机 390×844 | 通过。含触控。 |
| Chrome 手机 390×844 | 通过。含触控。 |
| 原 V2 实际浏览器回归 | 通过。Edge 桌面、Edge 平板、Chrome 手机各一轮。 |
| 迁移及库隔离 | 两库均为 v1，各 13 张 InnoDB 表和 8 个合成账号；验证 TLS、隔离标记、跨库账号拒绝、迁移可重复执行和外键拒绝无效数据。 |
| 专用 MySQL 停机与重启 | 停机时 API 返回脱敏 HTTP 503；重启后以原会话读回提交结果，字段一致。 |
| Windows 人工验收启动与停止命令 | `Start-UAT.cmd` 返回 HTTPS 200，开发库初始有 0 条业务记录；`Stop-UAT.cmd` 成功关闭 HTTPS 和本次启动的专用 MySQL 端口。证据 `uat-launcher.log`。 |
| 依赖及静态检查 | `pip check`、两份 JavaScript 语法检查和 `git diff --check` 通过。 |
| Git 纳管安全检查 | 共 24 个文件。唯一 JSON 是原 V2 合成夹具。已检查纳管文件中无本轮本地口令、隔离标记、私钥或识别到的 Token 模式。 |
| 负责人及门店首次人工验收 | 待执行。浏览器行由自动化驱动，验收设备使用真实安装的浏览器和模拟视口。 |

四种业务浏览器视口均检查中文回执、次要字段展开和收起、刷新后草稿回填、提交后店长详情、页面宽度、仅访问本机 HTTP(S) 端点及无 JavaScript 异常。日志保存在项目旁 `BeautyLedger-Phase1.1-Local` 中的 `legacy-api-results.log`、`integration-results.log` 和 `browser-all.log`。迁移文件 `app/migrations/001_work.sql` 的 SHA-256 为 `6991f67698ec4be46754a58b183916d137eb7ff7b23a89f6c23e061602f99df3`。

自动化验证使用独立合成库。先按 [WP10a 合成 MySQL 指南](wp10a-database-development.md) 配置显式 `BL1_TEST_*` 环境和 TLS。然后可从 `BeautyLedger-Phase1.1-Local` 使用兼容入口。`scope` 只读，`integration` 清理合成测试记录，`browser` 启动本次专属的测试应用。手工 UAT 仍使用 `Start-UAT.cmd`，旧 `restart` 和 `launcher` 自动化命令已停用。

```powershell
.\venv\Scripts\python.exe -B .\verify.py scope
.\venv\Scripts\python.exe -B -W error .\verify.py integration
.\venv\Scripts\python.exe -B .\verify.py browser --precheck
```

## 四、代码变更与本地提交

| 新增/修改 | 文件 | 内容 |
| --- | --- | --- |
| 新增 | `app/migrations/001_work.sql`、`app/work_db.py` | InnoDB 表、带版本和校验的隔离数据库入口。 |
| 新增 | `app/work_auth.py`、`app/work_ledger.py`、`app/work_seed.py` | 个人账号、权限、记工及审计接口和合成初始化。 |
| 新增 | `app/static/work.js` | 单笔录入、回执、同账号请求恢复及店长列表。 |
| 新增 | `tests/test_work_ledger.py` | MySQL 集成验收。 |
| 新增 | `docs/phase1.1-reuse-matrix.md`、`docs/phase1.1-delivery.md` | 复用依据、测试证据和验收步骤。 |
| 修改 | `app/__main__.py`、`app/main.py` | 双模式入口、业务 HTTPS 和错误脱敏。 |
| 修改 | `app/static/index.html`、`app/static/app.js`、`app/static/styles.css` | 复用 V2 页面外壳及布局，启用记工面板。 |
| 修改 | `requirements.txt`、`README.md`、`tests/browser_smoke.cjs` | 锁定 MySQL 客户端、区分演示和记工入口、扩展实际浏览器覆盖。 |

数据库结构与连接提交 `927b38c`，认证和业务 API 提交 `f0af273`，记工页面、浏览器测试与本报告由独立本地提交交付。完整差异见项目旁 `BeautyLedger-Phase1.1-Local/phase1.1-full.diff`，也可运行 `git diff ac93f1c30df80e77119b79b89912e0669dde32d3..HEAD`。

## 五、人工验收步骤

1. 在同一台 Windows 电脑打开项目旁的 `BeautyLedger-Phase1.1-Local`，运行 `Start-UAT.cmd`，保留窗口。再运行 `Open-UAT.cmd`，使用单独的 Edge 配置打开 `https://127.0.0.1:8871/`。该浏览器配置只为这里的本机开发证书配置公钥校验，系统证书设置无须更改。
2. 从同目录 `uat-logins.json` 的 `dev` 部分读取 `demo-jc-01` 和 `demo-manager` 的合成口令。请留在本机使用。
3. 用 `demo-jc-01` 登录。点「新增服务」，选择日期和服务，按需修改金额，再点「保存草稿」。刷新页面，通过「我的记录」重新打开草稿，修改并保存后点「提交审核」。核对中文回执和「等待审核」状态。
4. 退出并用 `demo-manager` 登录。默认显示「待审核记录」。如上一步用了其他营业日期，在页面修改查看日期。找到刚提交的服务，打开「查看详情」核对实际员工、金额、创建人和提交时间。可以切换「只看异常记录」核对金额提示。
5. 运行同目录 `Stop-UAT.cmd`。程序关闭网页服务，并停止由本次启动的专用 MySQL。再次打开可读回原合成记录。若需回到 V2 演示，停止本轮服务后切换至 `main` 并使用原 README 的 `TEST_ONLY` 启动方式。保留两个合成数据库和功能分支，供后续验收使用。

## 六、未决事项

| 事项 | 状态 | 当前处理 |
| --- | --- | --- |
| 无凭证补录与凭证业务防重 | PENDING_BUSINESS_DECISION | 当前按请求键防止传输重试重复写入。 |
| 每日实际人数及月表金额口径 | PENDING_BUSINESS_DECISION | 仅展示单笔记录。独立的业绩统计仍待确认。 |
| 跨店员工及调店后历史记录权限 | PENDING_BUSINESS_DECISION | 员工仅能使用当前唯一有效门店授权，历史权限待确认。 |
| 审核通过后的更正权限 | PENDING_BUSINESS_DECISION | 已提交后禁止编辑，Manager 只读。 |
| 特殊退款和财务调整审批 | PENDING_BUSINESS_DECISION | 审批和资金流继续待确认。 |

预约关联目前保存可选文本；正式预约校验有待确认。系统保留每笔服务的原价快照，现有提成模块继续独立。本次新增外部费用 S$0。真实门店及负责人首次人工操作验收待执行。
