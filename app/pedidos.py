"""Execução dos pedidos de download em segundo plano."""
import json
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import adn, ixc, nfe, relatorio
from .db import DATA_DIR, db
from .seguranca import decifrar

BASE_ADN = adn.ADN_HOMOLOG if os.environ.get("NFSE_AMBIENTE", "").lower() == "homologacao" else adn.ADN_PROD
CACHE = DATA_DIR / "cache"
CACHE_NFE = DATA_DIR / "cache_nfe"
CACHE_IXC = DATA_DIR / "cache_ixc"
AMB_NFE = 2 if os.environ.get("NFSE_AMBIENTE", "").lower() == "homologacao" else 1
ARQUIVOS = DATA_DIR / "arquivos"
DIAS_GUARDAR = int(os.environ.get("DIAS_GUARDAR_ARQUIVOS", "30"))

ROTULO_ZIP = {"nfse": "NFSe", "nfe": "NFe_recebidas", "emitidas": "NFe_NFCom_emitidas"}

_executor = ThreadPoolExecutor(max_workers=2)
_locks_cnpj: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_cnpj(cnpj):
    with _locks_guard:
        return _locks_cnpj.setdefault(cnpj, threading.Lock())


def _atualizar(pid, **campos):
    sets = ", ".join(f"{k} = ?" for k in campos)
    with db() as con:
        con.execute(f"UPDATE pedidos SET {sets} WHERE id = ?", (*campos.values(), pid))


def enfileirar(pid: int):
    _executor.submit(_executar, pid)


def _executar(pid: int):
    try:
        with db() as con:
            p = con.execute("SELECT * FROM pedidos WHERE id = ?", (pid,)).fetchone()
        par = json.loads(p["parametros"])
        meses = adn.meses_entre(par["de"], par["ate"])
        with db() as con:
            q = ",".join("?" * len(par["empresas"]))
            empresas = con.execute(
                f"SELECT e.*, c.pfx_cifrado, c.senha_cifrada FROM empresas e "
                f"LEFT JOIN certificados c ON c.id = e.certificado_id WHERE e.id IN ({q})",
                par["empresas"]).fetchall()

        tipo = par.get("tipo", "nfse")
        todas, nomes, avisos = [], {}, []
        mapa_filiais = None
        for i, e in enumerate(empresas, 1):
            nomes[e["cnpj"]] = e["nome"]
            prefixo = f"{e['nome']} ({i}/{len(empresas)})"
            if tipo == "emitidas":
                _atualizar(pid, status="baixando", mensagem=f"{prefixo}: conectando ao IXC...")
                if mapa_filiais is None:
                    mapa_filiais = ixc.filiais()
                with _lock_cnpj("ixc:" + e["cnpj"]):
                    ixc.sincronizar(e["cnpj"], CACHE_IXC / e["cnpj"], meses, mapa_filiais=mapa_filiais,
                                    progresso=lambda m: _atualizar(pid, mensagem=f"{prefixo}: {m}"))
                todas += ixc.selecionar(e["cnpj"], CACHE_IXC / e["cnpj"], set(meses),
                                        par.get("autorizadas", True), par.get("canceladas", True))
                continue
            if not e["pfx_cifrado"]:
                raise adn.ErroADN(f"{e['nome']} está sem certificado digital. Peça ao administrador para cadastrar.")
            _atualizar(pid, status="baixando", mensagem=f"{prefixo}: conectando ao sistema nacional...")
            pfx = decifrar(e["pfx_cifrado"])
            senha = decifrar(e["senha_cifrada"]).decode()
            if tipo == "nfe":
                todas += _nfe_empresa(pid, e, pfx, senha, prefixo, set(meses), par, avisos)
                continue
            with _lock_cnpj(e["cnpj"]):
                with adn.ContextoTLS(pfx, senha) as ctx:
                    adn.sincronizar(ctx, BASE_ADN, e["cnpj"], CACHE / e["cnpj"],
                                    progresso=lambda m: _atualizar(pid, mensagem=f"{prefixo}: {m}"))
            todas += adn.selecionar(e["cnpj"], CACHE / e["cnpj"], set(meses), par.get("por", "emissao"),
                                    par.get("autorizadas", True), par.get("canceladas", True))

        try:
            registrar_resumo(pid, par, [e["cnpj"] for e in empresas], meses, todas)
        except Exception:  # o painel nunca derruba o pedido
            traceback.print_exc()

        if not todas:
            _atualizar(pid, status="vazio", total_notas=0, autorizadas=0, canceladas=0,
                       mensagem=" ".join(["Nenhuma nota encontrada nesse período.", *avisos]),
                       concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))
            return

        _atualizar(pid, status="baixando", mensagem="Montando o arquivo .zip...")
        periodo = par["de"] if par["de"] == par["ate"] else f"{par['de']}_a_{par['ate']}"
        nome_zip = f"{ROTULO_ZIP[tipo]}_{periodo}_pedido{pid}.zip"
        _atualizar(pid, mensagem="Gerando o relatório em PDF...")
        pdf = relatorio.gerar_pdf(todas, ARQUIVOS / nome_zip.replace(".zip", ".pdf"), nomes,
                                  par["de"], par["ate"], par.get("por", "emissao"), tipo=tipo)
        _atualizar(pid, mensagem="Montando o arquivo .zip...")
        {"nfe": nfe, "emitidas": ixc}.get(tipo, adn).gerar_zip(todas, ARQUIVOS / nome_zip, nomes, extras=[(pdf, "relatorio.pdf")])
        aut = sum(1 for n in todas if n["situacao"] == "autorizada")
        _atualizar(pid, status="pronto", arquivo=nome_zip, total_notas=len(todas),
                   autorizadas=aut, canceladas=len(todas) - aut,
                   mensagem=" ".join([f"{len(todas)} nota(s) prontas para baixar.", *avisos]),
                   concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))
    except (adn.ErroADN, nfe.ErroNFe, ixc.ErroIXC, ValueError) as e:
        _atualizar(pid, status="erro", mensagem=str(e), concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))
    except Exception as e:  # noqa
        traceback.print_exc()
        _atualizar(pid, status="erro", mensagem=f"Erro inesperado: {e}",
                   concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))


CATEGORIAS = {"nfse": ["NFS-e"], "emitidas": ["NF-e", "NFCom"], "nfe": ["NF-e recebidas"]}


def categoria(tipo, n) -> str:
    if tipo == "emitidas":
        return "NFCom" if n.get("modelo") == "62" else "NF-e"
    return CATEGORIAS.get(tipo, ["NFS-e"])[0]


def valor_nota(tipo, n) -> int:
    """Valor da nota em centavos (NFS-e: valor do serviço; NF-e/NFCom: valor total)."""
    v = relatorio._dec(n.get("valor_servico") if tipo == "nfse" else n.get("valor"))
    return int((v * 100).to_integral_value())


def registrar_resumo(pid, par, cnpjs, meses, todas):
    """Grava no painel os totais do pedido. Cada CNPJ/mês/tipo fica com o último pedido que o cobriu
    (pedir o mesmo mês de novo substitui, não soma em dobro). Se o pedido não incluiu autorizadas ou
    canceladas, mantém o que já havia dessa parte."""
    tipo = par.get("tipo", "nfse")
    aut_ok, canc_ok = par.get("autorizadas", True), par.get("canceladas", True)
    soma = {}
    for n in todas:
        k = (n["cnpj"], n["mes"], categoria(tipo, n))
        a, v, c = soma.get(k, (0, 0, 0))
        if n["situacao"] == "autorizada":
            soma[k] = (a + 1, v + valor_nota(tipo, n), c)
        else:
            soma[k] = (a, v, c + 1)
    with db() as con:
        for cnpj in cnpjs:
            for mes in meses:
                for cat in CATEGORIAS.get(tipo, ["NFS-e"]):
                    a, v, c = soma.get((cnpj, mes, cat), (0, 0, 0))
                    ant = con.execute("SELECT * FROM resumo_mensal WHERE cnpj=? AND mes=? AND categoria=?",
                                      (cnpj, mes, cat)).fetchone()
                    if ant is not None:
                        if not aut_ok:
                            a, v = ant["autorizadas"], ant["valor_centavos"]
                        if not canc_ok:
                            c = ant["canceladas"]
                    if not a and not c:
                        con.execute("DELETE FROM resumo_mensal WHERE cnpj=? AND mes=? AND categoria=?", (cnpj, mes, cat))
                        continue
                    con.execute(
                        "INSERT INTO resumo_mensal (cnpj, mes, categoria, autorizadas, valor_centavos, canceladas, pedido_id, atualizado_em) "
                        "VALUES (?,?,?,?,?,?,?,datetime('now','localtime')) ON CONFLICT(cnpj, mes, categoria) DO UPDATE SET "
                        "autorizadas=excluded.autorizadas, valor_centavos=excluded.valor_centavos, canceladas=excluded.canceladas, "
                        "pedido_id=excluded.pedido_id, atualizado_em=excluded.atualizado_em",
                        (cnpj, mes, cat, a, v, c, pid))


def importar_pedidos_antigos():
    """Na primeira vez (painel vazio), preenche o painel com os pedidos prontos de antes dele existir,
    lendo o resumo.csv que vai dentro de cada .zip. Do mais antigo para o mais novo."""
    import csv
    import io
    import zipfile
    with db() as con:
        if con.execute("SELECT 1 FROM resumo_mensal LIMIT 1").fetchone():
            return 0
        lista = con.execute("SELECT * FROM pedidos WHERE status = 'pronto' AND arquivo IS NOT NULL ORDER BY id").fetchall()
        cnpj_de = {r["id"]: r["cnpj"] for r in con.execute("SELECT id, cnpj FROM empresas")}
    feitos = 0
    for p in lista:
        caminho = ARQUIVOS / p["arquivo"]
        if not caminho.is_file():
            continue
        try:
            par = json.loads(p["parametros"])
            with zipfile.ZipFile(caminho) as z:
                texto = z.read("resumo.csv").decode("utf-8-sig")
            todas = list(csv.DictReader(io.StringIO(texto), delimiter=";"))
            cnpjs = [cnpj_de[i] for i in par["empresas"] if i in cnpj_de]
            registrar_resumo(p["id"], par, cnpjs, adn.meses_entre(par["de"], par["ate"]), todas)
            feitos += 1
        except Exception:  # noqa: um pedido antigo com problema não impede os outros
            traceback.print_exc()
    return feitos


def _nfe_empresa(pid, e, pfx, senha, prefixo, meses, par, avisos):
    """NF-e recebidas de uma empresa: sincroniza, dá ciência nas que vieram só com resumo e seleciona."""
    pasta = CACHE_NFE / e["cnpj"]
    progresso = lambda m: _atualizar(pid, mensagem=f"{prefixo}: {m}")  # noqa: E731
    _atualizar(pid, mensagem=f"{prefixo}: consultando a SEFAZ...")
    with _lock_cnpj("nfe:" + e["cnpj"]):
        with adn.ContextoTLS(pfx, senha, tls12=True) as ctx:
            r = nfe.sincronizar(ctx, e["cnpj"], pasta, progresso=progresso, amb=AMB_NFE)
            if r["aviso"]:
                avisos.append(f"{e['nome']}: {r['aviso']}")
            notas = nfe.selecionar(e["cnpj"], pasta, meses, par.get("autorizadas", True), par.get("canceladas", True))
            if par.get("ciencia"):
                ja = nfe.ciencias_enviadas(pasta)
                pendentes = [n["chave"] for n in notas
                             if not n["completo"] and n["situacao"] == "autorizada"
                             and not n["ciencia"] and n["chave"] not in ja]
                if pendentes:
                    progresso(f"dando ciência em {len(pendentes)} nota(s)...")
                    chave_priv, cert, _ = adn.ler_pfx(pfx, senha)
                    res = nfe.manifestar_ciencia(ctx, e["cnpj"], pendentes, chave_priv, cert, amb=AMB_NFE,
                                                 progresso=progresso)
                    nfe.registrar_ciencias(pasta, res["ok"])
                    if res["ok"]:
                        avisos.append(f"{e['nome']}: ciência registrada em {len(res['ok'])} nota(s); a SEFAZ "
                                      "libera o XML completo delas; peça de novo daqui a pouco mais de 1 hora para trazê-los.")
                    if res["erros"]:
                        ch, motivo = next(iter(res["erros"].items()))
                        avisos.append(f"{e['nome']}: {len(res['erros'])} nota(s) não aceitaram a ciência "
                                      f"(ex.: {motivo}).")
    return notas


def retomar_pendentes():
    """Na inicialização, recoloca na fila os pedidos interrompidos por um reinício."""
    with db() as con:
        ids = [r["id"] for r in con.execute(
            "SELECT id FROM pedidos WHERE status IN ('na_fila','baixando')").fetchall()]
    for pid in ids:
        enfileirar(pid)


def limpar_antigos():
    limite = time.time() - DIAS_GUARDAR * 86400
    if ARQUIVOS.exists():
        for f in [*ARQUIVOS.glob("*.zip"), *ARQUIVOS.glob("*.pdf")]:
            if f.stat().st_mtime < limite:
                f.unlink(missing_ok=True)
