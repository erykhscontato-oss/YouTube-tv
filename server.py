"""
Jarvis TV - conector MCP que controla o YouTube da TV pelo pareamento por código
(YouTube Lounge API, não oficial). Funciona de qualquer lugar: não precisa
estar na mesma rede da TV.

Variáveis de ambiente:
  JARVIS_TOKEN  -> segredo que vai no endereço do conector (obrigatório)
  YT_AUTH       -> estado de pareamento salvo (opcional; o tool 'parear_tv' gera)
  PORT          -> porta (padrão 8000)
"""

import ast
import json
import logging
import os
import re
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP
from pyytlounge import YtLoungeApi

TOKEN = os.environ.get("JARVIS_TOKEN", "")
if len(TOKEN) < 16:
    raise SystemExit("Defina JARVIS_TOKEN com pelo menos 16 caracteres aleatórios.")

PORT = int(os.environ.get("PORT", "8000"))
AUTH_FILE = Path(os.environ.get("YT_AUTH_FILE", "yt_auth.json"))
log = logging.getLogger("jarvis-tv")
logging.basicConfig(level=logging.INFO)

mcp = FastMCP(
    "jarvis-tv",
    host="0.0.0.0",
    port=PORT,
    streamable_http_path=f"/{TOKEN}/mcp",
)


# ---------- estado do pareamento ----------

def _load_auth():
    if AUTH_FILE.exists():
        return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
    raw = os.environ.get("YT_AUTH")
    if raw:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return ast.literal_eval(raw)
    return None


def _save_auth(state) -> str:
    text = json.dumps(state)
    AUTH_FILE.write_text(text, encoding="utf-8")
    return text


async def _run(action):
    """Conecta na TV pareada, executa a ação e salva o token renovado."""
    auth = _load_auth()
    if not auth:
        return "TV não pareada. Use parear_tv com o código que aparece na TV."
    async with YtLoungeApi("Jarvis", None, log) as api:
        api.load_auth_state(auth)
        if not await api.connect():
            # token de sessão vencido: tenta renovar e conectar de novo
            if hasattr(api, "refresh_auth"):
                await api.refresh_auth()
            if not await api.connect():
                return "Não consegui conectar. A TV está ligada com o YouTube aberto?"
        result = await action(api)
        try:
            _save_auth(api.auth.serialize())
        except Exception:  # noqa: BLE001
            pass
        return result or "Feito."


async def _call(api, *names, **kw):
    for name in names:
        fn = getattr(api, name, None)
        if fn:
            return await fn(**kw)
    raise RuntimeError(f"Função não disponível na pyytlounge: {names}")


# ---------- busca no YouTube (sem chave de API) ----------

async def _buscar(query: str, n: int = 1):
    async with httpx.AsyncClient(
        headers={"Accept-Language": "pt-BR,pt;q=0.9", "User-Agent": "Mozilla/5.0"},
        timeout=15,
    ) as c:
        r = await c.get("https://www.youtube.com/results", params={"search_query": query})
    ids, seen = [], set()
    for vid in re.findall(r'"videoId":"([\w-]{11})"', r.text):
        if vid not in seen:
            seen.add(vid)
            ids.append(vid)
        if len(ids) >= n:
            break
    titles = re.findall(r'"title":\{"runs":\[\{"text":"(.*?)"\}', r.text)
    return list(zip(ids, titles + [""] * len(ids)))


# ---------- ferramentas que o Claude enxerga ----------

@mcp.tool()
async def parear_tv(codigo: str) -> str:
    """Pareia com a TV. Na TV: YouTube > Configurações > Vincular com código de TV."""
    codigo = re.sub(r"\D", "", codigo)
    async with YtLoungeApi("Jarvis", None, log) as api:
        if not await api.pair(codigo):
            return "Pareamento falhou. Confere o código e tenta de novo."
        text = _save_auth(api.auth.serialize())
    return (
        "Pareado. Se o servidor apagar arquivos ao reiniciar (Render), "
        f"salve isto na variável YT_AUTH: {text}"
    )


@mcp.tool()
async def tocar(busca: str) -> str:
    """Busca no YouTube e toca o primeiro resultado na TV. Ex.: 'Legião Urbana Tempo Perdido'."""
    achados = await _buscar(busca, 1)
    if not achados:
        return f"Nada encontrado para '{busca}'."
    vid, titulo = achados[0]

    async def go(api):
        await api.play_video(vid)
        return f"Tocando na TV: {titulo or vid}"

    return await _run(go)


@mcp.tool()
async def tocar_id(video_id: str) -> str:
    """Toca um vídeo específico pelo ID (11 caracteres) ou link do YouTube."""
    m = re.search(r"([\w-]{11})(?:[?&].*)?$", video_id.strip())
    vid = m.group(1) if m else video_id

    async def go(api):
        await api.play_video(vid)
        return f"Tocando {vid}."

    return await _run(go)


@mcp.tool()
async def pausar() -> str:
    """Pausa a TV."""
    return await _run(lambda api: _call(api, "pause"))


@mcp.tool()
async def continuar() -> str:
    """Retoma a reprodução."""
    return await _run(lambda api: _call(api, "play"))


@mcp.tool()
async def proxima() -> str:
    """Pula para o próximo vídeo/música."""
    return await _run(lambda api: _call(api, "next"))


@mcp.tool()
async def anterior() -> str:
    """Volta para o vídeo/música anterior."""
    return await _run(lambda api: _call(api, "previous"))


@mcp.tool()
async def volume(nivel: int) -> str:
    """Define o volume do YouTube na TV, de 0 a 100."""
    nivel = max(0, min(100, nivel))
    return await _run(lambda api: _call(api, "set_volume", volume=nivel))


@mcp.tool()
async def pular_para(segundos: int) -> str:
    """Vai para um ponto do vídeo atual, em segundos."""
    return await _run(lambda api: _call(api, "seek_to", "seek", time=segundos))


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
