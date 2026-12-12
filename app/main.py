import datetime as dt
import json
import os
import re
from urllib.parse import urlencode
import secrets
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import adn, ixc, painel, pedidos, seguranca

ROTULO_TIPO = {"nfse": "NFS-e emitidas", "nfe": "NF-e recebidas", "emitidas": "NF-e/NFCom emitidas"}
from .db import db, iniciar

BASE = Path(__file__).parent
VERSAO = os.environ.get("APP_VERSION", "1.1.1")

seguranca.checar_config()
app = FastAPI(title="Descomplica", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=seguranca.SECRET_KEY, session_cookie="descomplica",
                   max_age=12 * 3600, same_site="strict",
                   https_only=os.environ.get("COOKIE_SEGURO", "0") == "1")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
tpl = Jinja2Templates(directory=BASE / "templates")

# Cabeçalhos de segurança. Os templates usam <script>/onsubmit/style inline e a fonte do Google,
# por isso 'unsafe-inline' e fonts.googleapis/gstatic; o resto fica restrito ao próprio site.
CABECALHOS_SEGURANCA = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}
HSTS = "max-age=31536000"  # só vai quando COOKIE_SEGURO=1 (atrás de HTTPS)


@app.middleware("http")
async def cabecalhos_seguranca(request: Request, call_next):
    resposta = await call_next(request)
    for k, v in CABECALHOS_SEGURANCA.items():
        resposta.headers.setdefault(k, v)
    if os.environ.get("COOKIE_SEGURO", "0") == "1":
        resposta.headers.setdefault("Strict-Transport-Security", HSTS)
    if request.url.path != "/saude" and not request.url.path.startswith("/static/"):
        resposta.headers.setdefault("Cache-Control", "no-store")
    return resposta


def formatar_cnpj(c):
    c = re.sub(r"\D", "", c or "")
    return f"{c[:2]}.{c[2:5]}.{c[5:8]}/{c[8:12]}-{c[12:]}" if len(c) == 14 else c


MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
         "agosto", "setembro", "outubro", "novembro", "dezembro"]


def nome_mes(am):
    try:
        a, m = am.split("-")
        return f"{MESES[int(m) - 1]} de {a}"
    except Exception:
        return am


tpl.env.filters["cnpj"] = formatar_cnpj
tpl.env.filters["mes"] = nome_mes


def data_br(s):
    try:
        return dt.datetime.fromisoformat(s).strftime("%d/%m/%Y %H:%M") if " " in s or "T" in s \
            else dt.date.fromisoformat(s).strftime("%d/%m/%Y")
    except Exception:
        return s or ""


tpl.env.filters["data"] = data_br
tpl.env.filters["moeda"] = painel.moeda
tpl.env.filters["milhar"] = lambda n: f"{int(n or 0):,}".replace(",", ".")


@app.on_event("startup")
def ao_iniciar():
    iniciar()
    with db() as con:
        if not con.execute("SELECT 1 FROM usuarios LIMIT 1").fetchone():
            u = os.environ.get("ADMIN_USUARIO", "admin")
            s = os.environ.get("ADMIN_SENHA") or secrets.token_urlsafe(12)
            con.execute("INSERT INTO usuarios (usuario, nome, senha_hash, admin, trocar_senha) VALUES (?,?,?,1,1)",
                        (u, "Administrador", seguranca.hash_senha(s)))
            if not os.environ.get("ADMIN_SENHA"):
                print(f"\n*** Usuário inicial: {u}  senha: {s}  (troque no primeiro acesso) ***\n", flush=True)
    pedidos.limpar_antigos()
    pedidos.importar_pedidos_antigos()
    pedidos.retomar_pendentes()


# ------------------------------------------------------------------ helpers
def usuario_atual(request: Request):
    uid = request.session.get("uid")
    if not uid:
        return None
    with db() as con:
        u = con.execute("SELECT * FROM usuarios WHERE id = ? AND ativo = 1", (uid,)).fetchone()
    return dict(u) if u else None


def csrf_token(request: Request):
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


def checar_csrf(request: Request, token: str):
    if not token or not secrets.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(400, "Sessão expirada. Volte e tente de novo.")


def render(request, nome, user=None, **ctx):
    ctx.update(request=request, user=user, csrf=csrf_token(request), versao=VERSAO,
               aviso=request.session.pop("aviso", None), erro=request.session.pop("erro", None))
    return tpl.TemplateResponse(request, nome, ctx)


def avisar(request, msg, erro=False):
    request.session["erro" if erro else "aviso"] = msg


class Redirecionar(Exception):
    def __init__(self, url):
        self.url = url


@app.exception_handler(Redirecionar)
async def _redir(request, exc):
    return RedirectResponse(exc.url, status_code=303)


def exigir(request, admin=False):
    u = usuario_atual(request)
    if not u:
        raise Redirecionar("/entrar")
    if u["trocar_senha"] and request.url.path not in ("/conta", "/sair"):
        raise Redirecionar("/conta")
    if admin and not u["admin"]:
        raise HTTPException(403, "Somente administradores.")
    return u


# --------------------------------------------------------------------- login
@app.get("/saude")
def saude():
    return {"ok": True, "versao": VERSAO}


@app.get("/")
def inicio(request: Request):
    return RedirectResponse("/baixar" if usuario_atual(request) else "/entrar", 303)


@app.get("/entrar")
def entrar_form(request: Request):
    return render(request, "entrar.html")


@app.post("/entrar")
def entrar(request: Request, usuario: str = Form(...), senha: str = Form(...), csrf: str = Form("")):
    checar_csrf(request, csrf)
    chave = f"{request.client.host}:{usuario.lower()}"
    if seguranca.bloqueado(chave):
        avisar(request, "Muitas tentativas. Aguarde 15 minutos e tente de novo.", erro=True)
        return RedirectResponse("/entrar", 303)
    with db() as con:
        u = con.execute("SELECT * FROM usuarios WHERE lower(usuario) = lower(?) AND ativo = 1",
                        (usuario.strip(),)).fetchone()
    if not u or not seguranca.conferir_senha(senha, u["senha_hash"]):
        seguranca.registrar_falha(chave)
        avisar(request, "Usuário ou senha incorretos.", erro=True)
        return RedirectResponse("/entrar", 303)
    seguranca.limpar_falhas(chave)
    request.session.clear()
    request.session["uid"] = u["id"]
    return RedirectResponse("/conta" if u["trocar_senha"] else "/baixar", 303)


@app.post("/sair")
def sair(request: Request, csrf: str = Form("")):
    checar_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/entrar", 303)


@app.get("/conta")
def conta_form(request: Request):
    return render(request, "conta.html", exigir(request))


@app.post("/conta")
def conta(request: Request, atual: str = Form(...), nova: str = Form(...), confirma: str = Form(...),
          csrf: str = Form("")):
    checar_csrf(request, csrf)
    u = exigir(request)
    if not seguranca.conferir_senha(atual, u["senha_hash"]):
        avisar(request, "A senha atual não confere.", erro=True)
    elif nova != confirma:
        avisar(request, "A nova senha e a confirmação estão diferentes.", erro=True)
    elif (msg := seguranca.senha_fraca(nova)):
        avisar(request, msg, erro=True)
    else:
        with db() as con:
            con.execute("UPDATE usuarios SET senha_hash = ?, trocar_senha = 0 WHERE id = ?",
                        (seguranca.hash_senha(nova), u["id"]))
        avisar(request, "Senha alterada.")
        return RedirectResponse("/baixar", 303)
    return RedirectResponse("/conta", 303)


# -------------------------------------------------------------- baixar notas
@app.get("/baixar")
def baixar_form(request: Request):
    u = exigir(request)
    hoje = dt.date.today()
    anterior = (hoje.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    with db() as con:
        empresas = con.execute("SELECT * FROM empresas WHERE ativo = 1 ORDER BY nome").fetchall()
        hist = con.execute(
            "SELECT p.*, u.nome AS usuario_nome FROM pedidos p LEFT JOIN usuarios u ON u.id = p.usuario_id "
            + ("" if u["admin"] else "WHERE p.usuario_id = ? ") + "ORDER BY p.id DESC LIMIT 15",
            () if u["admin"] else (u["id"],)).fetchall()
    return render(request, "baixar.html", u, empresas=empresas, historico=hist,
                  mes_padrao=anterior, mes_max=hoje.strftime("%Y-%m"), ixc_ok=ixc.configurado())


@app.post("/baixar")
async def baixar(request: Request):
    u = exigir(request)
    form = await request.form()
    checar_csrf(request, form.get("csrf", ""))
    ids = [int(x) for x in form.getlist("empresas") if str(x).isdigit()]
    de = form.get("de", "")
    ate = form.get("ate", "") if form.get("modo") == "periodo" else de
    if not ids:
        avisar(request, "Escolha pelo menos uma empresa.", erro=True)
        return RedirectResponse("/baixar", 303)
    if not re.fullmatch(r"\d{4}-\d{2}", de or "") or not re.fullmatch(r"\d{4}-\d{2}", ate or "") or ate < de:
        avisar(request, "Escolha um mês válido.", erro=True)
        return RedirectResponse("/baixar", 303)
    if len(adn.meses_entre(de, ate)) > 24:
        avisar(request, "Escolha um período de até 24 meses.", erro=True)
        return RedirectResponse("/baixar", 303)
    aut, can = bool(form.get("autorizadas")), bool(form.get("canceladas"))
    if not (aut or can):
        avisar(request, "Marque autorizadas, canceladas ou as duas.", erro=True)
        return RedirectResponse("/baixar", 303)
    tipo = form.get("tipo") if form.get("tipo") in ("nfe", "emitidas") else "nfse"
    if tipo == "emitidas" and not ixc.configurado():
        avisar(request, "A ligação com o IXC ainda não está configurada.", erro=True)
        return RedirectResponse("/baixar", 303)
    par = {"empresas": ids, "de": de, "ate": ate, "autorizadas": aut, "canceladas": can, "tipo": tipo,
           "por": "competencia" if form.get("por") == "competencia" and tipo == "nfse" else "emissao",
           "ciencia": tipo == "nfe" and bool(form.get("ciencia"))}
    with db() as con:
        nomes = [r["nome"] for r in con.execute(
            f"SELECT nome FROM empresas WHERE id IN ({','.join('?' * len(ids))})", ids)]
        periodo = nome_mes(de) if de == ate else f"{nome_mes(de)} a {nome_mes(ate)}"
        desc = f"{ROTULO_TIPO[tipo]} · {periodo} · {', '.join(nomes)}"
        cur = con.execute("INSERT INTO pedidos (usuario_id, descricao, parametros, mensagem) VALUES (?,?,?,?)",
                          (u["id"], desc, json.dumps(par), "Na fila..."))
        pid = cur.lastrowid
    pedidos.enfileirar(pid)
    return RedirectResponse(f"/pedido/{pid}", 303)


def _pedido(request, pid):
    u = exigir(request)
    with db() as con:
        p = con.execute("SELECT * FROM pedidos WHERE id = ?", (pid,)).fetchone()
    if not p or (not u["admin"] and p["usuario_id"] != u["id"]):
        raise HTTPException(404, "Pedido não encontrado.")
    return u, dict(p)


@app.get("/pedido/{pid}")
def pedido(request: Request, pid: int):
    u, p = _pedido(request, pid)
    return render(request, "pedido.html", u, p=p, tem_pdf=p["status"] == "pronto" and _caminho_pdf(p).is_file())


@app.get("/pedido/{pid}/status")
def pedido_status(request: Request, pid: int):
    _, p = _pedido(request, pid)
    return JSONResponse({k: p[k] for k in ("status", "mensagem", "total_notas", "autorizadas", "canceladas")})


@app.get("/pedido/{pid}/arquivo")
def pedido_arquivo(request: Request, pid: int):
    _, p = _pedido(request, pid)
    caminho = pedidos.ARQUIVOS / (p["arquivo"] or "")
    if p["status"] != "pronto" or not caminho.is_file():
        avisar(request, "Este arquivo não está mais disponível. Peça de novo.", erro=True)
        return RedirectResponse("/baixar", 303)
    return FileResponse(caminho, filename=p["arquivo"], media_type="application/zip")


def _caminho_pdf(p):
    return pedidos.ARQUIVOS / (p["arquivo"] or "x.zip").replace(".zip", ".pdf")


@app.get("/pedido/{pid}/relatorio")
def pedido_relatorio(request: Request, pid: int):
    _, p = _pedido(request, pid)
    caminho = _caminho_pdf(p)
    if p["status"] != "pronto" or not caminho.is_file():
        avisar(request, "O relatório deste pedido não está disponível. Peça de novo.", erro=True)
        return RedirectResponse("/baixar", 303)
    return FileResponse(caminho, filename=caminho.name, media_type="application/pdf",
                        content_disposition_type="inline")


def _apagar_pedido(p):
    """Apaga o pedido e o .zip/.pdf dele. Pedido na fila ou baixando não sai (a tarefa ainda está rodando)."""
    if p["status"] in ("na_fila", "baixando"):
        return False
    if p["arquivo"]:
        (pedidos.ARQUIVOS / p["arquivo"]).unlink(missing_ok=True)
        _caminho_pdf(p).unlink(missing_ok=True)
    with db() as con:
        con.execute("DELETE FROM pedidos WHERE id = ?", (p["id"],))
    return True


@app.post("/pedido/{pid}/excluir")
def pedido_excluir(request: Request, pid: int, csrf: str = Form("")):
    checar_csrf(request, csrf)
    _, p = _pedido(request, pid)
    if _apagar_pedido(p):
        avisar(request, "Pedido excluído.")
    else:
        avisar(request, "Este pedido ainda está rodando. Espere terminar para excluir.", erro=True)
    return RedirectResponse("/baixar", 303)


@app.post("/pedidos/limpar-erros")
def pedidos_limpar_erros(request: Request, csrf: str = Form("")):
    u = exigir(request)
    checar_csrf(request, csrf)
    with db() as con:
        lista = con.execute("SELECT * FROM pedidos WHERE status = 'erro'"
                            + ("" if u["admin"] else " AND usuario_id = ?"),
                            () if u["admin"] else (u["id"],)).fetchall()
    n = sum(_apagar_pedido(dict(p)) for p in lista)
    avisar(request, f"{n} pedido{'s' if n != 1 else ''} com erro excluído{'s' if n != 1 else ''}.")
    return RedirectResponse("/baixar", 303)


# ------------------------------------------------------------------- painel
@app.get("/painel")
def painel_view(request: Request, ano: str = "", grupo: str = "emitidas", empresa: str = "", mes: str = ""):
    u = exigir(request)
    anos = painel.anos_com_dados()
    if not re.fullmatch(r"\d{4}", ano or ""):
        ano = anos[0] if anos else dt.date.today().strftime("%Y")
    if ano not in anos:
        anos = sorted({*anos, ano}, reverse=True)
    grupo = grupo if grupo in painel.GRUPOS else "emitidas"
    empresa = re.sub(r"\D", "", empresa)
    return render(request, "painel.html", u, ano=ano, anos=anos, grupo=grupo, grupos=painel.GRUPOS,
                  d=painel.montar(ano, grupo, empresa, f"{ano}-{mes}" if re.fullmatch(r"(0[1-9]|1[0-2])", mes) else "",
                                  link=lambda m: "/painel?" + urlencode({k: v for k, v in (
                                      ("ano", ano), ("grupo", grupo), ("empresa", empresa), ("mes", m[5:])) if v})),
                  mes_curto=painel.MESES_CURTOS,
                  cor=painel.COR_CAT, rot=painel.ROTULO_CAT, curto=painel.CURTO_CAT)


# --------------------------------------------------------- admin: certificados
@app.get("/admin/certificados")
def certificados(request: Request):
    u = exigir(request, admin=True)
    with db() as con:
        certs = con.execute(
            "SELECT c.id, c.apelido, c.titular, c.cnpj, c.validade, c.criado_em, "
            "(SELECT count(*) FROM empresas e WHERE e.certificado_id = c.id) AS n_empresas "
            "FROM certificados c ORDER BY c.apelido").fetchall()
    return render(request, "certificados.html", u, certs=certs, hoje=dt.date.today().isoformat())


@app.post("/admin/certificados")
async def certificado_novo(request: Request, arquivo: UploadFile = File(...), senha: str = Form(...),
                           apelido: str = Form(""), municipio: str = Form(""), csrf: str = Form("")):
    checar_csrf(request, csrf)
    exigir(request, admin=True)
    pfx = await arquivo.read()
    if not pfx or len(pfx) > 200_000:
        avisar(request, "Envie o arquivo .pfx do certificado A1.", erro=True)
        return RedirectResponse("/admin/certificados", 303)
    try:
        info = adn.info_certificado(pfx, senha)
    except Exception:
        avisar(request, "Não consegui abrir o certificado. Confira o arquivo e a senha.", erro=True)
        return RedirectResponse("/admin/certificados", 303)
    with db() as con:
        cur = con.execute(
            "INSERT INTO certificados (apelido, titular, cnpj, validade, pfx_cifrado, senha_cifrada) VALUES (?,?,?,?,?,?)",
            (apelido.strip() or info["nome"], info["nome"], info["cnpj"], info["validade"],
             seguranca.cifrar(pfx), seguranca.cifrar(senha.encode())))
        cid = cur.lastrowid
        if info["cnpj"]:
            existe = con.execute("SELECT id FROM empresas WHERE cnpj = ?", (info["cnpj"],)).fetchone()
            if existe:
                con.execute("UPDATE empresas SET certificado_id = ? WHERE id = ?", (cid, existe["id"]))
            else:
                con.execute("INSERT INTO empresas (nome, cnpj, municipio, certificado_id) VALUES (?,?,?,?)",
                            (apelido.strip() or info["nome"], info["cnpj"], municipio.strip(), cid))
    avisar(request, f"Certificado de {info['nome']} cadastrado (válido até {data_br(info['validade'])}).")
    return RedirectResponse("/admin/certificados", 303)


@app.post("/admin/certificados/{cid}/excluir")
def certificado_excluir(request: Request, cid: int, csrf: str = Form("")):
    checar_csrf(request, csrf)
    exigir(request, admin=True)
    with db() as con:
        con.execute("DELETE FROM certificados WHERE id = ?", (cid,))
    avisar(request, "Certificado excluído.")
    return RedirectResponse("/admin/certificados", 303)


# ------------------------------------------------------------ admin: empresas
@app.get("/admin/empresas")
def empresas(request: Request):
    u = exigir(request, admin=True)
    with db() as con:
        emps = con.execute("SELECT e.*, c.apelido AS cert_apelido, c.validade AS cert_validade FROM empresas e "
                           "LEFT JOIN certificados c ON c.id = e.certificado_id ORDER BY e.nome").fetchall()
        certs = con.execute("SELECT id, apelido, cnpj FROM certificados ORDER BY apelido").fetchall()
    return render(request, "empresas.html", u, emps=emps, certs=certs)


@app.post("/admin/empresas")
def empresa_salvar(request: Request, nome: str = Form(...), cnpj: str = Form(...), municipio: str = Form(""),
                   certificado_id: str = Form(""), eid: str = Form(""), csrf: str = Form("")):
    checar_csrf(request, csrf)
    exigir(request, admin=True)
    c = re.sub(r"\D", "", cnpj)
    if len(c) != 14:
        avisar(request, "CNPJ inválido: use os 14 números.", erro=True)
        return RedirectResponse("/admin/empresas", 303)
    cert = int(certificado_id) if certificado_id.isdigit() else None
    with db() as con:
        try:
            if eid.isdigit():
                con.execute("UPDATE empresas SET nome=?, cnpj=?, municipio=?, certificado_id=? WHERE id=?",
                            (nome.strip(), c, municipio.strip(), cert, int(eid)))
            else:
                con.execute("INSERT INTO empresas (nome, cnpj, municipio, certificado_id) VALUES (?,?,?,?)",
                            (nome.strip(), c, municipio.strip(), cert))
        except Exception:
            avisar(request, "Já existe uma empresa com esse CNPJ.", erro=True)
            return RedirectResponse("/admin/empresas", 303)
    avisar(request, "Empresa salva.")
    return RedirectResponse("/admin/empresas", 303)


@app.post("/admin/empresas/{eid}/ativo")
def empresa_ativo(request: Request, eid: int, csrf: str = Form("")):
    checar_csrf(request, csrf)
    exigir(request, admin=True)
    with db() as con:
        con.execute("UPDATE empresas SET ativo = 1 - ativo WHERE id = ?", (eid,))
    return RedirectResponse("/admin/empresas", 303)


# ------------------------------------------------------------ admin: usuários
@app.get("/admin/usuarios")
def usuarios(request: Request):
    u = exigir(request, admin=True)
    with db() as con:
        lst = con.execute("SELECT id, usuario, nome, admin, ativo, criado_em FROM usuarios ORDER BY nome").fetchall()
    return render(request, "usuarios.html", u, usuarios=lst, senha_gerada=request.session.pop("senha_gerada", None))


@app.post("/admin/usuarios")
def usuario_novo(request: Request, usuario: str = Form(...), nome: str = Form(...), admin: str = Form(""),
                 csrf: str = Form("")):
    checar_csrf(request, csrf)
    exigir(request, admin=True)
    login = usuario.strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", login):
        avisar(request, "Usuário: de 3 a 40 letras minúsculas, números, ponto, traço ou sublinhado.", erro=True)
        return RedirectResponse("/admin/usuarios", 303)
    senha = secrets.token_urlsafe(9)
    with db() as con:
        try:
            con.execute("INSERT INTO usuarios (usuario, nome, senha_hash, admin, trocar_senha) VALUES (?,?,?,?,1)",
                        (login, nome.strip(), seguranca.hash_senha(senha), 1 if admin else 0))
        except Exception:
            avisar(request, "Esse usuário já existe.", erro=True)
            return RedirectResponse("/admin/usuarios", 303)
    request.session["senha_gerada"] = {"usuario": login, "senha": senha}
    return RedirectResponse("/admin/usuarios", 303)


@app.post("/admin/usuarios/{uid}/redefinir")
def usuario_redefinir(request: Request, uid: int, csrf: str = Form("")):
    checar_csrf(request, csrf)
    exigir(request, admin=True)
    senha = secrets.token_urlsafe(9)
    with db() as con:
        r = con.execute("SELECT usuario FROM usuarios WHERE id = ?", (uid,)).fetchone()
        con.execute("UPDATE usuarios SET senha_hash = ?, trocar_senha = 1 WHERE id = ?",
                    (seguranca.hash_senha(senha), uid))
    if r:
        request.session["senha_gerada"] = {"usuario": r["usuario"], "senha": senha}
    return RedirectResponse("/admin/usuarios", 303)


@app.post("/admin/usuarios/{uid}/ativo")
def usuario_ativo(request: Request, uid: int, csrf: str = Form("")):
    checar_csrf(request, csrf)
    u = exigir(request, admin=True)
    if uid == u["id"]:
        avisar(request, "Você não pode desativar o seu próprio usuário.", erro=True)
    else:
        with db() as con:
            con.execute("UPDATE usuarios SET ativo = 1 - ativo WHERE id = ?", (uid,))
    return RedirectResponse("/admin/usuarios", 303)
