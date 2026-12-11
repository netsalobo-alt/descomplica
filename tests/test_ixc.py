"""Testes das notas emitidas vindas do IXC (sem rede: _req é simulado)."""
import base64
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app import ixc, relatorio

CNPJ = "21154357000102"


def nfcom(num, cstat="100", dia="02", valor="109.99"):
    chave = f"152611{CNPJ}62001{num:09d}1043400189"[:44]
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<nfcomProc xmlns="http://www.portalfiscal.inf.br/nfcom" versao="1.00"><NFCom><infNFCom Id="NFCom{chave}" versao="1.00">
<ide><cUF>15</cUF><mod>62</mod><serie>1</serie><nNF>{num}</nNF><dhEmi>2026-11-{dia}T08:38:54-03:00</dhEmi></ide>
<emit><CNPJ>{CNPJ}</CNPJ><xNome>NORTE TELECOM</xNome></emit>
<dest><xNome>JOÃO DA SILVA</xNome><CPF>12345678909</CPF></dest>
<total><vProd>{valor}</vProd><vNF>{valor}</vNF></total></infNFCom></NFCom>
<protNFCom versao="1.00"><infProt><chNFCom>{chave}</chNFCom><cStat>{cstat}</cStat></infProt></protNFCom></nfcomProc>""".encode()


def nfe(num, cnpj=CNPJ):
    chave = f"152611{cnpj}55002{num:09d}1433778291"[:44]
    return f"""<?xml version="1.0"?><nfeProc xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00"><NFe>
<infNFe Id="NFe{chave}" versao="4.00"><ide><mod>55</mod><serie>2</serie><nNF>{num}</nNF>
<dhEmi>2026-11-03T10:00:00-03:00</dhEmi></ide><emit><CNPJ>{cnpj}</CNPJ></emit>
<dest><CNPJ>11222333000181</CNPJ><xNome>Cliente Ação Ltda</xNome></dest>
<total><ICMSTot><vNF>65.00</vNF></ICMSTot></total></infNFe></NFe>
<protNFe><infProt><cStat>100</cStat></infProt></protNFe></nfeProc>""".encode()


def zip_de(arqs: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for nome, dados in arqs.items():
            z.writestr(nome, dados)
    return b.getvalue()


class TesteIXC(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        ixc._endpoint_ok = None

    def test_ler_xml(self):
        n = ixc.ler_xml(nfcom(2943))
        self.assertEqual((n["modelo"], n["numero"], n["serie"], n["valor"], n["situacao"]),
                         ("62", "2943", "1", "109.99", "autorizada"))
        self.assertEqual(n["dest_doc"], "12345678909")
        self.assertEqual(ixc.ler_xml(nfcom(1, cstat="101"))["situacao"], "cancelada")
        self.assertEqual(ixc.ler_xml(nfe(648))["valor"], "65.00")

    def test_sincronizar_selecionar_zip_e_pdf(self):
        respostas = {
            "62": (200, "application/zip", zip_de({"nfCom-1.xml": nfcom(1), "nfCom-2.xml": nfcom(2, cstat="101")})),
            "55": (404, "text/x-json", b'{"type":"error","message":"Nenhum dado foi encontrado para o per\\u00edodo informado."}'),
        }
        chamadas = []

        def falso(filial, modelo, mes):
            chamadas.append((filial, modelo, mes))
            st, tipo, b = respostas[modelo]
            return b if b[:2] == b"PK" else None

        with mock.patch.object(ixc, "baixar_zip", side_effect=falso), \
                mock.patch.object(ixc, "URL", "https://ixc.exemplo"), mock.patch.object(ixc, "USUARIO", "u@x"), \
                mock.patch.object(ixc, "SENHA", "s"), mock.patch.object(ixc, "TOKEN", "1:abc"):
            ixc.sincronizar(CNPJ, self.tmp, ["2026-11"], mapa_filiais={CNPJ: "2"})
        self.assertEqual(chamadas, [("2", "55", "2026-11"), ("2", "62", "2026-11")])
        todas = ixc.selecionar(CNPJ, self.tmp, {"2026-11"})
        self.assertEqual(sorted(n["situacao"] for n in todas), ["autorizada", "cancelada"])
        self.assertEqual(len(ixc.selecionar(CNPJ, self.tmp, {"2026-11"}, canceladas=False)), 1)
        self.assertEqual(ixc.selecionar("10386926000110", self.tmp, {"2026-11"}), [])

        pdf = relatorio.gerar_pdf(todas, self.tmp / "r.pdf", {CNPJ: "Norte Telecom"}, "2026-11", "2026-11",
                                  tipo="emitidas")
        self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))
        ixc.gerar_zip(todas, self.tmp / "s.zip", {CNPJ: "Norte Telecom"}, extras=[(pdf, "relatorio.pdf")])
        nomes = zipfile.ZipFile(self.tmp / "s.zip").namelist()
        self.assertIn("resumo.csv", nomes)
        self.assertTrue(any("/nfcom-emitidas/autorizadas/NFCom_" in n for n in nomes))
        self.assertTrue(any("/nfcom-emitidas/canceladas/NFCom_" in n for n in nomes))
        self.assertIn("relatorio.pdf", nomes)

    def test_totp_rfc6238(self):
        segredo = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(ixc.totp(segredo, 59), "287082")
        self.assertEqual(ixc.totp(segredo, 1111111109), "081804")
        self.assertEqual(ixc.totp(segredo.lower() + " ", 59), "287082")

    def test_login_com_2fa_e_download(self):
        p = ixc.Painel()
        passos = []
        respostas = iter([{"type": "password"}, {"type": "token"}, {"type": "redirect", "url": "/adm.php"}])

        def passo(campos):
            passos.append(sorted(campos))
            return next(respostas)

        downloads = iter([(200, "text/html", b"<html>login</html>"), (200, "application/zip", zip_de({"a.xml": nfcom(1)}))])
        with mock.patch.object(p, "_passo", side_effect=passo), \
                mock.patch.object(p, "_cookie_versao"), mock.patch.object(p, "_abrir", side_effect=lambda c, *a, **k: next(downloads) if "rfn_nfe_danfe" in c
                                  else (200, "text/html", b"")), \
                mock.patch.object(ixc, "SEGREDO_2FA", "JBSWY3DPEHPK3PXP"), mock.patch.object(ixc, "USUARIO", "u@x"), \
                mock.patch.object(ixc, "time", mock.Mock(time=lambda: 1000.0, sleep=lambda s: None)):
            p.logado = True  # sessão "expirada": primeira resposta é a tela de login, entra de novo
            z = p.baixar_zip("2", "62", "2026-11")
        self.assertEqual(z[:2], b"PK")
        self.assertEqual(passos, [["email"], ["password"], ["token", "trustDevice"]])

    def test_login_sessao_ativa_tenta_de_novo(self):
        p = ixc.Painel()
        respostas = iter([{"type": "password"}, {"type": "token"},
                          {"messages": [{"body": "Já existe uma sessão ativa, tente novamente para acessar!"}]},
                          {"type": "password"}, {"type": "token"}, {"type": "redirect", "url": "/adm.php"}])
        with mock.patch.object(p, "_passo", side_effect=lambda c: next(respostas)), \
                mock.patch.object(p, "_cookie_versao"), mock.patch.object(p, "_abrir", return_value=(200, "text/html", b"")), \
                mock.patch.object(ixc, "SEGREDO_2FA", "JBSWY3DPEHPK3PXP"), mock.patch.object(ixc, "USUARIO", "u@x"), \
                mock.patch.object(ixc, "time", mock.Mock(time=lambda: 1000.0, sleep=lambda s: None)):
            p.login()
        self.assertTrue(p.logado)

    def test_login_sessao_ativa_na_senha(self):
        p = ixc.Painel()
        respostas = iter([{"type": "password"},
                          {"messages": [{"type": "error", "body": "Já existe uma sessão ativa, tente novamente para acessar!"}]},
                          {"type": "redirect"}])
        with mock.patch.object(p, "_passo", side_effect=lambda c: next(respostas)), \
                mock.patch.object(p, "_cookie_versao") as cv, mock.patch.object(p, "_abrir", return_value=(200, "text/html", b"")), \
                mock.patch.object(ixc, "USUARIO", "u@x"), mock.patch.object(ixc.time, "sleep"):
            p.login()
        self.assertTrue(p.logado)
        cv.assert_called_once()

    def test_cookie_versao(self):
        p = ixc.Painel()
        html = b"<html>" + b"x" * 200000 + b'<script src="js/a.bundle.js?versao=81.26.1"></script>'

        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass

        with mock.patch.object(p.opener, "open", return_value=R(html)), mock.patch.object(ixc, "URL", "https://ixc.exemplo"):
            p._cookie_versao()
        self.assertEqual({c.name: c.value for c in p.cookies}, {"IXC_VERSAO": "81.26.1"})

    def test_login_recusado(self):
        p = ixc.Painel()
        with mock.patch.object(p, "_passo", side_effect=[{"type": "password"}, {"messages": [{"body": "Senha inválida"}]}]), \
                mock.patch.object(p, "_cookie_versao"), mock.patch.object(p, "_abrir", return_value=(200, "text/html", b"")), \
                mock.patch.object(ixc, "USUARIO", "u@x"):
            with self.assertRaisesRegex(ixc.ErroIXC, "Senha inválida"):
                p.login()


if __name__ == "__main__":
    unittest.main()
