from fastapi import APIRouter, HTTPException, Depends, Request
from pydantic import BaseModel, Field

from app.llm.settings import ModelSettingsStore


def local_settings_write(request: Request):
    from urllib.parse import urlsplit
    if request.client is None or request.client.host not in {'127.0.0.1','::1','testclient'}:
        raise HTTPException(403,'模型配置仅允许本机修改')
    origin=request.headers.get('origin')
    if origin and urlsplit(origin).netloc!=request.url.netloc:
        raise HTTPException(403,'模型配置不接受跨站请求')


def probe_model(model):
    method=getattr(model,'answer_messages',None)
    if callable(method):method([{'role':'user','content':'只回答 OK。'}],max_output_tokens=16)
    else:model.answer('只回答 OK。')


class ModelSettingsRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=40)
    base_url: str = Field(min_length=8, max_length=500)
    model: str = Field(min_length=1, max_length=120)
    api_key: str | None = Field(default=None, max_length=4096)


class ModelSettingsTestRequest(ModelSettingsRequest):
    pass


def model_settings_router(store: ModelSettingsStore, model_factory):
    router = APIRouter()

    @router.get("/api/settings/model")
    def read_model_settings():
        return store.public()

    @router.patch("/api/settings/model",dependencies=[Depends(local_settings_write)])
    def save_model_settings(data: ModelSettingsRequest):
        if store.locked():
            raise HTTPException(409, "模型配置由部署环境锁定")
        try:
            return store.save(data.provider, data.base_url, data.model, data.api_key)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.delete("/api/settings/model/secret",dependencies=[Depends(local_settings_write)])
    def delete_model_secret():
        if store.locked():
            raise HTTPException(409, "模型配置由部署环境锁定")
        return store.clear_secret()

    @router.post("/api/settings/model/test",dependencies=[Depends(local_settings_write)])
    def test_model_settings(data: ModelSettingsTestRequest):
        try:
            provider, base_url, model_name = store._validate(data.provider, data.base_url, data.model)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        api_key=data.api_key
        if not api_key:
            current=store.effective()
            if base_url!=current['base_url'] or not current.get('api_key'):
                raise HTTPException(422, "新接口地址的连接测试需要填写 API Key")
            api_key=current['api_key']
        try:
            probe_model(model_factory({"provider": provider, "base_url": base_url, "model": model_name,
                                       "api_key": api_key}))
        except RuntimeError as exc:
            message = str(exc)
            if 'key was rejected' in message:status,message=401,'模型密钥被拒绝，请核对密钥和权限'
            elif 'timed out' in message:status,message=504,'模型请求超时，请检查网络后重试'
            elif 'connection failed' in message:status,message=503,'无法连接模型接口，请检查地址、网络与代理'
            elif 'HTTP 404' in message:status,message=404,'模型或接口地址不存在，请核对模型名称和 Base URL'
            elif 'rate limit' in message:status,message=429,'模型服务限流，请稍后重试'
            else:status,message=502,'模型服务未返回有效结果，请核对接口协议'
            raise HTTPException(status, message) from None
        except Exception as exc:
            raise HTTPException(502, "模型协议或响应格式错误") from exc
        return {"ok": True}

    return router
