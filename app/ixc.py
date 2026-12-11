"""Notas fiscais EMITIDAS (NF-e modelo 55 e NFCom modelo 62) a partir do IXC Provedor.

A SEFAZ não devolve ao emitente o XML das próprias notas; quem guarda é o sistema emissor.
O IXC tem, em Relatórios fiscais > Baixar|Imprimir NF, o botão "Baixar XMLs" (formulário
rfn_nfe_danfe, botão 34461): por filial, modelo e mês devolve um .zip com os XMLs autorizados
(nfeProc / nfcomProc, com o protocolo da SEFAZ).

Esse botão não existe na API (webservice) do IXC, então o Descomplica entra no painel como um
usuário próprio: e-mail, senha e o código de 6 dígitos do 2FA, calculado a partir da chave secreta
(TOTP, o mesmo que o Google Authenticator faz). A API com token é usada só para achar a filial
de cada CNPJ (ou IXC_FILIAIS).
"""
from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import http.client
import http.cookiejar
import io
import json
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

URL = os.environ.get("IXC_URL", "").rstrip("/")
TOKEN = os.environ.get("IXC_TOKEN", "").strip()
USUARIO = os.environ.get("IXC_USUARIO", "").strip()
SENHA = os.environ.get("IXC_SENHA", "")
SEGREDO_2FA = os.environ.get("IXC_2FA_SEGREDO", "")
# filiais do IXC por CNPJ, opcional: "10386926000110=1,21154357000102=2" (senão consulta a API)
FILIAIS_ENV = os.environ.get("IXC_FILIAIS", "")
MODELOS = {"55": "NF-e", "62": "NFCom"}
BOTAO_XML = "aplicativo/rfn_nfe_danfe/action/action.php?action=botaoAjax_34461"
LOGIN = "api-module/auth/login"
# cStat do protocolo: 100 autorizada; 101/151/135/155 cancelada; 110/301/302/303 denegada
CANCELADA = {"101", "151", "135", "155"}
DENEGADA = {"110", "205", "301", "302", "303"}


class ErroIXC(Exception):
    pass


def configurado() -> bool:
    return bool(URL and USUARIO and SENHA and (TOKEN or FILIAIS_ENV))


def totp(segredo: str, quando: float | None = None, passo=30, digitos=6) -> str:
    """Código de 6 dígitos do autenticador (RFC 6238, HMAC-SHA1)."""
    chave = re.sub(r"[\s-]", "", segredo).upper()
    chave = base64.b32decode(chave + "=" * (-len(chave) % 8))
    contador = int((time.time() if quando is None else quando) // passo)
    h = hmac.new(chave, struct.pack(">Q", contador), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return str((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digitos).zfill(digitos)


def _auth() -> str:
    return "Basic " + base64.b64encode(TOKEN.encode()).decode()


def _req(caminho, corpo: dict, listar=False, tentativas=3, timeout=300):
    dados = json.dumps(corpo).encode()
    cab = {"Authorization": _auth(), "Content-Type": "application/json"}
    if listar:
        cab["ixcsoft"] = "listar"
    ultimo = None
    for t in range(tentativas):
        req = urllib.request.Request(f"{URL}/webservice/v1/{caminho}", data=dados, headers=cab, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.headers.get_content_type(), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get_content_type(), e.read()
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ConnectionError) as e:
            ultimo = e
            time.sleep(2 * (t + 1))
    raise ErroIXC(f"Não consegui falar com o IXC ({ultimo}).")


def _json(b: bytes) -> dict:
    try:
        return json.loads(b.decode("utf-8", "replace"))
    except ValueError:
        return {}


def filiais() -> dict:
    """{cnpj: id_filial} das filiais do IXC."""
    out = {}
    for par in filter(None, FILIAIS_ENV.split(",")):
        cnpj, _, fid = par.partition("=")
        out[re.sub(r"\D", "", cnpj)] = fid.strip()
    if out:
        return out
    st, _, b = _req("filial", {"qtype": "filial.id", "query": "0", "oper": ">", "page": "1", "rp": "100"}, listar=True)
    d = _json(b)
    if st in (401, 403) or d.get("type") == "error":
        raise ErroIXC("O IXC recusou o token. Confira o IXC_TOKEN (formato id:token) e as permissões do usuário.")
    for r in d.get("registros", []):
        cnpj = re.sub(r"\D", "", r.get("cnpj", "") or r.get("cpf_cnpj", ""))
        if cnpj:
            out[cnpj] = str(r["id"])
    return out


def _multipart(campos: dict) -> tuple[bytes, str]:
    limite = uuid.uuid4().hex
    partes = []
    for k, v in campos.items():
        partes.append(f'--{limite}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    partes.append(f"--{limite}--\r\n".encode())
    return b"".join(partes), f"multipart/form-data; boundary={limite}"


class Painel:
    """Sessão no painel do IXC (cookie), com login de e-mail, senha e 2FA."""

    def __init__(self):
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.opener.addheaders = [("User-Agent", "Descomplica/1.0"), ("Accept", "application/json, */*")]
        self.logado = False
        self.trava = threading.Lock()

    def _abrir(self, caminho, dados=None, tipo=None, timeout=300):
        req = urllib.request.Request(f"{URL}/{caminho}", data=dados, method="POST" if dados is not None else "GET")
        if tipo:
            req.add_header("Content-Type", tipo)
        ultimo = None
        for t in range(3):
            try:
                with self.opener.open(req, timeout=timeout) as r:
                    return r.status, r.headers.get_content_type(), r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.headers.get_content_type(), e.read()
            except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ConnectionError) as e:
                ultimo = e
                time.sleep(2 * (t + 1))
        raise ErroIXC(f"Não consegui falar com o IXC ({ultimo}).")

    def _passo(self, campos: dict) -> dict:
        corpo, tipo = _multipart(campos)
        st, _, b = self._abrir(LOGIN, corpo, tipo, timeout=60)
        d = _json(b)
        d = d.get("data", d) if isinstance(d.get("data"), dict) else d
        return d

    @staticmethod
    def _erro(d: dict) -> str:
        msgs = d.get("messages") or []
        if isinstance(msgs, dict):
            msgs = list(msgs.values())
        texto = " ".join(str(m.get("body", "")) for m in msgs if isinstance(m, dict)) or str(d.get("msg") or "")
        return re.sub(r"<[^>]+>", "", texto).strip()

    def login(self):
        try:
            self._login()
        except ErroIXC as e:
            if "sess" not in str(e).lower() or "ativa" not in str(e).lower():
                raise
            # o IXC aceita um usuário por vez: a 2ª tentativa encerra a sessão antiga ("tente novamente").
            # Espera o próximo código de 6 dígitos (o mesmo código não vale duas vezes).
            time.sleep(30 - time.time() % 30 + 1)
            self._login()

    def _login(self):
        self.cookies.clear()
        self._abrir("adm.php", timeout=60)
        d = self._passo({"email": USUARIO})
        if d.get("type") not in ("password", "token"):
            raise ErroIXC(f"O IXC não aceitou o usuário {USUARIO}: {self._erro(d) or d.get('type')}.")
        if d.get("type") == "password":
            d = self._passo({"password": SENHA})
            if "sessão ativa" in self._erro(d).lower():
                # o IXC derruba a sessão anterior do usuário e pede para repetir
                time.sleep(3)
                d = self._passo({"password": SENHA})
        if d.get("time"):
            raise ErroIXC(f"O IXC bloqueou o login por {d['time']} s (tentativas demais). Tente mais tarde.")
        if d.get("type") == "token":
            if not SEGREDO_2FA:
                raise ErroIXC("O IXC pediu o código de 2 fatores, mas IXC_2FA_SEGREDO não está configurado.")
            # um envio só (código errado repetido pode bloquear o usuário): se faltam menos de 5 s
            # para o código mudar, espera o próximo intervalo de 30 s
            resto = 30 - time.time() % 30
            if resto < 5:
                time.sleep(resto + 0.5)
            d = self._passo({"token": totp(SEGREDO_2FA), "trustDevice": "false"})
        if d.get("type") == "expire2fa":
            raise ErroIXC("O usuário do IXC precisa configurar o 2FA no painel antes de ser usado aqui.")
        if d.get("type") == "passwordPolicy":
            raise ErroIXC("O IXC exige trocar a senha do usuário do Descomplica. Troque no painel e atualize IXC_SENHA.")
        if d.get("type") != "redirect" and (d.get("message") or {}).get("type") != "success":
            raise ErroIXC(f"Não consegui entrar no painel do IXC: {self._erro(d) or d.get('type') or 'resposta inesperada'}.")
        self._cookie_versao()
        self.logado = True

    def _cookie_versao(self):
        """O painel só atende quem manda o cookie IXC_VERSAO com a versão atual do sistema (o navegador
        cria pelo JavaScript); sem ele responde "Foi instalado uma nova versão do sistema". A versão
        aparece no adm.php, nos links "?versao=81.26.1"."""
        versao, lido = None, b""
        try:
            with self.opener.open(f"{URL}/adm.php", timeout=120) as r:
                while len(lido) < 4_000_000:
                    bloco = r.read(65536)
                    if not bloco:
                        break
                    lido += bloco
                    m = re.search(rb"[?&]versao=(\d+(?:\.\d+)+)", lido)
                    if m:
                        versao = m.group(1).decode()
                        break
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ConnectionError) as e:
            raise ErroIXC(f"Não consegui abrir o painel do IXC depois do login ({e}).")
        if not versao:
            raise ErroIXC("Entrei no painel do IXC, mas não achei a versão do sistema na página.")
        host = urllib.parse.urlsplit(URL).hostname
        self.cookies.set_cookie(http.cookiejar.Cookie(
            0, "IXC_VERSAO", versao, None, False, host, False, False, "/", True,
            URL.startswith("https"), None, False, None, None, {}))

    def baixar_zip(self, filial: str, modelo: str, mes: str) -> bytes | None:
        """.zip dos XMLs da filial/modelo/mês ("AAAA-MM"); None quando não há notas."""
        q = urllib.parse.urlencode({"modelo_nf": modelo, "filial_id": filial, "meses": mes[5:7], "ano": mes[:4]})
        with self.trava:
            for tentativa in range(2):
                if not self.logado:
                    self.login()
                st, tipo, b = self._abrir(f"{BOTAO_XML}&{q}", q.encode(),
                                          "application/x-www-form-urlencoded; charset=UTF-8")
                if b[:2] == b"PK":
                    return b
                msg = str(_json(b).get("message", ""))
                if "nenhum dado" in msg.lower():
                    return None
                self.logado = False  # sessão expirada ou recusada: entra de novo uma vez
            raise ErroIXC(f"O IXC não entregou os XMLs ({msg or b[:120].decode('utf-8', 'replace')}).")


_painel = Painel()


def baixar_zip(filial: str, modelo: str, mes: str) -> bytes | None:
    return _painel.baixar_zip(filial, modelo, mes)


# ------------------------------------------------------------------ leitura
def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _achar(raiz, *nomes):
    el = raiz
    for n in nomes:
        el = next((f for f in el.iter() if _local(f.tag) == n and f is not el), None)
        if el is None:
            return None
    return el


def _t(raiz, *nomes) -> str:
    el = _achar(raiz, *nomes)
    return (el.text or "").strip() if el is not None else ""


def ler_xml(xml: bytes) -> dict | None:
    raiz = ET.fromstring(xml)
    inf = next((e for e in raiz.iter() if _local(e.tag) in ("infNFe", "infNFCom")), None)
    if inf is None:
        return None
    chave = re.sub(r"\D", "", inf.get("Id", ""))
    modelo = chave[20:22] if len(chave) == 44 else _t(inf, "ide", "mod")
    dest = _achar(inf, "dest")
    doc = ""
    if dest is not None:
        doc = _t(dest, "CNPJ") or _t(dest, "CPF") or _t(dest, "idOutros")
    cstat = ""
    prot = next((e for e in raiz.iter() if _local(e.tag) in ("infProt",)), None)
    if prot is not None:
        cstat = _t(prot, "cStat")
    situacao = "cancelada" if cstat in CANCELADA else "denegada" if cstat in DENEGADA else "autorizada"
    total = _achar(inf, "total")
    valor = (_t(total, "vNF") if total is not None else "") or "0"
    return {"chave": chave, "modelo": modelo, "numero": _t(inf, "ide", "nNF"), "serie": _t(inf, "ide", "serie"),
            "emissao": _t(inf, "ide", "dhEmi")[:19], "emitente_doc": _t(inf, "emit", "CNPJ"),
            "dest_nome": _t(dest, "xNome") if dest is not None else "", "dest_doc": doc,
            "valor": valor, "situacao": situacao, "cstat": cstat}


def sincronizar(cnpj: str, pasta: Path, meses, progresso=lambda m: None, mapa_filiais=None) -> list[str]:
    """Traz do IXC os XMLs emitidos pelo CNPJ nos meses pedidos. Devolve avisos."""
    if not configurado():
        raise ErroIXC("A ligação com o IXC não está configurada (IXC_URL, IXC_USUARIO, IXC_SENHA e IXC_TOKEN na stack).")
    mapa = mapa_filiais if mapa_filiais is not None else filiais()
    filial = mapa.get(cnpj)
    if not filial:
        raise ErroIXC(f"O CNPJ {cnpj} não corresponde a nenhuma filial do IXC.")
    avisos = []
    for mes in sorted(meses):
        for modelo, nome in MODELOS.items():
            progresso(f"buscando {nome} de {mes[5:7]}/{mes[:4]} no IXC...")
            dz = baixar_zip(filial, modelo, mes)
            destino = pasta / modelo / mes
            if dz is None:
                continue
            destino.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(dz)) as z:
                for info in z.infolist():
                    if info.is_dir() or not info.filename.lower().endswith(".xml"):
                        continue
                    nome_arq = Path(info.filename).name
                    (destino / nome_arq).write_bytes(z.read(info))
    return avisos


def selecionar(cnpj, pasta: Path, meses, autorizadas=True, canceladas=True) -> list[dict]:
    out, vistas = [], set()
    for mes in sorted(meses):
        for modelo in MODELOS:
            for arq in sorted((pasta / modelo / mes).glob("*.xml")):
                try:
                    n = ler_xml(arq.read_bytes())
                except ET.ParseError:
                    continue
                if not n or n["chave"] in vistas or n["emissao"][:7] != mes:
                    continue
                if re.sub(r"\D", "", n["emitente_doc"]) != cnpj:
                    continue
                sit = n["situacao"]
                if (sit == "autorizada" and not autorizadas) or (sit != "autorizada" and not canceladas):
                    continue
                vistas.add(n["chave"])
                out.append({**n, "cnpj": cnpj, "mes": mes, "_xml": arq})
    return out


COLUNAS = ["cnpj", "empresa", "mes", "modelo", "situacao", "numero", "serie", "chave", "emissao",
           "dest_doc", "dest_nome", "valor"]
PREFIXO = {"55": "NFe", "62": "NFCom"}


def gerar_zip(notas, destino_zip: Path, nomes_empresas: dict, extras=()):
    destino_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destino_zip, "w", zipfile.ZIP_DEFLATED) as z:
        linhas = []
        for n in sorted(notas, key=lambda r: (r["cnpj"], r["modelo"], r["emissao"])):
            sit = "canceladas" if n["situacao"] != "autorizada" else "autorizadas"
            pre = PREFIXO.get(n["modelo"], "NF")
            z.write(n["_xml"], f"{n['cnpj']}/{n['mes']}/{pre.lower()}-emitidas/{sit}/{pre}_{n['chave']}.xml")
            linhas.append({**n, "empresa": nomes_empresas.get(n["cnpj"], "")})
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=COLUNAS, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(linhas)
        z.writestr("resumo.csv", ("﻿" + buf.getvalue()).encode("utf-8"))
        for arq, nome in extras:
            z.write(arq, nome)
