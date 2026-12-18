# JARVIS TV - controle do YouTube da TV via MCP
# Versão que reconecta sozinha depois de reiniciar, usando a variável YT_AUTH do Render.
#
# Variáveis de ambiente no Render:
#   JARVIS_TOKEN  -> senha do conector (a que já existe)
#   YT_AUTH       -> pareamento da TV (o texto que começa com {"version": ...)
#
# requirements.txt precisa ter: mcp, pyytlounge, uvicorn, aiohttp

import os
import re
import json
import time
import secrets
import asyncio
import contextlib
import urllib.parse

import aiohttp
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.responses import JSONResponse, RedirectResponse, HTMLResponse, PlainTextResponse
from pyytlounge import YtLoungeApi
from mcp.server.fastmcp import FastMCP

AUTH_FILE = "/tmp/yt_auth.json"
JARVIS_TOKEN = (os.environ.get("JARVIS_TOKEN") or os.environ.get("Jarvis_Token") or "").strip()

mcp = FastMCP("JARVIS TV", host="0.0.0.0")

_api = None
_lock = asyncio.Lock()


# ---------------------------------------------------------------- pareamento

def _ler_auth_salvo():
    """Pega o pareamento mais novo: primeiro o arquivo (re-pareamento recente), depois a YT_AUTH."""
    try:
        with open(AUTH_FILE) as f:
            return json.load(f)
    except Exception:
        pass
    raw = (os.environ.get("YT_AUTH") or "").strip()
    if raw:
        try:
            return json.loads(raw)
        except Exception as e:
            print("YT_AUTH com JSON inválido:", e)
    return None


def _carregar_auth(api, auth):
    try:
        api.load_auth_state(auth)
    except Exception:
        # versões que não aceitam campos extras
        limpo = {k: v for k, v in auth.items() if k != "deviceId"}
        api.load_auth_state(limpo)


async def _get_api():
    global _api
    if _api is None:
        _api = YtLoungeApi("Jarvis")
        if hasattr(_api, "__aenter__"):
            await _api.__aenter__()
        auth = _ler_auth_salvo()
        if auth:
            try:
                _carregar_auth(_api, auth)
                print("Pareamento carregado. paired =", _api.paired())
            except Exception as e:
                print("Falha ao carregar pareamento:", e)
    return _api


async def _conectar(forcar=False):
    api = await _get_api()
    if not api.paired():
        return None
    if forcar or not api.connected():
        try:
            r = await api.refresh_auth()
            print("refresh_auth ->", r)
        except Exception as e:
            print("refresh_auth falhou:", repr(e))
        try:
            r = await api.connect()
            print("connect ->", r)
            if not r:
                return None
        except Exception as e:
            print("connect falhou:", e)
            return None
    return api


async def _comando(nome, *args, ok_msg="Feito"):
    """Roda um comando na TV. Se falhar, reconecta e tenta de novo uma vez."""
    async with _lock:
        for tentativa in range(2):
            api = await _conectar(forcar=(tentativa == 1))
            if api is None:
                if not (await _get_api()).paired():
                    return "TV não pareada. Use parear_tv com o código da TV."
                continue
            try:
                resultado = await getattr(api, nome)(*args)
                if resultado is not False:
                    return ok_msg
            except Exception as e:
                print(f"{nome} falhou (tentativa {tentativa + 1}):", e)
        return "Não consegui falar com a TV. O YouTube está aberto nela?"


# ---------------------------------------------------------------- busca

async def _buscar_video(busca):
    url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(busca)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
        "Cookie": "CONSENT=YES+1",
    }
    async with aiohttp.ClientSession() as s:
        async with s.get(url, headers=headers) as r:
            html = await r.text()
    m = re.search(r'"videoId":"([\w-]{11})"', html)
    return m.group(1) if m else None


# ---------------------------------------------------------------- ferramentas

@mcp.tool()
async def parear_tv(codigo: str) -> str:
    """Pareia com a TV. Na TV: YouTube > Configurações > Vincular com código de TV."""
    codigo = re.sub(r"\D", "", codigo)
    async with _lock:
        api = await _get_api()
        try:
            ok = await api.pair(codigo)
        except Exception as e:
            return f"Falha ao parear: {e}"
        if not ok:
            return "Código recusado. Gere um novo na TV e tente de novo."
        estado = api.store_auth_state()
        try:
            with open(AUTH_FILE, "w") as f:
                json.dump(estado, f)
        except Exception:
            pass
        try:
            await api.connect()
        except Exception:
            pass
        return ("Pareado. Para não perder ao reiniciar, salve isto na variável YT_AUTH do Render:\n"
                + json.dumps(estado))


@mcp.tool()
async def tocar(busca: str) -> str:
    """Busca no YouTube e toca o primeiro resultado na TV. Ex.: 'Legião Urbana Tempo Perdido'."""
    try:
        video_id = await _buscar_video(busca)
    except Exception as e:
        return f"Busca falhou: {e}"
    if not video_id:
        return f"Nada encontrado para: {busca}"
    return await _comando("play_video", video_id, ok_msg=f"Tocando: {busca}")


@mcp.tool()
async def tocar_id(video_id: str) -> str:
    """Toca um vídeo pelo ID do YouTube (os 11 caracteres depois de v= no link)."""
    return await _comando("play_video", video_id.strip(), ok_msg=f"Tocando vídeo {video_id}")


@mcp.tool()
async def pausar() -> str:
    """Pausa a TV."""
    return await _comando("pause", ok_msg="Pausado")


@mcp.tool()
async def continuar() -> str:
    """Continua (dá play) na TV."""
    return await _comando("play", ok_msg="Tocando")


@mcp.tool()
async def proxima() -> str:
    """Pula para o próximo vídeo."""
    return await _comando("next", ok_msg="Próxima")


@mcp.tool()
async def anterior() -> str:
    """Volta para o vídeo anterior."""
    return await _comando("previous", ok_msg="Anterior")


@mcp.tool()
async def pular_para(segundos: int) -> str:
    """Pula para um ponto do vídeo, em segundos."""
    return await _comando("seek_to", float(segundos), ok_msg=f"Pulei para {segundos}s")


@mcp.tool()
async def volume(nivel: int) -> str:
    """Ajusta o volume da TV de 0 a 100."""
    nivel = max(0, min(100, int(nivel)))
    return await _comando("set_volume", nivel, ok_msg=f"Volume {nivel}")


@mcp.tool()
async def status_tv() -> str:
    """Diagnóstico: mostra se o servidor está pareado e conectado à TV."""
    api = await _get_api()
    fonte = "arquivo" if os.path.exists(AUTH_FILE) else ("YT_AUTH" if os.environ.get("YT_AUTH") else "nenhuma")
    try:
        conectado = api.connected()
    except Exception:
        conectado = "?"
    return f"pareado={api.paired()} conectado={conectado} fonte_do_pareamento={fonte}"


# ---------------------------------------------------------------- conta do YouTube (API oficial)
#
# Variáveis no Render:
#   GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET  -> do Google Cloud Console
#   GOOGLE_REFRESH_TOKEN                    -> aparece na tela depois do login em /google/login

GOOGLE_CLIENT_ID = (os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
GOOGLE_CLIENT_SECRET = (os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
GOOGLE_SCOPES = "https://www.googleapis.com/auth/youtube"
GOOGLE_FILE = "/tmp/google_refresh.txt"
BASE_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")

_google = {"refresh": (os.environ.get("GOOGLE_REFRESH_TOKEN") or "").strip(), "access": None, "exp": 0}
_oauth_states = {}

if not _google["refresh"]:
    try:
        with open(GOOGLE_FILE) as f:
            _google["refresh"] = f.read().strip()
    except Exception:
        pass


def _redirect_uri(request):
    base = BASE_URL or str(request.base_url).rstrip("/")
    return base + "/google/callback"


async def _google_token():
    if _google["access"] and time.time() < _google["exp"] - 60:
        return _google["access"]
    if not _google["refresh"]:
        raise RuntimeError("Conta do YouTube não conectada. Abra no navegador: "
                           f"{BASE_URL or 'SEU_ENDERECO_DO_RENDER'}/google/login?token=SUA_SENHA")
    async with aiohttp.ClientSession() as s:
        async with s.post("https://oauth2.googleapis.com/token", data={
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "refresh_token": _google["refresh"],
            "grant_type": "refresh_token",
        }) as r:
            data = await r.json(content_type=None)
    if "access_token" not in data:
        raise RuntimeError(f"Google recusou o token: {data}")
    _google["access"] = data["access_token"]
    _google["exp"] = time.time() + int(data.get("expires_in", 3600))
    return _google["access"]


async def _yt(method, path, params=None, body=None):
    token = await _google_token()
    params = {k: str(v) for k, v in (params or {}).items()}
    async with aiohttp.ClientSession() as s:
        async with s.request(method, "https://www.googleapis.com/youtube/v3/" + path,
                             params=params, json=body,
                             headers={"Authorization": f"Bearer {token}"}) as r:
            if r.status == 204:
                return {}
            data = await r.json(content_type=None)
            if r.status >= 400:
                msg = data.get("error", {}).get("message", data) if isinstance(data, dict) else data
                raise RuntimeError(f"YouTube API {r.status}: {msg}")
            return data


async def _seguro(coro):
    try:
        return await coro
    except Exception as e:
        return f"Erro: {e}"


async def _playlists():
    data = await _yt("GET", "playlists", {"part": "snippet,contentDetails", "mine": "true", "maxResults": 50})
    linhas = [f"{p['snippet']['title']} ({p['contentDetails']['itemCount']} vídeos) | id: {p['id']}"
              for p in data.get("items", [])]
    return "\n".join(linhas) or "Nenhuma playlist."


async def _itens_playlist(playlist_id, maximo):
    data = await _yt("GET", "playlistItems", {"part": "snippet,contentDetails",
                                              "playlistId": playlist_id, "maxResults": min(maximo, 50)})
    return [(i["snippet"]["title"], i["contentDetails"]["videoId"]) for i in data.get("items", [])]


@mcp.tool()
async def minhas_playlists() -> str:
    """Lista as playlists da conta do YouTube do Eryk, com os IDs."""
    return await _seguro(_playlists())


@mcp.tool()
async def videos_da_playlist(playlist_id: str, maximo: int = 25) -> str:
    """Lista os vídeos de uma playlist (título e ID)."""
    async def f():
        itens = await _itens_playlist(playlist_id, maximo)
        return "\n".join(f"{t} | id: {v}" for t, v in itens) or "Playlist vazia."
    return await _seguro(f())


@mcp.tool()
async def videos_curtidos(maximo: int = 25) -> str:
    """Lista os vídeos que o Eryk curtiu no YouTube."""
    async def f():
        data = await _yt("GET", "videos", {"part": "snippet", "myRating": "like", "maxResults": min(maximo, 50)})
        return "\n".join(f"{v['snippet']['title']} | id: {v['id']}" for v in data.get("items", [])) or "Nenhum."
    return await _seguro(f())


@mcp.tool()
async def minhas_inscricoes(maximo: int = 50) -> str:
    """Lista os canais em que o Eryk é inscrito."""
    async def f():
        data = await _yt("GET", "subscriptions", {"part": "snippet", "mine": "true",
                                                  "maxResults": min(maximo, 50), "order": "alphabetical"})
        return "\n".join(f"{s['snippet']['title']} | canal: {s['snippet']['resourceId']['channelId']}"
                         for s in data.get("items", [])) or "Nenhuma."
    return await _seguro(f())


@mcp.tool()
async def tocar_playlist(playlist_id: str) -> str:
    """Toca na TV o primeiro vídeo de uma playlist da conta."""
    async def f():
        itens = await _itens_playlist(playlist_id, 1)
        if not itens:
            return "Playlist vazia."
        titulo, vid = itens[0]
        return await _comando("play_video", vid, ok_msg=f"Tocando: {titulo}")
    return await _seguro(f())


@mcp.tool()
async def curtir_video(video_id: str) -> str:
    """Dá like num vídeo pela conta do Eryk."""
    async def f():
        await _yt("POST", "videos/rate", {"id": video_id, "rating": "like"})
        return "Curtido."
    return await _seguro(f())


@mcp.tool()
async def criar_playlist(nome: str, privada: bool = True) -> str:
    """Cria uma playlist nova na conta."""
    async def f():
        data = await _yt("POST", "playlists", {"part": "snippet,status"}, {
            "snippet": {"title": nome},
            "status": {"privacyStatus": "private" if privada else "public"},
        })
        return f"Playlist criada: {nome} | id: {data.get('id')}"
    return await _seguro(f())


@mcp.tool()
async def adicionar_na_playlist(playlist_id: str, video_id: str) -> str:
    """Adiciona um vídeo a uma playlist da conta."""
    async def f():
        await _yt("POST", "playlistItems", {"part": "snippet"}, {
            "snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}
        })
        return "Adicionado."
    return await _seguro(f())


async def google_login(request):
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return PlainTextResponse("Faltam GOOGLE_CLIENT_ID e GOOGLE_CLIENT_SECRET no Render.")
    state = secrets.token_urlsafe(16)
    _oauth_states[state] = time.time()
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "scope": GOOGLE_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params))


async def google_callback(request):
    state = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    if state not in _oauth_states or not code:
        return PlainTextResponse("Login inválido ou expirado. Abra /google/login de novo.", status_code=400)
    _oauth_states.pop(state, None)
    async with aiohttp.ClientSession() as s:
        async with s.post("https://oauth2.googleapis.com/token", data={
            "code": code,
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": _redirect_uri(request),
            "grant_type": "authorization_code",
        }) as r:
            data = await r.json(content_type=None)
    refresh = data.get("refresh_token")
    if not refresh:
        return PlainTextResponse(f"O Google não devolveu o refresh token: {data}", status_code=400)
    _google.update({"refresh": refresh, "access": data.get("access_token"),
                    "exp": time.time() + int(data.get("expires_in", 3600))})
    try:
        with open(GOOGLE_FILE, "w") as f:
            f.write(refresh)
    except Exception:
        pass
    return HTMLResponse(
        "<h2>Conta do YouTube conectada ao Jarvis.</h2>"
        "<p>Para não perder ao reiniciar, crie no Render a variável <b>GOOGLE_REFRESH_TOKEN</b> com este valor:</p>"
        f"<textarea rows='4' cols='90' onclick='this.select()'>{refresh}</textarea>"
    )


# ---------------------------------------------------------------- servidor + senha

class SenhaMiddleware:
    """Aceita a senha no header (Bearer), na URL (?token= ou ?key=) ou como primeiro pedaço do caminho."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not JARVIS_TOKEN:
            return await self.app(scope, receive, send)

        path = scope.get("path", "")
        if path in ("/", "/health"):
            return await JSONResponse({"ok": True})(scope, receive, send)
        if path == "/google/callback":  # volta do login do Google, sem senha
            return await self.app(scope, receive, send)

        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        query = urllib.parse.parse_qs(scope.get("query_string", b"").decode())
        auth = headers.get("authorization", "")

        ok = (
            auth == f"Bearer {JARVIS_TOKEN}"
            or headers.get("x-api-key") == JARVIS_TOKEN
            or JARVIS_TOKEN in query.get("token", [])
            or JARVIS_TOKEN in query.get("key", [])
        )
        prefixo = f"/{JARVIS_TOKEN}"
        if path == prefixo or path.startswith(prefixo + "/"):
            ok = True
            scope = dict(scope)
            scope["path"] = path[len(prefixo):] or "/"
            scope["raw_path"] = scope["path"].encode()

        if not ok:
            return await JSONResponse({"erro": "não autorizado"}, status_code=401)(scope, receive, send)
        return await self.app(scope, receive, send)


http_app = mcp.streamable_http_app()   # rota /mcp
sse_app = mcp.sse_app()                # rotas /sse e /messages/


@contextlib.asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        # já conecta na TV ao subir, usando a YT_AUTH
        try:
            await _conectar()
        except Exception as e:
            print("Conexão inicial falhou (tenta de novo no primeiro comando):", e)
        yield


app = SenhaMiddleware(Starlette(
    routes=[
        Route("/google/login", google_login),
        Route("/google/callback", google_callback),
        *http_app.routes,
        *sse_app.routes,
    ],
    lifespan=lifespan,
))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
