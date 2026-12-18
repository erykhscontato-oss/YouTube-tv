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
import asyncio
import contextlib
import urllib.parse

import aiohttp
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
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
            await api.refresh_auth()
        except Exception as e:
            print("refresh_auth falhou:", e)
        try:
            if not await api.connect():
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


app = SenhaMiddleware(Starlette(routes=[*http_app.routes, *sse_app.routes], lifespan=lifespan))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
