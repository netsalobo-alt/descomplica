"""Download de NFS-e (modelo 13) pelo Ambiente de Dados Nacional (ADN).

Belém, Ananindeua e Parauapebas (e qualquer município no padrão nacional)
compartilham as notas com o ADN, então uma única integração atende todas.
"""
import base64
import csv
import gzip
import http.client
import json
import re
import shutil
import ssl
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ADN_PROD = "https://adn.nfse.gov.br/contribuintes"
ADN_HOMOLOG = "https://adn.producaorestrita.nfse.gov.br/contribuintes"

# e101101 = cancelamento; e105102 = cancelamento por substituição
EVENTOS_CANCELAMENTO = ("e101101", "e105102")


class ErroADN(Exception):
    pass


# ----------------------------------------------------------------- certificado
def ler_pfx(pfx: bytes, senha: str):
    """Abre o .pfx e devolve (chave, cert, extras). Lança ValueError se a senha estiver errada."""
    from cryptography.hazmat.primitives.serialization import pkcs12
    return pkcs12.load_key_and_certificates(pfx, senha.encode())


def info_certificado(pfx: bytes, senha: str) -> dict:
    _, cert, _ = ler_pfx(pfx, senha)
    titular = cert.subject.rfc4514_string()
    cn = ""
    for attr in cert.subject:
        if attr.oid.dotted_string == "2.5.4.3":
            cn = attr.value
    cnpj = ""
    m = re.search(r":(\d{14})\b", cn) or re.search(r"\b(\d{14})\b", titular)
    if m:
        cnpj = m.group(1)
    nome = cn.split(":")[0] if cn else titular
    return {"nome": nome, "cnpj": cnpj, "validade": cert.not_valid_after_utc.date().isoformat()}


class ContextoTLS:
    """Context manager: cria o contexto TLS mútuo e apaga a chave temporária ao sair."""

    def __init__(self, pfx: bytes, senha: str, tls12=False):
        # ADN: só TLS 1.3 (em 1.2 ele derruba a conexão). SEFAZ/Ambiente Nacional da NF-e: só TLS 1.2.
        self.pfx, self.senha, self.tls12 = pfx, senha, tls12

    def __enter__(self):
        from cryptography.hazmat.primitives import serialization
        chave, cert, extras = ler_pfx(self.pfx, self.senha)
        self.tmp = Path(tempfile.mkdtemp(prefix="nfse_"))
        cert_pem, key_pem = self.tmp / "c.pem", self.tmp / "k.pem"
        with open(cert_pem, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
            for c in extras or []:
                f.write(c.public_bytes(serialization.Encoding.PEM))
        key_pem.touch(mode=0o600)
        key_pem.write_bytes(chave.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        ctx = ssl.create_default_context()
        if self.tls12:
            ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
            # o servidor de eventos da SEFAZ usa a raiz nova "ISRG Root YR" (Let's Encrypt), que o
            # ca-certificates do Debian ainda não traz: soma o pacote de raízes da Mozilla (certifi)
            import certifi
            ctx.load_verify_locations(certifi.where())
        else:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(cert_pem, key_pem)
        shutil.rmtree(self.tmp, ignore_errors=True)  # já carregado na memória
        return ctx

    def __exit__(self, *exc):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ API do ADN
def _campo(d, nome):
    for k, v in d.items():
        if k.lower() == nome.lower():
            return v
    return None


def consultar_lote(ctx, base, nsu, cnpj, tentativas=5):
    url = f"{base}/DFe/{nsu}?cnpjConsulta={cnpj}&lote=true"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    for t in range(tentativas):
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=90) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            corpo = e.read().decode("utf-8", "replace")
            if e.code == 404:
                try:
                    return json.loads(corpo)
                except ValueError:
                    return {"StatusProcessamento": "NENHUM_DOCUMENTO_LOCALIZADO"}
            if e.code in (429, 500, 502, 503, 504) and t < tentativas - 1:
                time.sleep(10 * (t + 1))
                continue
            if e.code in (401, 403):
                raise ErroADN("O governo recusou o certificado para este CNPJ. "
                              "Confira se o certificado é desta empresa ou se há procuração no portal nacional.")
            raise ErroADN(f"O ADN respondeu {e.code}: {corpo[:500]}")
        except (urllib.error.URLError, TimeoutError, ssl.SSLError,
                http.client.HTTPException, ConnectionError) as e:
            # o ADN às vezes derruba a conexão sem responder (RemoteDisconnected): tenta de novo
            if t < tentativas - 1:
                time.sleep(10 * (t + 1))
                continue
            raise ErroADN(f"Não foi possível falar com o sistema nacional da NFS-e: {e}")


def sincronizar(ctx, base, cnpj, pasta_cache: Path, progresso=lambda msg: None, pausa=1.0):
    """Baixa do ADN o que ainda não está no cache, a partir do último NSU."""
    pasta_cache.mkdir(parents=True, exist_ok=True)
    estado_arq = pasta_cache / "estado.json"
    estado = json.loads(estado_arq.read_text()) if estado_arq.exists() else {"ultNSU": 0}
    nsu, novos = int(estado["ultNSU"]), 0
    while True:
        resp = consultar_lote(ctx, base, nsu, cnpj)
        status = (_campo(resp, "StatusProcessamento") or "").upper()
        lote = _campo(resp, "LoteDFe") or []
        if status not in ("DOCUMENTOS_LOCALIZADOS", "NENHUM_DOCUMENTO_LOCALIZADO", ""):
            raise ErroADN(f"O ADN retornou {status}: {_campo(resp, 'Erros')}")
        if not lote:
            break
        maior = nsu
        for doc in lote:
            n = int(_campo(doc, "NSU"))
            xml = gzip.decompress(base64.b64decode(_campo(doc, "ArquivoXml")))
            tipo = (_campo(doc, "TipoDocumento") or "DOC").upper()
            (pasta_cache / f"{n:015d}_{tipo}.xml").write_bytes(xml)
            maior = max(maior, n)
            novos += 1
        nsu = maior
        estado["ultNSU"] = nsu
        estado_arq.write_text(json.dumps(estado))
        progresso(f"{novos} documento(s) novos recebidos do governo")
        if len(lote) < 50:
            break
        time.sleep(pausa)
    return novos


# ------------------------------------------------------------- leitura do XML
def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _achar(raiz, *caminho):
    atual = [raiz]
    for nome in caminho:
        prox = []
        for el in atual:
            prox.extend(x for x in el.iter() if _local(x.tag) == nome)
        if not prox:
            return None
        atual = prox
    return (atual[0].text or "").strip()


def ler_nfse(xml: bytes) -> dict:
    raiz = ET.fromstring(xml)
    inf = next((x for x in raiz.iter() if _local(x.tag) == "infNFSe"), None)
    chave = re.sub(r"\D", "", inf.get("Id", "")) if inf is not None else ""
    return {
        "chave": chave,
        "numero": _achar(raiz, "nNFSe") or "",
        "emissao": _achar(raiz, "dhEmi") or _achar(raiz, "dhProc") or "",
        "competencia": _achar(raiz, "dCompet") or "",
        "cnpj_emit": _achar(raiz, "emit", "CNPJ") or _achar(raiz, "prest", "CNPJ") or "",
        "municipio": _achar(raiz, "xLocEmi") or _achar(raiz, "xLocPrestacao") or "",
        "tomador_doc": _achar(raiz, "toma", "CNPJ") or _achar(raiz, "toma", "CPF") or "",
        "tomador_nome": _achar(raiz, "toma", "xNome") or "",
        "valor_servico": _achar(raiz, "vServ") or "",
        "valor_liquido": _achar(raiz, "vLiq") or "",
        "iss": _achar(raiz, "infNFSe", "valores", "vISSQN") or _achar(raiz, "vISSQN") or "",
    }


def ler_evento(xml: bytes) -> dict:
    raiz = ET.fromstring(xml)
    tags = {_local(x.tag) for x in raiz.iter()}
    return {"chave": re.sub(r"\D", "", _achar(raiz, "chNFSe") or ""),
            "cancelamento": any(t in tags for t in EVENTOS_CANCELAMENTO)}


# ------------------------------------------------------------------ montagem
def meses_entre(de: str, ate: str):
    a, m = map(int, de.split("-"))
    a2, m2 = map(int, ate.split("-"))
    out = []
    while (a, m) <= (a2, m2):
        out.append(f"{a:04d}-{m:02d}")
        m += 1
        if m > 12:
            a, m = a + 1, 1
    return out


def selecionar(cnpj, pasta_cache: Path, meses, por="emissao", autorizadas=True, canceladas=True):
    """Devolve a lista de notas emitidas pelo CNPJ no período, com os arquivos."""
    notas, cancel = {}, {}
    for arq in sorted(pasta_cache.glob("*.xml")):
        try:
            xml = arq.read_bytes()
            if "_EVENTO" in arq.name:
                ev = ler_evento(xml)
                if ev["cancelamento"] and ev["chave"]:
                    cancel[ev["chave"]] = arq
            else:
                info = ler_nfse(xml)
                if info["chave"]:
                    notas[info["chave"]] = (info, arq)
        except ET.ParseError:
            continue
    out = []
    for chave, (info, arq) in notas.items():
        if re.sub(r"\D", "", info["cnpj_emit"]) != cnpj:
            continue
        data = info["competencia"] if por == "competencia" else info["emissao"]
        mes = data[:7]
        if mes not in meses:
            continue
        situacao = "cancelada" if chave in cancel else "autorizada"
        if (situacao == "autorizada" and not autorizadas) or (situacao == "cancelada" and not canceladas):
            continue
        out.append({"cnpj": cnpj, "mes": mes, "situacao": situacao, **info,
                    "_xml": arq, "_evento": cancel.get(chave)})
    return out


COLUNAS = ["cnpj", "empresa", "mes", "situacao", "numero", "chave", "emissao", "competencia",
           "municipio", "tomador_doc", "tomador_nome", "valor_servico", "iss", "valor_liquido"]


def gerar_zip(notas, destino_zip: Path, nomes_empresas: dict, extras=()):
    """Monta o .zip com os XMLs e o resumo.csv; `extras` = [(arquivo, nome no zip)]."""
    destino_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destino_zip, "w", zipfile.ZIP_DEFLATED) as z:
        linhas = []
        for n in sorted(notas, key=lambda r: (r["cnpj"], r["emissao"])):
            pasta = f"{n['cnpj']}/{n['mes']}/{'canceladas' if n['situacao'] == 'cancelada' else 'autorizadas'}"
            base = f"NFSe_{n['numero'] or 'sn'}_{n['chave']}"
            z.write(n["_xml"], f"{pasta}/{base}.xml")
            if n["_evento"]:
                z.write(n["_evento"], f"{pasta}/{base}_evento_cancelamento.xml")
            linhas.append({**n, "empresa": nomes_empresas.get(n["cnpj"], "")})
        tmp = destino_zip.with_suffix(".csv")
        with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=COLUNAS, delimiter=";", extrasaction="ignore")
            w.writeheader()
            w.writerows(linhas)
        z.write(tmp, "resumo.csv")
        tmp.unlink()
        for arq, nome in extras:
            z.write(arq, nome)
