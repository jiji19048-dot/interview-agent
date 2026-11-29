"""Host-owned resource context; nested bridge/provider layers share one request."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

_scope=ContextVar('model_resource_scope',default=None)
_active=ContextVar('active_model_resource_request',default=None)


@contextmanager
def resource_scope(path,root,trace,group):
    # Cross-group child work shares its existing execution root. Text-only
    # adapters create a separate root only when no execution scope exists.
    current=_scope.get()
    token=_scope.set((path,root,trace,group) if current is None else (*current[:3],group))
    try:yield
    finally:_scope.reset(token)


@dataclass
class Usage:
    input_estimate: int
    ledger: object = None
    reservation: str = ''
    dispatched: bool = False
    output_bytes: int = 0
    reported: tuple | None = None

    def output(self,text):
        if isinstance(text,str):self.output_bytes+=len(text.encode('utf-8'))


def observe_usage(data):
    current=_active.get()
    if current is None or not isinstance(data,dict):return
    inputs,outputs=data.get('prompt_tokens'),data.get('completion_tokens')
    if type(inputs) is int and inputs>=0 and type(outputs) is int and outputs>=0:
        # Streaming usage is normally a cumulative final receipt, never sum
        # repeated usage frames. Keep latest valid totals for this request.
        current.reported=(inputs,outputs)


def mark_request_dispatched():
    current=_active.get()
    if current is not None and not current.dispatched:
        current.ledger.dispatch(current.reservation)
        current.dispatched=True


@contextmanager
def meter_request(messages,max_output_tokens,model):
    scope=_scope.get()
    if scope is None or _active.get() is not None:
        yield None
        return
    from app.agent.runtime.resource_ledger import ResourceLedger
    path,root,trace,group=scope
    ledger=ResourceLedger(path);ledger.ensure(root,trace)
    # UTF8 bytes are a deliberately conservative estimate, not a tokenizer.
    estimate=sum(len(m.get('content','').encode('utf-8'))+8 for m in messages)
    key=ledger.reserve(root,input_estimate=estimate,output_limit=max_output_tokens,
                       group=group,model=str(model)[:120])
    usage=Usage(estimate,ledger,key);token=_active.set(usage)
    try:
        yield usage
    except BaseException:
        if not usage.dispatched:ledger.release(key)
        elif usage.reported is not None:
            ledger.settle(key,*usage.reported,source='provider_reported')
        else:ledger.unknown(key)
        raise
    else:
        if not usage.dispatched:ledger.release(key)
        elif usage.reported is not None:
            ledger.settle(key,*usage.reported,source='provider_reported')
        else:ledger.settle(key,usage.input_estimate,usage.output_bytes,source='estimated')
    finally:_active.reset(token)


@contextmanager
def meter_external(input_estimate, *, output_estimate=0, model='external', group=None):
    """Meter non-chat model work (Embedding/OCR) when a root scope is active.

    Local fallbacks remain free and do not create a ledger request. Under an
    active host scope the operation consumes the same token/cost budget, using
    conservative UTF-8 estimates and never pretending these are provider bills.
    """
    scope = _scope.get()
    if scope is None or _active.get() is not None:
        yield None
        return
    if type(input_estimate) is not int or input_estimate < 0 or type(output_estimate) is not int or output_estimate < 0:
        raise ValueError('External usage estimates must be nonnegative integers')
    from app.agent.runtime.resource_ledger import ResourceLedger
    path, root, trace, scoped_group = scope
    ledger = ResourceLedger(path); ledger.ensure(root, trace)
    key = ledger.reserve(root, input_estimate=input_estimate,
                         output_limit=output_estimate, group=group or scoped_group,
                         model=str(model)[:120])
    usage = Usage(input_estimate, ledger, key)
    token = _active.set(usage)
    try:
        ledger.dispatch(key); usage.dispatched = True
        yield usage
    except BaseException:
        ledger.unknown(key)
        raise
    else:
        ledger.settle(key, input_estimate, output_estimate, source='estimated')
    finally:
        _active.reset(token)


def meter_external_call(input_estimate, fn, *args, output_estimate=0, model='external', group=None, **kwargs):
    """Run one external operation under :func:`meter_external`."""
    with meter_external(input_estimate, output_estimate=output_estimate,
                        model=model, group=group):
        return fn(*args, **kwargs)
