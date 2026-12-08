"""Servidor MCP remoto + sincronização diária + endpoints de administração."""
import asyncio
import base64
import contextlib
import hmac
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route

from . import auth, config, db, sync
from .moodle import Moodle, TokenInvalido

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("estudos")
logging.getLogger("httpx").setLevel(logging.WARNING)  # os URLs dos ficheiros levam o token
TZ = ZoneInfo(config.TZ)
PART = 15000  # caracteres por parte em `ler`

BASE_URL = f"https://{config.PUBLIC_HOST}"

mcp = MCPServer(
    name="Estudos UAb",
    auth_server_provider=auth.provider,
    auth=AuthSettings(
        issuer_url=BASE_URL,
        resource_server_url=f"{BASE_URL}/mcp",
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    ),
    instructions=(
        "Conteúdos dos cursos da PlataformAbERTA (Universidade Aberta) da estudante, sincronizados "
        "diariamente. Usa `listar_cursos` e `ver_curso` para navegar, `pesquisar` para encontrar matéria, "
        "`ler` para ler o texto completo (livros, PDFs, fóruns), `prazos` para datas de e-fólios e testes, "
        "e `novidades` para saber o que mudou. Responde em português de Portugal e cita sempre o curso, "
        "o tópico e o link da plataforma de onde veio a informação. Se `estado` indicar que o acesso "
        "expirou, avisa que é preciso renovar o token."
    ),
)


def _dt(v):
    return v.astimezone(TZ).strftime("%d/%m/%Y %H:%M") if v else "—"


def _course_names():
    with db.conn() as c:
        return {r["id"]: r["fullname"] for r in c.execute("SELECT id, fullname FROM courses")}


@mcp.tool()
def estado() -> str:
    """Estado do sistema: última sincronização, acesso à plataforma e cursos sincronizados."""
    last = db.get_state("last_sync") or {}
    tok = db.get_state("token_status") or {}
    prog = db.get_state("sync_progress")
    lines = ["# Estado"]
    lines.append(f"- Acesso à plataforma: {'OK' if tok.get('ok') else 'EXPIRADO — é preciso renovar o token' if tok else 'ainda não verificado'}")
    if last:
        lines.append(f"- Última sincronização: {last.get('fim') or last.get('inicio', '—')} "
                     f"({'sucesso' if last.get('ok') else 'falhou: ' + str(last.get('erro'))})")
    if prog:
        lines.append(f"- A sincronizar agora: {prog.get('fase')}")
    lines.append(f"- Sincronização automática: todos os dias às {config.SYNC_HOUR}h")
    with db.conn() as c:
        for r in c.execute("""SELECT c.id, c.fullname, c.synced_at,
                                (SELECT count(*) FROM items i WHERE i.course_id=c.id AND NOT removed) n
                              FROM courses c WHERE c.id = ANY(%s) ORDER BY c.fullname""", (sync.course_ids(),)):
            lines.append(f"- {r['fullname']} (id {r['id']}): {r['n']} itens, sincronizado {_dt(r['synced_at'])}")
    return "\n".join(lines)


@mcp.tool()
def listar_cursos() -> str:
    """Lista os cursos sincronizados com o número de tópicos e itens."""
    with db.conn() as c:
        rows = c.execute("""SELECT c.id, c.fullname, c.url, c.synced_at, jsonb_array_length(c.outline) secs,
                              (SELECT count(*) FROM items i WHERE i.course_id=c.id AND NOT removed) n
                            FROM courses c WHERE c.id = ANY(%s) ORDER BY c.fullname""",
                         (sync.course_ids(),)).fetchall()
    if not rows:
        return "Ainda não há cursos sincronizados. Usa `sincronizar_agora`."
    return "\n".join(f"- **{r['fullname']}** — id {r['id']}, {r['secs']} tópicos, {r['n']} itens "
                     f"(atualizado {_dt(r['synced_at'])}) — {r['url']}" for r in rows)


@mcp.tool()
def ver_curso(curso_id: int, topico: str | None = None) -> str:
    """Estrutura de um curso: tópicos e atividades, com a chave de cada item para usar em `ler`.

    curso_id: id do curso (ver `listar_cursos`).
    topico: opcional, parte do nome de um tópico para mostrar só esse.
    """
    with db.conn() as c:
        r = c.execute("SELECT fullname, url, outline FROM courses WHERE id=%s", (curso_id,)).fetchone()
    if not r:
        return f"Curso {curso_id} não está sincronizado."
    out = [f"# {r['fullname']}", r["url"], ""]
    for node in r["outline"]:
        if topico and topico.lower() not in node["seccao"].lower():
            continue
        if not node["itens"] and not topico:
            continue
        out.append(f"{'###' if node['subseccao'] else '##'} {node['seccao']}")
        for it in node["itens"]:
            out.append(f"- [{it['tipo']}] {it['titulo']} — `{it['key']}`")
            for p in it.get("partes") or []:
                out.append(f"    - [{p['tipo']}] {p['titulo']} — `{p['key']}`")
        out.append("")
    return "\n".join(out)


@mcp.tool()
def ler(chave: str, parte: int = 1) -> str:
    """Lê o texto completo de um item (atividade, capítulo, ficheiro/PDF, discussão de fórum).

    chave: a chave do item, como aparece em `ver_curso` ou `pesquisar` (ex.: `cm:1372213`, `book:…`, `file:…`).
    parte: textos longos são divididos em partes; pede a seguinte quando indicado.
    """
    with db.conn() as c:
        r = c.execute("SELECT * FROM items WHERE key=%s", (chave,)).fetchone()
        if r and r["key"].startswith("cm:"):
            cm = r["key"][3:]
            subs = c.execute("""SELECT key, kind, title FROM items WHERE NOT removed AND
                                  (key LIKE %s OR key LIKE %s OR key = %s) ORDER BY key""",
                             (f"book:{cm}:%", f"file:{cm}:%", f"page:{cm}")).fetchall()
        else:
            subs = []
    if not r:
        return f"Não encontrei o item `{chave}`."
    names = _course_names()
    total = max(1, -(-len(r["text"]) // PART))
    parte = min(max(1, parte), total)
    chunk = r["text"][(parte - 1) * PART: parte * PART]
    head = [f"# {r['title']}", f"Curso: {names.get(r['course_id'], r['course_id'])} · Tópico: {r['section']} · "
            f"Tipo: {r['kind']}", f"Link: {r['url']}", f"Atualizado: {_dt(r['updated_at'])}"]
    if r["removed"]:
        head.append("⚠️ Este item já não existe na plataforma.")
    if total > 1:
        head.append(f"Parte {parte} de {total}" + (f" — pede `parte={parte + 1}` para continuar." if parte < total else ""))
    body = "\n".join(head) + "\n\n" + (chunk or "(sem texto)")
    if subs and parte == 1:
        body += "\n\nConteúdos desta atividade:\n" + "\n".join(f"- [{s['kind']}] {s['title']} — `{s['key']}`" for s in subs)
    return body


@mcp.tool()
def pesquisar(consulta: str, curso_id: int | None = None, limite: int = 10) -> str:
    """Pesquisa em todos os conteúdos (textos, livros, PDFs, Word, fóruns). Devolve excertos e chaves para `ler`.

    consulta: palavras a procurar (aceita "frase exata" e -excluir).
    curso_id: opcional, limita a um curso.
    """
    limite = max(1, min(limite, 30))
    ids = [curso_id] if curso_id else sync.course_ids()
    sql = """SELECT key, course_id, section, kind, title, url,
                    ts_rank(tsv, q) rank,
                    ts_headline('portuguese', left(text, 200000), q,
                                'MaxFragments=2, MaxWords=35, MinWords=12, StartSel=**, StopSel=**') excerto
             FROM items, websearch_to_tsquery('portuguese', %s) q
             WHERE tsv @@ q AND NOT removed AND course_id = ANY(%s)
             ORDER BY rank DESC LIMIT %s"""
    with db.conn() as c:
        rows = c.execute(sql, (consulta, ids, limite)).fetchall()
        if not rows:  # recurso: procura literal (nomes próprios, siglas)
            rows = c.execute("""SELECT key, course_id, section, kind, title, url,
                                  substr(text, greatest(1, strpos(lower(text), lower(%s)) - 150), 400) excerto
                                FROM items WHERE NOT removed AND course_id = ANY(%s)
                                  AND (title ILIKE %s OR text ILIKE %s) LIMIT %s""",
                             (consulta, ids, f"%{consulta}%", f"%{consulta}%", limite)).fetchall()
    if not rows:
        return f"Nada encontrado para «{consulta}»."
    names = _course_names()
    out = []
    for r in rows:
        out.append(f"### {r['title']} — `{r['key']}`\n{names.get(r['course_id'])} · {r['section']} · {r['kind']}\n"
                   f"{r['url']}\n> {' '.join((r['excerto'] or '').split())}")
    return "\n\n".join(out)


@mcp.tool()
def prazos(incluir_passados: bool = False) -> str:
    """Datas de entrega e abertura de trabalhos (e-fólios) e testes de todos os cursos."""
    since = datetime(2000, 1, 1, tzinfo=timezone.utc) if incluir_passados else datetime.now(timezone.utc) - timedelta(days=1)
    with db.conn() as c:
        rows = c.execute("""SELECT * FROM deadlines WHERE course_id = ANY(%s)
                              AND coalesce(due_at, cutoff_at, opens_at) >= %s
                            ORDER BY coalesce(due_at, cutoff_at, opens_at)""",
                         (sync.course_ids(), since)).fetchall()
    if not rows:
        return "Não há prazos registados" + ("." if incluir_passados else " a partir de hoje.")
    names = _course_names()
    out = []
    for r in rows:
        parts = []
        if r["opens_at"]:
            parts.append(f"abre {_dt(r['opens_at'])}")
        if r["due_at"]:
            parts.append(f"entrega {_dt(r['due_at'])}")
        if r["cutoff_at"] and r["cutoff_at"] != r["due_at"]:
            parts.append(f"limite {_dt(r['cutoff_at'])}")
        out.append(f"- **{r['title']}** ({r['kind']}, {names.get(r['course_id'], r['course_id'])}): "
                   f"{', '.join(parts) or 'sem data'} — {r['url']}")
    return "\n".join(out)


@mcp.tool()
def novidades(dias: int = 7, curso_id: int | None = None) -> str:
    """O que foi adicionado, alterado ou removido nos cursos nos últimos dias (inclui novas mensagens nos fóruns)."""
    ids = [curso_id] if curso_id else sync.course_ids()
    with db.conn() as c:
        rows = c.execute("""SELECT ch.*, i.kind, i.url FROM changes ch LEFT JOIN items i ON i.key = ch.item_key
                            WHERE ch.at >= now() - make_interval(days => %s) AND ch.course_id = ANY(%s)
                            ORDER BY ch.course_id, ch.at DESC""", (dias, ids)).fetchall()
    tok = db.get_state("token_status") or {}
    warn = "" if tok.get("ok", True) else "⚠️ O acesso à plataforma expirou: estas novidades podem estar desatualizadas.\n\n"
    if not rows:
        return warn + f"Sem alterações nos últimos {dias} dias."
    names = _course_names()
    out, current = [warn] if warn else [], None
    for r in rows:
        if r["course_id"] != current:
            current = r["course_id"]
            out.append(f"\n## {names.get(current, current)}")
        out.append(f"- {r['change'].upper()} {_dt(r['at'])} · [{r['kind'] or ''}] {r['title']} "
                   f"({r['section']}) — `{r['item_key']}`")
    return "\n".join(out).strip()


@mcp.tool()
async def sincronizar_agora() -> str:
    """Vai buscar já as atualizações à plataforma (demora alguns minutos; corre em segundo plano)."""
    if sync.running():
        return "Já está a sincronizar. Consulta `estado` daqui a pouco."
    asyncio.get_running_loop().create_task(sync.sync_all())
    return "Sincronização iniciada. Demora normalmente 2 a 5 minutos; depois usa `novidades` ou `estado`."


@mcp.tool()
async def cursos_inscritos() -> str:
    """Todos os cursos em que a estudante está inscrita na plataforma, e quais estão a ser sincronizados."""
    m = Moodle(sync.current_token())
    try:
        info = await m.call("core_webservice_get_site_info")
        courses = await m.call("core_enrol_get_users_courses", userid=info["userid"])
    except TokenInvalido:
        return "O acesso à plataforma expirou: é preciso renovar o token."
    finally:
        await m.close()
    active = set(sync.course_ids())
    return "\n".join(f"- {'✅' if c['id'] in active else '◻️'} {c['fullname']} (id {c['id']})"
                     for c in sorted(courses, key=lambda c: c["fullname"]))


@mcp.tool()
def gerir_cursos(adicionar: list[int] | None = None, remover: list[int] | None = None) -> str:
    """Escolhe que cursos são sincronizados (ids de `cursos_inscritos`). Depois corre `sincronizar_agora`."""
    ids = list(sync.course_ids())
    for i in adicionar or []:
        if i not in ids:
            ids.append(i)
    ids = [i for i in ids if i not in set(remover or [])]
    db.set_state("course_ids", ids)
    return f"Cursos sincronizados agora: {ids}. Corre `sincronizar_agora` para atualizar."


# ---------- administração (renovar token, forçar sync) ----------

def _authorized(request: Request) -> bool:
    got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    return hmac.compare_digest(got, config.ADMIN_SECRET)


async def admin_token(request: Request):
    """POST {"token": "..."} ou {"url": "moodlemobile://token=..."} — guarda um token novo."""
    if not _authorized(request):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    body = await request.json()
    token = body.get("token")
    if not token and body.get("url"):
        b64 = body["url"].split("token=", 1)[1]
        token = base64.b64decode(b64 + "=" * (-len(b64) % 4)).decode().split(":::")[1]
    m = Moodle(token)
    try:
        info = await m.call("core_webservice_get_site_info")
    except TokenInvalido:
        return JSONResponse({"erro": "token inválido"}, status_code=400)
    finally:
        await m.close()
    db.set_state("moodle_token", token)
    db.set_state("token_status", {"ok": True, "verificado": datetime.now(timezone.utc).isoformat(),
                                  "utilizador": info.get("fullname")})
    asyncio.get_running_loop().create_task(sync.sync_all())
    return JSONResponse({"ok": True, "utilizador": info.get("fullname"), "sync": "iniciada"})


async def admin_sync(request: Request):
    if not _authorized(request):
        return JSONResponse({"erro": "não autorizado"}, status_code=401)
    if request.query_params.get("wait"):
        return JSONResponse(await sync.sync_all())
    asyncio.get_running_loop().create_task(sync.sync_all())
    return JSONResponse({"ok": True, "sync": "iniciada"})


async def health(_):
    return PlainTextResponse("ok")


async def daily_loop():
    """Sincroniza ao arrancar (se nunca sincronizou) e depois todos os dias à SYNC_HOUR."""
    if not db.get_state("last_sync"):
        await sync.sync_all()
    while True:
        now = datetime.now(TZ)
        nxt = now.replace(hour=config.SYNC_HOUR, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            log.info("sincronização diária: %s", await sync.sync_all())
        except Exception:
            log.exception("sincronização diária falhou")


def build_app():
    db.init()
    auth.init()
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(
            allowed_hosts=[config.PUBLIC_HOST, "localhost:*", "127.0.0.1:*"],
            allowed_origins=["https://claude.ai", f"https://{config.PUBLIC_HOST}"],
        ),
    )

    @contextlib.asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(daily_loop())
        async with inner.router.lifespan_context(inner):
            yield
        task.cancel()

    return Starlette(
        routes=[
            Route("/", health),
            Route("/admin/token", admin_token, methods=["POST"]),
            Route("/admin/sync", admin_sync, methods=["POST"]),
            Route("/login", auth.login, methods=["GET", "POST"]),
            Mount("/", app=inner),
        ],
        lifespan=lifespan,
    )


if __name__ == "__main__":
    uvicorn.run(build_app(), host="0.0.0.0", port=int(__import__("os").environ.get("PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips="*")
