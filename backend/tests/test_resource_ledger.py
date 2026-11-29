from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.agent.runtime.resource_ledger import ResourceLedger
from app.agent.runtime.guards import BudgetExhausted, IdempotencyConflict


def setup(tmp_path):
    ledger=ResourceLedger(tmp_path/'runtime.sqlite')
    ledger.ensure('root','trace')
    return ledger


def test_limits_survive_reopen_and_same_receipt_does_not_double_charge(tmp_path):
    l=setup(tmp_path)
    l.configure('root',input_limit=100,output_limit=40,request_id='config')
    r=l.reserve('root',input_estimate=30,output_limit=20,group='C',model='fake')
    l.settle(r,10,5,source='provider_reported')
    l.settle(r,10,5,source='provider_reported')
    info=ResourceLedger(l.path).snapshot('root')
    assert info['input_tokens']['used']==10
    assert info['output_tokens']['used']==5
    with pytest.raises(IdempotencyConflict):l.settle(r,11,5,source='provider_reported')


def test_parallel_groups_cannot_spend_same_last_tokens(tmp_path):
    l=setup(tmp_path);l.configure('root',input_limit=10,request_id='limit')
    barrier=Barrier(2)
    def reserve(group):
        barrier.wait()
        try:return l.reserve('root',input_estimate=10,output_limit=2,group=group,model='fake')
        except BudgetExhausted:return None
    with ThreadPoolExecutor(2) as pool:values=list(pool.map(reserve,['C','E']))
    assert sum(v is not None for v in values)==1


def test_unknown_retains_hold_and_extension_does_not_clear_history(tmp_path):
    l=setup(tmp_path);l.configure('root',output_limit=10,request_id='limit')
    r=l.reserve('root',input_estimate=5,output_limit=10,group='D',model='fake')
    l.unknown(r)
    with pytest.raises(BudgetExhausted):l.reserve('root',input_estimate=1,output_limit=1,group='E',model='fake')
    l.configure('root',output_limit=15,request_id='extend')
    assert l.snapshot('root')['output_tokens']['held']==10


def test_overrun_is_truthful_and_stops_new_requests(tmp_path):
    l=setup(tmp_path);l.configure('root',output_limit=10,request_id='limit')
    r=l.reserve('root',input_estimate=1,output_limit=5,group='B',model='fake')
    l.settle(r,1,12,source='provider_reported')
    assert l.snapshot('root')['output_tokens']['available']==-2
    with pytest.raises(BudgetExhausted):l.reserve('root',input_estimate=1,output_limit=1,group='B',model='fake')


def test_price_snapshot_and_estimate_never_claim_provider_bill(tmp_path):
    l=setup(tmp_path)
    with pytest.raises(ValueError):l.configure('root',cost_limit=100,request_id='bad')
    l.configure('root',cost_limit=100,currency='CNY',input_rate=1000000,output_rate=2000000,request_id='price')
    r=l.reserve('root',input_estimate=10,output_limit=10,group='F',model='fake')
    l.settle(r,3,4,source='estimated')
    info=l.snapshot('root')
    assert info['cost']['used']==11 and info['cost']['source']=='rate_estimated'
    assert info['usage_sources']['estimated']==1
    with pytest.raises(ValueError):l.configure('root',currency='USD',input_rate=1,output_rate=1,request_id='change')


def test_zero_limit_is_not_unlimited_and_configuration_is_idempotent(tmp_path):
    l=setup(tmp_path);l.configure('root',output_limit=0,request_id='zero')
    l.configure('root',output_limit=0,request_id='zero')
    with pytest.raises(IdempotencyConflict):l.configure('root',output_limit=2,request_id='zero')
    with pytest.raises(BudgetExhausted):l.reserve('root',input_estimate=1,output_limit=1,group='A',model='fake')


def test_unissued_release_does_not_freeze_price_or_accept_late_settlement(tmp_path):
    l=setup(tmp_path)
    key=l.reserve('root',input_estimate=5,output_limit=5,group='C',model='fake')
    l.release(key)
    l.configure('root',currency='CNY',input_rate=1,output_rate=2,request_id='price')
    with pytest.raises(ValueError):l.settle(key,1,1,source='provider_reported')
    assert l.snapshot('root')['requests']==0
