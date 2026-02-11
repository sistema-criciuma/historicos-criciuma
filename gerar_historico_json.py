# gerar_historico_json_corrigido.py
#
# Objetivo:
# - Gerar PDF de histórico escolar a partir de um JSON (mesma estrutura do teu fluxo)
# - Ser tolerante a JSONs "enxutos" vindos do banco (sem ativo, sem ref_sequencial, sem grade_id etc.)
#
# Principais correções/robustez:
# 1) historico_escolar: se "ativo" não existe, considera como ativo (não descarta tudo)
# 2) disciplinas: se NÃO existir "ref_sequencial", tenta inferir "blocos" pela repetição de disciplina
#    e mapeia os blocos às etapas existentes; se ainda assim não der, preenche sem quebrar
# 3) campos ausentes viram "-" sem explodir
#
# Uso CLI (opcional):
#   python gerar_historico_json_corrigido.py --in aluno.json --out historico.pdf
#
# No Streamlit, você continua chamando:
#   pack = build_pack(hist_json)
#   generate_pdf(pack, emitted_dt, out_path, logo_path=LOGO_PATH)

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    Image,
    KeepInFrame,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

HEADER_TITLES = [
    "PREFEITURA MUNICIPAL DE CRICIÚMA",
    "SECRETARIA MUNICIPAL DE EDUCAÇÃO",
]
HEADER_LINES = [
    "ENDEREÇO: RUA PALESTINA, 120",
    "BAIRRO: PINHEIRINHO",
    "CIDADE: CRICIÚMA - SC",
    "CEP: 88803-170",
    "TELEFONE 48 3431-0100",
    "EMAIL: sistema@edu.criciuma.sc.gov.br",
]

HIST_TITLE = "HISTÓRICO ESCOLAR"
TABLE_FONT = 7.6

RESULTADO_MAP = {
    "1": "Aprov",
    "2": "Reprov",
    "3": "Curs",
    "4": "Transf",
    "5": "Reclas",
    "6": "DeixFreq",
    "12": "AprDep",
    "13": "AprCons",
    "14": "RepFaltas",
}

ETAPAS = list(range(1, 10))


def _xml_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def normalize_intlike(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if s == "" or s.lower() in ("nan", "none", "null"):
        return ""
    if re.fullmatch(r"\d+\.0", s):
        return s[:-2]
    if "e" in s.lower():
        try:
            return str(int(float(s)))
        except Exception:
            pass
    digits = re.sub(r"\D", "", s)
    return digits if digits else s


def to_int(value: Any) -> Optional[int]:
    s = normalize_intlike(value)
    if not s:
        return None
    try:
        return int(s)
    except Exception:
        return None


def fmt_date_br(s: Any) -> str:
    if s is None:
        return ""
    s = str(s).strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return ""
    if " " in s:
        s = s.split(" ", 1)[0].strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        y, m, d = s.split("-")
        return f"{d}/{m}/{y}"
    if len(s) == 10 and s[2] == "/" and s[5] == "/":
        return s
    return s


def _to_float_maybe(s: Any) -> Optional[float]:
    if s is None:
        return None
    t = str(s).strip()
    if not t or t.lower() in ("nan", "none", "null", "-"):
        return None
    t = t.replace("%", "").strip()
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".")
    else:
        t = t.replace(",", ".")
    try:
        return float(t)
    except Exception:
        return None


def dash_if_empty_or_zero(value: Any) -> str:
    if value is None:
        return "-"
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return "-"
    v = _to_float_maybe(s)
    if v is not None and abs(v) < 1e-12:
        return "-"
    if normalize_intlike(s) == "0":
        return "-"
    return s


def fmt_pct_nonzero(value: Any) -> str:
    if value is None:
        return "-"
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return "-"
    v = _to_float_maybe(s)
    if v is None:
        return dash_if_empty_or_zero(s)
    if abs(v) < 1e-12:
        return "-"
    if abs(v - round(v)) < 1e-9:
        return f"{int(round(v))}%"
    return f"{v:.1f}%".replace(".", ",")


def fmt_nota(value: Any) -> str:
    if value is None:
        return "-"
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return "-"
    if re.fullmatch(r"[A-Za-zÀ-ÿ\.]{1,30}", s):
        x = s.upper()
        if x.startswith("DESC"):
            return "DESC."
        return x
    try:
        v = float(s.replace(",", "."))
        return f"{v:.1f}".replace(".", ",")
    except Exception:
        return s


def map_resultado(raw: Any) -> str:
    s = normalize_intlike(raw)
    if s in RESULTADO_MAP:
        return RESULTADO_MAP[s]
    if raw is None:
        return "-"
    t = str(raw).strip()
    return t if t else "-"


def grade_idx_from_nm_serie(nm_serie: Any) -> Optional[int]:
    if nm_serie is None:
        return None
    s = str(nm_serie).strip()
    # pega 1..9 quando aparece "solto" no texto (ex.: "8º Ano PROEJA", "3º Ano", "1")
    m = re.search(r"(?<!\d)([1-9])\s*(?:º|°|ª|a)?(?!\d)", s)
    if not m:
        return None
    try:
        v = int(m.group(1))
        return v if 1 <= v <= 9 else None
    except Exception:
        return None


def infer_grade_id(nm_serie: str, fallback: str) -> str:
    s = (nm_serie or "").upper()
    if "EJA" in s:
        return "3"
    if "SÉRIE" in s or "SERIE" in s:
        return "1"
    if "ANO" in s:
        return "2"
    return fallback


def get_grade_id(row: Dict[str, Any]) -> str:
    gid = normalize_intlike(row.get("grade_id"))
    return gid if gid in ("1", "2", "3") else ""


def label_etapa(etapa: int, grade_id: str, nm_serie: Optional[str] = None) -> str:
    if grade_id == "3":
        if nm_serie and str(nm_serie).strip():
            return str(nm_serie).strip()
        return f"EJA {etapa}"
    if grade_id == "1":
        return f"{etapa}ª SÉRIE"
    if grade_id == "2":
        return f"{etapa}º ANO"
    return f"{etapa}º"


def parse_data_cadastro(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("T", " ")
    fmts = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ]
    for f in fmts:
        try:
            return datetime.strptime(s, f)
        except Exception:
            pass
    return None


@dataclass
class Pack:
    aluno: Dict[str, str]
    per_etapa: Dict[int, Dict[str, Any]]
    etapa_labels: Dict[int, str]
    notas: Dict[str, Dict[int, str]]     # disciplina -> {etapa: nota}
    disc_order: List[str]
    resumo: Dict[int, Dict[str, str]]
    trajetoria: List[Dict[str, str]]
    observacoes: List[str]


def parse_aluno(data: Dict[str, Any]) -> Dict[str, str]:
    a = data.get("aluno", {}) or {}
    if not isinstance(a, dict):
        a = {}

    def g(*keys: str) -> Any:
        for k in keys:
            if k in a:
                return a.get(k)
        return None

    nome = (g("Nome", "nome") or "").strip()
    cod_aluno = g("Codigo aluno", "Código aluno", "cod_aluno", "codigo_aluno", "codAluno")
    inep = g("INEP", "inep", "cod_inep")
    cidade = (g("Cidade", "cidade") or "").strip()
    uf = (g("UF", "uf") or "").strip()
    nasc = g("Data de nascimento", "data_nascimento", "dat_nascimento", "nascimento")
    pai = g("Pai", "pai", "nome_pai")
    mae = g("Mãe", "Mae", "mãe", "mae", "nome_mae")

    naturalidade = ""
    if cidade and uf:
        naturalidade = f"{cidade}/{uf}"
    elif cidade:
        naturalidade = cidade

    return {
        "nome": nome,
        "cod_aluno": normalize_intlike(cod_aluno),
        "inep": normalize_intlike(inep),
        "naturalidade": naturalidade,
        "nascimento": fmt_date_br(nasc),
        "pai": ("" if pai is None else str(pai).strip()),
        "mae": ("" if mae is None else str(mae).strip()),
    }


def _is_ativo(row: Dict[str, Any]) -> bool:
    # se não existir "ativo", considera como ativo
    if "ativo" not in row:
        return True
    v = normalize_intlike(row.get("ativo"))
    if v == "":
        return True
    return v == "1"


def choose_best_per_etapa(hist: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    active_rows: List[Tuple[int, Dict[str, Any]]] = []
    for pos, row in enumerate(hist):
        if isinstance(row, dict) and _is_ativo(row):
            active_rows.append((pos, row))

    buckets: Dict[int, List[Tuple[int, Dict[str, Any]]]] = {}
    for pos, row in active_rows:
        etapa = grade_idx_from_nm_serie(row.get("nm_serie"))
        if etapa is None:
            continue
        buckets.setdefault(etapa, []).append((pos, row))

    chosen: Dict[int, Dict[str, Any]] = {}
    for etapa, rows in buckets.items():
        best_key = None  # (dt_has, dt, pos)
        best_row = None
        for pos, r in rows:
            dt = parse_data_cadastro(r.get("data_cadastro"))
            dt_has = 1 if dt is not None else 0
            key = (dt_has, dt or datetime.min, pos)
            if best_key is None or key > best_key:
                best_key = key
                best_row = r
        if best_row is not None:
            chosen[etapa] = best_row

    return chosen


def build_labels(per_etapa: Dict[int, Dict[str, Any]]) -> Dict[int, str]:
    def infer_grade_id_for(etapa: int) -> str:
        if etapa in per_etapa:
            row = per_etapa[etapa]
            nm = str(row.get("nm_serie") or "").strip()
            gid = get_grade_id(row) or "2"
            return infer_grade_id(nm, gid)

        keys = sorted(per_etapa.keys())
        if not keys:
            return "2"

        # pega a etapa mais próxima para inferir tipo (ano/série/eja)
        nearest = min(keys, key=lambda k: abs(k - etapa))
        row = per_etapa[nearest]
        nm = str(row.get("nm_serie") or "").strip()
        gid = get_grade_id(row) or "2"
        return infer_grade_id(nm, gid)

    labels: Dict[int, str] = {}
    for e in ETAPAS:
        if e in per_etapa:
            row = per_etapa[e]
            nm = str(row.get("nm_serie") or "").strip()
            gid = get_grade_id(row) or infer_grade_id_for(e)
            gid = infer_grade_id(nm, gid)
            labels[e] = label_etapa(e, gid, nm_serie=nm)
        else:
            gid = infer_grade_id_for(e)
            labels[e] = label_etapa(e, gid, nm_serie=None)
    return labels


def collect_observacoes(per_etapa: Dict[int, Dict[str, Any]]) -> List[str]:
    seen = set()
    out: List[str] = []
    for e in sorted(per_etapa.keys()):
        row = per_etapa[e]
        obs = row.get("observacao") or row.get("observação") or ""
        obs = str(obs).strip()
        if not obs:
            continue
        obs = re.sub(r"^\s*obs\.?\s*:\s*", "", obs, flags=re.IGNORECASE).strip()
        if not obs:
            continue
        if obs not in seen:
            seen.add(obs)
            out.append(obs)
    return out


def build_resumo(per_etapa: Dict[int, Dict[str, Any]]) -> Dict[int, Dict[str, str]]:
    resumo: Dict[int, Dict[str, str]] = {}
    for e in ETAPAS:
        row = per_etapa.get(e)
        if not row:
            resumo[e] = {"carga": "-", "dias": "-", "freq": "-", "resultado": "-"}
            continue
        resumo[e] = {
            "carga": dash_if_empty_or_zero(row.get("carga_horaria")),
            "dias": dash_if_empty_or_zero(row.get("dias_letivos")),
            "freq": fmt_pct_nonzero(row.get("frequencia")),
            "resultado": map_resultado(row.get("aprovado")),
        }
    return resumo


def build_trajetoria(per_etapa: Dict[int, Dict[str, Any]]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for e in sorted(per_etapa.keys()):
        row = per_etapa[e]
        out.append({
            "etapa": str(row.get("nm_serie") or "").strip(),
            "ano": str(row.get("ano") or "").strip(),
            "escola": str(row.get("escola") or "").strip(),
            "municipio": str(row.get("escola_cidade") or "").strip().upper(),
            "uf": str(row.get("escola_uf") or "").strip(),
        })
    return out


def _sorted_ref_keys(ref_keys: List[str]) -> List[str]:
    def keyfun(x: str):
        xi = to_int(x)
        return (0, xi) if xi is not None else (1, x)
    return sorted(ref_keys, key=keyfun)


def group_has_any_nota(items: List[Dict[str, Any]]) -> bool:
    for r in items:
        n = r.get("nota")
        if n is None:
            continue
        if str(n).strip() != "":
            return True
    return False


def build_notas_por_ref_sequencial(
    etapas_existentes: List[int],
    disciplinas: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[int, str]], List[str]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for d in disciplinas:
        if not isinstance(d, dict):
            continue
        ref = normalize_intlike(d.get("ref_sequencial"))
        if not ref:
            continue
        groups.setdefault(ref, []).append(d)

    groups = {ref: items for ref, items in groups.items() if group_has_any_nota(items)}
    ref_keys = _sorted_ref_keys(list(groups.keys()))
    if not etapas_existentes or not ref_keys:
        return {}, []

    n = min(len(etapas_existentes), len(ref_keys))
    mapping = {ref_keys[i]: etapas_existentes[i] for i in range(n)}

    notas: Dict[str, Dict[int, str]] = {}
    disc_rank: Dict[str, int] = {}

    for ref, items in groups.items():
        if ref not in mapping:
            continue
        etapa = mapping[ref]

        def item_key(r: Dict[str, Any]):
            return (to_int(r.get("sequencial")) or 10**9, str(r.get("nm_disciplina") or ""))

        items_sorted = sorted(items, key=item_key)

        last_by_disc: Dict[str, str] = {}
        last_rank: Dict[str, int] = {}

        for r in items_sorted:
            disc = str(r.get("nm_disciplina") or "").strip().upper()
            if not disc:
                continue
            val = fmt_nota(r.get("nota"))
            last_by_disc[disc] = val
            seq_i = to_int(r.get("sequencial"))
            if seq_i is not None:
                last_rank[disc] = seq_i

        for disc, val in last_by_disc.items():
            notas.setdefault(disc, {})[etapa] = val
            if disc in last_rank:
                disc_rank[disc] = min(disc_rank.get(disc, last_rank[disc]), last_rank[disc])
            else:
                disc_rank.setdefault(disc, 9999)

    disc_order = sorted(notas.keys(), key=lambda d: (disc_rank.get(d, 9999), d))
    return notas, disc_order


def build_notas_por_blocos_inferidos(
    etapas_existentes: List[int],
    disciplinas: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[int, str]], List[str]]:
    # Heurística: cria "blocos" quando uma disciplina se repete dentro do bloco atual.
    # Cada bloco tenta representar um período/etapa.
    if not etapas_existentes:
        return {}, []

    chunks: List[Dict[str, str]] = []
    current: Dict[str, str] = {}

    def flush():
        nonlocal current
        if current:
            chunks.append(current)
            current = {}

    for d in disciplinas:
        if not isinstance(d, dict):
            continue
        disc = str(d.get("nm_disciplina") or "").strip().upper()
        if not disc:
            continue
        val = fmt_nota(d.get("nota"))

        if disc in current:
            flush()
        current[disc] = val

    flush()

    if not chunks:
        return {}, []

    # mapeia os primeiros blocos para as etapas existentes (em ordem)
    n = min(len(chunks), len(etapas_existentes))
    mapping: List[Tuple[int, Dict[str, str]]] = [(etapas_existentes[i], chunks[i]) for i in range(n)]

    notas: Dict[str, Dict[int, str]] = {}
    disc_order: List[str] = []
    seen = set()

    for etapa, chunk in mapping:
        for disc, val in chunk.items():
            notas.setdefault(disc, {})[etapa] = val
            if disc not in seen:
                seen.add(disc)
                disc_order.append(disc)

    # se alguma disciplina apareceu depois mas não entrou na ordem, adiciona no fim
    for disc in sorted(notas.keys()):
        if disc not in seen:
            disc_order.append(disc)

    return notas, disc_order


def build_notas_por_ordem(
    etapas_existentes: List[int],
    disciplinas: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[int, str]], List[str]]:
    # 1) tenta via ref_sequencial (estrutura "completa")
    has_ref = False
    for d in disciplinas:
        if isinstance(d, dict) and normalize_intlike(d.get("ref_sequencial")):
            has_ref = True
            break

    if has_ref:
        notas, order = build_notas_por_ref_sequencial(etapas_existentes, disciplinas)
        if notas:
            return notas, order

    # 2) fallback: inferir blocos por repetição
    notas, order = build_notas_por_blocos_inferidos(etapas_existentes, disciplinas)
    if notas:
        return notas, order

    # 3) último fallback: usa "último valor" por disciplina e joga na última etapa existente
    last_by_disc: Dict[str, str] = {}
    for d in disciplinas:
        if not isinstance(d, dict):
            continue
        disc = str(d.get("nm_disciplina") or "").strip().upper()
        if not disc:
            continue
        last_by_disc[disc] = fmt_nota(d.get("nota"))

    if not last_by_disc:
        return {}, []

    last_etapa = max(etapas_existentes)
    notas2: Dict[str, Dict[int, str]] = {disc: {last_etapa: val} for disc, val in last_by_disc.items()}
    order2 = list(last_by_disc.keys())
    return notas2, order2


def build_cert_text(a: Dict[str, str]) -> str:
    nome = a.get("nome", "").strip()
    inep = a.get("inep", "").strip()
    nat = a.get("naturalidade", "").strip()
    nasc = a.get("nascimento", "").strip()
    mae = a.get("mae", "").strip()
    pai = a.get("pai", "").strip()

    parts: List[str] = []
    parts.append(f"Certificamos que {nome}" if nome else "Certificamos que")
    if inep:
        parts.append(f"cód INEP: {inep}")
    if nat:
        parts.append(f"natural de {nat}")
    if nasc:
        parts.append(f"nascido(a) em {nasc}")
    if mae and pai:
        parts.append(f"filho(a) de {mae} e {pai}")
    elif mae:
        parts.append(f"filho(a) de {mae}")
    elif pai:
        parts.append(f"filho(a) de {pai}")

    return ", ".join(parts) + ", possui os seguintes registros nesta Rede Municipal de Ensino:"


def build_pack(data: Dict[str, Any]) -> Pack:
    if not isinstance(data, dict):
        raise ValueError("JSON raiz precisa ser um objeto (dict).")

    aluno = parse_aluno(data)

    hist = data.get("historico_escolar") or []
    if not isinstance(hist, list):
        raise ValueError("Campo historico_escolar deve ser uma lista.")

    disciplinas = data.get("disciplinas") or []
    if not isinstance(disciplinas, list):
        raise ValueError("Campo disciplinas deve ser uma lista.")

    per_etapa = choose_best_per_etapa([r for r in hist if isinstance(r, dict)])
    etapa_labels = build_labels(per_etapa)
    resumo = build_resumo(per_etapa)
    trajetoria = build_trajetoria(per_etapa)
    observacoes = collect_observacoes(per_etapa)

    etapas_existentes = sorted(per_etapa.keys())
    notas, disc_order = build_notas_por_ordem(etapas_existentes, [d for d in disciplinas if isinstance(d, dict)])

    return Pack(
        aluno=aluno,
        per_etapa=per_etapa,
        etapa_labels=etapa_labels,
        notas=notas,
        disc_order=disc_order,
        resumo=resumo,
        trajetoria=trajetoria,
        observacoes=observacoes,
    )


def generate_pdf(pack: Pack, emitted_dt: datetime, out_path: Path, logo_path: Optional[Path] = None) -> None:
    buf = BytesIO()

    footer_table_h = 50 * mm
    footer_line_h = 5 * mm

    left = 12 * mm
    right = 12 * mm
    top = 10 * mm
    bottom = 10 * mm + footer_table_h + footer_line_h + 3 * mm

    W, H = A4
    frame_w = W - left - right
    frame_h = H - top - bottom

    st_title_center = ParagraphStyle("t_center", fontName="Helvetica-Bold", fontSize=9.8, leading=11.4, alignment=1)
    st_h = ParagraphStyle("h", fontName="Helvetica", fontSize=9.0, leading=10.6)
    st_p = ParagraphStyle("p", fontName="Helvetica", fontSize=8.6, leading=10.2)
    st_mid_title = ParagraphStyle("mid", fontName="Helvetica-Bold", fontSize=10.5, leading=12, alignment=1)
    st_obs = ParagraphStyle("obs", fontName="Helvetica", fontSize=7.6, leading=9.2)
    disc_style = ParagraphStyle("disc", fontName="Helvetica", fontSize=TABLE_FONT, leading=TABLE_FONT + 0.6)
    hdr_style = ParagraphStyle("hdr", fontName="Helvetica-Bold", fontSize=6.8, leading=7.6, alignment=1)

    doc = BaseDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=left,
        rightMargin=right,
        topMargin=top,
        bottomMargin=bottom,
    )

    frame = Frame(left, bottom, frame_w, frame_h, showBoundary=0)

    def on_page(canvas, doc_):
        data_br = emitted_dt.strftime("%d/%m/%Y")
        x = doc_.leftMargin
        y_table = 8 * mm

        row = [["Secretário(a):", "Diretor(a):"]]
        col0 = frame_w / 2
        col1 = frame_w / 2

        footer = Table(row, colWidths=[col0, col1])
        footer.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
            ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 0), (-1, -1), 7.4),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 58),
        ]))

        _, h = footer.wrap(frame_w, 0)
        y_line = y_table + h + 1.5 * mm
        canvas.saveState()
        canvas.setFont("Helvetica", 7.4)
        canvas.drawString(x + 3, y_line, f"Município e Data: Criciúma, {data_br}")
        canvas.restoreState()

        footer.drawOn(canvas, x, y_table)

    doc.addPageTemplates([PageTemplate(id="one", frames=[frame], onPage=on_page)])

    inner: List[Any] = []

    logo_cell: Any = ""
    if logo_path and Path(logo_path).exists():
        try:
            logo_cell = Image(str(logo_path), width=19.2 * 2 * mm, height=10.8 * 2 * mm)
        except Exception:
            logo_cell = ""

    titles_block = [
        Paragraph(HEADER_TITLES[0], st_title_center),
        Paragraph(HEADER_TITLES[1], st_title_center),
    ]
    info_block = [Paragraph(line, st_h) for line in HEADER_LINES]

    header_table = Table(
        [
            [logo_cell, titles_block, ""],
            [info_block, "", ""],
        ],
        colWidths=[18 * mm, frame_w - 36 * mm, 18 * mm],
    )
    header_table.hAlign = "CENTER"
    header_table.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("SPAN", (0, 1), (-1, 1)),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (1, 0), (1, 0), 6 * mm),
        ("BOTTOMPADDING", (1, 0), (1, 0), 2),
    ]))
    inner.append(header_table)
    inner.append(Spacer(1, 2.2 * mm))

    cert_text = Paragraph(build_cert_text(pack.aluno), st_p)
    cert_box = Table([[cert_text]], colWidths=[frame_w])
    cert_box.hAlign = "CENTER"
    cert_box.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 12),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
    ]))
    inner.append(cert_box)
    inner.append(Spacer(1, 2.0 * mm))

    inner.append(Paragraph(HIST_TITLE, st_mid_title))
    inner.append(Spacer(1, 1.6 * mm))

    first_col = 50 * mm
    other_w = (frame_w - first_col) / 9
    col_widths = [first_col] + [other_w] * 9
    col_widths[-1] += (frame_w - sum(col_widths))

    header_cells = [Paragraph("COMPONENTE CURRICULAR", hdr_style)] + [
        Paragraph(_xml_escape(pack.etapa_labels[e]), hdr_style) for e in ETAPAS
    ]
    data = [header_cells]

    # se não houver mapeamento possível, ainda gera a tabela com só cabeçalho e uma linha "-"
    if not pack.disc_order:
        data.append([Paragraph("-", disc_style)] + ["-"] * 9)
    else:
        for disc in pack.disc_order:
            row_map = pack.notas.get(disc, {})
            disc_cell = Paragraph(_xml_escape(disc.upper()), disc_style)
            row_cells = [(row_map.get(e, "-") or "-") for e in ETAPAS]
            data.append([disc_cell] + row_cells)

    t_notas = Table(data, repeatRows=1, colWidths=col_widths)
    t_notas.hAlign = "CENTER"
    ts = TableStyle([
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 1), (-1, -1), TABLE_FONT),
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 0), (-1, -1), "CENTER"),
        ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.8),
        ("TOPPADDING", (0, 0), (-1, -1), 2.0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.0),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#CFCFCF")),
    ])
    for r in range(1, len(data)):
        if r % 2 == 0:
            ts.add("BACKGROUND", (0, r), (-1, r), colors.HexColor("#EFEFEF"))
    t_notas.setStyle(ts)
    inner.append(t_notas)
    inner.append(Spacer(1, 1.4 * mm))

    def resumo_row(label: str, key: str) -> List[Any]:
        vals = []
        for e in ETAPAS:
            v = pack.resumo.get(e, {}).get(key, "-")
            vals.append(v if v and str(v).strip() else "-")
        return [Paragraph(label, hdr_style)] + vals

    resumo_data = [
        resumo_row("CARGA HORÁRIA", "carga"),
        resumo_row("DIAS LETIVOS", "dias"),
        resumo_row("% FREQUÊNCIA", "freq"),
        resumo_row("RESULTADO FINAL", "resultado"),
    ]

    t_resumo = Table(resumo_data, colWidths=col_widths)
    t_resumo.hAlign = "CENTER"
    t_resumo.setStyle(TableStyle([
        ("FONTNAME", (1, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (1, 0), (-1, -1), TABLE_FONT),
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.8),
        ("TOPPADDING", (0, 0), (-1, -1), 0.4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0.4),
        ("FONTSIZE", (0, 3), (-1, 3), 6.8),
        ("LEFTPADDING", (0, 3), (-1, 3), 1.2),
        ("RIGHTPADDING", (0, 3), (-1, 3), 1.2),
    ]))
    inner.append(t_resumo)
    inner.append(Spacer(1, 1.6 * mm))

    traj_header = ["ETAPA", "ANO LETIVO", "ESTABELECIMENTO DE ENSINO", "MUNICÍPIO", "UF"]
    traj_data = [traj_header]
    if pack.trajetoria:
        for r in pack.trajetoria:
            traj_data.append([r.get("etapa", ""), r.get("ano", ""), r.get("escola", ""), r.get("municipio", ""), r.get("uf", "")])
    else:
        traj_data.append(["-", "-", "-", "-", "-"])

    traj_mm = [22, 22, 98, 34, 10]
    traj_w = [x * mm for x in traj_mm]
    traj_w[2] += (frame_w - sum(traj_w))

    tt = Table(traj_data, repeatRows=1, colWidths=traj_w)
    tt.hAlign = "CENTER"
    tt.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.2),
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.8),
        ("TOPPADDING", (0, 0), (-1, -1), 0.4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0.4),
    ]))
    inner.append(tt)
    inner.append(Spacer(1, 1.6 * mm))

    if pack.observacoes:
        parts = []
        for t in pack.observacoes:
            lines = [ln.strip() for ln in str(t).splitlines() if ln.strip()]
            if not lines:
                continue
            parts.append("<br/>".join(_xml_escape(ln) for ln in lines))
        obs_html = "<br/><br/>".join(parts) if parts else "-"
        inner.append(Paragraph(f"Obs.: {obs_html}", st_obs))
    else:
        inner.append(Paragraph("Obs.: -", st_obs))

    kif = KeepInFrame(frame_w, frame_h, inner, mode="shrink", hAlign="CENTER", vAlign="TOP")
    doc.build([kif])

    out_path.write_bytes(buf.getvalue())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True, help="Caminho do JSON de entrada.")
    ap.add_argument("--out", dest="out", required=True, help="Caminho do PDF de saída.")
    ap.add_argument("--emit", dest="emit", default=None, help="Data/hora de emissão (YYYY-mm-dd HH:MM). Se vazio, usa agora.")
    args = ap.parse_args()

    data = json.loads(Path(args.inp).read_text(encoding="utf-8"))
    pack = build_pack(data)

    emitted_dt = datetime.strptime(args.emit, "%Y-%m-%d %H:%M") if args.emit else datetime.now()
    base_dir = Path(__file__).resolve().parent
    logo_path = base_dir / "logo.png"

    out_path = Path(args.out)
    generate_pdf(pack, emitted_dt, out_path, logo_path=logo_path if logo_path.exists() else None)


if __name__ == "__main__":
    main()
