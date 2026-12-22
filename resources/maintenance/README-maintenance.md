# qTrading 数据库离线维护工具

本目录提供 qTrading 主程序无法启动时的数据库诊断/备份/恢复入口，直接调用 embedded PostgreSQL sidecar binary，不依赖主程序运行。

> **危险操作提示**：`restore`（默认模式）会替换当前数据目录（原目录保留为 `.bak-<时间戳>`），`reset-password` 会覆盖密码文件。执行前必须完全退出 qTrading；执行 `restore` 前确认备份文件可用；在确认新数据可用前保留 `.bak-*` / `.restore-*` 目录（它们是唯一回滚点）。

## 适用场景

- qTrading 主程序启动失败，怀疑 embedded PostgreSQL 数据目录损坏
- 需要备份数据库（一致性快照，建议在主程序停止状态下执行）
- 需要从备份文件恢复数据库（成功后自动切换为当前数据目录，详见下文 restore 说明）
- 需要重置 postgres 密码（密码文件缺失、不可解密或与数据库不匹配）
- 诊断 sidecar / PostgreSQL 状态（postmaster.pid 残留、锁文件、版本不匹配等）

## 前置条件

- 已通过 **embedded variant** 安装包安装 qTrading（standard variant 不含 sidecar binary）
- sidecar binary 位于 `<安装目录>\_internal\sidecars\qtrading-pg-sidecar.exe`（Windows）或 `_internal/sidecars/qtrading-pg-sidecar`（Linux/macOS）
- 维护类命令（`restore` / `stop` / `maintenance-shell` / `reset-password`，以及离线模式 `dump`）需持有维护锁：qTrading 与 sidecar 必须完全退出，否则返回 exit 50
- 下文的默认数据目录与日志路径，仅在未在应用配置中自定义 `embedded_pg_data_root` / `embedded_pg_log_dir` 时成立（见「默认数据目录」）

## 使用方法

### Windows

```cmd
cd "<安装目录>\resources\maintenance"
set QTRADING_PG_DATABASE=<库名>
qtrading-db-maintenance.bat <command> [args]
```

### Linux / macOS

```bash
cd "<安装目录>/resources/maintenance"
./qtrading-db-maintenance.sh --database <库名> <command> [args]
# 或：export QTRADING_PG_DATABASE=<库名>
```

> `<库名>` 必须与应用配置 `embedded_pg_database` 一致（默认 `qtrading`），详见「业务库名（必填）」。

## 命令列表

| 命令 | 说明 | 参数 |
|------|------|------|
| `status` | 查询 embedded PostgreSQL 状态（state.json + postmaster.pid 活性 + 锁探测） | 无 |
| `doctor` | 诊断数据目录/版本/锁/上次异常退出，输出 doctor JSON | 无 |
| `dump <file>` | 备份**指定业务库**到文件（PostgreSQL custom format；运行中实例直连，离线时启动临时实例）；stdout 无输出，完成提示（`备份完成：<输出路径>`）走 stderr | `--database <库名>`（必填）、输出文件路径 |
| `restore <file>` | 从备份文件恢复**指定业务库**；默认采用原子切换（成功后替换当前数据目录，原目录改名为 `.bak-<时间戳>` 保留），详见「安全注意事项」第 2 条；成功后向 stdout 输出一行目标数据目录路径 | `--database <库名>`（必填）、输入文件路径 |
| `stop` | 停止运行中的 PostgreSQL（分级停止：smart 25s → fast 5s → kill） | 无 |
| `maintenance-shell` | 启动临时维护实例，在 stdout 输出单行 JSON（`psql_path` 与 `connection_string_redacted`，密码段固定 `***`）；连接串/psql 提示中的库名取 `--database` 传入值 | `--database <库名>`（必填） |
| `version` | 显示 sidecar 版本与构建元数据 | 无 |
| `help` | 显示帮助 | 无 |

> 维护脚本未路由 `reset-password`（重置 postgres 密码）命令。密码文件缺失/不可解密/密码不匹配时，在 qTrading 完全退出且数据目录已初始化（`PG_VERSION` 存在）的前提下，直接调用 sidecar binary：`"<安装目录>\_internal\sidecars\qtrading-pg-sidecar.exe" reset-password --data-dir "<数据目录>" [--username "<角色>"]`（Linux/macOS 用对应 `_internal/sidecars/qtrading-pg-sidecar`）。`--username` 可选，默认 `postgres`；自定义超级用户名实例须与既有 PGDATA 超级用户一致。成功后重启 qTrading，并重新 `dump` 建立新备份；完整分流见 `docs/guides/how-to.md` §9.9（源码仓库路径，安装包内不含该文档）。

## 输出契约（dump / restore / maintenance-shell）

三个命令均为成功 exit 0，stdout 仅承载机器可解析的结果，进度与交互提示一律走 stderr（Windows 与 Linux/macOS 行为一致）：

- **`dump`**：stdout 无输出；备份完成时 stderr 打印 `备份完成：<输出路径>`。
- **`restore`**：成功后 stdout 输出一行目标数据目录（绝对路径，分隔符统一为 `/`，Windows 的 `\` 亦归一化）；默认原子切换时报告当前数据目录，显式 `--target-data-dir` 时报告该目标目录。失败时不输出该行——含临时实例停止结果不可证明的情形（恢复成功为 exit 20；恢复同时失败则保留原错误码，如 exit 30；均不切换、不清理、不报告成功，见「安全注意事项」第 2 条）。目标目录不满足资源预检（文件系统为 FAT32/exFAT/网络盘、网盘同步路径、磁盘剩余 <500MB、目录不可写）时，在 `initdb` 之前以 exit 15 失败并清理本次申请的恢复目录。
- **`maintenance-shell`**：临时实例就绪后 stdout 输出一行 JSON，字段为 `psql_path`（内置 psql 可执行文件路径）与 `connection_string_redacted`（形如 `postgresql://postgres:***@127.0.0.1:<随机端口>/<库名>`，库名取 `--database` 传入值，密码段固定 `***`，不输出明文密码）；连接串、psql 命令行、密码文件位置及按 Enter 结束等提示均走 stderr。按 Enter 或 stdin 到达 EOF 后停止实例并退出。

失败时按 sidecar 退出码语义返回：2 参数错误、10 binaries 安装失败、11 initdb 失败、12 临时实例启动失败、13 `maintenance-shell` JSON 输出失败、15 资源预检失败（restore 目标目录所在卷不满足要求）、16 密码文件不可用、20 停止失败（临时实例停止结果不可证明）、30 备份/恢复失败、40 数据目录异常、50 维护锁冲突或该 PGDATA 存在活实例（具体以各命令实际执行路径为准）。旧版本文档曾描述 `maintenance-shell` 的 stdout 无输出，依赖该旧行为的脚本需改为解析上述 JSON。

## 默认数据目录

脚本自动使用 platformdirs 默认路径作为 `--data-dir`：

- **Windows**: `%LOCALAPPDATA%\qTrading\qTrading\postgres\16\data`
- **Linux**: `~/.local/share/qTrading/postgres/16/data`（或 `$XDG_DATA_HOME/qTrading/postgres/16/data`）
- **macOS**: `~/Library/Application Support/qTrading/postgres/16/data`

> Windows 上 platformdirs 默认追加 author（= `appname`），因此路径为 `qTrading\qTrading` 两层；Linux/macOS 忽略 author，保持单层。

如需操作其他数据目录，直接调用 sidecar binary 并显式传 `--data-dir`：

```cmd
"<安装目录>\_internal\sidecars\qtrading-pg-sidecar.exe" status --data-dir "D:\custom\pgdata"
```

> 若曾在应用配置中自定义 `embedded_pg_data_root`（数据目录）或 `embedded_pg_log_dir`（日志目录），脚本的上述默认路径不再适用：`status` 会指向空目录并显示 `not_initialized`，`doctor` 会报 `initialized: false`（`state_file: missing`），`restore` 也会作用在错误目录。此时一律直接调用 sidecar binary 并显式传 `--data-dir`。内置 PostgreSQL 主版本以安装包随附的 sidecar 为准（当前默认 `16`），升级主版本后路径中的版本号需相应调整。

## 业务库名（必填）

`dump` / `restore` / `maintenance-shell` 必须显式指定业务库名（sidecar `--database`）。脚本**不内置默认库名**，也不会静默回落到 `qtrading`：否则自定义 `embedded_pg_database` 的部署会把备份/恢复作用到错误库——轻则得到空备份，重则把旧备份写进非应用库却误以为已回退。

取值必须与应用配置 `embedded_pg_database` 一致：

- **默认部署**：`embedded_pg_database = qtrading`
- **自定义部署**：填写应用配置中的 `embedded_pg_database`（设置界面 / 配置文件），不要凭安装包默认值猜测
- **Linux / macOS**：`--database <库名>` 或 `export QTRADING_PG_DATABASE=<库名>`（前置参数优先）
- **Windows**：`set QTRADING_PG_DATABASE=<库名>`

`status` / `doctor` / `stop` / `version` 不访问业务库，无需提供库名。

脚本与 sidecar 分层校验：脚本先校验必填、安全标识符、维护库/测试库误用，sidecar 再对库名做标识符白名单校验（`[A-Za-z_][A-Za-z0-9_]*`，长度 ≤ 63）。脚本拒绝以下误用：

- 维护库 `postgres` / `template0` / `template1`：不承载业务数据，误用会得到空备份或恢复失败
- 测试库 `test` / `test_*` / `*_test`（含测试配置常用的 `test_astock`）：避免生产维护流程误碰测试数据

### 升级 / 回退 / 自定义库分流

1. **升级前保护**：按当前配置库名执行 `dump` 建立备份。Linux/macOS：`--database qtrading dump <备份文件>`；Windows：先 `set QTRADING_PG_DATABASE=qtrading`，再 `dump <备份文件>`（自定义库换成实际库名）。
2. **升级后回退**：`restore` 必须带**与备份时相同**的库名。若升级过程修改了 `embedded_pg_database`，先把应用配置改回备份库名再 `restore`；恢复到升级后的新库名不会被应用读取，只会造成“回退已成功”的假象。恢复后保留 `.bak-*` 目录作为回滚点，确认应用可启动且数据正确后再清理。
3. **自定义库日常维护**：每次 `dump` / `restore` / `maintenance-shell` 都带同一个自定义库名；不要使用 `qtrading`，否则备份为空/恢复落空。
4. **跨库改名/导入**：脚本不做库名重写。需要把数据导入另一库名时，先 `maintenance-shell` 用 psql 导出/导入，或显式创建目标库后 `restore` 并通过应用配置指向它；不要仅改 `--database` 就期待原库数据被“搬走”。

## 超级用户名

`dump` / `restore` / `maintenance-shell` 默认以超级用户 `postgres` 连接，此时脚本不传 `--username`（行为与旧版脚本一致）。若应用配置自定义了 `embedded_pg_username`（非 `postgres`），必须显式指定用户名，否则 sidecar 会按默认超级用户连接而认证失败：

- **Linux / macOS**：`./qtrading-db-maintenance.sh --username <user> dump <file>`，或设置环境变量 `QTRADING_PG_USERNAME=<user>`
- **Windows**：`set QTRADING_PG_USERNAME=<user>` 后执行 `qtrading-db-maintenance.bat <command> [args]`

前置参数 `--username` 优先于环境变量；两者均未设置时按 `postgres` 处理（不追加 `--username`）。用户名须为安全标识符（`[A-Za-z_][A-Za-z0-9_]*`，长度 ≤ 63，与 sidecar / Python 侧校验一致）；脚本在调用 sidecar 前即拒绝其他取值，避免空格、通配符或命令元字符被解析为额外参数。

## 安全注意事项

1. **dump 的在线/离线模式**：主程序运行时 `dump` 直连运行中的实例执行 `pg_dump`（其输出为事务级一致性快照）；若希望备份与当前应用状态严格对应，或应用已无法正常响应，建议先 `stop`，由 sidecar 启动离线临时实例再备份（离线模式需持有维护锁）
2. **restore 采用原子切换**：先恢复到数据目录同级的 `<数据目录名>.restore-<时间戳>` 临时目录，全部成功后**自动切换为当前数据目录**，旧目录改名为 `<数据目录名>.bak-<时间戳>` **保留为备份（原数据不被销毁）**，确认恢复无误后可自行清理；恢复中途失败（含健康检查失败）时，**仅当临时实例停止已证明**才自动清理临时目录、原数据目录不受影响。**停止未证明例外（不限 exit 20）**：临时实例停止结果不可证明时，一律不切换目录、不自动清理、不报告成功，`.restore-*`（或 `--target-data-dir` 指定目录）原地保留——可能仍被 postgres 进程占用，且是唯一恢复成果，**不得手动删除或清理**，待确认无 postgres 进程占用后再按 `docs/guides/how-to.md` §9.9.2 评估恢复使用或后续处理。该例外按恢复本身结果分两种：恢复成功但停止未证明 → exit 20；恢复失败且停止也未证明 → 保留**原恢复失败错误码**（如 `pg_restore`/健康检查失败的 exit 30、临时实例启动失败的 exit 12），同样不清理、不切换、不报成功。**切换阶段例外**：旧目录改名失败时，原目录与 `.restore-*` 临时目录均原地保留；旧目录改名成功但新目录切换失败时，sidecar 会尝试回滚，若回滚也失败，原数据仅存于 `.bak-<时间戳>`，需手动改名恢复——确认新库可正常启动并使用前，不得删除任何 `.bak-*` / `.restore-*` 目录。如需恢复到指定目录而不切换当前目录，直接调用 sidecar binary 并传 `--target-data-dir <新目录>`（目标目录须为空，不存在亦可；成功后需自行让应用指向该目录）
3. **维护锁前置**：`restore` / `stop` / `maintenance-shell` / `reset-password` 及离线 `dump` 均需维护锁，qTrading 或另一维护进程运行中会拒绝（exit 50）；先正常关闭 qTrading，存在活实例时再 `stop`
4. **操作前备份**：任何破坏性操作前先 `dump` 备份当前数据目录（凭证已丢失时 `dump` 不可用，见「故障排查」exit 16 行；数据目录损坏时 `dump` 也可能失败）
5. **备份文件安全**：`dump` 输出为未加密的 PostgreSQL custom format 文件，请勿放入云同步目录（OneDrive / iCloud / 网盘）或共享盘，也不要通过不受控渠道传输
6. **日志位置**：默认 sidecar 日志在 `<app data>/postgres-logs/sidecar.log`（Windows 的 `<app data>` 为 `%LOCALAPPDATA%\qTrading\qTrading`），service 日志在同目录 `embedded-pg-service.log`

## 故障排查

| 现象 | 可能原因 | 处理 |
|------|---------|------|
| `sidecar binary not found` | 使用了 standard variant 安装包 | 改用 embedded variant 安装包，或联系分发方 |
| `status` 显示 `not_initialized` | 数据目录未初始化（首次启动前），或脚本默认路径与实际配置的数据目录不一致 | 首次启动前属正常现象，启动 qTrading 会自动 initdb；若应用此前可正常使用，按「默认数据目录」核对自定义 `embedded_pg_data_root` 并显式传 `--data-dir` |
| `doctor` 报告 `state_file: corrupted` | state.json 损坏（异常退出/磁盘错误） | 按 doctor 输出指引修复，必要时从备份恢复 |
| `stop` / `restore` / `maintenance-shell` / `reset-password` 返回 exit 50 | 维护锁被持有（qTrading 或另一维护进程正在使用该 PGDATA），或该 PGDATA 仍有活实例（如 sidecar 崩溃/被 kill 后残留的孤儿 postgres） | 先正常关闭 qTrading（必要时先 `stop`）再试；若应用已关闭仍返回 50，按 sidecar 提示执行 `stop --data-dir <数据目录>` 确认实例已停止后重试；若为残留的维护进程/维护实例，结束该进程后重试 |
| `dump`/`restore` 等返回 exit 16，报「密码文件缺失…走 reset-password 流程」 | `runtime/password` 缺失、为空或不可解密（跨机器/账号复制后 DPAPI 无法解密）；数据目录本身未必损坏 | 先 `doctor` 确认 `issues` 无数据损坏项，再按 `docs/guides/how-to.md` §9.9 走 reset-password 分流（注意：此时 `dump` 补做备份也不可用，恢复只能依赖既有备份文件） |
| `dump` / `restore` / `maintenance-shell` 报「business database name is required」或「invalid database」 | 未提供 `--database` / `QTRADING_PG_DATABASE`，或库名不是安全标识符 | 按「业务库名（必填）」传入与应用配置 `embedded_pg_database` 一致的库名（默认 `qtrading`）；`status` / `doctor` / `stop` / `version` 不需要库名 |
| `dump` / `restore` 返回 exit 30 | 备份/恢复执行失败：备份文件不存在或损坏、版本不兼容、数据目录未初始化（`dump` 无可备份数据）、`--target-data-dir` 目标非空、`pg_dump`/`pg_restore` 失败、恢复目录切换失败 | 核对输入文件路径与完整性；`.partial` 仅在未保留为备份成果时清理；恢复临时目录仅在**临时实例停止已证明**时自动清理，停止未证明（含恢复本身失败）时保留目录且仍返回原错误码，切换阶段失败的保留物处理见「安全注意事项」第 2 条 |
| `restore` 返回 exit 20 | 恢复数据已写入但临时实例停止结果不可证明（停止状态未确认） | 不切换、不清理、不报告成功；`.restore-*` 目录保留且是唯一恢复成果，不得手动删除——先确认无 postgres 进程占用，再按 `docs/guides/how-to.md` §9.9.2 评估恢复使用或后续处理 |
| 应用启动时 sidecar `run` 返回 exit 40 / `doctor` `issues` 报 pg_control/WAL 损坏、关键文件缺失 | 数据目录损坏 | 按 `docs/guides/how-to.md` §9.9.2 恢复路径处理：先确认备份文件与 `.bak-*`/`.restore-*` 目录等恢复点，再执行 restore；若密码文件同时不可用且无法 reset-password，则无自动恢复路径——移走损坏目录后由应用全新初始化，库内数据不可恢复 |

## 相关文档

- sidecar 命令详细语义（源码仓库）：`sidecars/qtrading-pg-sidecar/src/cli.rs`
- 离线维护完整流程与故障分流（源码仓库）：`docs/guides/how-to.md` §9

> 以上为源码仓库内路径；安装包的 `resources/maintenance` 目录仅包含维护脚本与本 README，不含 `docs/` 与 `sidecars/` 源码。
