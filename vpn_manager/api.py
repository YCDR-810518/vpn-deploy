"""Public subscription and authenticated node API. Administrative writes stay in CLI."""
import os
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field, StrictBool, StrictInt, model_validator
import yaml

from .store import Store

Name = Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')]
Count = Annotated[StrictInt, Field(ge=0, le=2**62)]


class Metadata(BaseModel):
    protocol: Literal['vless','hysteria2'] = 'vless'
    server: str = Field(min_length=1,max_length=253,pattern=r'^[A-Za-z0-9.-]+$')
    port: int = Field(ge=1,le=65535)
    sni: str = Field(min_length=1,max_length=253,pattern=r'^[A-Za-z0-9.-]+$')
    public_key: str = Field(default='',pattern=r'^([A-Za-z0-9_-]{43})?$')
    short_id: str = Field(default='',pattern=r'^([0-9a-fA-F]{2}){0,8}$')
    fingerprint: str = Field(default='',max_length=95)
    flow: Literal['','xtls-rprx-vision'] = ''

    @model_validator(mode='after')
    def protocol_fields(self):
        import re
        if self.protocol == 'vless' and not self.public_key:
            raise ValueError('VLESS requires a public key')
        if self.protocol == 'hysteria2' and not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){31}[0-9a-fA-F]{2}|[0-9a-fA-F]{64}',self.fingerprint):
            raise ValueError('Hysteria 2 requires a SHA256 certificate fingerprint')
        return self


class Enrollment(BaseModel):
    name: Name
    enrollment: str = Field(min_length=32,max_length=100)
    node_secret: str = Field(min_length=32,max_length=100)
    metadata: Metadata


class Usage(BaseModel):
    id: str = Field(pattern=r'^vpn_[a-f0-9]{32}$')
    up: Count
    down: Count
    enabled: StrictBool
    revision: Count


class Report(BaseModel):
    seq: Count
    usage: list[Usage] = Field(max_length=10000)
    error: str = Field(default='',max_length=500)


def create_app(db_path=None):
    store = Store(db_path or os.environ.get('VPN_DATABASE','/var/lib/vpn-manager/controller.sqlite3'))
    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None)

    @app.middleware('http')
    async def limit_body(request, call_next):
        # Reject chunked writes too, so a client cannot bypass the public request size limit.
        if request.method == 'POST':
            length = request.headers.get('content-length','')
            if not length.isdigit() or int(length)>1024*1024:
                return Response(status_code=413)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.get('/healthz')
    def health():
        with store.transaction(False) as c:
            c.execute('SELECT 1 FROM settings').fetchone()
        return {'status':'ok'}

    @app.post('/agent/enroll')
    def enroll(body:Enrollment):
        try:
            store.enroll(body.name,body.enrollment,body.metadata.model_dump(),body.node_secret)
        except ValueError:
            raise HTTPException(403,'Enrollment rejected') from None
        return {'registered':True}

    @app.post('/agent/{name}/sync')
    def sync(name:Name, body:Report, authorization:Annotated[str | None,Header()]=None):
        if not authorization or not authorization.startswith('Bearer '):
            raise HTTPException(401,'Authentication required')
        ids = [entry.id for entry in body.usage]
        if len(ids)!=len(set(ids)):
            raise HTTPException(422,'Duplicate member report')
        try:
            return store.sync(name,authorization.removeprefix('Bearer '),body.model_dump())
        except PermissionError:
            raise HTTPException(403,'Authentication rejected') from None
        except ValueError:
            raise HTTPException(409,'Usage state requires review') from None

    @app.get('/s/{token}/clash.yaml')
    def subscription(token:str):
        if len(token)>100:
            raise HTTPException(404,'Unavailable')
        try:
            config,metadata = store.subscription_config(token)
        except PermissionError:
            raise HTTPException(403,'Subscription unavailable') from None
        except LookupError:
            raise HTTPException(503,'Node synchronization pending') from None
        return Response(yaml.safe_dump(config,allow_unicode=True,sort_keys=False),
                        media_type='application/yaml',headers={
                            'Subscription-Userinfo':'; '.join(f'{k}={v}' for k,v in metadata.items()),
                            'Content-Disposition':'attachment; filename="clash-config.yaml"',
                        })

    return app


app = create_app()
