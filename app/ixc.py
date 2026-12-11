"""Notas fiscais EMITIDAS (NF-e modelo 55 e NFCom modelo 62) a partir do IXC Provedor.

A SEFAZ não devolve ao emitente o XML das próprias notas; quem guarda é o sistema emissor.
O IXC tem, em Relatórios fiscais > Baixar|Imprimir NF, o botão "Baixar XMLs" (formulário
rfn_nfe_danfe, botão 34461): por filial, modelo e mês devolve um .zip com os XMLs autorizados
(nfeProc / nfcomProc, com o protocolo da SEFAZ).

Pela API (token de um usuário do IXC: "id:token", autenticação Basic) o mesmo botão é chamado em
/webservice/v1/<nome>; o nome exato é descoberto na primeira chamada e guardado.
"""
from __future__ import annotations

import base64
import csv
import http.client
import io
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

URL = os.environ.get("IXC_URL", "").rstrip("/")
TOKEN = os.environ.get("IXC_TOKEN", "").strip()
# filiais do IXC por CNPJ, opcional: "10386926000110=1,21154357000102=2" (senão consulta a API)
FILIAIS_ENV = os.environ.get("IXC_FILIAIS", "")
MODELOS = {"55": "NF-e", "62": "NFCom"}
BOTAO = "34461"
CANDIDATOS = [f"botaoAjax_{BOTAO}", f"rfn_nfe_danfe_{BOTAO}", f"botao_rel_{BOTAO}"]
# cStat do protocolo: 100 autorizada; 101/151/135/155 cancelada; 110/301/302/303 denegada
CANCELADA = {"101", "151", "135", "155"}
DENEGADA = {"110", "205", "301", "302", "303"}


class ErroIXC(Exception):
    pass


def configurado() -> bool:
    return bool(URL and TOKEN)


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


_endpoint_ok: str | None = None


def baixar_zip(filial: str, modelo: str, mes: str) -> bytes | None:
    """.zip dos XMLs da filial/modelo/mês ("AAAA-MM"); None quando não há notas."""
    global _endpoint_ok
    corpo = {"modelo_nf": modelo, "filial_id": filial, "meses": mes[5:7], "ano": mes[:4]}
    candidatos = [_endpoint_ok] if _endpoint_ok else CANDIDATOS
    respostas = []
    for nome in candidatos:
        st, tipo, b = _req(nome, corpo)
        if b[:2] == b"PK":
            _endpoint_ok = nome
            return b
        d = _json(b)
        msg = str(d.get("message", "")) or b[:150].decode("utf-8", "replace")
        if "nenhum dado" in msg.lower():
            _endpoint_ok = nome
            return None
        if st in (401, 403):
            raise ErroIXC("O IXC recusou o token. Confira o IXC_TOKEN (formato id:token) e as permissões do usuário.")
        respostas.append(f"{nome}: HTTP {st} {msg[:80]}")
    raise ErroIXC("O IXC não entregou os XMLs (" + "; ".join(respostas) + ").")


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
        raise ErroIXC("A ligação com o IXC não está configurada (IXC_URL e IXC_TOKEN na stack).")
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
