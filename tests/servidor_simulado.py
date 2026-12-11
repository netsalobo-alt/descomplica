"""Sobe o Descomplica com o ADN simulado (para testes locais e de tela)."""
import base64, gzip, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SECRET_KEY", "teste-" + "x" * 40)
os.environ.setdefault("DATA_DIR", "/tmp/descomplica-teste")
os.environ.setdefault("ADMIN_SENHA", "admin12345")
from app import adn

NS = 'xmlns="http://www.sped.fazenda.gov.br/nfse"'
CNPJ = os.environ.get("CNPJ_TESTE", "12345678000190")

def nf(ch, num, emit, dh):
    return (f'<NFSe {NS}><infNFSe Id="NFS{ch}"><xLocEmi>Parauapebas</xLocEmi><nNFSe>{num}</nNFSe>'
            f'<emit><CNPJ>{emit}</CNPJ></emit><valores><vLiq>99.90</vLiq></valores><DPS><infDPS>'
            f'<dhEmi>{dh}</dhEmi><dCompet>{dh[:10]}</dCompet><toma><CPF>11122233344</CPF><xNome>Cliente {num}</xNome></toma>'
            f'<valores><vServPrest><vServ>99.90</vServ></vServPrest></valores></infDPS></DPS></infNFSe></NFSe>')

DOCS = [(i, "NFSE", nf(str(i), str(100 + i), CNPJ, f"2026-11-{(i % 28) + 1:02d}T10:00:00-03:00")) for i in range(1, 121)]
DOCS.append((121, "EVENTO", f'<evento {NS}><infEvento><pedRegEvento><infPedReg><chNFSe>5</chNFSe><e101101/></infPedReg></pedRegEvento></infEvento></evento>'))

def falso(ctx, base, nsu, cnpj, tentativas=5):
    time.sleep(0.6)
    lote = [{"NSU": d[0], "TipoDocumento": d[1], "ArquivoXml": base64.b64encode(gzip.compress(d[2].encode())).decode()}
            for d in DOCS if d[0] > nsu][:50]
    return {"StatusProcessamento": "DOCUMENTOS_LOCALIZADOS" if lote else "NENHUM_DOCUMENTO_LOCALIZADO", "LoteDFe": lote}

adn.consultar_lote = falso

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=8765)
