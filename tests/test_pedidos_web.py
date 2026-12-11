"""Excluir pedidos pela tela (um a um e "limpar pedidos com erro")."""
import os
import re
import sys
import tempfile
import unittest

DADOS = tempfile.mkdtemp(prefix="descomplica-web-")
os.environ["DATA_DIR"] = DADOS
os.environ.setdefault("SECRET_KEY", "teste-" + "x" * 40)
os.environ["ADMIN_USUARIO"] = "admin"
os.environ["ADMIN_SENHA"] = "senha-de-teste-123"

try:
    import httpx  # noqa: F401  (o TestClient precisa)
    PODE = sys.version_info >= (3, 10)
except ImportError:
    PODE = False


@unittest.skipUnless(PODE, "precisa de Python 3.10+ e httpx")
class TesteExcluirPedido(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app import main, pedidos
        from app.db import db
        self.pedidos, self.db = pedidos, db
        self.c = TestClient(main.app)
        self.c.__enter__()
        with db() as con:  # o admin criado na partida teria de trocar a senha antes
            con.execute("UPDATE usuarios SET trocar_senha = 0")
        tok = self._csrf("/entrar")
        self.c.post("/entrar", data={"usuario": "admin", "senha": "senha-de-teste-123", "csrf": tok})
        pedidos.ARQUIVOS.mkdir(parents=True, exist_ok=True)
        with db() as con:
            con.execute("DELETE FROM pedidos")
            self.ids = {}
            for st, arq in [("erro", None), ("erro", None), ("pronto", "Z_pedido.zip"), ("baixando", None)]:
                self.ids.setdefault(st, []).append(con.execute(
                    "INSERT INTO pedidos (usuario_id, descricao, parametros, mensagem, status, arquivo) "
                    "VALUES (1, ?, '{}', 'x', ?, ?)", (f"teste {st}", st, arq)).lastrowid)
        (pedidos.ARQUIVOS / "Z_pedido.zip").write_bytes(b"PK")
        (pedidos.ARQUIVOS / "Z_pedido.pdf").write_bytes(b"%PDF")

    def tearDown(self):
        self.c.__exit__(None, None, None)

    def _csrf(self, url):
        return re.search(r'name="csrf" value="([^"]+)"', self.c.get(url).text).group(1)

    def _restam(self):
        with self.db() as con:
            return sorted(r["status"] for r in con.execute("SELECT status FROM pedidos"))

    def test_excluir_um_e_limpar_erros(self):
        pg = self.c.get("/baixar").text
        self.assertIn("Limpar pedidos com erro", pg)
        self.assertEqual(pg.count('/excluir"'), 3)  # o que está baixando não tem botão
        pronto = self.ids["pronto"][0]
        self.assertIn(f'href="/pedido/{pronto}"', pg)  # "Ver" também no pronto (relatório sem baixar o .zip)
        self.assertIn(f'href="/pedido/{pronto}/arquivo"', pg)
        tok = self._csrf("/baixar")

        r = self.c.post(f"/pedido/{self.ids['pronto'][0]}/excluir", data={"csrf": tok})
        self.assertIn("Pedido excluído", r.text)
        self.assertFalse((self.pedidos.ARQUIVOS / "Z_pedido.zip").exists())
        self.assertFalse((self.pedidos.ARQUIVOS / "Z_pedido.pdf").exists())

        r = self.c.post(f"/pedido/{self.ids['baixando'][0]}/excluir", data={"csrf": tok})
        self.assertIn("ainda está rodando", r.text)

        r = self.c.post("/pedidos/limpar-erros", data={"csrf": tok})
        self.assertIn("2 pedidos com erro excluídos", r.text)
        self.assertEqual(self._restam(), ["baixando"])

    def test_sem_csrf_nao_exclui(self):
        r = self.c.post(f"/pedido/{self.ids['erro'][0]}/excluir", data={}, follow_redirects=False)
        self.assertGreaterEqual(r.status_code, 400)
        self.assertEqual(len(self._restam()), 4)


if __name__ == "__main__":
    unittest.main()
