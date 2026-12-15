"""Register an offline directory entry in an initialized HQ database."""
import argparse
import sqlite3
from pathlib import Path

from backend.db import Database, create_dm


def register(db: Database) -> bool:
    with db.connect(write=True) as connection:
        rows = connection.execute("""
            SELECT id, name, provider FROM agents
            WHERE id = 'agora-ioa' COLLATE NOCASE OR name = 'Agora_ioa' COLLATE NOCASE
        """).fetchall()
        if rows:
            if len(rows) == 1 and tuple(rows[0]) == ("agora-ioa", "Agora_ioa", "remote_worker"):
                return False  # Preserve subsequent edits, including disablement or membership revocation.
            raise ValueError("员工 ID 或名称冲突，已取消登记。")
        if not connection.execute("SELECT 1 FROM agents WHERE id = 'master'").fetchone():
            raise ValueError("找不到直属指挥官 Agora，已取消登记。")
        connection.execute("""
            INSERT INTO agents(id, name, role_title, avatar_color, provider, persona, reports_to, enabled)
            VALUES ('agora-ioa', 'Agora_ioa', '公司 Mac 远程节点', '#64748b', 'remote_worker',
                    '公司 Mac 节点，向 Agora 汇报。', 'master', 1)
        """)
        connection.execute("""
            INSERT INTO project_members(project_key, agent_id, is_primary) VALUES ('Agora', 'agora-ioa', 1)
        """)
        create_dm(connection, "agora-ioa", "Agora_ioa")
        return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("请指定已完成迁移的 HQ 数据库。")
    try:
        created = register(Database(args.db))
    except sqlite3.Error as exc:
        parser.error(f"登记失败，请核对数据库路径和迁移状态。{exc}")
    except ValueError as exc:
        parser.error(str(exc))
    print("已登记 Agora_ioa 离线档案。" if created else "Agora_ioa 已登记，未更改已有配置。")
