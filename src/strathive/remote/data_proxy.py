"""Compatibility bridge. No ledger tokens, account scope or ledger preview keys leave Core."""
import hashlib
import hmac

import httpx
from starlette.responses import StreamingResponse, JSONResponse

from strathive.core.rules import LedgerError, require


def resign(cursor, old, new):
    body, _, mac = cursor.rpartition('.')
    def sign(key):
        return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()[:32]
    require(body and hmac.compare_digest(mac, sign(old)), 'invalid cursor')
    return body + '.' + sign(new)


class Proxy:
    def __init__(self, data):
        self.data = data

    def status(self):
        try:
            return self.data.request('/admin/market', timeout=2)
        except LedgerError as exc:
            return {'available': False, 'error': exc.code}

    def call(self, principal, tool, values, key, ledger):
        # The caller's action and strategy grants have already been checked inside Core.
        cursor_key = hmac.digest(key, b'strathive/data/cursor/v1', 'sha256')
        if tool == 'history_bars' and values.get('cursor'):
            values = dict(values, cursor=resign(values['cursor'], key, cursor_key))
        result = self.data.request('/bridge/tool', timeout=125, actor=principal.name,
                                   tool=tool, arguments=values)
        if tool == 'history_bars' and result.get('next_cursor'):
            result['next_cursor'] = resign(result['next_cursor'], cursor_key, key)
        if tool == 'data_capabilities':
            result['ledger'] = ledger
        return result

    def product(self, actor, name, arguments):
        return self.data.request('/bridge/product', actor=actor, name=name, arguments=arguments)

    async def download(self, actor, export_id):
        client = httpx.AsyncClient(base_url=self.data.http.base_url, headers=self.data.http.headers,
                                   trust_env=False, timeout=httpx.Timeout(30, connect=1))
        async def stream():
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await client.aclose()
        try:
            request = client.build_request('POST', '/bridge/file', json=dict(actor=actor, export_id=export_id))
            response = await client.send(request, stream=True)
            if response.status_code != 200:
                await response.aread()
                return JSONResponse(response.json(), status_code=response.status_code)
            headers = {k: v for k, v in response.headers.items() if k in (
                'content-type','content-disposition','content-length','x-content-sha256','x-row-count')}
            return StreamingResponse(stream(), headers=headers)
        except (httpx.HTTPError, ValueError):
            raise LedgerError('source_unavailable', 'Data 导出服务暂不可用。') from None
        finally:
            if 'response' not in locals() or response.status_code != 200:
                await client.aclose()
