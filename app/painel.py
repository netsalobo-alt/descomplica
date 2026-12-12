"""Painel: notas e valores por CNPJ, mês a mês, a partir dos pedidos prontos (tabela resumo_mensal)."""
from __future__ import annotations

from html import escape

from .db import db


# cores da Norte Telecom ajustadas para gráfico (validadas: dá para distinguir as três, inclusive com
# daltonismo). O azul-marinho do logo é escuro demais para barra: fica no cabeçalho e no cartão de total.
COR_CAT = {"NF-e": "#1d56a8", "NFS-e": "#6f9a1f", "NFCom": "#2bb0d9", "NF-e recebidas": "#1d56a8"}
ROTULO_CAT = {"NF-e": "NF-e · modelo 55", "NFS-e": "NFS-e · modelo 13", "NFCom": "NFCom · modelo 62",
              "NF-e recebidas": "NF-e recebidas"}
CURTO_CAT = {"NF-e": "NF-e 55", "NFS-e": "NFS-e 13", "NFCom": "NFCom 62", "NF-e recebidas": "NF-e recebidas"}
GRUPOS = {
    "emitidas": ("Notas emitidas", ["NF-e", "NFS-e", "NFCom"]),
    "recebidas": ("NF-e recebidas (compras)", ["NF-e recebidas"]),
}
MESES_CURTOS = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]


def moeda(centavos: int) -> str:
    s = f"{centavos / 100:,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def moeda_curta(centavos: int) -> str:
    v = centavos / 100
    for lim, suf in ((1e6, " mi"), (1e3, " mil")):
        if v >= lim:
            n = v / lim
            return "R$ " + (f"{n:.1f}".rstrip("0").rstrip(".") if n < 100 else f"{n:.0f}").replace(".", ",") + suf
    return f"R$ {v:.0f}"


def anos_com_dados() -> list[str]:
    with db() as con:
        return [r[0] for r in con.execute("SELECT DISTINCT substr(mes,1,4) FROM resumo_mensal ORDER BY 1 DESC")]


def montar(ano: str, grupo: str, empresa: str = "", mes: str = "", link=None) -> dict:
    """Totais do ano (ou de um mês) por tipo de nota, de uma empresa (CNPJ) ou de todas somadas."""
    rotulo, cats = GRUPOS[grupo]
    with db() as con:
        empresas = con.execute("SELECT id, nome, cnpj FROM empresas ORDER BY id").fetchall()
        q = ",".join("?" * len(cats))
        linhas = con.execute(
            f"SELECT * FROM resumo_mensal WHERE substr(mes,1,4) = ? AND categoria IN ({q})", (ano, *cats)).fetchall()
    nomes = {e["cnpj"]: e["nome"] for e in empresas}
    com_dados = {r["cnpj"] for r in linhas}
    lista_emp = [(c, nomes.get(c, c)) for c in [e["cnpj"] for e in empresas if e["cnpj"] in com_dados]
                 + sorted(com_dados - set(nomes))]
    if empresa not in com_dados:
        empresa = ""
    meses = [f"{ano}-{m:02d}" for m in range(1, 13)]
    cel = {}  # (mes, categoria) -> {notas, valor, canceladas}
    for r in linhas:
        if empresa and r["cnpj"] != empresa:
            continue
        c = cel.setdefault((r["mes"], r["categoria"]), {"notas": 0, "valor": 0, "canceladas": 0})
        c["notas"] += r["autorizadas"]
        c["valor"] += r["valor_centavos"]
        c["canceladas"] += r["canceladas"]
    if mes not in meses:
        mes = ""
    por_cat = {k: {"notas": 0, "valor": 0, "canceladas": 0} for k in cats}
    por_mes = {m: {"notas": 0, "valor": 0, "canceladas": 0, "tem": False} for m in meses}
    for (m, k), c in cel.items():
        for x in ("notas", "valor", "canceladas"):
            if not mes or m == mes:
                por_cat[k][x] += c[x]
            por_mes[m][x] += c[x]
        por_mes[m]["tem"] = True
    total = {x: sum(v[x] for v in por_cat.values()) for x in ("notas", "valor", "canceladas")}
    total["meses"] = sum(1 for v in por_mes.values() if v["tem"])
    # comparação com o mês anterior (só quando um mês está escolhido e os dois foram baixados)
    total["variacao"] = None
    if mes:
        i = meses.index(mes)
        ant = por_mes[meses[i - 1]] if i else None
        if ant and ant["tem"] and ant["valor"] and por_mes[mes]["tem"]:
            total["variacao"] = (por_mes[mes]["valor"] - ant["valor"]) / ant["valor"] * 100
    total["tem"] = por_mes[mes]["tem"] if mes else bool(cel)
    ultima = max((r["atualizado_em"] or "" for r in linhas), default="")
    return {"rotulo": rotulo, "cats": cats, "empresas": lista_emp, "empresa": empresa, "mes": mes,
            "periodo": f"{MESES_CURTOS[int(mes[5:]) - 1]}/{ano}" if mes else ano,
            "nome_empresa": nomes.get(empresa, "Todas as empresas") if empresa else "Todas as empresas",
            "meses": meses, "cel": cel, "por_cat": por_cat, "por_mes": por_mes, "total": total, "ultima": ultima,
            "grafico": grafico(cats, meses, cel, mes, link) if cel else ""}


def _escala(maximo: int) -> int:
    """Topo 'redondo' do eixo (1, 2, 2,5 ou 5 vezes potência de 10), em centavos."""
    if maximo <= 0:
        return 100
    p = 10 ** (len(str(int(maximo))) - 1)
    for f in (1, 2, 2.5, 5, 10):
        if maximo <= f * p:
            return int(f * p)
    return 10 * p


def _barra(x, y, w, h, r=4):
    """Barra com as pontas de cima arredondadas, apoiada na linha de base."""
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{y + h:.1f}V{y + r:.1f}Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f}"
            f"H{x + w - r:.1f}Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f}V{y + h:.1f}Z")


def grafico(cats, meses, cel, mes_sel="", link=None) -> str:
    """Barras agrupadas: por mês, uma barra por tipo de nota (cor fixa por tipo). Com um mês escolhido,
    os outros meses ficam apagados (ênfase). Clicar num mês filtra por ele (link(mes) -> url)."""
    L, T, W, H, B = 76, 16, 960, 320, 30  # margens: esquerda (eixo), topo, largura, altura, rodapé
    pw, ph = W - L - 8, H - T - B
    topo = _escala(max((c["valor"] for c in cel.values()), default=0))
    partes = [f'<svg viewBox="0 0 {W} {H}" class="grafico" role="img" '
              f'aria-label="Valor das notas autorizadas por mês e por tipo de nota">']
    for i in range(5):  # grade recessiva + rótulos do eixo
        y = T + ph - ph * i / 4
        partes.append(f'<line x1="{L}" x2="{W - 8}" y1="{y:.1f}" y2="{y:.1f}" class="{"base" if i == 0 else "grade"}"/>')
        partes.append(f'<text x="{L - 10}" y="{y + 4:.1f}" text-anchor="end" class="eixo">'
                      f'{moeda_curta(int(topo * i / 4)) if i else "0"}</text>')
    gw = pw / 12
    n = len(cats)
    bw = min(16.0, (gw - 18 - 2 * (n - 1)) / n)
    for mi, mes in enumerate(meses):
        x0 = L + gw * mi + (gw - (bw * n + 2 * (n - 1))) / 2
        apagado = bool(mes_sel) and mes != mes_sel
        tem = any((mes, c) in cel for c in cats)
        if link and tem:
            destino = link("" if mes == mes_sel else mes)
            partes.append(f'<a href="{escape(destino)}" class="mes-link{" apagado" if apagado else ""}'
                          f'{" sel" if mes == mes_sel else ""}" aria-label="Filtrar {MESES_CURTOS[mi]}/{mes[:4]}">'
                          f'<rect x="{L + gw * mi:.1f}" y="{T}" width="{gw:.1f}" height="{ph + B}" class="alvo-mes"/>')
        else:
            partes.append(f'<g class="{"apagado" if apagado else ""}">')
        partes.append(f'<text x="{L + gw * mi + gw / 2:.1f}" y="{H - 8}" text-anchor="middle" '
                      f'class="eixo{" eixo-sel" if mes == mes_sel else ""}">{MESES_CURTOS[mi]}</text>')
        for ci, cat in enumerate(cats):
            c = cel.get((mes, cat))
            if not c or c["valor"] <= 0:
                continue
            h = max(1.5, ph * c["valor"] / topo)
            x = x0 + ci * (bw + 2)
            dica = f'{CURTO_CAT[cat]} · {MESES_CURTOS[mi]}/{mes[:4]}: {moeda(c["valor"])} em {c["notas"]:,} nota(s)'.replace(",", ".")
            partes.append(f'<g class="marca"><title>{escape(dica)}</title>'
                          f'<rect x="{x - 1:.1f}" y="{T}" width="{bw + 2:.1f}" height="{ph}" class="alvo"/>'
                          f'<path d="{_barra(x, T + ph - h, bw, h)}" fill="{COR_CAT[cat]}"/></g>')
        partes.append("</a>" if link and tem else "</g>")
    partes.append("</svg>")
    return "".join(partes)
