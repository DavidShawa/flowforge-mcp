"""The page at /sign-in. It needs no script, no cookie and no other file of this server."""

import base64
import hashlib
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

from flowforge.signin.clients import is_on_this_machine
from flowforge.signin.memory import WAIT
from flowforge.signin.provider import Reason, Refused, SignIn, SignInRequest
from flowforge.signin.words import CHINESE, ENGLISH, LANGUAGES, Words

MAX_FORM_SIZE = 16 * 1024
STYLE = Path(__file__).with_name("page.css").read_text("utf-8")
STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()

HEADERS = {
    "Cache-Control": "no-store",
    # No form-action: browsers apply it to every redirect after the form as well, and only the
    # client knows where its own address leads next.
    "Content-Security-Policy": f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; "
    "base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}
STATUS: dict[Reason, int] = {"wrong": 403, "wait": 429, "busy": 503, "expired": 400}


def sign_in_route(sign_in: SignIn) -> Route:
    async def show(request: Request) -> Response:
        if request.method == "POST":
            form = await request.form()
            sent = {name: value for name, value in form.items() if isinstance(value, str)}
            return await _answer(sign_in, sent)
        words = LANGUAGES.get(request.query_params.get("language", ""), CHINESE)
        request_id = request.query_params.get("request", "")
        waiting = sign_in.request(request_id)
        if waiting is None:
            return _page(words, request_id, _expired(words), STATUS["expired"])
        return _page(words, request_id, _form(words, request_id, waiting))

    limited = RequestBodyLimitMiddleware(request_response(show), MAX_FORM_SIZE)
    return Route("/sign-in", endpoint=limited, methods=["GET", "POST"])


async def _answer(sign_in: SignIn, sent: dict[str, str]) -> Response:
    words = LANGUAGES.get(sent.get("language", ""), CHINESE)
    request_id, name = sent.get("request", ""), sent.get("user", "").strip()
    try:
        if sent.get("answer") == "allow":
            address = await sign_in.allow(request_id, name, sent.get("password", ""))
        else:
            address = await sign_in.deny(request_id)
    except Refused as refused:
        status = STATUS[refused.reason]
        waiting = sign_in.request(request_id)
        if refused.reason == "expired" or waiting is None:
            return _page(words, request_id, _expired(words), STATUS["expired"])
        problem = {"wrong": words.wrong, "wait": words.wait, "busy": words.busy}[refused.reason]
        page = _page(words, request_id, _form(words, request_id, waiting, problem, name), status)
        if refused.reason == "wait":
            page.headers["Retry-After"] = str(WAIT.seconds)
        return page
    return RedirectResponse(address, status_code=303, headers=HEADERS)


def _form(
    words: Words, request_id: str, waiting: SignInRequest, problem: str = "", name: str = ""
) -> str:
    client = waiting.client.client_name or words.unnamed_client
    is_local = is_on_this_machine(waiting.params.redirect_uri)
    place = f"<small>{escape(words.this_machine)}</small>" if is_local else ""
    notice = (
        f'<p class="notice" role="alert">{REFUSAL_ICON}{escape(problem)}</p>' if problem else ""
    )
    # The cursor starts where something has to be typed.
    at_user, at_password = ("", " autofocus") if name else (" autofocus", "")
    return f"""
      <h1>{escape(words.heading)}</h1>
      <dl>
        <div><dt>{escape(words.client)}</dt><dd>{escape(client)}</dd></div>
        <div><dt>{escape(words.return_address)}</dt>
          <dd>{escape(waiting.return_address)}{place}</dd></div>
      </dl>
      <p>{escape(words.warning)}</p>
      <form method="post" action="/sign-in">
        <input type="hidden" name="request" value="{escape(request_id)}">
        <input type="hidden" name="language" value="{words.language}">
        {notice}
        <label for="user">{escape(words.user)}</label>
        <input id="user" name="user" value="{escape(name)}" autocomplete="username"
          autocapitalize="none" spellcheck="false" required{at_user}>
        <label for="password">{escape(words.password)}</label>
        <input id="password" name="password" type="password" autocomplete="current-password"
          required{at_password}>
        <div class="answers">
          <button name="answer" value="allow">{escape(words.allow)}</button>
          <button name="answer" value="deny" class="second" formnovalidate>
            {escape(words.deny)}</button>
        </div>
      </form>"""


def _expired(words: Words) -> str:
    return f"""
      <h1>{escape(words.expired_heading)}</h1>
      <p>{escape(words.expired)}</p>"""


def _page(words: Words, request_id: str, content: str, status: int = 200) -> HTMLResponse:
    other = ENGLISH if words is CHINESE else CHINESE
    link = "/sign-in?" + urlencode({"request": request_id, "language": other.language})
    page = f"""<!doctype html>
<html lang="{words.language}">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escape(words.title)}</title>
    <style>{STYLE}</style>
  </head>
  <body>
    <header>
      <p class="brand">{LOGO}Flowforge</p>
      <a href="{escape(link)}" lang="{other.language}">{escape(words.other_language)}</a>
    </header>
    <main>{content}
    </main>
  </body>
</html>
"""
    return HTMLResponse(page, status, HEADERS)


LOGO = """<svg viewBox="0 0 24 24" aria-hidden="true">
        <path class="ply-3" d="M9 9h11v11H9z"/><path class="ply-2" d="M6.5 6.5h11v11h-11z"/>
        <path class="sheet" d="M4 4h11v11H4z"/><path class="mark" d="m6.7 9.6 2 2 3.7-4.2"/>
      </svg>"""
REFUSAL_ICON = """<svg viewBox="0 0 16 16" aria-hidden="true">
          <path d="M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12Z"/><path d="m3.9 3.9 8.2 8.2"/></svg>"""
