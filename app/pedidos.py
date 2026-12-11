"""Execução dos pedidos de download em segundo plano."""
import json
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import adn, relatorio
from .db import DATA_DIR, db
from .seguranca import decifrar

BASE_ADN = adn.ADN_HOMOLOG if os.environ.get("NFSE_AMBIENTE", "").lower() == "homologacao" else adn.ADN_PROD
CACHE = DATA_DIR / "cache"
ARQUIVOS = DATA_DIR / "arquivos"
DIAS_GUARDAR = int(os.environ.get("DIAS_GUARDAR_ARQUIVOS", "30"))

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

        todas, nomes = [], {}
        for i, e in enumerate(empresas, 1):
            nomes[e["cnpj"]] = e["nome"]
            prefixo = f"{e['nome']} ({i}/{len(empresas)})"
            if not e["pfx_cifrado"]:
                raise adn.ErroADN(f"{e['nome']} está sem certificado digital. Peça ao administrador para cadastrar.")
            _atualizar(pid, status="baixando", mensagem=f"{prefixo}: conectando ao sistema nacional...")
            pfx = decifrar(e["pfx_cifrado"])
            senha = decifrar(e["senha_cifrada"]).decode()
            with _lock_cnpj(e["cnpj"]):
                with adn.ContextoTLS(pfx, senha) as ctx:
                    adn.sincronizar(ctx, BASE_ADN, e["cnpj"], CACHE / e["cnpj"],
                                    progresso=lambda m: _atualizar(pid, mensagem=f"{prefixo}: {m}"))
            todas += adn.selecionar(e["cnpj"], CACHE / e["cnpj"], set(meses), par.get("por", "emissao"),
                                    par.get("autorizadas", True), par.get("canceladas", True))

        if not todas:
            _atualizar(pid, status="vazio", total_notas=0, autorizadas=0, canceladas=0,
                       mensagem="Nenhuma nota encontrada nesse período.",
                       concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))
            return

        _atualizar(pid, status="baixando", mensagem="Montando o arquivo .zip...")
        periodo = par["de"] if par["de"] == par["ate"] else f"{par['de']}_a_{par['ate']}"
        nome_zip = f"NFSe_{periodo}_pedido{pid}.zip"
        _atualizar(pid, mensagem="Gerando o relatório em PDF...")
        pdf = relatorio.gerar_pdf(todas, ARQUIVOS / nome_zip.replace(".zip", ".pdf"), nomes,
                                  par["de"], par["ate"], par.get("por", "emissao"))
        _atualizar(pid, mensagem="Montando o arquivo .zip...")
        adn.gerar_zip(todas, ARQUIVOS / nome_zip, nomes, extras=[(pdf, "relatorio.pdf")])
        aut = sum(1 for n in todas if n["situacao"] == "autorizada")
        _atualizar(pid, status="pronto", arquivo=nome_zip, total_notas=len(todas),
                   autorizadas=aut, canceladas=len(todas) - aut,
                   mensagem=f"{len(todas)} nota(s) prontas para baixar.",
                   concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))
    except (adn.ErroADN, ValueError) as e:
        _atualizar(pid, status="erro", mensagem=str(e), concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))
    except Exception as e:  # noqa
        traceback.print_exc()
        _atualizar(pid, status="erro", mensagem=f"Erro inesperado: {e}",
                   concluido_em=time.strftime("%Y-%m-%d %H:%M:%S"))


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
