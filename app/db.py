import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "descomplica.db"
_lock = threading.Lock()

ESQUEMA = """
CREATE TABLE IF NOT EXISTS usuarios (
  id INTEGER PRIMARY KEY,
  usuario TEXT UNIQUE NOT NULL,
  nome TEXT NOT NULL,
  senha_hash TEXT NOT NULL,
  admin INTEGER NOT NULL DEFAULT 0,
  ativo INTEGER NOT NULL DEFAULT 1,
  trocar_senha INTEGER NOT NULL DEFAULT 0,
  criado_em TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS certificados (
  id INTEGER PRIMARY KEY,
  apelido TEXT NOT NULL,
  titular TEXT,
  cnpj TEXT,
  validade TEXT,
  pfx_cifrado BLOB NOT NULL,
  senha_cifrada BLOB NOT NULL,
  criado_em TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS empresas (
  id INTEGER PRIMARY KEY,
  nome TEXT NOT NULL,
  cnpj TEXT UNIQUE NOT NULL,
  municipio TEXT,
  certificado_id INTEGER REFERENCES certificados(id) ON DELETE SET NULL,
  ativo INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS pedidos (
  id INTEGER PRIMARY KEY,
  usuario_id INTEGER REFERENCES usuarios(id),
  descricao TEXT,
  parametros TEXT,
  status TEXT NOT NULL DEFAULT 'na_fila',
  mensagem TEXT,
  total_notas INTEGER,
  autorizadas INTEGER,
  canceladas INTEGER,
  arquivo TEXT,
  criado_em TEXT DEFAULT (datetime('now','localtime')),
  concluido_em TEXT
);
-- painel: totais por CNPJ, mês e tipo de nota, do último pedido pronto que cobriu aquele mês
CREATE TABLE IF NOT EXISTS resumo_mensal (
  cnpj TEXT NOT NULL,
  mes TEXT NOT NULL,
  categoria TEXT NOT NULL,
  autorizadas INTEGER NOT NULL DEFAULT 0,
  valor_centavos INTEGER NOT NULL DEFAULT 0,
  canceladas INTEGER NOT NULL DEFAULT 0,
  pedido_id INTEGER,
  atualizado_em TEXT DEFAULT (datetime('now','localtime')),
  PRIMARY KEY (cnpj, mes, categoria)
);
"""


def conectar():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    return con


@contextmanager
def db():
    con = conectar()
    try:
        with _lock:
            yield con
            con.commit()
    finally:
        con.close()


def iniciar():
    with db() as con:
        con.executescript(ESQUEMA)
