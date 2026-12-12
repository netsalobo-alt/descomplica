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


@unittest.skipUnless(PODE, "precisa de Python 3.10+ e httpx")
class TestePainel(TesteExcluirPedido):
    def test_excluir_um_e_limpar_erros(self):  # herdado: aqui não precisa
        pass

    def test_sem_csrf_nao_exclui(self):
        pass

    def test_resumo_soma_substitui_e_painel(self):
        P = self.pedidos
        with self.db() as con:
            con.execute("DELETE FROM resumo_mensal")
            con.execute("DELETE FROM empresas")
            con.execute("INSERT INTO empresas (id, nome, cnpj) VALUES (1, 'Norte Telecom', '21154357000102'), "
                        "(2, 'NortePlay', '10386926000110')")

        def nota(cnpj, mes, modelo, valor, sit="autorizada"):
            return {"cnpj": cnpj, "mes": mes, "modelo": modelo, "valor": valor, "situacao": sit}

        par = {"tipo": "emitidas", "autorizadas": True, "canceladas": True}
        todas = [nota("21154357000102", "2026-11", "62", "100.10"), nota("21154357000102", "2026-11", "62", "50"),
                 nota("21154357000102", "2026-11", "62", "9", "cancelada"),
                 nota("10386926000110", "2026-11", "55", "1000.00")]
        P.registrar_resumo(10, par, ["21154357000102", "10386926000110"], ["2026-11"], todas)
        # o mesmo mês de novo substitui (não soma em dobro)
        P.registrar_resumo(11, par, ["21154357000102", "10386926000110"], ["2026-11"], todas)
        with self.db() as con:
            rows = {(r["cnpj"], r["categoria"]): tuple(r)[3:6] for r in con.execute("SELECT * FROM resumo_mensal")}
        self.assertEqual(rows, {("21154357000102", "NFCom"): (2, 15010, 1), ("10386926000110", "NF-e"): (1, 100000, 0)})

        # pedido só de canceladas não mexe nas autorizadas
        P.registrar_resumo(12, {**par, "autorizadas": False}, ["21154357000102"], ["2026-11"], [])
        with self.db() as con:
            r = con.execute("SELECT * FROM resumo_mensal WHERE cnpj='21154357000102'").fetchone()
        self.assertEqual((r["autorizadas"], r["valor_centavos"], r["canceladas"]), (2, 15010, 0))

        pg = self.c.get("/painel?ano=2026").text
        self.assertIn("R$ 150,10", pg)
        self.assertIn("R$ 1.000,00", pg)
        self.assertIn("<svg", pg)
        self.assertIn("NortePlay", pg)
        self.assertIn("NFCom · modelo 62", pg)
        self.assertIn("NFS-e · modelo 13", pg)
        self.assertIn("R$ 1.150,10", pg)  # total das duas empresas
        so_np = self.c.get("/painel?ano=2026&empresa=10386926000110").text
        self.assertIn("R$ 1.000,00", so_np)
        self.assertNotIn("R$ 1.150,10", so_np)
        self.assertIn("Ainda sem números", self.c.get("/painel?ano=2020").text)

        # filtro de mês: outubro com outros números, novembro escolhido mostra só novembro
        P.registrar_resumo(13, par, ["10386926000110"], ["2026-10"], [nota("10386926000110", "2026-10", "55", "800")])
        nov = self.c.get("/painel?ano=2026&mes=11").text
        self.assertIn("Total de nov/2026", nov)
        self.assertIn("R$ 1.150,10", nov)
        self.assertIn("+43,8% sobre o mês anterior", nov)  # 1.150,10 contra 800,00
        self.assertIn('class="linha-sel"', nov)
        self.assertIn("R$ 800,00", self.c.get("/painel?ano=2026&mes=10").text)
        self.assertIn("ainda não foi baixado", self.c.get("/painel?ano=2026&mes=03").text)
        self.assertIn("Total em 2026", self.c.get("/painel?ano=2026&mes=99").text)  # mês inválido = ano todo

    def test_importa_pedidos_antigos(self):
        import json, zipfile
        P = self.pedidos
        with self.db() as con:
            con.execute("DELETE FROM resumo_mensal")
            con.execute("DELETE FROM empresas")
            con.execute("INSERT INTO empresas (id, nome, cnpj) VALUES (1, 'Norte Telecom', '21154357000102')")
            con.execute("UPDATE pedidos SET parametros = ? WHERE arquivo = 'Z_pedido.zip'",
                        (json.dumps({"empresas": [1], "de": "2026-10", "ate": "2026-10", "tipo": "nfse"}),))
        csv_txt = "\ufeffcnpj;empresa;mes;situacao;valor_servico\n21154357000102;N;2026-10;autorizada;80.50\n"
        with zipfile.ZipFile(P.ARQUIVOS / "Z_pedido.zip", "w") as z:
            z.writestr("resumo.csv", csv_txt.encode("utf-8"))
        self.assertEqual(P.importar_pedidos_antigos(), 1)
        self.assertEqual(P.importar_pedidos_antigos(), 0)  # só na primeira vez
        with self.db() as con:
            r = con.execute("SELECT * FROM resumo_mensal").fetchone()
        self.assertEqual((r["categoria"], r["autorizadas"], r["valor_centavos"]), ("NFS-e", 1, 8050))


if __name__ == "__main__":
    unittest.main()
