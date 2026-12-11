"""Testes da NF-e recebidas e do relatório (python -m unittest discover tests)."""
import base64
import datetime as dt
import hashlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import nfe, relatorio  # noqa: E402

CNPJ = "21154357000102"
NS = 'xmlns="http://www.portalfiscal.inf.br/nfe"'


def chave(n, cnpj_emit="11222333000181"):
    return f"15261{1}{cnpj_emit}55001{n:09d}1{n:08d}0"[:44].ljust(44, "0")


def res_nfe(ch, sit="1", v="150.00", dh="2026-11-10T09:00:00-03:00"):
    return (f'<resNFe {NS} versao="1.01"><chNFe>{ch}</chNFe><CNPJ>11222333000181</CNPJ>'
            f"<xNome>Fornecedor Ação Ltda</xNome><IE>1</IE><dhEmi>{dh}</dhEmi><tpNF>1</tpNF>"
            f"<vNF>{v}</vNF><digVal>x</digVal><dhRecbto>{dh}</dhRecbto><nProt>1</nProt>"
            f"<cSitNFe>{sit}</cSitNFe></resNFe>")


def proc_nfe(ch, n, v="150.00", dh="2026-11-10T09:00:00-03:00"):
    return (f'<nfeProc {NS} versao="4.00"><NFe><infNFe Id="NFe{ch}" versao="4.00"><ide><nNF>{n}</nNF>'
            f"<serie>1</serie><dhEmi>{dh}</dhEmi></ide><emit><CNPJ>11222333000181</CNPJ>"
            f"<xNome>Fornecedor Ação Ltda</xNome></emit><dest><CNPJ>{CNPJ}</CNPJ></dest>"
            f"<total><ICMSTot><vNF>{v}</vNF></ICMSTot></total></infNFe></NFe>"
            f"<protNFe><infProt><cStat>100</cStat></infProt></protNFe></nfeProc>")


def evento(ch, tp):
    return (f'<procEventoNFe {NS}><evento><infEvento><chNFe>{ch}</chNFe><tpEvento>{tp}</tpEvento>'
            "</infEvento></evento></procEventoNFe>")


def montar_cache(pasta: Path):
    docs = [
        (1, "resNFe", res_nfe(chave(1))),                 # só resumo
        (2, "resNFe", res_nfe(chave(2))),                 # resumo que depois vira completa
        (3, "procNFe", proc_nfe(chave(2), 2)),
        (4, "resNFe", res_nfe(chave(3), sit="3")),        # cancelada pelo resumo
        (5, "procNFe", proc_nfe(chave(4), 4, v="99.90")),
        (6, "procEventoNFe", evento(chave(4), "110111")),  # cancelamento por evento
        (7, "resNFe", res_nfe(chave(5), dh="2026-10-30T09:00:00-03:00")),  # outro mês
        (8, "resEvento", evento(chave(1), "210210")),     # ciência já registrada
    ]
    pasta.mkdir(parents=True, exist_ok=True)
    for nsu, tipo, xml in docs:
        (pasta / f"{nsu:015d}_{tipo}.xml").write_text(xml, encoding="utf-8")


class TesteSelecao(unittest.TestCase):
    def test_seleciona_recebidas(self):
        with tempfile.TemporaryDirectory() as d:
            pasta = Path(d) / "c"
            montar_cache(pasta)
            notas = {n["chave"]: n for n in nfe.selecionar(CNPJ, pasta, {"2026-11"})}
            self.assertEqual(len(notas), 4)
            self.assertFalse(notas[chave(1)]["completo"])
            self.assertTrue(notas[chave(1)]["ciencia"])
            self.assertTrue(notas[chave(2)]["completo"])
            self.assertEqual(notas[chave(2)]["numero"], "2")
            self.assertEqual(notas[chave(3)]["situacao"], "cancelada")
            self.assertEqual(notas[chave(4)]["situacao"], "cancelada")
            self.assertEqual(notas[chave(1)]["numero"], "1")  # tirado da chave
            so_aut = nfe.selecionar(CNPJ, pasta, {"2026-11"}, canceladas=False)
            self.assertEqual(len(so_aut), 2)

    def test_zip_e_relatorio(self):
        with tempfile.TemporaryDirectory() as d:
            pasta = Path(d) / "c"
            montar_cache(pasta)
            notas = nfe.selecionar(CNPJ, pasta, {"2026-11"})
            pdf = relatorio.gerar_pdf(notas, Path(d) / "r.pdf", {CNPJ: "Norte Telecom"}, "2026-11", "2026-11",
                                      tipo="nfe")
            self.assertEqual(pdf.read_bytes()[:5], b"%PDF-")
            nfe.gerar_zip(notas, Path(d) / "t.zip", {CNPJ: "Norte Telecom"}, extras=[(pdf, "relatorio.pdf")])
            nomes = zipfile.ZipFile(Path(d) / "t.zip").namelist()
            self.assertIn("relatorio.pdf", nomes)
            self.assertIn("resumo.csv", nomes)
            self.assertTrue(any("/resumos/resumo_NFe_" in n for n in nomes))
            self.assertTrue(any(n.endswith(f"NFe_{chave(2)}.xml") for n in nomes))

    def test_relatorio_nfse(self):
        notas = [{"cnpj": CNPJ, "mes": "2026-11", "situacao": s, "numero": str(i), "emissao": "2026-11-05T10:00:00",
                  "competencia": "2026-11-01", "tomador_nome": "Cliente Ação", "tomador_doc": "11122233344",
                  "valor_servico": "99.90", "iss": "5.00", "valor_liquido": "99.90"}
                 for i, s in enumerate(["autorizada"] * 5 + ["cancelada"])]
        with tempfile.TemporaryDirectory() as d:
            pdf = relatorio.gerar_pdf(notas, Path(d) / "r.pdf", {CNPJ: "Norte"}, "2026-11", "2026-11")
            self.assertGreater(pdf.stat().st_size, 1000)


class TesteSincronizar(unittest.TestCase):
    def test_paginacao_e_espera(self):
        lotes = {0: ("138", 2, 3, [(1, "resNFe_v1.01.xsd"), (2, "resNFe_v1.01.xsd")]),
                 2: ("138", 3, 3, [(3, "procNFe_v4.00.xsd")])}
        chamadas = []

        def falso(ctx, cnpj, ult, amb=1, uf="15"):
            chamadas.append(ult)
            st, u, m, docs = lotes[ult]
            return {"cStat": st, "xMotivo": "", "ultNSU": u, "maxNSU": m,
                    "docs": [{"nsu": n, "schema": s, "xml": res_nfe(chave(n)).encode()} for n, s in docs]}

        original = nfe.consultar_dist
        nfe.consultar_dist = falso
        try:
            with tempfile.TemporaryDirectory() as d:
                pasta = Path(d)
                r = nfe.sincronizar(None, CNPJ, pasta, pausa=0, agora=lambda: 1000.0)
                self.assertEqual(r["novos"], 3)
                self.assertEqual(chamadas, [0, 2])
                self.assertTrue((pasta / "000000000000003_procNFe.xml").exists())
                # dentro da 1 hora seguinte não consulta de novo
                r2 = nfe.sincronizar(None, CNPJ, pasta, pausa=0, agora=lambda: 2000.0)
                self.assertEqual(chamadas, [0, 2])
                self.assertIn("só permite buscar", r2["aviso"])
        finally:
            nfe.consultar_dist = original

    def test_656_nao_quebra(self):
        original = nfe.consultar_dist
        nfe.consultar_dist = lambda *a, **k: {"cStat": "656", "xMotivo": "Consumo indevido", "ultNSU": 0,
                                              "maxNSU": 0, "docs": []}
        try:
            with tempfile.TemporaryDirectory() as d:
                r = nfe.sincronizar(None, CNPJ, Path(d), pausa=0)
                self.assertIn("aguardar 1 hora", r["aviso"])
        finally:
            nfe.consultar_dist = original


class TesteAssinatura(unittest.TestCase):
    def test_assinatura_confere(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.x509.oid import NameOID
        from lxml import etree

        chave_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nome = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TESTE:" + CNPJ)])
        agora = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(nome).issuer_name(nome).public_key(chave_priv.public_key())
                .serial_number(1).not_valid_before(agora).not_valid_after(agora + dt.timedelta(days=1))
                .sign(chave_priv, hashes.SHA256()))
        xml = nfe.assinar_evento(nfe._evento_ciencia(CNPJ, chave(1), 2, agora.astimezone(nfe.FUSO).replace(microsecond=0)),
                                 chave_priv, cert)
        ev = etree.fromstring(xml.encode())
        ds = "{http://www.w3.org/2000/09/xmldsig#}"
        inf = ev.find("{http://www.portalfiscal.inf.br/nfe}infEvento")
        sig = ev.find(f"{ds}Signature")
        self.assertIsNotNone(sig)
        self.assertEqual(sig.find(f"{ds}SignedInfo/{ds}Reference").get("URI"), "#" + inf.get("Id"))
        self.assertTrue(inf.get("Id").startswith("ID210210"))
        # o digest é do infEvento canonicalizado (a assinatura fica fora dele)
        digest = base64.b64encode(hashlib.sha1(etree.tostring(inf, method="c14n")).digest()).decode()
        self.assertEqual(sig.find(f"{ds}SignedInfo/{ds}Reference/{ds}DigestValue").text, digest)
        assinatura = base64.b64decode(sig.find(f"{ds}SignatureValue").text)
        si = etree.tostring(sig.find(f"{ds}SignedInfo"), method="c14n")
        chave_priv.public_key().verify(assinatura, si, padding.PKCS1v15(), hashes.SHA1())
        self.assertNotIn("\n", xml)


if __name__ == "__main__":
    unittest.main()
