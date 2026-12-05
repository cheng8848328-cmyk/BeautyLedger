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

Work 模式浏览器测试使用空闲的显式端口。运行 `node tests/browser_smoke.cjs "$env:BL1_TEST_WORK_ORIGIN/" --work --precheck`，验证本次启动的应用进程、HTTPS 与数据库身份。运行器持有该应用的生命周期，每次测试写入都核验运行标识及合成库身份。移除 `--precheck` 可运行完整浏览器流程。预检与完整浏览器结果分别记录。

## 编号与状态

- `001_work.sql` 保留原文件与业务定义，运行器固定校验它和 `001_work.schema.json` 各自的指纹。后续从 `002_<name>.sql` 连续追加，首次执行前以 LF 换行保存。已执行文件及其结构合同保留原字节和名称。
- 普通 SQL 文件用单独一行 `-- statement` 分隔 DML。支持本库 InnoDB 单表 `INSERT INTO`、`UPDATE … SET`、`DELETE FROM`。语句可保留尾分号。数据改动与已执行记录同事务提交。
- 每个新 DDL 版本含一条 `CREATE TABLE … ENGINE=InnoDB` 或本库 InnoDB 的 `ALTER TABLE … ADD`。配对 `NNN_<name>.schema.json`，用 `before`、`after` 两个映射保存该表的完整 `SHOW CREATE TABLE` 定义。新建表的 `before` 值为 `null`。合同和 SQL 一并校验，比较时忽略会随插入变化的表级自增计数。
- `python -B -m app.work_db status` 和 `dry-run` 只读迁移状态，输出环境、主机、端口、库名、版本、已应用、待应用、中断项和写入状态。无参数默认执行 `status`。
- 已开放写入的合成库需先执行 `python -B -m app.work_db maintenance`，待进行中的事务排空后再执行 `apply`。迁移运行器串行执行。每次迁移完成后，历史和独立的最新成功记录一起提交。所有已应用的目标结构核验通过后才恢复写入。 [MySQL 8.4 行锁读取](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html)
- 仅对已停写、可核验且只含旧 001 历史的合成库，允许显式使用 `maintenance --adopt-legacy`，再执行 `apply`。原应用时间保留。旧版本程序和直连维护脚本不参与新门闩，兼容性处理前应先停止这些写入端。

## 中断后的处理

保持维护状态，核对目标、错误号与文件指纹，再用相同文件查看 `status`。DML 失败会回滚当次数据及版本记录。MySQL DDL 可能隐式提交，运行器先持久化尝试记录，重启时核对同一指纹与实际结构，只在完整匹配时补登记，已核验步骤无需重做。部分 001 结构缺少尝试记录、结构与合同不符或历史与最新成功记录不一致时，需人工对照可信保护点。已应用文件及历史记录保留，修复条件后按原文件重试。 [MySQL 隐式提交](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html)
