#!/usr/bin/env python3
"""
Baixar XML de NFS-e (modelo 13) pelo Ambiente de Dados Nacional (ADN).

Atende Belém, Ananindeua e Parauapebas (e qualquer município no padrão
nacional), porque todas as notas acabam no ADN.

Uso (exemplos):
  python baixar_nfse.py --pfx certificado.pfx --cnpj 12345678000190 --mes 2026-11
  python baixar_nfse.py --pfx cert.pfx --cnpj 12345678000190 12345678000270 --de 2026-01 --ate 2026-11

A senha do certificado é pedida na hora (não fica gravada em lugar nenhum).

Saída:
  saida/<CNPJ>/<AAAA-MM>/autorizadas/*.xml
  saida/<CNPJ>/<AAAA-MM>/canceladas/*.xml        (nota + XML do evento de cancelamento)
  saida/resumo.csv                                (uma linha por nota)
  saida/NFSe_<periodo>.zip                        (tudo acima, pronto para a contabilidade)

Cache: .cache_adn/<CNPJ>/ guarda tudo o que já veio do ADN e o último NSU,
então a segunda execução só baixa o que é novo.

Dependência: pip install cryptography
"""
import argparse
import base64
import csv
import getpass
import gzip
import http.client
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ADN_PROD = "https://adn.nfse.gov.br/contribuintes"
ADN_HOMOLOG = "https://adn.producaorestrita.nfse.gov.br/contribuintes"

# Eventos que tornam a nota cancelada:
#   e101101 = cancelamento; e105102 = cancelamento por substituição
EVENTOS_CANCELAMENTO = ("e101101", "e105102")


# ----------------------------------------------------------------- certificado
def preparar_certificado(pfx_path: Path, senha: str, pasta_tmp: Path):
    """Converte o .pfx em PEM temporário (apagado ao final) para o TLS mútuo."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    dados = pfx_path.read_bytes()
    try:
        chave, cert, extras = pkcs12.load_key_and_certificates(dados, senha.encode())
    except ValueError:
        sys.exit("Senha do certificado incorreta (ou arquivo .pfx inválido).")

    cert_pem = pasta_tmp / "cert.pem"
    key_pem = pasta_tmp / "key.pem"
    with open(cert_pem, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
        for c in extras or []:
            f.write(c.public_bytes(serialization.Encoding.PEM))
    fd = os.open(key_pem, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(chave.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))

    print(f"Certificado: {cert.subject.rfc4514_string()}")
    print(f"Válido até:  {cert.not_valid_after_utc:%d/%m/%Y}")
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3  # o ADN derruba conexões em TLS 1.2
    ctx.load_cert_chain(cert_pem, key_pem)
    return ctx


# ------------------------------------------------------------------ ADN (API)
def consultar_lote(ctx, base, nsu, cnpj, tentativas=5):
    url = f"{base}/DFe/{nsu}?cnpjConsulta={cnpj}&lote=true"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    for t in range(tentativas):
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=90) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            corpo = e.read().decode("utf-8", "replace")
            if e.code == 404:  # ADN responde 404 quando não há mais documentos
                try:
                    return json.loads(corpo)
                except ValueError:
                    return {"StatusProcessamento": "NENHUM_DOCUMENTO_LOCALIZADO"}
            if e.code in (429, 500, 502, 503, 504) and t < tentativas - 1:
                espera = 10 * (t + 1)
                print(f"  ADN respondeu {e.code}; nova tentativa em {espera}s...")
                time.sleep(espera)
                continue
            sys.exit(f"Erro {e.code} do ADN para o CNPJ {cnpj}:\n{corpo[:1500]}")
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionError) as e:
            if t < tentativas - 1:
                time.sleep(10 * (t + 1))
                continue
            sys.exit(f"Não foi possível falar com o ADN: {e}")


def campo(d, nome):
    """Lê campo do JSON aceitando variações de maiúsculas/minúsculas."""
    for k, v in d.items():
        if k.lower() == nome.lower():
            return v
    return None


def sincronizar(ctx, base, cnpj, pasta_cache: Path, pausa: float):
    """Baixa do ADN tudo o que ainda não está no cache, a partir do último NSU."""
    pasta_cache.mkdir(parents=True, exist_ok=True)
    estado_arq = pasta_cache / "estado.json"
    estado = json.loads(estado_arq.read_text()) if estado_arq.exists() else {"ultNSU": 0}
    nsu = int(estado["ultNSU"])
    novos = 0
    print(f"\n[{cnpj}] sincronizando com o ADN a partir do NSU {nsu}...")

    while True:
        resp = consultar_lote(ctx, base, nsu, cnpj)
        status = (campo(resp, "StatusProcessamento") or "").upper()
        lote = campo(resp, "LoteDFe") or []
        if status not in ("DOCUMENTOS_LOCALIZADOS", "NENHUM_DOCUMENTO_LOCALIZADO", ""):
            erros = campo(resp, "Erros")
            sys.exit(f"ADN retornou {status} para {cnpj}: {erros}")
        if not lote:
            break

        maior = nsu
        for doc in lote:
            n = int(campo(doc, "NSU"))
            xml = gzip.decompress(base64.b64decode(campo(doc, "ArquivoXml")))
            tipo = (campo(doc, "TipoDocumento") or "").upper()
            (pasta_cache / f"{n:015d}_{tipo or 'DOC'}.xml").write_bytes(xml)
            maior = max(maior, n)
            novos += 1

        nsu = maior
        estado["ultNSU"] = nsu
        estado_arq.write_text(json.dumps(estado))
        print(f"  ... {novos} documento(s) novos (NSU {nsu})")
        if len(lote) < 50:  # página incompleta = chegou ao fim
            break
        time.sleep(pausa)

    print(f"[{cnpj}] {novos} documento(s) novos baixados.")


# ------------------------------------------------------------- leitura do XML
def _local(tag):
    return tag.rsplit("}", 1)[-1]


def achar(raiz, *caminho):
    """Busca ignorando namespace: achar(raiz, 'emit', 'CNPJ')."""
    atual = [raiz]
    for nome in caminho:
        prox = []
        for el in atual:
            prox.extend(x for x in el.iter() if _local(x.tag) == nome)
        if not prox:
            return None
        atual = prox
    return (atual[0].text or "").strip()


def ler_nfse(xml: bytes):
    raiz = ET.fromstring(xml)
    inf = next((x for x in raiz.iter() if _local(x.tag) == "infNFSe"), None)
    chave = ""
    if inf is not None:
        chave = re.sub(r"\D", "", inf.get("Id", ""))
    return {
        "chave": chave,
        "numero": achar(raiz, "nNFSe") or "",
        "emissao": achar(raiz, "dhEmi") or achar(raiz, "dhProc") or "",
        "competencia": achar(raiz, "dCompet") or "",
        "cnpj_emit": achar(raiz, "emit", "CNPJ") or achar(raiz, "prest", "CNPJ") or "",
        "municipio": achar(raiz, "xLocEmi") or achar(raiz, "xLocPrestacao") or "",
        "tomador_doc": achar(raiz, "toma", "CNPJ") or achar(raiz, "toma", "CPF") or "",
        "tomador_nome": achar(raiz, "toma", "xNome") or "",
        "valor_servico": achar(raiz, "vServ") or "",
        "valor_liquido": achar(raiz, "vLiq") or "",
    }


def ler_evento(xml: bytes):
    raiz = ET.fromstring(xml)
    tags = {_local(x.tag) for x in raiz.iter()}
    return {
        "chave": re.sub(r"\D", "", achar(raiz, "chNFSe") or ""),
        "cancelamento": any(t in tags for t in EVENTOS_CANCELAMENTO),
    }


# ------------------------------------------------------------------ montagem
def meses_entre(de, ate):
    a, m = map(int, de.split("-"))
    a2, m2 = map(int, ate.split("-"))
    out = []
    while (a, m) <= (a2, m2):
        out.append(f"{a:04d}-{m:02d}")
        m += 1
        if m > 12:
            a, m = a + 1, 1
    return out


def montar_saida(cnpj, pasta_cache: Path, saida: Path, meses, por, linhas):
    notas, cancel = {}, {}
    for arq in sorted(pasta_cache.glob("*.xml")):
        xml = arq.read_bytes()
        try:
            if "_EVENTO" in arq.name:
                ev = ler_evento(xml)
                if ev["cancelamento"] and ev["chave"]:
                    cancel[ev["chave"]] = arq
            else:
                info = ler_nfse(xml)
                if info["chave"]:
                    notas[info["chave"]] = (info, arq)
        except ET.ParseError:
            print(f"  aviso: XML ilegível ignorado: {arq.name}")

    total = 0
    for chave, (info, arq) in notas.items():
        if re.sub(r"\D", "", info["cnpj_emit"]) != cnpj:
            continue  # só notas EMITIDAS por este CNPJ
        data = info["competencia"] if por == "competencia" else info["emissao"]
        mes = data[:7]
        if mes not in meses:
            continue
        situacao = "cancelada" if chave in cancel else "autorizada"
        destino = saida / cnpj / mes / ("canceladas" if situacao == "cancelada" else "autorizadas")
        destino.mkdir(parents=True, exist_ok=True)
        nome = f"NFSe_{info['numero'] or 'sn'}_{chave}.xml"
        shutil.copy2(arq, destino / nome)
        arquivos = [destino / nome]
        if situacao == "cancelada":
            ev_nome = destino / f"NFSe_{info['numero'] or 'sn'}_{chave}_evento_cancelamento.xml"
            shutil.copy2(cancel[chave], ev_nome)
            arquivos.append(ev_nome)
        linhas.append({"cnpj": cnpj, "mes": mes, "situacao": situacao, "_arquivos": arquivos, **info})
        total += 1
    print(f"[{cnpj}] {total} nota(s) emitidas no período.")


def main():
    p = argparse.ArgumentParser(description="Baixa XMLs de NFS-e (modelo 13) pelo ADN nacional.")
    p.add_argument("--pfx", required=True, help="Certificado A1 (.pfx/.p12) da empresa")
    p.add_argument("--cnpj", required=True, nargs="+", help="CNPJ(s) da matriz/filiais (só números)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--mes", help="Mês único, ex.: 2026-11")
    g.add_argument("--de", help="Mês inicial, ex.: 2026-01 (use com --ate)")
    p.add_argument("--ate", help="Mês final, ex.: 2026-11")
    p.add_argument("--por", choices=["emissao", "competencia"], default="emissao",
                   help="Filtrar o mês pela data de emissão (padrão) ou de competência")
    p.add_argument("--saida", default="saida", help="Pasta de saída (padrão: saida)")
    p.add_argument("--cache", default=".cache_adn", help="Pasta de cache (padrão: .cache_adn)")
    p.add_argument("--homologacao", action="store_true", help="Usar o ambiente de testes do ADN")
    p.add_argument("--pausa", type=float, default=1.0, help="Segundos entre páginas (padrão 1)")
    a = p.parse_args()

    if a.de and not a.ate:
        p.error("--de precisa de --ate")
    meses = [a.mes] if a.mes else meses_entre(a.de, a.ate)
    cnpjs = [re.sub(r"\D", "", c) for c in a.cnpj]
    for c in cnpjs:
        if len(c) != 14:
            p.error(f"CNPJ inválido: {c}")

    senha = os.environ.get("NFSE_PFX_SENHA") or getpass.getpass("Senha do certificado: ")
    base = ADN_HOMOLOG if a.homologacao else ADN_PROD
    saida = Path(a.saida)
    linhas = []

    tmp = Path(tempfile.mkdtemp(prefix="nfse_"))
    try:
        ctx = preparar_certificado(Path(a.pfx), senha, tmp)
        for c in cnpjs:
            sincronizar(ctx, base, c, Path(a.cache) / c, a.pausa)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)  # apaga a chave privada temporária

    for c in cnpjs:
        montar_saida(c, Path(a.cache) / c, saida, set(meses), a.por, linhas)

    if not linhas:
        print("\nNenhuma nota encontrada no período.")
        return

    saida.mkdir(parents=True, exist_ok=True)
    resumo = saida / "resumo.csv"
    cols = ["cnpj", "mes", "situacao", "numero", "chave", "emissao", "competencia",
            "municipio", "tomador_doc", "tomador_nome", "valor_servico", "valor_liquido"]
    with open(resumo, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(linhas, key=lambda r: (r["cnpj"], r["emissao"])))

    periodo = meses[0] if len(meses) == 1 else f"{meses[0]}_a_{meses[-1]}"
    zip_path = saida / f"NFSe_{periodo}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(resumo, resumo.relative_to(saida))
        for l in linhas:
            for arq in l["_arquivos"]:
                z.write(arq, arq.relative_to(saida))

    aut = sum(1 for l in linhas if l["situacao"] == "autorizada")
    print(f"\nPronto: {aut} autorizada(s), {len(linhas) - aut} cancelada(s).")
    print(f"Resumo: {resumo}\nZIP:    {zip_path}")


if __name__ == "__main__":
    main()
