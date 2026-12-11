"""Relatório em PDF das NFS-e de um pedido (lista das notas + totais por empresa)."""
import datetime as dt
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fpdf import FPDF

LOGO = Path(__file__).parent / "static" / "logo-padrao.png"

NAVY = (0, 41, 70)
NAVY_CLARO = (0, 55, 90)
VERDE = (135, 177, 55)
CINZA = (86, 103, 122)
LINHA = (230, 231, 232)
ZEBRA = (244, 245, 246)
VERMELHO = (179, 38, 30)

MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
         "agosto", "setembro", "outubro", "novembro", "dezembro"]

SITUACAO = {"autorizada": "Autorizada", "cancelada": "Cancelada", "denegada": "Denegada"}


def _txt(s) -> str:
    """As fontes padrão do PDF só têm Latin-1: troca o que não couber."""
    s = str(s or "").replace("—", "-").replace("–", "-").replace("’", "'")
    return s.encode("latin-1", "replace").decode("latin-1")


def _dec(v) -> Decimal:
    try:
        return Decimal(str(v).strip() or "0")
    except InvalidOperation:
        return Decimal(0)


def moeda(v: Decimal) -> str:
    s = f"{v:,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def data_br(iso: str) -> str:
    iso = (iso or "")[:10]
    try:
        return dt.date.fromisoformat(iso).strftime("%d/%m/%Y")
    except ValueError:
        return iso


def competencia_br(iso: str) -> str:
    iso = (iso or "")[:7]
    return f"{iso[5:7]}/{iso[:4]}" if len(iso) == 7 else iso


def mes_extenso(aaaamm: str) -> str:
    try:
        a, m = aaaamm.split("-")
        return f"{MESES[int(m) - 1]} de {a}"
    except (ValueError, IndexError):
        return aaaamm


def documento(doc: str) -> str:
    d = "".join(c for c in (doc or "") if c.isdigit())
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    if len(d) == 11:
        return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
    return d


def periodo_br(de: str, ate: str) -> str:
    return mes_extenso(de) if de == ate else f"{mes_extenso(de)} a {mes_extenso(ate)}"


class _PDF(FPDF):
    def __init__(self, titulo, subtitulo, colunas):
        super().__init__(orientation="L", unit="mm", format="A4")
        self.titulo, self.subtitulo, self.colunas = titulo, subtitulo, colunas
        self.gerado = dt.datetime.now().strftime("%d/%m/%Y %H:%M")
        self.set_auto_page_break(True, margin=16)
        self.set_margins(10, 10, 10)
        self.alias_nb_pages()

    def header(self):
        if LOGO.exists():
            self.image(str(LOGO), x=10, y=8, h=14)
        self.set_xy(40, 9)
        self.set_font("Helvetica", "B", 15)
        self.set_text_color(*NAVY)
        self.cell(0, 7, _txt(self.titulo), new_x="LMARGIN", new_y="NEXT")
        self.set_x(40)
        self.set_font("Helvetica", "", 10)
        self.set_text_color(*CINZA)
        self.cell(0, 6, _txt(self.subtitulo))
        self.set_draw_color(*VERDE)
        self.set_line_width(0.8)
        self.line(10, 25, 287, 25)
        self.set_y(29)

    def footer(self):
        self.set_y(-11)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(*CINZA)
        self.cell(0, 5, _txt(f"Descomplica · Norte Telecom · gerado em {self.gerado}"), align="L")
        self.set_x(10)
        self.cell(0, 5, _txt(f"Página {self.page_no()}/{{nb}}"), align="R")

    def cabecalho_tabela(self):
        self.set_font("Helvetica", "B", 8)
        self.set_fill_color(*NAVY_CLARO)
        self.set_text_color(255, 255, 255)
        for titulo, larg, alin, _ in self.colunas:
            self.cell(larg, 7, _txt(titulo), border=0, align=alin, fill=True)
        self.ln()


def _situacao(n):
    return SITUACAO.get(n["situacao"], n["situacao"].capitalize())


# Cada layout: título, colunas da lista (título, largura mm, alinhamento, função) — A4 paisagem
# tem 277 mm úteis — e os totais em reais (rótulo, campo), somados só nas autorizadas.
LAYOUTS = {
    "nfse": {
        "titulo": "Relatório de NFS-e emitidas",
        "colunas": [
            ("Nº", 18, "L", lambda n: n.get("numero", "")),
            ("Emissão", 20, "L", lambda n: data_br(n.get("emissao"))),
            ("Compet.", 20, "L", lambda n: competencia_br(n.get("competencia"))),
            ("Tomador", 87, "L", lambda n: n.get("tomador_nome", "")),
            ("CPF/CNPJ", 34, "L", lambda n: documento(n.get("tomador_doc"))),
            ("Valor serviço", 27, "R", lambda n: moeda(_dec(n.get("valor_servico")))),
            ("ISS", 22, "R", lambda n: moeda(_dec(n.get("iss")))),
            ("Valor líquido", 27, "R", lambda n: moeda(_dec(n.get("valor_liquido")))),
            ("Situação", 22, "L", _situacao)],
        "totais": [("Valor dos serviços", "valor_servico"), ("ISS", "iss"), ("Valor líquido", "valor_liquido")],
        "nota": "Os totais em reais consideram só as notas autorizadas.",
    },
    "nfe": {
        "titulo": "Relatório de NF-e recebidas",
        "colunas": [
            ("Nº", 20, "L", lambda n: n.get("numero", "")),
            ("Série", 12, "L", lambda n: n.get("serie", "")),
            ("Emissão", 20, "L", lambda n: data_br(n.get("emissao"))),
            ("Emitente (fornecedor)", 92, "L", lambda n: n.get("emitente_nome", "")),
            ("CNPJ/CPF", 34, "L", lambda n: documento(n.get("emitente_doc"))),
            ("Valor da nota", 30, "R", lambda n: moeda(_dec(n.get("valor")))),
            ("  XML", 47, "L", lambda n: "  completo" if n.get("completo") else
             ("  resumo (ciência enviada)" if n.get("ciencia") else "  resumo")),
            ("Situação", 22, "L", _situacao)],
        "totais": [("Valor das notas", "valor")],
        "nota": "O total em reais considera só as notas autorizadas. \"Resumo\": a SEFAZ ainda não liberou "
                "o XML completo (é liberado depois da ciência da operação).",
    },
    "emitidas": {
        "titulo": "Relatório de NF-e e NFCom emitidas",
        "colunas": [
            ("Modelo", 18, "L", lambda n: {"55": "NF-e", "62": "NFCom"}.get(n.get("modelo"), n.get("modelo", ""))),
            ("Nº", 20, "L", lambda n: n.get("numero", "")),
            ("Série", 12, "L", lambda n: n.get("serie", "")),
            ("Emissão", 20, "L", lambda n: data_br(n.get("emissao"))),
            ("Destinatário", 119, "L", lambda n: n.get("dest_nome", "")),
            ("CPF/CNPJ", 34, "L", lambda n: documento(n.get("dest_doc"))),
            ("Valor da nota", 30, "R", lambda n: moeda(_dec(n.get("valor")))),
            ("Situação", 24, "L", _situacao)],
        "totais": [("Valor das notas", "valor")],
        "nota": "XMLs tirados do IXC Provedor (sistema emissor). O total em reais considera só as notas autorizadas.",
    },
}


def _totais(notas, layout):
    aut = [n for n in notas if n["situacao"] == "autorizada"]
    return {"qtd": len(notas), "aut": len(aut), "can": len(notas) - len(aut),
            "reais": [(rot, sum((_dec(n.get(campo)) for n in aut), Decimal(0))) for rot, campo in layout["totais"]]}


def gerar_pdf(notas, destino: Path, nomes_empresas: dict, de: str, ate: str, por: str = "emissao", tipo: str = "nfse"):
    """Gera o relatório e grava em `destino`. As canceladas aparecem, mas não entram nos totais."""
    lay = LAYOUTS[tipo]
    colunas = lay["colunas"]
    destino.parent.mkdir(parents=True, exist_ok=True)
    criterio = "data de competência" if por == "competencia" else "data de emissão"
    pdf = _PDF(lay["titulo"], f"Período: {periodo_br(de, ate)} (por {criterio})", colunas)
    pdf.add_page()

    por_empresa = defaultdict(list)
    for n in notas:
        por_empresa[n["cnpj"]].append(n)
    empresas = sorted(por_empresa, key=lambda c: (nomes_empresas.get(c, ""), c))

    # ---- resumo geral
    t = _totais(notas, lay)
    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(*NAVY)
    pdf.cell(0, 7, "Resumo", new_x="LMARGIN", new_y="NEXT")
    caixas = [("Notas", str(t["qtd"])), ("Autorizadas", str(t["aut"])), ("Canceladas", str(t["can"]))]
    caixas += [(rot, moeda(v)) for rot, v in t["reais"]]
    if tipo == "nfe":
        caixas.append(("Só com resumo", str(sum(1 for n in notas if not n.get("completo")))))
    larg = 277 / len(caixas)
    y = pdf.get_y()
    for i, (rot, val) in enumerate(caixas):
        x = 10 + i * larg
        pdf.set_fill_color(*ZEBRA)
        pdf.rect(x + 1, y, larg - 2, 16, style="F")
        pdf.set_xy(x + 4, y + 2)
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(*CINZA)
        pdf.cell(larg - 8, 4, _txt(rot))
        pdf.set_xy(x + 4, y + 7)
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_text_color(*(VERMELHO if rot == "Canceladas" and t["can"] else NAVY))
        pdf.cell(larg - 8, 7, _txt(val))
    pdf.set_y(y + 19)
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*CINZA)
    pdf.multi_cell(0, 4, _txt(lay["nota"]), new_x="LMARGIN", new_y="NEXT")

    # ---- resumo por empresa (quando há mais de uma)
    if len(empresas) > 1:
        pdf.ln(2)
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_fill_color(*NAVY_CLARO)
        pdf.set_text_color(255, 255, 255)
        larg_reais = 100 / len(lay["totais"])
        cols = [("Empresa", 97, "L"), ("CNPJ", 36, "L"), ("Autorizadas", 22, "R"), ("Canceladas", 22, "R")]
        cols += [(rot, larg_reais, "R") for rot, _ in lay["totais"]]
        for tit, lg, al in cols:
            pdf.cell(lg, 7, _txt(tit), align=al, fill=True)
        pdf.ln()
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(*NAVY)
        for i, c in enumerate(empresas):
            te = _totais(por_empresa[c], lay)
            pdf.set_fill_color(*(ZEBRA if i % 2 else (255, 255, 255)))
            vals = [nomes_empresas.get(c, ""), documento(c), str(te["aut"]), str(te["can"])]
            vals += [moeda(v) for _, v in te["reais"]]
            for (tit, lg, al), v in zip(cols, vals):
                pdf.cell(lg, 6, _txt(v)[:60], align=al, fill=True)
            pdf.ln()

    # ---- notas, empresa por empresa e mês a mês
    for c in empresas:
        lista = sorted(por_empresa[c], key=lambda n: (n.get("mes", ""), n.get("emissao", ""), n.get("numero", "")))
        meses = defaultdict(list)
        for n in lista:
            meses[n.get("mes", "")].append(n)
        for mes in sorted(meses):
            itens = meses[mes]
            if pdf.get_y() > 170:
                pdf.add_page()
            pdf.ln(4)
            pdf.set_font("Helvetica", "B", 11)
            pdf.set_text_color(*NAVY)
            pdf.cell(0, 6, _txt(f"{nomes_empresas.get(c, '')} · {documento(c)} · {mes_extenso(mes)}"),
                     new_x="LMARGIN", new_y="NEXT")
            pdf.cabecalho_tabela()
            pdf.set_font("Helvetica", "", 8)
            for i, n in enumerate(itens):
                if pdf.will_page_break(6):
                    pdf.add_page()
                    pdf.cabecalho_tabela()
                    pdf.set_font("Helvetica", "", 8)
                anulada = n["situacao"] != "autorizada"
                pdf.set_fill_color(*(ZEBRA if i % 2 else (255, 255, 255)))
                pdf.set_text_color(*(CINZA if anulada else NAVY))
                for tit, lg, al, func in colunas:
                    texto = _txt(func(n))
                    while texto and pdf.get_string_width(texto) > lg - 2:
                        texto = texto[:-1]
                    if tit == "Situação" and anulada:
                        pdf.set_text_color(*VERMELHO)
                    pdf.cell(lg, 6, texto, align=al, fill=True)
                pdf.ln()
            tm = _totais(itens, lay)
            pdf.set_draw_color(*LINHA)
            pdf.set_line_width(0.3)
            pdf.line(10, pdf.get_y(), 287, pdf.get_y())
            pdf.set_font("Helvetica", "B", 8)
            pdf.set_text_color(*NAVY)
            # cada total fica embaixo da sua coluna
            titulos_reais = {rot: v for rot, v in tm["reais"]}
            rotulo = f"Total do mês: {tm['aut']} autorizada(s), {tm['can']} cancelada(s)"
            # o rótulo ocupa as colunas antes da primeira coluna de valor; cada total fica sob a sua
            x, escrito = 10, False
            alvo = {"Valor serviço": "Valor dos serviços", "ISS": "ISS", "Valor líquido": "Valor líquido",
                    "Valor da nota": "Valor das notas"}
            for tit, lg, al, func in colunas:
                if tit in alvo:
                    if not escrito:
                        pdf.set_x(10)
                        pdf.cell(x - 10, 7, _txt(rotulo))
                        escrito = True
                    pdf.cell(lg, 7, moeda(titulos_reais[alvo[tit]]), align="R")
                x += lg
            pdf.ln()

    pdf.output(str(destino))
    return destino
