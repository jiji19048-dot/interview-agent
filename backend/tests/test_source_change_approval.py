from fastapi.testclient import TestClient
import pytest
from app.main import create_app
from app.sources.change_approval import SourceChangeApproval
from concurrent.futures import ThreadPoolExecutor
import sqlite3

def setup(tmp_path):
 app=create_app(tmp_path,seed_defaults=False);repo=app.state.agent_executor.questions
 source=repo.create_source('github','Redis 面试题',10,'Redis')
 return app,repo,source['id'],SourceChangeApproval(repo)

def test_source_archive_requires_preview_approval_and_is_idempotent(tmp_path):
 app,repo,sid,service=setup(tmp_path);p=service.preview(sid,request_id='p');assert repo.get_source(sid)['archived']==0
 service.decide(p['id'],'approve',p['scope_hash'],'a');assert service.apply(p['id'],sid)=={'archived':True};assert service.apply(p['id'],sid)=={'archived':True}
 with pytest.raises(ValueError):service.revoke(p['id'])

def test_source_change_rejects_direct_api_without_approval(tmp_path):
 app,repo,sid,service=setup(tmp_path)
 with TestClient(app) as c:
  assert c.delete(f'/api/sources/{sid}').status_code==409
  p=c.post(f'/api/sources/{sid}/change-requests',params={'request_id':'p'}).json()
  assert c.post(f"/api/source-changes/{p['id']}/decision",json={'decision':'approve','scope_hash':p['scope_hash'],'request_id':'a'}).status_code==200
  assert c.delete(f'/api/sources/{sid}',headers={'X-Source-Approval':p['id']}).status_code==200

def test_expiry_revoke_and_source_update_invalidate_old_scope(tmp_path):
 app,repo,sid,_=setup(tmp_path);now=[100.0];service=SourceChangeApproval(repo,clock=lambda:now[0])
 p=service.preview(sid,request_id='expire');now[0]+=1801
 assert service.revoke(p['id'])['status']=='expired';assert repo.get_source(sid)['archived']==0
 p=service.preview(sid,request_id='change');repo.update_source(sid,keywords='Redis 新题',topic='Redis',daily_limit=8)
 with pytest.raises(ValueError):service.decide(p['id'],'approve',p['scope_hash'],'decision')

def test_concurrent_source_archive_has_one_business_receipt(tmp_path):
 app,repo,sid,service=setup(tmp_path);p=service.preview(sid,request_id='concurrent');service.decide(p['id'],'approve',p['scope_hash'],'a')
 with ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:service.apply(p['id'],sid),range(2)))
 assert results==[{'archived':True}]*2
 with repo._connect() as db:assert db.execute("SELECT COUNT(*) FROM source_change_audit WHERE approval_id=? AND kind='applied'",(p['id'],)).fetchone()[0]==1

def test_source_audit_failure_rolls_back_archive(tmp_path):
 app,repo,sid,service=setup(tmp_path);p=service.preview(sid,request_id='audit');service.decide(p['id'],'approve',p['scope_hash'],'a')
 with repo._connect() as db:db.execute("""CREATE TRIGGER fail_source_apply BEFORE INSERT ON source_change_audit WHEN NEW.kind='applied' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END""")
 with pytest.raises(sqlite3.IntegrityError):service.apply(p['id'],sid)
 assert repo.get_source(sid)['archived']==0 and service.get(p['id'])['status']=='approved'
