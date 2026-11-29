"""Read-only audit for the retained LangGraph compatibility database."""
import argparse
import json
import sqlite3
from pathlib import Path


def audit(path):
    path=Path(path)
    result={'path':str(path),'exists':path.exists(),'checkpoint_threads':0,
            'tasks_with_checkpoints':[],'safe_to_archive':False,'reason':''}
    if not path.exists():
        result['safe_to_archive']=True; result['reason']='未发现旧检查点数据库'; return result
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'checkpoints' not in tables:
            result['safe_to_archive']=True; result['reason']='数据库中没有 checkpoints 表'; return result
        rows=db.execute('SELECT DISTINCT thread_id FROM checkpoints WHERE thread_id IS NOT NULL').fetchall()
        result['checkpoint_threads']=len(rows)
        result['tasks_with_checkpoints']=sorted(str(row[0]) for row in rows)
    result['reason']='仍保留历史检查点，需确认所有任务已迁移后再删除'
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('path',type=Path)
    print(json.dumps(audit(parser.parse_args().path),ensure_ascii=False,indent=2))
