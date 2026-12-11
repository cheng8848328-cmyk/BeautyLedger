# WP10a 合成 MySQL 与增量迁移

## 配置合成测试

使用独立的本机 MySQL 8.4 实例、空数据目录和专用回环端口。建库前核对实例端口、数据目录及服务器 UUID。测试库固定为 `beautyledger_test`，TLS 证书须验证 `127.0.0.1`。在该库预置 `phase1_scope`，字段为 `id INT PRIMARY KEY`、`marker CHAR(32) NOT NULL`，行 `id=1` 放该库新生成的 32 位小写十六进制标记。运行账号和迁移账号分开。运行账号能读取迁移元数据，业务写权限限于既有应用需要的表，审计表只允许读和追加。迁移账号只在合成库具备所需的 DDL/DML 权限。

| 进程环境变量 | 值 |
| --- | --- |
| `BL1_ENV` | `work-test` |
| `BL1_TEST_MYSQL_DATABASE` | `beautyledger_test` |
| `BL1_TEST_MYSQL_PORT`、`BL1_TEST_MYSQL_SERVER_UUID` | 已核对的独立实例端口及 UUID，来自该实例的 `auto.cnf` 或受控配置 |
| `BL1_TEST_MYSQL_CA`、`BL1_TEST_DB_MARKER` | 该实例的 TLS 信任文件和已预置的库标记 |
| `BL1_TEST_MYSQL_USER`、`BL1_TEST_MYSQL_PASSWORD` | 专用运行账号凭据 |
| `BL1_TEST_MIGRATION_USER`、`BL1_TEST_MIGRATION_PASSWORD` | 专用迁移和测试清理账号凭据 |
| `BL1_TEST_WORK_ORIGIN` | 合成应用的显式回环 HTTPS Origin |
| `BL1_SEED_PASSWORDS`、`BL1_TEST_ACCOUNT_PASSWORDS` | 同一组本次测试用的合成账号密码 JSON，分别供种子和集成用例 |
| `BL1_TEST_PYTHON`、`BL1_TEST_WEB_CERT`、`BL1_TEST_WEB_KEY` | 浏览器运行器启动本次专属应用所用的 Python、HTTPS 证书和私钥路径 |

测试模式只读取上述测试连接配置。原 Phase1.1 本机脚本如果仍仅传 `BL1_MYSQL_*`／`BL1_MIGRATION_*`，测试会拒绝配置。`work-development` 保留原配置入口。凭据通过当前测试进程或受控配置传入，禁止写入 Git、命令历史或终端输出。

在项目根目录使用现有 Python 环境。首次 `apply` 和 `work_seed` 针对已确认的新合成库。种子沿用现有三店六员工夹具，另含店长与 Owner，每个账号独立生成随机密码。

```powershell
python -B -m app.work_db dry-run
python -B -m app.work_db apply
python -B -m app.work_seed
python -B -m unittest discover -s tests
```

整套测试会清理合成记录。测试类预检两套账号的连接及迁移状态，清理和写入前在同一连接重新验证 TLS、库名、服务器 UUID、端口、实际账号及隔离标记。离线可分别运行 `python -B -m unittest discover -s tests -p test_api.py` 和 `python -B -m unittest discover -s tests -p 'test_wp10a*.py'`。

WP1b-1 的运行账号仅增加 `users.enabled` 列的 `UPDATE` 权限。合成测试运行器会设置该权限。账号停复和门店撤权使用目标账号行锁，将状态更新、会话删除、追加审计和请求回执放在同一事务。账号恢复保留现有门店授权和任职。门店启停和账号停复请求都需携带独立的 `request_key`，让服务端拒绝已处理请求的重放。角色和凭据没有正式变更入口，后续任何获批的变更入口必须沿用账号锁及同事务会话撤销。

复验原有 MySQL 回归、浏览器实例预检、恢复和并发保护时，可以让仓库内的运行器启动并清除一个全新的合成实例。命令需要本机已有的 MySQL 8.4、OpenSSL 和 Node.js，使用临时数据目录和临时凭据。

```powershell
python -B tests/run_wp10a_mysql_safety.py --mysqld <mysqld.exe路径> --openssl <openssl.exe路径>
```

Work 模式浏览器测试使用空闲的显式端口。运行 `node tests/browser_smoke.cjs "$env:BL1_TEST_WORK_ORIGIN/" --work --precheck`，验证本次启动的应用进程、HTTPS 与数据库身份。运行器持有该应用的生命周期，每次测试写入都核验运行标识及合成库身份。完整浏览器流程使用尚未设置身份验证器的新合成店长账号。预检与完整浏览器结果分别记录。

## 管理员身份验证

Work 服务启动时需要明确提供 `BL1_MFA_KEY_ID` 和 `BL1_MFA_KEY`。前者是最多 32 位的字母、数字、下划线或短横线标识，后者是独立保管的随机 32 字节密钥，以 64 位十六进制传入。服务不会代为生成密钥。升级或重启须使用相同密钥和标识。密钥应保存在仓库和数据库之外，并纳入受控备份。当前版本只使用一个配置密钥，轮换须另行设计。测试运行器仅对每次新建的合成库生成临时密钥。

003 增加管理员凭据、短期挑战、账号级失败状态、一次性设置授权、恢复代码摘要与预留，以及追加审计。运行账号的 MFA 写权限见合成测试运行器，审计只允许追加。升级后原管理员会话失效，Employee 的既有会话按原有效期处理。

第一个 Owner 须先由业务方现场核实身份。获授权的本地运维使用已明确配置的迁移账号，在私有交互终端运行 `python -B -m app.work_mfa_bootstrap <Owner账号> --identity-verified`，将十分钟内有效的一次性授权直接交给本人。终端输出含设置授权，应避免录屏和记录输出。首个 Owner 确认设置后，数据库永久关闭这个启动入口。已完成 MFA 的 Owner 可通过 `POST /api/auth/mfa/owner-enrollment` 为本主体内尚未绑定的另一位 Owner 发放初始授权。

店长的首次设置和重置后设置都由当前获准、已完成 MFA 的 Owner 在原门店权限面板发放设置授权，经独立渠道交给本人。设置挑战可在授权到期前重新开始，只有正确验证码和恢复代码保存确认一同完成时才消耗授权。

同一账号只保留一个活跃登录挑战。验证码第 5、10、15 次连续失败分别触发 60 秒、5 分钟和 15 分钟冷却，第 20 次锁定当前验证器。成功完成 MFA 后清除失败状态。恢复代码仍有独立限速。若 Owner 只剩最后一条恢复代码，可在密码登录页选择「更换管理员验证器」。这条路径会预留恢复代码，确认更换后才原子消费并切换凭据。取消或到期会在后续验证时安全释放预留。用于普通登录的恢复代码会在签发会话时立即消费。

TOTP 登录和 Owner 更换验证器共用同一账号状态。验证先锁定账号并检查冷却和锁定，再写入本次尝试，最后比较验证码。正确验证码撤销本次预记，保留防重放和会话操作的事务边界。错误验证码直接提交计数、冷却或锁定以及挑战状态。限速状态写入失败时拒绝验证。账号冷却、锁定和 TOTP 挑战达到上限的审计在安全事务提交后追加。审计不可用时，以请求编号记录应用告警，审计事件可能缺失，已提交的限速状态仍生效。

真实 MySQL 回归在运行器自建并核验身份的合成库内用临时触发器注入写入异常。测试覆盖限速审计失败、限速状态写入失败、并发累计，以及首次 Owner 授权并发签发、绑定并发确认和授权消费后的回滚。

## 编号与状态

- `001_work.sql` 保留原文件与业务定义，运行器固定校验它和 `001_work.schema.json` 各自的指纹。后续从 `002_<name>.sql` 连续追加，首次执行前以 LF 换行保存。已执行文件及其结构合同保留原字节和名称。
- 普通 SQL 文件用单独一行 `-- statement` 分隔 DML。支持本库 InnoDB 单表 `INSERT INTO`、`UPDATE … SET`、`DELETE FROM`。语句可保留尾分号。数据改动与已执行记录同事务提交。
- DDL 版本用单独一行 `-- statement` 分隔语句，每张目标表只允许一条 `CREATE TABLE … ENGINE=InnoDB` 或本库 InnoDB 的 `ALTER TABLE … ADD`。配对 `NNN_<name>.schema.json`，用 `before`、`after` 两个映射保存各表的完整 `SHOW CREATE TABLE` 定义。新建表的 `before` 值为 `null`。合同和 SQL 一并校验，比较时忽略会随插入变化的表级自增计数。
- `python -B -m app.work_db status` 和 `dry-run` 只读迁移状态，输出环境、主机、端口、库名、版本、已应用、待应用、中断项和保存的写入门禁状态。它们不核验物理结构。无参数默认执行 `status`。
- 已开放写入且有待执行迁移的库须先运行 `python -B -m app.work_db maintenance`。Operator 使用 `python -B -m app.work_db verify` 复验已迁移的恢复库。该命令排空已有事务，提交维护状态，核验历史、四张控制表和全部已应用业务表，再提交开放状态。它只写门禁，不应用迁移或修补结构。无待执行迁移时，`apply` 走相同的结构复验。结构不符或核验中断时，若能确认并更新门禁，则保持已提交的维护状态。无法确认隔离标记或门禁的库由 Runtime 拒绝访问。 [MySQL 8.4 行锁读取](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html)
- 控制面由 `phase1_scope`、`phase1_schema_versions`、`phase1_migration_state` 和 `phase1_migration_attempt` 组成。完成受管理 DDL 的库须保留空的尝试表或合法的在途记录。Schema 验证在同一连接持有表级元数据读锁，覆盖比较至开放提交。迁移命名锁串行化 Operator 指令。迁移历史和最新成功记录仍在同一事务提交。 [MySQL 8.4 元数据锁](https://dev.mysql.com/doc/refman/8.4/en/metadata-locking.html)
- Work 启动、合成浏览器预检以及新的 Runtime 连接均须核验实际结构。应用可复用已验证的连接。每次业务事务仍在同一连接检查数据库身份、共享门禁、完整迁移历史和门禁时点。新连接或门禁时点变化触发全量物理复验。门禁处于维护态的请求返回 503。
- 仅对已停写、可核验且只含旧 001 历史的合成库，允许显式使用 `maintenance --adopt-legacy`，再执行 `apply`。原应用时间保留。采用中断需重新执行显式采用，再继续执行迁移。

### 隔离恢复

为每个目标库预置独立、绝对路径的 `BL1_RESTORE_DIRECTORY`。该路径位于 MySQL 数据目录和备份范围之外，由 Operator 系统身份写入，并向独立的 Runtime 系统身份只读开放。目录和父目录的访问控制应同时阻止 Runtime 替换文件或更改指向目标的路径。Operator 进程分别配置迁移和 Runtime 数据库凭据，以同一目标的 Runtime 权限完成核对。Runtime 进程只需要自己的数据库凭据。不同目标不要共用目录。

1. 使用 `python -B -m app.work_restore_executor export <archive>` 生成绑定目标与冻结合同的数据备份。备份目录须由恢复服务控制。备份含真实业务及认证数据时，应采用部署方的访问控制、加密及保留策略。
2. 核对恢复点，隔离其他写入端，以专用系统服务身份执行 `python -B -m app.work_restore_executor restore <archive>`。该命令持久化外部恢复世代及备份摘要，提交 MySQL 维护门禁排空已有事务，随后使用专用导入身份在单个 InnoDB 事务中替换受控表数据。导入期间保留外部门禁并强制写入 MAINTENANCE。成功返回的操作 ID 仍处于待核准状态。
3. 检查恢复点、业务数据和权限证据。由核准人明确执行 `python -B -m app.work_db verify --restore-operation <id>`。该命令只允许当前已完成的导入，重新核对迁移历史、四张控制表、二十张业务表及实际授权。提交 OPEN 后才公布该世代的外部核准。
4. 检查 `/api/ready` 再恢复流量。`/api/health` 保留数据库就绪语义。`/api/live` 仅报告服务进程存活。失败后仍保留外部门禁。换用同一受控路径重新执行完整恢复，再明确核准新操作。单独运行 `restore-begin` 不授予导入权限。

导入服务单独读取 `BL1_RESTORE_MYSQL_USER` 和 `BL1_RESTORE_MYSQL_PASSWORD`，Runtime 和普通操作者不得读取这组凭据。导入账号在目标库具备 SELECT，只对受控恢复表具备 INSERT 和 DELETE。核准账号在目标库具备 SELECT，只对门禁的 `mode`、`updated_at` 具备列级 UPDATE。普通 DBA 使用只读权限。迁移服务所需的 DDL 与 DML 凭据同样须隔离在受控迁移服务。运行恢复命令与修改恢复世代文件的操作系统权限由部署方分别授予。Windows 需要管理员验证服务目录及父目录 ACL。POSIX 应配置相应的受限组和目录继承。

这条路径只支持原目标及相同冻结合同的数据恢复。原始 MySQL SQL 导入、物理数据目录替换和从零恢复实例属于独立的基础设施应急操作。紧急访问期间必须在基础设施层隔离 Runtime，先建立或保留独立恢复门禁，完成数据导入与核对后再授权连接。具有无限制权限的基础设施管理员仍能直接还原数据库。应用无法识别一个未登记且外部证据未变的特权还原。外部世代目录不应随数据库快照回滚。

Operator 验证使用专用会话。MySQL 的元数据锁及 InnoDB 行锁等待分别配置为 3 秒。验证在获取身份后有 25 秒总限时，阻塞时由同一 Operator 账号的独立会话终止验证连接，并在报告超时前确认目标会话消失。该账号仅终止自己的验证会话，无需全局管理权限。如果数据库通信故障导致无法确认终止，命令报告该状态，仍需观察持久门禁和外部核准后再启动 Runtime。 [MySQL KILL](https://dev.mysql.com/doc/refman/8.4/en/kill.html)

Runtime 不应具备 DDL 权限。Operator 在迁移维护流程内执行 DDL。具有直接权限的 Operator 或 DBA 仍可在应用之外修改 Schema。应用持有元数据锁期间，影响已验证表定义的 DDL 需要等待。提交后的既有连接依赖已批准的维护流程，不持续扫描以检测绕过门禁的 DBA 变更。运维须把备份还原和直连 DDL 纳入同一隔离流程。

## 中断后的处理

保持维护状态，核对目标、错误号与文件指纹，再用相同文件查看 `status`。DML 失败会回滚当次数据及版本记录。MySQL DDL 可能隐式提交，运行器先持久化尝试记录，重启时核对同一指纹与实际结构，只在完整匹配时补登记，已核验步骤无需重做。部分 001 结构缺少尝试记录、结构与合同不符或历史与最新成功记录不一致时，需人工对照可信保护点。已应用文件及历史记录保留，修复条件后按原文件重试。 [MySQL 隐式提交](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html)
