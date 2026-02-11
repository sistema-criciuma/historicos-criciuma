# app.py
#
# Streamlit app para:
# - Login simples (usuarios/senhas hash32 no secrets.toml)
# - Solicitar histórico (POST na API "requisicoes")
# - Atualizar e listar retornos (GET na API "retornos")
# - Gerar PDF em tempo real a partir do JSON usando gerar_historico_json.py
# - Permitir edição temporária do JSON (sem persistência) antes de gerar o PDF
#
# Requisitos:
#   pip install streamlit requests reportlab
#
# Arquivos no mesmo diretório:
#   - app.py
#   - gerar_historico_json.py
#   - logo.png
#
# secrets.toml esperado (Streamlit):
#   [auth]
#   salt = "A3194ris!!!"
#
#   [users]
#   AMANTE = "hash32..."
#   ...
#
#   [apis]
#   requisicoes_url = "https://....../exec"
#   requisicoes_token = "...."
#   retornos_url = "https://....../exec"
#   retornos_token = "...."

from __future__ import annotations

import json
import re
import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
import streamlit as st
import traceback
import sys


APP_DIR = Path(__file__).resolve().parent
LOGO_PATH = APP_DIR / "logo.png"

GENERATOR_FILENAME = "gerar_historico_json.py"
st.set_page_config(page_title="Históricos - Criciúma", layout="wide")

def normalize_username(u: str) -> str:
    # usuário não é case sensitive
    return (u or "").strip().upper()

def check_credentials(username: str, password: str) -> bool:
    username_raw = (username or "").strip()
    password = (password or "")
    if not username_raw or not password:
        return False

    username_key = normalize_username(username_raw)

    auth = st.secrets.get("auth", {})
    salt = str(auth.get("salt", ""))

    users = st.secrets.get("users", {})
    stored = str(users.get(username_key, "")).strip().lower()
    if not stored:
        return False

    candidate_full = hashlib.sha256((salt + password).encode("utf-8")).hexdigest().lower()
    candidate_32 = candidate_full[:32]
    return stored == candidate_32 or stored == candidate_full


def require_login() -> None:
    if st.session_state.get("logged_in"):
        return

    st.title("Acesso")
    st.write("Informe usuário e senha.")

    with st.form("login_form", clear_on_submit=False):
        u = st.text_input("Usuário", key="login_user")
        p = st.text_input("Senha", type="password", key="login_pass")
        ok = st.form_submit_button("Entrar")

    if ok:
        if check_credentials(u, p):
            st.session_state["logged_in"] = True
            # guarda normalizado (upper) para bater com a planilha/retornos
            st.session_state["username"] = normalize_username(u)
            st.session_state.pop("login_pass", None)
            st.rerun()
        else:
            st.error("Usuário ou senha inválidos.")
    st.stop()


@dataclass
class ApiCfg:
    requisicoes_url: str
    requisicoes_token: str
    retornos_url: str
    retornos_token: str


def load_api_cfg() -> ApiCfg:
    apis = st.secrets.get("apis", {})
    return ApiCfg(
        requisicoes_url=str(apis.get("requisicoes_url", "")).strip(),
        requisicoes_token=str(apis.get("requisicoes_token", "")).strip(),
        retornos_url=str(apis.get("retornos_url", "")).strip(),
        retornos_token=str(apis.get("retornos_token", "")).strip(),
    )


def _raise_for_missing_cfg(cfg: ApiCfg) -> None:
    missing = []
    if not cfg.requisicoes_url:
        missing.append("apis.requisicoes_url")
    if not cfg.requisicoes_token:
        missing.append("apis.requisicoes_token")
    if not cfg.retornos_url:
        missing.append("apis.retornos_url")
    if not cfg.retornos_token:
        missing.append("apis.retornos_token")
    if missing:
        st.error("Configuração ausente no secrets.toml: " + ", ".join(missing))
        st.stop()


def api_post_requisicao(cfg: ApiCfg, usuario: str, consulta: str) -> Dict[str, Any]:
    url = f"{cfg.requisicoes_url}?token={cfg.requisicoes_token}"
    payload = {"usuario": usuario, "nome": consulta}
    try:
        r = requests.post(url, json=payload, timeout=30)
    except requests.RequestException as e:
        return {"ok": False, "error": f"Falha de rede na API de requisições: {e}"}

    try:
        return r.json()
    except Exception:
        return {
            "ok": False,
            "error": "Resposta não-JSON da API de requisições",
            "raw": r.text,
            "http_status": r.status_code,
        }


def api_get_retornos(cfg: ApiCfg, usuario: str) -> Dict[str, Any]:
    u = requests.utils.quote(usuario)
    url = f"{cfg.retornos_url}?token={cfg.retornos_token}&usuario={u}"

    try:
        r = requests.get(url, timeout=30)
    except requests.RequestException as e:
        return {"ok": False, "error": f"Falha de rede na API de retornos: {e}"}

    try:
        return r.json()
    except Exception:
        return {
            "ok": False,
            "error": "Resposta não-JSON da API de retornos",
            "raw": r.text,
            "http_status": r.status_code,
        }


_BR_RE = re.compile(r"<\s*br\s*/?\s*>", flags=re.IGNORECASE)


def convert_br_to_newline_in_observacao(data: Dict[str, Any]) -> Dict[str, Any]:
    # Converte <br>, <br/>, <br /> em newline em historico_escolar[*].observacao
    if not isinstance(data, dict):
        return data
    hist = data.get("historico_escolar")
    if isinstance(hist, list):
        for row in hist:
            if isinstance(row, dict) and isinstance(row.get("observacao"), str):
                row["observacao"] = _BR_RE.sub("\n", row["observacao"])
    return data


def _get_aluno_field(aluno: Dict[str, Any], *keys: str) -> str:
    for k in keys:
        if k in aluno and aluno[k] not in (None, ""):
            return str(aluno[k]).strip()
    return ""


def resumo_do_json(h: Dict[str, Any]) -> Dict[str, str]:
    aluno = h.get("aluno") or {}
    if not isinstance(aluno, dict):
        aluno = {}

    nome = _get_aluno_field(aluno, "Nome", "nome")
    cpf = _get_aluno_field(aluno, "CPF", "Cpf", "cpf")
    cod = _get_aluno_field(aluno, "Codigo aluno", "Código aluno", "cod_aluno", "codigo_aluno")
    inep = _get_aluno_field(aluno, "INEP", "inep")
    nasc = _get_aluno_field(aluno, "Data de nascimento", "data_nascimento", "nascimento")

    return {
        "nome": nome or "-",
        "cpf": cpf or "-",
        "codigo_aluno": cod or "-",
        "inep": inep or "-",
        "nascimento": nasc or "-",
    }


def safe_filename(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return "historico"
    s = re.sub(r"[^\w\s\-\.]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", "_", s).strip("_")
    return s[:120] or "historico"


def make_item_id(it: Dict[str, Any], hist_json: Dict[str, Any], idx: int) -> str:
    # json_hash pode vir ausente; precisamos de id estável para keys do Streamlit
    jh = str(it.get("json_hash", "") or "").strip()
    if jh:
        return jh

    try:
        raw = json.dumps(hist_json, ensure_ascii=False, sort_keys=True)
    except Exception:
        raw = str(hist_json)

    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{digest}_{idx}"

def load_generator_module():
    import importlib.util

    path = APP_DIR / "gerar_historico_json.py"
    if not path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado: {path}")

    # nome único evita colisão e evita pegar estado velho
    module_name = f"gerar_historico_json_runtime_{path.stat().st_mtime_ns}"

    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Falha ao carregar {path.name}")

    mod = importlib.util.module_from_spec(spec)

    # essencial no Python 3.13: registrar antes de executar
    sys.modules[module_name] = mod

    spec.loader.exec_module(mod)
    return mod



def generate_pdf_bytes_from_json(hist_json: Dict[str, Any]) -> bytes:
    if not LOGO_PATH.exists():
        raise FileNotFoundError(f"Logo obrigatório não encontrado: {LOGO_PATH}")

    # sanity check bem agressivo: garante que é dict e contém a estrutura esperada
    if not isinstance(hist_json, dict):
        raise TypeError(f"hist_json precisa ser dict, veio {type(hist_json)}")

    # se alguém passar acidentalmente o item inteiro do retorno, tenta “desembrulhar”
    if "historico_json" in hist_json and isinstance(hist_json.get("historico_json"), dict):
        hist_json = hist_json["historico_json"]

    mod = load_generator_module()

    # debug: confirma no navegador qual arquivo foi carregado
    # (pode comentar depois de resolver)
    st.caption(f"Gerador carregado: {getattr(mod, '__file__', 'sem __file__')}")

    hist_json = convert_br_to_newline_in_observacao(hist_json)
    pack = mod.build_pack(hist_json)

    emitted_dt = datetime.now()
    from tempfile import NamedTemporaryFile

    tmp = NamedTemporaryFile(delete=False, suffix=".pdf")
    tmp_path = Path(tmp.name)
    tmp.close()

    mod.generate_pdf(pack, emitted_dt, tmp_path, logo_path=LOGO_PATH)
    pdf_bytes = tmp_path.read_bytes()

    try:
        tmp_path.unlink(missing_ok=True)
    except Exception:
        pass

    return pdf_bytes


def sidebar_user():
    with st.sidebar:
        st.write(f"Usuário logado: {st.session_state.get('username')}")
        if st.button("Sair"):
            st.session_state.clear()
            st.rerun()


def main():
    require_login()
    sidebar_user()

    cfg = load_api_cfg()
    _raise_for_missing_cfg(cfg)

    username = st.session_state.get("username", "").strip()

    st.title("Históricos escolares")

    tab1, tab2 = st.tabs(["Solicitar histórico", "Retornos e PDF"])

    with tab1:
        st.subheader("Solicitar")
        st.write(
            "Informe nome ou CPF. Se houver ambiguidade por nome, poderão retornar múltiplos JSON para você escolher.")

        with st.form("form_solicitar", clear_on_submit=True):
            consulta = st.text_input("Nome ou CPF", key="consulta_input")
            submitted = st.form_submit_button("Enviar requisição")

        if submitted:
            q = (consulta or "").strip()
            if not q:
                st.warning("Preencha nome ou CPF.")
            else:
                resp = api_post_requisicao(cfg, username, q)
                if resp.get("ok") is True:
                    st.success("Requisição enviada.")
                    st.json(resp)
                else:
                    st.error("Falha ao enviar requisição.")
                    st.json(resp)

        st.info(
            "A API do banco varre as requisições e escreve os retornos periodicamente. Use a aba Retornos para atualizar e gerar PDFs.")

    with tab2:
        st.subheader("Retornos")
        st.write("Atualize para buscar todos os JSON retornados para o seu usuário e gerar PDFs individualmente.")

        if st.button("Atualizar retornos"):
            ret = api_get_retornos(cfg, username)
            st.session_state["retornos"] = ret

        ret = st.session_state.get("retornos")
        if not ret:
            st.write("Clique em Atualizar retornos.")
            return

        if ret.get("ok") is not True:
            st.error("Falha ao consultar retornos.")
            st.json(ret)
            return

        items = ret.get("items") or []
        if not isinstance(items, list) or not items:
            st.write("Nenhum retorno disponível para este usuário.")
            return

        # Monta opções com ids estáveis (evita DuplicateWidgetID quando json_hash vier vazio)
        options: List[Dict[str, Any]] = []
        for idx_it, it in enumerate(items):
            h = it.get("historico_json")

            if isinstance(h, str):
                try:
                    h = json.loads(h)
                except Exception:
                    h = {"_raw": h}

            if not isinstance(h, dict):
                h = {"_raw": h}

            resumo = resumo_do_json(h)
            item_id = make_item_id(it, h, idx_it)

            # label com índice para ficar único e amigável mesmo em duplicidades
            label = (
                f"#{idx_it + 1} | {resumo['nome']} | CPF {resumo['cpf']} | "
                f"Cód {resumo['codigo_aluno']} | INEP {resumo['inep']} | {it.get('criado_em','')}"
            )

            options.append({
                "label": label,
                "item": it,
                "json": h,
                "resumo": resumo,
                "item_id": item_id,
            })

        st.write(f"Total de retornos: {len(options)}")

        choice_label = st.selectbox("Escolha um retorno", options=[o["label"] for o in options])
        chosen = next(o for o in options if o["label"] == choice_label)

        resumo = chosen["resumo"]
        hist_json = chosen["json"]
        item_id = chosen["item_id"]

        st.write("Resumo")
        st.dataframe(
            [{
                "Nome": resumo["nome"],
                "CPF": resumo["cpf"],
                "Código aluno": resumo["codigo_aluno"],
                "INEP": resumo["inep"],
                "Nascimento": resumo["nascimento"],
            }],
            use_container_width=True,
            hide_index=True
        )

        st.session_state.setdefault("pdf_cache", {})
        cache: Dict[str, bytes] = st.session_state["pdf_cache"]

        col1, col2, col3 = st.columns([1, 1, 2])

        with col1:
            if st.button("Gerar PDF", key=f"gen_{item_id}"):
                try:
                    pdf_bytes = generate_pdf_bytes_from_json(hist_json)
                    cache[item_id] = pdf_bytes
                    st.success("PDF gerado.")
                except Exception as e:
                    st.error(f"Falha ao gerar PDF: {e}")
                    st.code(traceback.format_exc())

        with col2:
            pdf_data = cache.get(item_id)
            if pdf_data:
                fname = safe_filename(f"historico_{resumo['codigo_aluno']}_{resumo['nome']}") + ".pdf"
                st.download_button(
                    "Baixar PDF",
                    data=pdf_data,
                    file_name=fname,
                    mime="application/pdf",
                    key=f"dl_{item_id}"
                )

        with col3:
            st.caption("Use 'Editar JSON' abaixo se precisar ajustar algo apenas para impressão (sem salvar).")

        with st.expander("Editar JSON (sem persistência)"):
            pretty = json.dumps(hist_json, ensure_ascii=False, indent=2)
            edited_text = st.text_area("JSON do histórico", value=pretty, height=380, key=f"edit_{item_id}")

            colE1, colE2 = st.columns([1, 3])
            with colE1:
                if st.button("Gerar PDF do JSON editado", key=f"gen_edit_{item_id}"):
                    try:
                        edited_obj = json.loads(edited_text)
                        pdf_bytes = generate_pdf_bytes_from_json(edited_obj)
                        cache[f"edited:{item_id}"] = pdf_bytes
                        st.success("PDF (editado) gerado.")
                    except Exception as e:
                        st.error(f"Erro no JSON ou na geração do PDF: {e}")

            with colE2:
                edited_pdf = cache.get(f"edited:{item_id}")
                if edited_pdf:
                    fname = safe_filename(f"historico_editado_{resumo['codigo_aluno']}_{resumo['nome']}") + ".pdf"
                    st.download_button(
                        "Baixar PDF (editado)",
                        data=edited_pdf,
                        file_name=fname,
                        mime="application/pdf",
                        key=f"dl_edit_{item_id}"
                    )

        with st.expander("Ver JSON (somente leitura)"):
            st.json(hist_json)


if __name__ == "__main__":
    main()
