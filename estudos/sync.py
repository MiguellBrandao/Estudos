"""Sincronização: lê os cursos pela API do Moodle e guarda tudo na base de dados.

A API devolve sempre a mesma estrutura (tópicos → atividades → ficheiros),
seja qual for o aspeto visual do curso, por isso não há scraping de HTML.
"""
import asyncio
import hashlib
import json
import logging
import unicodedata
from datetime import datetime, timezone

from . import config, db
from .extract import OCR_PENDING, file_to_text, html_to_text, wanted
from .moodle import Moodle, MoodleErro, TokenInvalido

log = logging.getLogger(__name__)

MOD_LABEL = {
    "book": "livro", "page": "página", "resource": "ficheiro", "folder": "pasta",
    "url": "link", "label": "texto", "forum": "fórum", "assign": "trabalho",
    "quiz": "teste", "scorm": "módulo interativo", "checklist": "lista de verificação",
    "lesson": "lição", "h5pactivity": "atividade H5P", "glossary": "glossário",
    "choice": "sondagem", "feedback": "inquérito", "wiki": "wiki", "workshop": "workshop",
}

_lock = asyncio.Lock()


def current_token() -> str:
    return db.get_state("moodle_token") or config.MOODLE_TOKEN


def course_ids() -> list[int]:
    ids = db.get_state("course_ids")
    return ids if ids is not None else config.DEFAULT_COURSES


def running() -> bool:
    return _lock.locked()


async def sync_all() -> dict:
    if _lock.locked():
        return {"ok": False, "erro": "Já há uma sincronização a decorrer."}
    async with _lock:
        started = datetime.now(timezone.utc)
        db.set_state("sync_progress", {"inicio": started.isoformat(), "fase": "a começar"})
        m = Moodle(current_token())
        resumo = {}
        try:
            info = await m.call("core_webservice_get_site_info")
            db.set_state("token_status", {"ok": True, "verificado": started.isoformat(),
                                          "utilizador": info.get("fullname")})
            ids = course_ids()
            intros = await sync_deadlines(m, ids)
            for cid in ids:
                db.set_state("sync_progress", {"inicio": started.isoformat(), "fase": f"curso {cid}"})
                try:
                    resumo[cid] = await sync_course(m, cid, intros)
                except MoodleErro as e:
                    log.exception("curso %s", cid)
                    resumo[cid] = {"erro": str(e)}
            result = {"ok": True, "inicio": started.isoformat(),
                      "fim": datetime.now(timezone.utc).isoformat(), "cursos": resumo}
            # Conteúdo todo já gravado; o OCR (lento) dos PDFs digitalizados vem depois.
            db.set_state("last_sync", result)
            result["ocr"] = await ocr_pending(m, ids, started)
        except TokenInvalido as e:
            db.set_state("token_status", {"ok": False, "verificado": started.isoformat(), "erro": str(e)})
            result = {"ok": False, "erro": "O acesso à PlataformAbERTA expirou: é preciso renovar o token."}
        except Exception as e:
            log.exception("sincronização falhou")
            result = {"ok": False, "erro": f"{e.__class__.__name__}: {e}"}
        finally:
            await m.close()
            db.set_state("sync_progress", None)
        db.set_state("last_sync", result)
        return result


async def ocr_pending(m: Moodle, ids: list[int], started) -> dict:
    """Segunda fase: OCR dos PDFs digitalizados, sem bloquear o resto do conteúdo."""
    with db.conn() as c:
        rows = c.execute("SELECT key, title, url, meta FROM items WHERE NOT removed AND course_id = ANY(%s) "
                         "AND text = %s", (ids, OCR_PENDING)).fetchall()
    if not rows:
        return {"ficheiros": 0}
    done = 0
    slots = asyncio.Semaphore(2)

    async def one(row):
        nonlocal done
        async with slots:
            fileurl = row["meta"].get("fileurl")
            data = await m.download(fileurl, config.MAX_FILE_MB * 1024 * 1024) if fileurl else None
            if data is None:
                return
            text = await asyncio.to_thread(file_to_text, row["meta"]["filename"], data, True)
            h = hashlib.sha1((row["title"] + "\x00" + text).encode()).hexdigest()
            with db.conn() as c:  # não conta como alteração: é o mesmo ficheiro, agora legível
                c.execute("UPDATE items SET text=%s, hash=%s WHERE key=%s AND text=%s",
                          (text, h, row["key"], OCR_PENDING))
            done += 1
            db.set_state("sync_progress", {"inicio": started.isoformat(),
                                           "fase": f"OCR de PDFs digitalizados ({done}/{len(rows)})"})

    db.set_state("sync_progress", {"inicio": started.isoformat(), "fase": f"OCR de PDFs digitalizados (0/{len(rows)})"})
    await asyncio.gather(*(one(r) for r in rows))
    return {"ficheiros": len(rows), "feitos": done}


async def sync_deadlines(m: Moodle, ids: list[int]) -> dict[int, str]:
    """Guarda prazos de trabalhos e testes; devolve as instruções (intro) por cmid."""
    intros: dict[int, str] = {}
    rows = []
    a = await m.call("mod_assign_get_assignments", courseids=ids)
    for c in a.get("courses", []):
        for x in c.get("assignments", []):
            intros[x["cmid"]] = html_to_text(x.get("intro"))
            rows.append((f"assign:{x['cmid']}", c["id"], "trabalho", x["name"],
                         f"{config.MOODLE_URL}/mod/assign/view.php?id={x['cmid']}",
                         _ts(x.get("allowsubmissionsfromdate")), _ts(x.get("duedate")), _ts(x.get("cutoffdate"))))
    q = await m.call("mod_quiz_get_quizzes_by_courses", courseids=ids)
    for x in q.get("quizzes", []):
        intros[x["coursemodule"]] = html_to_text(x.get("intro"))
        rows.append((f"quiz:{x['coursemodule']}", x["course"], "teste", x["name"],
                     f"{config.MOODLE_URL}/mod/quiz/view.php?id={x['coursemodule']}",
                     _ts(x.get("timeopen")), _ts(x.get("timeclose")), None))
    with db.conn() as c, c.transaction():
        c.execute("DELETE FROM deadlines WHERE course_id = ANY(%s)", (ids,))
        c.cursor().executemany("INSERT INTO deadlines VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (key) DO NOTHING", rows)
    return intros


async def sync_course(m: Moodle, cid: int, intros: dict[int, str]) -> dict:
    info = (await m.call("core_course_get_courses_by_field", field="id", value=cid))["courses"]
    if not info:
        raise MoodleErro(f"curso {cid} não encontrado ou sem acesso")
    info = info[0]
    sections = await m.call("core_course_get_contents", courseid=cid)

    with db.conn() as c:
        old = {r["key"]: r for r in c.execute(
            "SELECT key, hash, meta, text, removed FROM items WHERE course_id=%s", (cid,))}
        first_time = c.execute("SELECT synced_at FROM courses WHERE id=%s", (cid,)).fetchone() is None

    items: dict[str, dict] = {}
    outline = []
    sem = asyncio.Semaphore(4)
    jobs = []

    def add(key, kind, title, section, url, text, meta=None):
        items[key] = {"key": key, "course_id": cid, "kind": kind, "title": title, "section": section,
                      "url": url, "text": text, "meta": meta or {}}

    # Subsecções (Moodle 4.5) aparecem como secções à parte: dá-lhes o nome do tópico-pai.
    by_id = {s["id"]: s for s in sections}
    parent_of = {}
    for s in sections:
        for mod in s["modules"]:
            if mod["modname"] == "subsection":
                try:
                    child = int(json.loads(mod.get("customdata") or "{}").get("sectionid"))
                    parent_of[child] = s["id"]
                except (TypeError, ValueError):
                    pass

    def section_path(sid):
        names, seen = [], set()
        while sid in by_id and sid not in seen:
            seen.add(sid)
            names.append(html_to_text(by_id[sid]["name"]) or f"Tópico {by_id[sid]['section']}")
            sid = parent_of.get(sid)
        return " › ".join(reversed(names))

    forums = await _forums(m, cid)

    for s in sections:
        path = section_path(s["id"])
        node = {"seccao": path, "subseccao": s["id"] in parent_of, "itens": []}
        summary = html_to_text(s.get("summary"))
        if summary:
            key = f"sec:{s['id']}"
            add(key, "apresentação do tópico", path, path,
                f"{config.MOODLE_URL}/course/section.php?id={s['id']}", summary)
            node["itens"].append({"key": key, "tipo": "apresentação do tópico", "titulo": path})

        for mod in s["modules"]:
            if not mod.get("uservisible", True) or mod["modname"] == "subsection":
                continue
            name = html_to_text(mod["name"])
            kind = MOD_LABEL.get(mod["modname"], mod["modname"])
            key = f"cm:{mod['id']}"
            url = mod.get("url") or f"{config.MOODLE_URL}/course/view.php?id={cid}"
            body = [html_to_text(mod.get("description"))]
            if mod["id"] in intros and intros[mod["id"]] not in body[0]:
                body.append(intros[mod["id"]])
            dates = [f"{d['label']} {datetime.fromtimestamp(d['timestamp']).strftime('%d/%m/%Y %H:%M')}"
                     for d in mod.get("dates") or [] if d.get("timestamp")]
            if dates:
                body.append("Datas: " + "; ".join(dates))
            children = []
            contents = mod.get("contents") or []

            if mod["modname"] == "book":
                titles = _book_titles(contents)
                for f in contents:
                    if f.get("filename") == "index.html" and f.get("fileurl"):
                        chap = f["filepath"].strip("/").split("/")[0]
                        ckey = f"book:{mod['id']}:{chap}"
                        ctitle = f"{name} — {titles.get(chap, 'capítulo')}"
                        children.append({"key": ckey, "tipo": "capítulo", "titulo": ctitle})
                        jobs.append(_file_job(m, sem, old, add, ckey, "capítulo", ctitle, path, url, f, html=True))
                body.append("Capítulos: " + "; ".join(titles.values()) if titles else "")
            elif mod["modname"] == "page":
                for f in contents:
                    if f.get("filename") == "index.html" and f.get("fileurl"):
                        jobs.append(_file_job(m, sem, old, add, f"page:{mod['id']}", "página", name, path, url, f,
                                              html=True))
                        children.append({"key": f"page:{mod['id']}", "tipo": "conteúdo da página", "titulo": name})
                media = [f["filename"] for f in contents if f.get("filename") != "index.html"]
                if media:
                    body.append("Ficheiros multimédia (não transcritos): " + ", ".join(media))
            elif mod["modname"] == "url":
                links = [f["fileurl"] for f in contents if f.get("fileurl")]
                body.append("Link: " + " ".join(links))
            elif mod["modname"] in ("resource", "folder"):
                skipped = []
                for f in contents:
                    if f.get("type") != "file" or not f.get("fileurl"):
                        continue
                    fname = unicodedata.normalize("NFC", f["filename"])
                    if wanted(fname):
                        fkey = f"file:{mod['id']}:" + hashlib.sha1((f.get('filepath', '/') + fname).encode()).hexdigest()[:8]
                        children.append({"key": fkey, "tipo": "ficheiro", "titulo": fname})
                        jobs.append(_file_job(m, sem, old, add, fkey, "ficheiro", fname, path, url, f,
                                              parent=name))
                    else:
                        skipped.append(fname)
                if skipped:
                    body.append("Outros ficheiros (imagem/vídeo/áudio, sem texto extraído): " + ", ".join(skipped))
            elif mod["modname"] == "forum" and mod["instance"] in forums:
                for d in forums[mod["instance"]]:
                    dkey = f"forum:{d['id']}"
                    children.append({"key": dkey, "tipo": "discussão", "titulo": d["title"]})
                    add(dkey, "discussão do fórum", f"{name}: {d['title']}", path,
                        f"{config.MOODLE_URL}/mod/forum/discuss.php?d={d['id']}", d["text"],
                        {"tm": d["tm"], "autor": d["autor"], "data": d["data"]})
                body.append(f"{len(forums[mod['instance']])} discussões")
            elif mod["modname"] in ("scorm", "h5pactivity", "lesson"):
                body.append("Conteúdo interativo: só pode ser visto na plataforma.")

            text = "\n\n".join(b for b in body if b)
            add(key, kind, name, path, url, text, {"modname": mod["modname"]})
            node["itens"].append({"key": key, "tipo": kind, "titulo": name, "partes": children})
        outline.append(node)

    await asyncio.gather(*jobs)
    stats = _save(cid, info, outline, items, old, first_time)
    return stats


async def _forums(m: Moodle, cid: int) -> dict[int, list[dict]]:
    """Discussões de todos os fóruns do curso, com as respostas."""
    out: dict[int, list[dict]] = {}
    for f in await m.call("mod_forum_get_forums_by_courses", courseids=[cid]):
        discussions = []
        page = 0
        while page < 10:
            r = await m.call("mod_forum_get_forum_discussions", forumid=f["id"], page=page, perpage=50)
            ds = r.get("discussions", [])
            discussions += ds
            if len(ds) < 50:
                break
            page += 1
        items = []
        for d in discussions:
            text = [f"{d.get('userfullname', '')} — {_fmt(d.get('created'))}\n{html_to_text(d.get('message'))}"]
            if d.get("numreplies"):
                try:
                    posts = (await m.call("mod_forum_get_discussion_posts", discussionid=d["discussion"],
                                          sortby="created", sortdirection="ASC"))["posts"]
                    text = [f"{p['author']['fullname']} — {_fmt(p['timecreated'])}\n{html_to_text(p['message'])}"
                            for p in posts]
                except MoodleErro:
                    pass
            items.append({"id": d["discussion"], "title": html_to_text(d["name"]),
                          "text": "\n\n---\n\n".join(text), "tm": d.get("timemodified"),
                          "autor": d.get("userfullname"), "data": _fmt(d.get("created"))})
        out[f["id"]] = items
    return out


def _file_job(m, sem, old, add, key, kind, title, section, url, f, html=False, parent=None):
    async def run():
        meta = {"tm": f.get("timemodified"), "size": f.get("filesize"), "filename": f["filename"],
                "fileurl": f["fileurl"]}
        if parent:
            meta["atividade"] = parent
        prev = old.get(key)
        # Ficheiro inalterado: reaproveita o texto já extraído, sem descarregar.
        if prev and not prev["removed"] and prev["meta"].get("tm") == meta["tm"] \
                and prev["meta"].get("size") == meta["size"] and not prev["text"].startswith(("[PDF sem texto", "[não foi possível")):
            add(key, kind, title, section, url, prev["text"], meta)
            return
        async with sem:
            data = await m.download(f["fileurl"], config.MAX_FILE_MB * 1024 * 1024)
        if data is None:
            text = f"[ficheiro não descarregado (demasiado grande ou indisponível): {f['filename']}]"
        elif html:
            text = html_to_text(data.decode("utf-8", "replace"))
        else:
            text = await asyncio.to_thread(file_to_text, f["filename"], data, False)
        add(key, kind, title, section, url, text, meta)
    return run()


def _book_titles(contents) -> dict[str, str]:
    for f in contents:
        if f.get("filename") == "structure" and f.get("content"):
            try:
                struct = json.loads(f["content"])
            except ValueError:
                return {}
            titles = {}

            def walk(nodes):
                for n in nodes:
                    titles[n["href"].split("/")[0]] = html_to_text(n.get("title"))
                    walk(n.get("subitems") or [])
            walk(struct)
            return titles
    return {}


def _save(cid, info, outline, items, old, first_time) -> dict:
    novos = alterados = removidos = 0
    with db.conn() as c, c.transaction():
        c.execute("""INSERT INTO courses (id, fullname, shortname, url, outline, synced_at)
                     VALUES (%s,%s,%s,%s,%s,now())
                     ON CONFLICT (id) DO UPDATE SET fullname=excluded.fullname, shortname=excluded.shortname,
                       url=excluded.url, outline=excluded.outline, synced_at=now()""",
                  (cid, info["fullname"], info.get("shortname"),
                   f"{config.MOODLE_URL}/course/view.php?id={cid}", json.dumps(outline, ensure_ascii=False)))
        for it in items.values():
            h = hashlib.sha1((it["title"] + "\x00" + it["text"]).encode()).hexdigest()
            prev = old.get(it["key"])
            change = None
            if prev is None or prev["removed"]:
                change = "novo"
            elif prev["hash"] != h:
                change = "alterado"
            c.execute("""INSERT INTO items (key, course_id, section, kind, title, url, text, hash, meta)
                         VALUES (%(key)s,%(course_id)s,%(section)s,%(kind)s,%(title)s,%(url)s,%(text)s,%(hash)s,%(meta)s)
                         ON CONFLICT (key) DO UPDATE SET section=excluded.section, kind=excluded.kind,
                           title=excluded.title, url=excluded.url, text=excluded.text, meta=excluded.meta,
                           removed=false,
                           updated_at = CASE WHEN items.hash<>excluded.hash OR items.removed THEN now()
                                        ELSE items.updated_at END,
                           hash=excluded.hash""",
                      {**it, "hash": h, "meta": json.dumps(it["meta"], ensure_ascii=False)})
            if change and not first_time:
                c.execute("INSERT INTO changes (course_id, item_key, change, title, section) VALUES (%s,%s,%s,%s,%s)",
                          (cid, it["key"], change, it["title"], it["section"]))
            novos += change == "novo"
            alterados += change == "alterado"
        gone = [k for k, r in old.items() if k not in items and not r["removed"]]
        for k in gone:
            row = c.execute("UPDATE items SET removed=true, updated_at=now() WHERE key=%s RETURNING title, section",
                            (k,)).fetchone()
            c.execute("INSERT INTO changes (course_id, item_key, change, title, section) VALUES (%s,%s,'removido',%s,%s)",
                      (cid, k, row["title"], row["section"]))
        removidos = len(gone)
    return {"curso": info["fullname"], "itens": len(items), "novos": novos, "alterados": alterados,
            "removidos": removidos, "primeira_vez": first_time}


def _ts(v):
    return datetime.fromtimestamp(v, timezone.utc) if v else None


def _fmt(v):
    return datetime.fromtimestamp(v).strftime("%d/%m/%Y %H:%M") if v else ""
