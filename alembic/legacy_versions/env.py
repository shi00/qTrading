"""legacy 升级链的 Alembic 入口：转发到主链的 alembic/env.py。

D02-11 迁移合一把 0001…0055 合并为单一冻结基线 0055，已发布版本（如 v0.11.7，
alembic_version=0045）的库因此不在当前脚本集中，主链按 fail-closed 拒绝推测。
本目录原样保留合一前的 55 个脚本，仅由
``data.persistence.db_migrator.DatabaseMigrator`` 在「库里记录的 revision 属于旧链」
时使用：先沿旧链推到 0055（当前链基线的净 DDL 就是这条链跑完的结果，等价性见
``alembic/versions/0055_initial_schema_baseline.py`` 的生成依据），再切回当前链升级到 head。

Alembic 必须从 script_location 加载 env.py，故此处必须有该文件；这里只做转发，
不复制实现——advisory lock、事务提交与取消语义必须与主链逐字一致，复制会漂移。
"""

import os
import runpy

_PARENT_ENV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "env.py")

runpy.run_path(_PARENT_ENV, run_name="__main__")
