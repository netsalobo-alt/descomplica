"""Painel: notas e valores por CNPJ, mês a mês, a partir dos pedidos prontos (tabela resumo_mensal)."""
from __future__ import annotations

from html import escape

from .db import db

# paleta categórica validada (ordem fixa: a cor acompanha a empresa, nunca a posição no gráfico)
CORES = ["#257de0", "#f47230", "#00b894"]
GRUPOS = {
    "emitidas": ("Notas emitidas", ["NFS-e", "NF-e", "NFCom"]),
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


def montar(ano: str, grupo: str) -> dict:
    rotulo, cats = GRUPOS[grupo]
    with db() as con:
        empresas = con.execute("SELECT id, nome, cnpj FROM empresas ORDER BY id").fetchall()
        q = ",".join("?" * len(cats))
        linhas = con.execute(
            f"SELECT r.*, p.concluido_em FROM resumo_mensal r LEFT JOIN pedidos p ON p.id = r.pedido_id "
            f"WHERE substr(r.mes,1,4) = ? AND r.categoria IN ({q})", (ano, *cats)).fetchall()
    cor = {e["cnpj"]: CORES[i % len(CORES)] for i, e in enumerate(empresas)}
    nomes = {e["cnpj"]: e["nome"] for e in empresas}
    com_dados = {r["cnpj"] for r in linhas}
    ordem = [e["cnpj"] for e in empresas if e["cnpj"] in com_dados] + sorted(com_dados - set(nomes))
    meses = [f"{ano}-{m:02d}" for m in range(1, 13)]
    cel = {}  # (cnpj, mes) -> {notas, valor, canceladas, por_cat}
    for r in linhas:
        c = cel.setdefault((r["cnpj"], r["mes"]), {"notas": 0, "valor": 0, "canceladas": 0, "por_cat": {}})
        c["notas"] += r["autorizadas"]
        c["valor"] += r["valor_centavos"]
        c["canceladas"] += r["canceladas"]
        c["por_cat"][r["categoria"]] = (r["autorizadas"], r["valor_centavos"])
    tot = {}
    for cnpj in ordem:
        t = {"notas": 0, "valor": 0, "canceladas": 0, "meses": 0, "por_cat": {k: [0, 0] for k in cats}}
        for m in meses:
            c = cel.get((cnpj, m))
            if c:
                t["meses"] += 1
                for k in ("notas", "valor", "canceladas"):
                    t[k] += c[k]
                for k, (n, v) in c["por_cat"].items():
                    t["por_cat"][k][0] += n
                    t["por_cat"][k][1] += v
        tot[cnpj] = t
    ultima = max((r["atualizado_em"] or "" for r in linhas), default="")
    return {"rotulo": rotulo, "cats": cats, "empresas": ordem, "nomes": nomes, "cor": cor, "meses": meses,
            "cel": cel, "tot": tot, "ultima": ultima,
            "grafico": grafico(ordem, meses, cel, cor, nomes) if ordem else ""}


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


def grafico(empresas, meses, cel, cor, nomes) -> str:
    L, T, W, H, B = 72, 12, 960, 300, 28  # margens: esquerda (eixo), topo, largura, altura, rodapé
    pw, ph = W - L - 8, H - T - B
    topo = _escala(max((c["valor"] for c in cel.values()), default=0))
    partes = [f'<svg viewBox="0 0 {W} {H}" class="grafico" role="img" '
              f'aria-label="Valor das notas autorizadas por mês e por empresa">']
    for i in range(5):  # grade recessiva + rótulos do eixo
        v = topo * i / 4
        y = T + ph - ph * i / 4
        partes.append(f'<line x1="{L}" x2="{W - 8}" y1="{y:.1f}" y2="{y:.1f}" class="{"base" if i == 0 else "grade"}"/>')
        partes.append(f'<text x="{L - 8}" y="{y + 4:.1f}" text-anchor="end" class="eixo">{moeda_curta(int(v))}</text>')
    gw = pw / 12
    n = max(1, len(empresas))
    bw = min(28.0, (gw - 16 - 2 * (n - 1)) / n)
    for mi, mes in enumerate(meses):
        x0 = L + gw * mi + (gw - (bw * n + 2 * (n - 1))) / 2
        partes.append(f'<text x="{L + gw * mi + gw / 2:.1f}" y="{H - 8}" text-anchor="middle" class="eixo">'
                      f'{MESES_CURTOS[int(mes[5:]) - 1]}</text>')
        for ei, cnpj in enumerate(empresas):
            c = cel.get((cnpj, mes))
            if not c or c["valor"] <= 0:
                continue
            h = max(1.0, ph * c["valor"] / topo)
            x = x0 + ei * (bw + 2)
            dica = f'{escape(nomes.get(cnpj, cnpj))} · {MESES_CURTOS[int(mes[5:]) - 1]}/{mes[:4]}: {moeda(c["valor"])} em {c["notas"]} nota(s)'
            partes.append(f'<g class="marca"><title>{dica}</title>'
                          f'<rect x="{x - 1:.1f}" y="{T}" width="{bw + 2:.1f}" height="{ph}" class="alvo"/>'
                          f'<path d="{_barra(x, T + ph - h, bw, h)}" fill="{cor.get(cnpj, CORES[0])}"/></g>')
    partes.append("</svg>")
    return "".join(partes)
