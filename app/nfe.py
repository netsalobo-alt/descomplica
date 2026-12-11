"""NF-e (modelo 55) recebidas pelo serviço de Distribuição de DF-e do Ambiente Nacional (NT 2014.002).

- `sincronizar`: baixa por NSU tudo o que é de interesse do CNPJ (resumos, NF-e completas e eventos).
  A SEFAZ entrega até 50 documentos por chamada e exige esperar 1 hora quando não há mais nada
  (ultNSU = maxNSU); consultar antes disso dá "656 - consumo indevido" e bloqueia por 1 hora.
- `manifestar_ciencia`: registra o evento 210210 (Ciência da Operação), que libera o XML completo
  das notas que chegaram só como resumo. O XML completo aparece numa distribuição seguinte.
- O emitente não recebe as próprias NF-e por este serviço: aqui são só as notas recebidas.
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import gzip
import hashlib
import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

NS_NFE = "http://www.portalfiscal.inf.br/nfe"
NS_DSIG = "http://www.w3.org/2000/09/xmldsig#"

URL_DIST = {1: "https://www1.nfe.fazenda.gov.br/NFeDistribuicaoDFe/NFeDistribuicaoDFe.asmx",
            2: "https://hom1.nfe.fazenda.gov.br/NFeDistribuicaoDFe/NFeDistribuicaoDFe.asmx"}
# www1 (certificado SERPRO/GlobalSign) em vez de www (Let's Encrypt "ISRG Root YR", que o
# ca-certificates do Debian/Mozilla ainda não traz): mesmo serviço, a imagem confia na cadeia.
URL_EVENTO = {1: "https://www1.nfe.fazenda.gov.br/NFeRecepcaoEvento4/NFeRecepcaoEvento4.asmx",
              2: "https://hom1.nfe.fazenda.gov.br/NFeRecepcaoEvento4/NFeRecepcaoEvento4.asmx"}
WSDL_DIST = "http://www.portalfiscal.inf.br/nfe/wsdl/NFeDistribuicaoDFe"
WSDL_EVENTO = "http://www.portalfiscal.inf.br/nfe/wsdl/NFeRecepcaoEvento4"

UF_PA = "15"
ESPERA_SEM_NOVIDADE = 3600 + 60  # 1 hora (regra da SEFAZ) + folga
FUSO = dt.timezone(dt.timedelta(hours=-3))

EV_CANCELAMENTO = "110111"
EV_CIENCIA = "210210"


class ErroNFe(Exception):
    pass


# ---------------------------------------------------------------- transporte
def _soap(ctx, url, acao, corpo_xml: str, tentativas=4) -> ET.Element:
    env = ('<?xml version="1.0" encoding="utf-8"?>'
           '<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope"><soap12:Body>'
           + corpo_xml + "</soap12:Body></soap12:Envelope>")
    req = urllib.request.Request(url, data=env.encode("utf-8"), method="POST", headers={
        "Content-Type": f'application/soap+xml; charset=utf-8; action="{acao}"'})
    for t in range(tentativas):
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=90) as r:
                return ET.fromstring(r.read())
        except urllib.error.HTTPError as e:
            corpo = e.read().decode("utf-8", "replace")
            if e.code in (500,) and "<soap" in corpo.lower():
                raise ErroNFe(f"A SEFAZ recusou a requisição: {_texto_fault(corpo)}")
            if e.code in (429, 502, 503, 504) and t < tentativas - 1:
                time.sleep(10 * (t + 1))
                continue
            if e.code in (401, 403):
                raise ErroNFe("A SEFAZ recusou o certificado digital. Confira se ele é desta empresa e está válido.")
            raise ErroNFe(f"A SEFAZ respondeu {e.code}: {corpo[:300]}")
        except (urllib.error.URLError, TimeoutError, ssl.SSLError,
                http.client.HTTPException, ConnectionError) as e:
            if t < tentativas - 1:
                time.sleep(10 * (t + 1))
                continue
            raise ErroNFe(f"Não foi possível falar com a SEFAZ (Ambiente Nacional): {e}")


def _texto_fault(xml: str) -> str:
    m = re.search(r"<(?:\w+:)?Text[^>]*>(.*?)</", xml, re.S)
    return (m.group(1) if m else xml[:300]).strip()


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _primeiro(raiz, nome):
    return next((x for x in raiz.iter() if _local(x.tag) == nome), None)


def _txt(raiz, *caminho):
    atual = [raiz]
    for nome in caminho:
        prox = []
        for el in atual:
            prox.extend(x for x in el.iter() if _local(x.tag) == nome)
        if not prox:
            return ""
        atual = prox
    return (atual[0].text or "").strip()


# -------------------------------------------------------------- distribuição
def consultar_dist(ctx, cnpj, ult_nsu: int, amb=1, uf=UF_PA) -> dict:
    dados = (f'<distDFeInt xmlns="{NS_NFE}" versao="1.01"><tpAmb>{amb}</tpAmb><cUFAutor>{uf}</cUFAutor>'
             f"<CNPJ>{cnpj}</CNPJ><distNSU><ultNSU>{ult_nsu:015d}</ultNSU></distNSU></distDFeInt>")
    corpo = f'<nfeDistDFeInteresse xmlns="{WSDL_DIST}"><nfeDadosMsg>{dados}</nfeDadosMsg></nfeDistDFeInteresse>'
    raiz = _soap(ctx, URL_DIST[amb], WSDL_DIST + "/nfeDistDFeInteresse", corpo)
    ret = _primeiro(raiz, "retDistDFeInt")
    if ret is None:
        raise ErroNFe("Resposta inesperada da SEFAZ (sem retDistDFeInt).")
    docs = []
    for d in ret.iter():
        if _local(d.tag) == "docZip":
            docs.append({"nsu": int(d.get("NSU")), "schema": d.get("schema", ""),
                         "xml": gzip.decompress(base64.b64decode(d.text or ""))})
    return {"cStat": _txt(ret, "cStat"), "xMotivo": _txt(ret, "xMotivo"),
            "ultNSU": int(_txt(ret, "ultNSU") or 0), "maxNSU": int(_txt(ret, "maxNSU") or 0), "docs": docs}


def _tipo_doc(schema: str) -> str:
    return schema.split("_v")[0] or "doc"  # resNFe, procNFe, resEvento, procEventoNFe


def _ler_estado(pasta: Path) -> dict:
    arq = pasta / "estado.json"
    return json.loads(arq.read_text()) if arq.exists() else {"ultNSU": 0}


def _gravar_estado(pasta: Path, estado: dict):
    (pasta / "estado.json").write_text(json.dumps(estado))


def sincronizar(ctx, cnpj, pasta: Path, progresso=lambda m: None, amb=1, pausa=1.5, agora=time.time) -> dict:
    """Traz da SEFAZ o que for novo. Devolve {"novos": n, "aviso": texto ou ""}."""
    pasta.mkdir(parents=True, exist_ok=True)
    estado = _ler_estado(pasta)
    if agora() < estado.get("aguardar_ate", 0):
        hora = dt.datetime.fromtimestamp(estado["aguardar_ate"], FUSO).strftime("%H:%M")
        return {"novos": 0, "aviso": f"A SEFAZ só permite buscar novidades de novo às {hora}; "
                                     "usei as notas já baixadas."}
    nsu, novos = int(estado.get("ultNSU", 0)), 0
    while True:
        r = consultar_dist(ctx, cnpj, nsu, amb)
        if r["cStat"] == "656":
            estado["aguardar_ate"] = agora() + ESPERA_SEM_NOVIDADE
            _gravar_estado(pasta, estado)
            print(f"[nfe] {cnpj}: 656 com ultNSU={nsu}: {r['xMotivo']}", flush=True)
            return {"novos": novos, "aviso": "A SEFAZ pediu para aguardar 1 hora antes de buscar de novo "
                                             f"({r['xMotivo'] or 'consumo indevido'}); usei as notas já baixadas."}
        if r["cStat"] not in ("137", "138"):
            raise ErroNFe(f"A SEFAZ retornou {r['cStat']}: {r['xMotivo']}")
        for d in r["docs"]:
            (pasta / f"{d['nsu']:015d}_{_tipo_doc(d['schema'])}.xml").write_bytes(d["xml"])
            novos += 1
        if r["ultNSU"]:
            nsu = r["ultNSU"]
        estado["ultNSU"] = nsu
        if r["cStat"] == "137" or not r["docs"] or r["ultNSU"] >= r["maxNSU"]:
            estado["aguardar_ate"] = agora() + ESPERA_SEM_NOVIDADE
            _gravar_estado(pasta, estado)
            return {"novos": novos, "aviso": ""}
        _gravar_estado(pasta, estado)
        progresso(f"{novos} documento(s) recebidos da SEFAZ")
        time.sleep(pausa)


# ------------------------------------------------------------- leitura
def chave_partes(ch: str) -> dict:
    ch = re.sub(r"\D", "", ch or "")
    if len(ch) != 44:
        return {"modelo": "", "serie": "", "numero": ""}
    return {"modelo": ch[20:22], "serie": str(int(ch[22:25])), "numero": str(int(ch[25:34]))}


def ler_doc(nome: str, xml: bytes) -> dict | None:
    raiz = ET.fromstring(xml)
    tipo = _local(raiz.tag)
    if tipo in ("nfeProc", "NFe"):
        inf = _primeiro(raiz, "infNFe")
        chave = re.sub(r"\D", "", inf.get("Id", "")) if inf is not None else ""
        cstat = _txt(raiz, "protNFe", "cStat")
        return {"tipo": "completa", "chave": chave, "numero": _txt(raiz, "ide", "nNF"),
                "serie": _txt(raiz, "ide", "serie"), "emissao": _txt(raiz, "ide", "dhEmi") or _txt(raiz, "ide", "dEmi"),
                "emitente_doc": _txt(raiz, "emit", "CNPJ") or _txt(raiz, "emit", "CPF"),
                "emitente_nome": _txt(raiz, "emit", "xNome"),
                "dest_doc": _txt(raiz, "dest", "CNPJ") or _txt(raiz, "dest", "CPF"),
                "valor": _txt(raiz, "total", "ICMSTot", "vNF"),
                "situacao": "denegada" if cstat in ("110", "205", "301", "302", "303") else "autorizada"}
    if tipo == "resNFe":
        chave = _txt(raiz, "chNFe")
        p = chave_partes(chave)
        sit = {"1": "autorizada", "2": "denegada", "3": "cancelada"}.get(_txt(raiz, "cSitNFe"), "autorizada")
        return {"tipo": "resumo", "chave": chave, "numero": p["numero"], "serie": p["serie"],
                "emissao": _txt(raiz, "dhEmi"), "emitente_doc": _txt(raiz, "CNPJ") or _txt(raiz, "CPF"),
                "emitente_nome": _txt(raiz, "xNome"), "dest_doc": "", "valor": _txt(raiz, "vNF"),
                "situacao": sit}
    if tipo in ("resEvento", "procEventoNFe", "evento"):
        return {"tipo": "evento", "chave": _txt(raiz, "chNFe"), "tpEvento": _txt(raiz, "tpEvento")}
    return None


def selecionar(cnpj, pasta: Path, meses, autorizadas=True, canceladas=True):
    """NF-e recebidas pelo CNPJ no período (pela data de emissão). Prefere o XML completo ao resumo."""
    notas, cancel, ciencia = {}, {}, set()
    for arq in sorted(pasta.glob("*.xml")):
        try:
            info = ler_doc(arq.name, arq.read_bytes())
        except ET.ParseError:
            continue
        if not info or not info.get("chave"):
            continue
        if info["tipo"] == "evento":
            if info["tpEvento"] == EV_CANCELAMENTO:
                cancel[info["chave"]] = arq
            elif info["tpEvento"] == EV_CIENCIA:
                ciencia.add(info["chave"])
            continue
        atual = notas.get(info["chave"])
        if atual is None or (atual[0]["tipo"] == "resumo" and info["tipo"] == "completa"):
            notas[info["chave"]] = (info, arq)
    out = []
    for chave, (info, arq) in notas.items():
        if re.sub(r"\D", "", info["emitente_doc"]) == cnpj:
            continue  # nota emitida pela própria empresa (não é "recebida")
        mes = info["emissao"][:7]
        if mes not in meses:
            continue
        situacao = "cancelada" if (chave in cancel or info["situacao"] == "cancelada") else info["situacao"]
        if (situacao == "autorizada" and not autorizadas) or (situacao != "autorizada" and not canceladas):
            continue
        out.append({**info, "cnpj": cnpj, "mes": mes, "situacao": situacao,
                    "completo": info["tipo"] == "completa", "ciencia": chave in ciencia,
                    "_xml": arq, "_evento": cancel.get(chave)})
    return out


# ------------------------------------------------- ciência da operação
def _c14n(el) -> bytes:
    from lxml import etree
    return etree.tostring(el, method="c14n", exclusive=False, with_comments=False)


def assinar_evento(evento_xml: str, chave_privada, certificado) -> str:
    """Assina <evento> (XMLDSig envelopado em infEvento, RSA-SHA1/C14N, como pede a NF-e)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from lxml import etree
    evento = etree.fromstring(evento_xml.encode("utf-8"))
    inf = evento.find(f"{{{NS_NFE}}}infEvento")
    digest = base64.b64encode(hashlib.sha1(_c14n(inf)).digest()).decode()
    ref = inf.get("Id")
    sig_xml = (
        f'<Signature xmlns="{NS_DSIG}"><SignedInfo>'
        '<CanonicalizationMethod Algorithm="http://www.w3.org/TR/2001/REC-xml-c14n-20010315"/>'
        '<SignatureMethod Algorithm="http://www.w3.org/2000/09/xmldsig#rsa-sha1"/>'
        f'<Reference URI="#{ref}"><Transforms>'
        '<Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"/>'
        '<Transform Algorithm="http://www.w3.org/TR/2001/REC-xml-c14n-20010315"/></Transforms>'
        '<DigestMethod Algorithm="http://www.w3.org/2000/09/xmldsig#sha1"/>'
        f"<DigestValue>{digest}</DigestValue></Reference></SignedInfo>"
        "<SignatureValue></SignatureValue><KeyInfo><X509Data><X509Certificate>"
        + base64.b64encode(certificado.public_bytes(serialization.Encoding.DER)).decode()
        + "</X509Certificate></X509Data></KeyInfo></Signature>")
    sig = etree.fromstring(sig_xml.encode())
    evento.append(sig)
    signed_info = sig.find(f"{{{NS_DSIG}}}SignedInfo")
    valor = chave_privada.sign(_c14n(signed_info), padding.PKCS1v15(), hashes.SHA1())
    sig.find(f"{{{NS_DSIG}}}SignatureValue").text = base64.b64encode(valor).decode()
    return etree.tostring(evento, encoding="unicode")


def _evento_ciencia(cnpj, chave, amb, quando: dt.datetime) -> str:
    return (f'<evento xmlns="{NS_NFE}" versao="1.00"><infEvento Id="ID{EV_CIENCIA}{chave}01">'
            f"<cOrgao>91</cOrgao><tpAmb>{amb}</tpAmb><CNPJ>{cnpj}</CNPJ><chNFe>{chave}</chNFe>"
            f"<dhEvento>{quando.isoformat()}</dhEvento><tpEvento>{EV_CIENCIA}</tpEvento>"
            f'<nSeqEvento>1</nSeqEvento><verEvento>1.00</verEvento><detEvento versao="1.00">'
            "<descEvento>Ciencia da Operacao</descEvento></detEvento></infEvento></evento>")


def manifestar_ciencia(ctx, cnpj, chaves, chave_privada, certificado, amb=1, progresso=lambda m: None) -> dict:
    """Registra Ciência da Operação nas chaves (lotes de 20). Devolve {"ok": [...], "erros": {chave: motivo}}."""
    ok, erros = [], {}
    # a SEFAZ rejeita evento com data/hora à frente do relógio dela: um minuto de folga
    quando = (dt.datetime.now(FUSO) - dt.timedelta(minutes=1)).replace(microsecond=0)
    for i in range(0, len(chaves), 20):
        lote = chaves[i:i + 20]
        eventos = "".join(assinar_evento(_evento_ciencia(cnpj, ch, amb, quando), chave_privada, certificado)
                          for ch in lote)
        id_lote = str(int(time.time() * 1000) % 10**15)
        env = f'<envEvento xmlns="{NS_NFE}" versao="1.00"><idLote>{id_lote}</idLote>{eventos}</envEvento>'
        corpo = f'<nfeDadosMsg xmlns="{WSDL_EVENTO}">{env}</nfeDadosMsg>'
        raiz = _soap(ctx, URL_EVENTO[amb], WSDL_EVENTO + "/nfeRecepcaoEvento", corpo)
        ret = _primeiro(raiz, "retEnvEvento")
        if ret is None or _txt(ret, "cStat") != "128":
            motivo = f"{_txt(ret, 'cStat')} {_txt(ret, 'xMotivo')}" if ret is not None else "sem resposta"
            for ch in lote:
                erros[ch] = motivo
            continue
        for r in ret.iter():
            if _local(r.tag) != "retEvento":
                continue
            ch, cstat = _txt(r, "chNFe"), _txt(r, "cStat")
            # 135/136 = registrado; 573 = já havia ciência (duplicidade)
            if cstat in ("135", "136", "573"):
                ok.append(ch)
            else:
                erros[ch] = f"{cstat} {_txt(r, 'xMotivo')}"
        progresso(f"ciência registrada em {len(ok)} nota(s)")
    return {"ok": ok, "erros": erros}


def registrar_ciencias(pasta: Path, chaves):
    estado = _ler_estado(pasta)
    feitas = set(estado.get("ciencia_enviada", []))
    feitas.update(chaves)
    estado["ciencia_enviada"] = sorted(feitas)
    _gravar_estado(pasta, estado)


def ciencias_enviadas(pasta: Path) -> set:
    return set(_ler_estado(pasta).get("ciencia_enviada", []))


# ------------------------------------------------------------------ zip
COLUNAS = ["cnpj", "empresa", "mes", "situacao", "xml", "numero", "serie", "chave", "emissao",
           "emitente_doc", "emitente_nome", "valor"]


def gerar_zip(notas, destino_zip: Path, nomes_empresas: dict, extras=()):
    destino_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destino_zip, "w", zipfile.ZIP_DEFLATED) as z:
        linhas = []
        for n in sorted(notas, key=lambda r: (r["cnpj"], r["emissao"])):
            sit = "canceladas" if n["situacao"] != "autorizada" else "autorizadas"
            pasta = f"{n['cnpj']}/{n['mes']}/nfe-recebidas/{sit}"
            if n["completo"]:
                z.write(n["_xml"], f"{pasta}/NFe_{n['chave']}.xml")
            else:
                z.write(n["_xml"], f"{pasta}/resumos/resumo_NFe_{n['chave']}.xml")
            if n["_evento"]:
                z.write(n["_evento"], f"{pasta}/NFe_{n['chave']}_evento_cancelamento.xml")
            linhas.append({**n, "empresa": nomes_empresas.get(n["cnpj"], ""),
                           "xml": "completo" if n["completo"] else "resumo"})
        tmp = destino_zip.with_suffix(".csv")
        with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=COLUNAS, delimiter=";", extrasaction="ignore")
            w.writeheader()
            w.writerows(linhas)
        z.write(tmp, "resumo.csv")
        tmp.unlink()
        for arq, nome in extras:
            z.write(arq, nome)
