"""
The /connect sign-in page for multi-user mode.

A person who adds this server as a connector is sent here during the OAuth
flow. They enter their own Intervals.icu athlete ID and API key; the key is
checked against Intervals.icu, then sealed into their access token (see
``auth.py``). Nothing is stored on the server.
"""

import html
import re

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from intervals_mcp_server.api.client import make_intervals_request
from intervals_mcp_server.auth import SingleClientOAuthProvider
from intervals_mcp_server.utils.user_credentials import UserCredentials

_ATHLETE_ID_RE = re.compile(r"i?\d+")

_PAGE = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Intervals.icu と接続</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:28rem;margin:2rem auto;padding:0 1rem;line-height:1.6}}
label{{display:block;margin-top:1rem;font-weight:600}}
input{{width:100%;padding:.5rem;font-size:1rem;box-sizing:border-box}}
button{{margin-top:1.5rem;padding:.6rem 1.2rem;font-size:1rem}}
.err{{color:#b00020}} .note{{font-size:.9rem;color:#555}}
</style></head><body>
<h1>Intervals.icu と接続</h1>
<p>あなたの Intervals.icu のアスリート ID と API キーを入力してください。
Intervals.icu の Settings → Developer Settings で確認できます。</p>
{error}
<form method="post">
<input type="hidden" name="request" value="{request_id}">
<label for="athlete_id">アスリート ID（例: i123456）</label>
<input id="athlete_id" name="athlete_id" value="{athlete_id}" required autocomplete="off">
<label for="api_key">API キー</label>
<input id="api_key" name="api_key" type="password" required autocomplete="off">
<button type="submit">接続する</button>
</form>
<p class="note">キーはサーバーに保存されず、暗号化してあなたの接続の中だけに入ります。
使うのをやめるときは、Intervals.icu で API キーを作り直すと、この接続は使えなくなります。</p>
</body></html>"""

_EXPIRED = """<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<title>期限切れ</title></head><body>
<p>この接続の手続きは期限が切れました。Claude でコネクタの接続をもう一度始めてください。</p>
</body></html>"""


def _render(request_id: str, athlete_id: str = "", error: str = "") -> HTMLResponse:
    error_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
    body = _PAGE.format(
        request_id=html.escape(request_id, quote=True),
        athlete_id=html.escape(athlete_id, quote=True),
        error=error_html,
    )
    return HTMLResponse(body, status_code=400 if error else 200)


async def verify_credentials(athlete_id: str, api_key: str) -> bool:
    """Return True if the key can read this athlete's profile on Intervals.icu."""
    result = await make_intervals_request(url=f"/athlete/{athlete_id}", api_key=api_key)
    return not (isinstance(result, dict) and result.get("error"))


def make_connect_handler(provider: SingleClientOAuthProvider):
    """Build the GET/POST handler for /connect bound to the given provider."""

    async def connect(request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request", "")
            if not provider.has_pending(request_id):
                return HTMLResponse(_EXPIRED, status_code=400)
            return _render(request_id)

        form = await request.form()
        request_id = str(form.get("request", ""))
        athlete_id = str(form.get("athlete_id", "")).strip()
        api_key = str(form.get("api_key", "")).strip()
        if not provider.has_pending(request_id):
            return HTMLResponse(_EXPIRED, status_code=400)
        if not _ATHLETE_ID_RE.fullmatch(athlete_id) or not api_key:
            return _render(
                request_id, athlete_id, "アスリート ID の形式か API キーを確認してください。"
            )
        if not await verify_credentials(athlete_id, api_key):
            return _render(
                request_id,
                athlete_id,
                "Intervals.icu で確認できませんでした。アスリート ID と API キーを確認してください。",
            )
        redirect = provider.complete_connect(request_id, UserCredentials(athlete_id, api_key))
        if redirect is None:
            return HTMLResponse(_EXPIRED, status_code=400)
        return RedirectResponse(redirect, status_code=302)

    return connect
