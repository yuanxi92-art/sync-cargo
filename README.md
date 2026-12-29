# SyncCargo

**通用接口同步工具** · 配置驱动的 HTTP 接口 → 数据库同步工具

Config-driven HTTP API → database sync tool for **SQL Server, MySQL, Oracle, PostgreSQL and SQLite**.
Desktop GUI + CLI, 7 pagination styles, 7 auth modes, retries, incremental sync, idempotent upsert.

接口是谁家的、返回什么字段、写到哪张表，全部由一份 JSON 配置决定；程序里不写死任何平台、业务分类或字段。

---

## 功能一览

| 环节 | 支持 |
| --- | --- |
| 请求 | GET / POST / PUT / PATCH；请求体 `none` / `form` / `multipart` / `json` / `raw`；参数可放 query / header / body |
| 鉴权 | 无、Basic、Bearer、API Key（header/query/body）、自定义签名（MD5/SHA1/SHA256/SHA512 + HMAC，模板拼串、时间戳秒/毫秒、附加字段、hex/base64）、先登录换 Token、OAuth2 客户端凭证 |
| 分页 | `none` / `page` / `offset` / `cursor` / `next_link` / `link_header` / `record_cursor`；支持步长、短页判定、`strict_total` 总数校验、最大页数保护 |
| 响应 | 任意记录路径（`data.list`、`items`、`$.data[*]`，留空=响应本身是数组）；业务码校验、错误信息、总数 |
| 增量 | 全量 / 用上次成功游标作参数 / 按时间倒序遇旧数据停止；游标只在整轮成功后推进 |
| 映射 | 自动建列（按实际返回拍平），或静态映射：嵌套路径、`parent.` 上层字段、`a|b|c` 多候选取非空、常量与模板列、`@md5:列A,列B` / `@row_md5` 哈希列、14 种清洗动作可串联 |
| 结构 | 子数组展开成多行；表不存在自动建表；新字段自动补列（流式 upsert） |
| 写入 | `upsert` 按主键有则更新无则新增（批内重复主键自动合并）、`append` 仅追加、`refresh` 清表重写（失败回滚） |
| 运行 | 批大小、提交间隔、超时重试退避、限速、失败明细日志、按间隔/每天定时、多套配置档案 |
| 数据库 | SQL Server（pymssql）、MySQL（PyMySQL）、Oracle（Thin，无需 Instant Client）、PostgreSQL（psycopg2）、SQLite（内置） |

## 快速开始

```powershell
# 1. 安装依赖（Python 3.10+）
pip install -r requirements.txt

# 2. 启动界面
python main.py

# 3. 或用命令行跑内置示例（写本地 SQLite，开箱即跑）
python main.py --cli --config configs\示例1_文章列表_自动建列_SQLite.json --run
```

界面共 7 个页签：**① 数据源 → ② 鉴权 → ③ 分页与响应 → ④ 字段映射 → ⑤ 数据库 → ⑥ 运行 → ⑦ 计划**。
第一次用建议先「载入模板」，把第 ⑤ 页的数据库换成自己的，点「测试接口 → 预览数据 → 开始同步」。

完整操作手册见 **[docs/使用说明书.docx](docs/使用说明书.docx)**；字段级参考见 **[docs/配置参考.md](docs/配置参考.md)**。

## 命令行

```text
python main.py --cli --config <配置.json> --check         只校验配置
python main.py --cli --config <配置.json> --test          测接口连通与鉴权
python main.py --cli --config <配置.json> --preview 20    预览前 20 条及将写入的列
python main.py --cli --config <配置.json> --db-test       只测数据库连接
python main.py --cli --config <配置.json> --make-columns  按实际数据推断列并写入 columns.json
python main.py --cli --config <配置.json> --run           正式同步
python main.py --cli --config <配置.json> --set-kv target.table TEST --run   临时覆盖配置项（不写盘）
```

退出码：`0` 成功 · `1` 配置错误 · `2` 接口/预览失败 · `3` 数据库连接失败 · `4` 有写入错误 · `5` 同步异常 · `6` 配置不存在 · `7` 未预期异常。

## 打包

```powershell
python -m PyInstaller 通用接口同步工具.spec --noconfirm
```

产物在 `dist\通用接口同步工具\`（onedir 模式），打包后运行 `通用接口同步工具.exe --drivercheck` 自检驱动。

## 自测

```powershell
python docs\selftest_mock.py       # 假接口：POST 表单+签名+分页+子数组展开；GET+Bearer+offset+自动建列；POST 原始文本+next_link
python docs\selftest_deep.py       # 深度专项：7 种分页/7 种鉴权/重试/类型推断/调度器/四库保真与回滚/CLI（80 项）
python docs\selftest_fidelity.py   # 逐行保真、长文本、断线恢复、方言类型映射、日志保留
python docs\selftest_real_db.py    # 真实 MySQL / Oracle（需本地库，见文件头环境变量）
python docs\selftest_stress.py     # 大数据量与多轮稳定性
python docs\selftest_ui.py         # 离屏界面自检
```

真实库测试的连接参数通过环境变量覆盖：`STRESS_MSSQL_HOST/PORT/DATABASE/USER/PASSWORD`、`STRESS_MYSQL_*`、`STRESS_ORACLE_*`、`SYNC_TEST_PASSWORD`。

## 目录结构

```text
main.py            入口（界面 / --cli / --uicheck / --drivercheck / --selftest）
app/               源码：constants jsonx template auth source config mapping dbs sync scheduler cli ui ui_widgets
presets/           内置模板（GET 列表自动建列 / GET 分页字段映射 / POST 表单签名分页 / 子数组展开嵌套映射）
configs/           可直接运行的示例配置（写本地 SQLite）
docs/              使用说明书、配置参考、设计说明、自测脚本
config.json        默认空白任务
通用接口同步工具.spec  PyInstaller 打包脚本
```

## 第三方开源组件与出处

本项目的业务代码为原创，运行时构建在下列开源项目之上，在此一并致谢并保留其许可要求：

| 组件 | 用途 | 许可证 | 项目地址 |
| --- | --- | --- | --- |
| [Qt for Python / PySide6](https://doc.qt.io/qtforpython/) | 桌面界面（Qt 6） | LGPL-3.0 | https://code.qt.io/cgit/pyside/pyside-setup.git |
| [requests](https://requests.readthedocs.io/) | HTTP 客户端 | Apache-2.0 | https://github.com/psf/requests |
| [urllib3](https://urllib3.readthedocs.io/) | requests 底层连接池与重试 | MIT | https://github.com/urllib3/urllib3 |
| [pymssql](https://pymssql.readthedocs.io/) | SQL Server 驱动（含 FreeTDS） | LGPL-2.1 | https://github.com/pymssql/pymssql |
| [PyMySQL](https://pymysql.readthedocs.io/) | MySQL 驱动 | MIT | https://github.com/PyMySQL/PyMySQL |
| [python-oracledb](https://python-oracledb.readthedocs.io/) | Oracle Thin 驱动 | Apache-2.0 / UPL | https://github.com/oracle/python-oracledb |
| [psycopg2-binary](https://www.psycopg.org/) | PostgreSQL 驱动 | LGPL-3.0 | https://github.com/psycopg/psycopg2 |
| [cryptography](https://cryptography.io/) | 加密原语（oracledb Thin 依赖） | Apache-2.0 / BSD-3-Clause | https://github.com/pyca/cryptography |
| [certifi](https://certifi.io/) | CA 根证书包 | MPL-2.0 | https://github.com/certifi/python-certifi |
| [charset_normalizer](https://github.com/Ousret/charset_normalizer) | 响应编码识别 | MIT | https://github.com/Ousret/charset_normalizer |
| [PyInstaller](https://pyinstaller.org/) | 打包为 Windows 可执行文件 | GPL-2.0 + bootloader exception | https://github.com/pyinstaller/pyinstaller |
| [SQLite](https://sqlite.org/) / Python `sqlite3` | 本地库 | Public Domain / PSF | https://sqlite.org |

**设计思路参考（非代码复用）**：配置驱动的 Source → Target 同步模型，以及增量游标、状态文件的组织方式，参考了 [Airbyte](https://github.com/airbytehq/airbyte)（连接器协议）与 [Singer](https://github.com/singer-io/getting-started/blob/master/docs/SPEC.md)（Spec 规范）的公开设计。本项目未复制其代码，只借鉴了"把接口差异全部放进配置"的思路。

**示例数据来源**：
- `configs/示例1`、`configs/示例2` 使用 [JSONPlaceholder](https://jsonplaceholder.typicode.com/)（公开假数据接口）；
- `configs/示例3` 使用 [httpbin.org](https://httpbin.org/)（回显请求，用于演示 POST 表单与嵌套拍平）。

分发本软件（尤其是打包版 exe）时，请一并遵守上表中 LGPL 组件（PySide6 / pymssql / psycopg2）的许可证要求：以动态链接方式使用、保留许可证声明，并保证使用者可以替换这些库。

## 许可证

本项目以 [MIT License](LICENSE) 发布。第三方组件仍遵循各自许可证。

## 版本

当前 **v2.1.2**。变更见 `docs/配置参考.md` 与 commit 记录。
