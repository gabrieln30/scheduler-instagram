"""Pautas dos clientes da agencia (so admin).

As pautas ficam no BANCO (o plano gratuito do Render nao tem disco persistente): na 1a vez o pautas.json que vai no
deploy e copiado para o banco e dali em diante o banco e a fonte da verdade. Da para criar/renomear/apagar clientes,
adicionar/editar/apagar pautas e importar pautas de um arquivo (DOCX ou TXT).
A marcacao "usada" continua em PautaMarca (o scheduler.py grava ali quando um post sai).
Exportacao: cliente que nao foi editado devolve o DOCX original com o amarelo; cliente editado ou novo gera um DOCX novo.
Tambem guarda preferencias por login (acompanhamento semanal)."""
import io
import json
import logging
import re
import secrets
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from Auth import so_admin, usuario_atual
from database import SessionLocal, get_db
from models import PautaConfig, PautaGrupo, PautaItem, PautaMarca, Preferencia, Usuario

try:  # so o DOCX novo e a importacao de DOCX dependem dele; o resto do app sobe sem
    import docx as _docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
    from docx.shared import Cm, Pt
except ImportError:  # pragma: no cover
    _docx = None

log = logging.getLogger("pautas")
router = APIRouter(tags=["pautas"])
DIR = Path(__file__).parent / "pautas_dados"
HLX = '<w:highlight w:val="yellow"/>'
RPRW = "<w:rPr>" + HLX + "</w:rPr>"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAX_ARQ = 30 * 1024 * 1024
MAX_ITENS_IMPORT = 500
RESERVADOS = {"limpar-tudo", "importar"}


# ---------- 1a vez: pautas.json -> banco ----------
def semear() -> None:
    db = SessionLocal()
    try:
        if db.get(PautaConfig, "semeado"):
            return
        try:
            grupos = json.loads((DIR / "pautas.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            log.error("pautas_dados/pautas.json nao encontrado: nada para copiar para o banco")
            return
        base = db.query(PautaGrupo).count()
        for ordem, g in enumerate(grupos):
            if db.get(PautaGrupo, g["id"]):
                continue
            db.add(PautaGrupo(id=g["id"], nome=g["n"], ordem=base + ordem, editado=False))
            for n, i in enumerate(g["itens"]):
                db.add(PautaItem(grupo=g["id"], chave=i["k"], titulo=i["t"], descricao=i["d"], extra=i["x"], ordem=n,
                                 meta=json.dumps({"u": i["u"], "e": i["e"], "r": i["r"]})))
        db.add(PautaConfig(chave="semeado", valor="1"))
        db.commit()
        log.info("pautas copiadas do pautas.json para o banco (%d clientes)", len(grupos))
    finally:
        db.close()


def _grupos(db: Session) -> List[PautaGrupo]:
    semear()
    return db.query(PautaGrupo).order_by(PautaGrupo.ordem, PautaGrupo.id).all()


def _grupo(db: Session, gid: str) -> PautaGrupo:
    semear()
    g = db.get(PautaGrupo, gid)
    if not g:
        raise HTTPException(404, "Cliente de pauta não encontrado")
    return g


def _itens(db: Session, gid: str) -> List[PautaItem]:
    return db.query(PautaItem).filter_by(grupo=gid).order_by(PautaItem.ordem, PautaItem.id).all()


def _marcas(db: Session, gid: str, itens: List[PautaItem]) -> dict:
    """Mapa chave -> usada. Na 1a vez parte do amarelo que ja estava no documento original."""
    rows = {r.chave: r for r in db.query(PautaMarca).filter_by(grupo=gid)}
    novos = []
    for i in itens:
        if i.chave not in rows:
            u = bool(json.loads(i.meta).get("u")) if i.meta else False
            novos.append(PautaMarca(grupo=gid, chave=i.chave, usada=u))
    if novos:
        db.add_all(novos)
        db.commit()
        rows = {r.chave: r for r in db.query(PautaMarca).filter_by(grupo=gid)}
    return {k: r.usada for k, r in rows.items()}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s)


def _tem_docx_original(g: PautaGrupo) -> bool:
    return not g.editado and (DIR / "docs" / (g.id + ".docx")).exists()


def _serializar(g: PautaGrupo, itens: List[PautaItem], m: dict) -> dict:
    return {"id": g.id, "n": g.nome, "original": _tem_docx_original(g), "itens": [
        {"k": i.chave, "t": i.titulo, "d": i.descricao, "x": i.extra, "usada": bool(m.get(i.chave, False))} for i in itens]}


@router.get("/pautas")
def listar(_: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    out = []
    for g in _grupos(db):
        itens = _itens(db, g.id)
        out.append(_serializar(g, itens, _marcas(db, g.id, itens)))
    return out


# ---------- marcacoes ----------
class Marca(BaseModel):
    usada: bool


@router.put("/pautas/{gid}/{chave}")
def marcar(gid: str, chave: str, dados: Marca, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    itens = _itens(db, gid)
    if chave not in {i.chave for i in itens}:
        raise HTTPException(404, "Pauta não encontrada")
    _marcas(db, g.id, itens)
    db.query(PautaMarca).filter_by(grupo=gid, chave=chave).update({"usada": dados.usada})
    db.commit()
    return {"ok": True}


@router.post("/pautas/limpar-tudo")
def limpar_tudo(_: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    for g in _grupos(db):
        _marcas(db, g.id, _itens(db, g.id))
    db.query(PautaMarca).update({"usada": False})
    db.commit()
    return {"ok": True}


@router.post("/pautas/{gid}/limpar")
def limpar(gid: str, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    _marcas(db, g.id, _itens(db, gid))
    db.query(PautaMarca).filter_by(grupo=gid).update({"usada": False})
    db.commit()
    return {"ok": True}


# ---------- clientes (abas) ----------
class ClienteIn(BaseModel):
    nome: str = Field(..., max_length=120)


def _nome_valido(db: Session, nome: str, ignorar: Optional[str] = None) -> str:
    nome = " ".join((nome or "").split())
    if not nome:
        raise HTTPException(400, "Informe o nome do cliente")
    n = _norm(nome)
    if not n:
        raise HTTPException(400, "O nome precisa ter letras ou números")
    for g in db.query(PautaGrupo):
        if g.id != ignorar and _norm(g.nome) == n:
            raise HTTPException(409, "Já existe um cliente com esse nome")
    return nome


def _novo_id(db: Session, nome: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode().lower()).strip("-")[:24] or "cliente"
    gid = base
    while gid in RESERVADOS or db.get(PautaGrupo, gid):
        gid = f"{base[:24]}-{secrets.token_hex(2)}"
    return gid


@router.post("/pautas")
def criar_cliente(dados: ClienteIn, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    semear()
    nome = _nome_valido(db, dados.nome)
    ordem = max([g.ordem for g in db.query(PautaGrupo)] or [-1]) + 1
    g = PautaGrupo(id=_novo_id(db, nome), nome=nome, ordem=ordem, editado=True)
    db.add(g)
    db.commit()
    return _serializar(g, [], {})


@router.put("/pautas/{gid}")
def renomear_cliente(gid: str, dados: ClienteIn, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    g.nome = _nome_valido(db, dados.nome, ignorar=gid)
    db.commit()
    return {"ok": True, "n": g.nome}


@router.delete("/pautas/{gid}")
def apagar_cliente(gid: str, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    db.query(PautaItem).filter_by(grupo=gid).delete()
    db.delete(g)  # as marcacoes ficam (inofensivas) para posts antigos que apontam para estas pautas
    db.commit()
    return {"ok": True}


# ---------- pautas (itens) ----------
class ItemIn(BaseModel):
    titulo: str = Field(..., max_length=300)
    descricao: str = Field("", max_length=6000)
    extra: str = Field("", max_length=1000)


def _limpo(txt: str) -> str:
    txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", (txt or "").replace("\r\n", "\n").replace("\r", "\n"))
    return re.sub(r"\n{3,}", "\n\n", txt).strip()


def _campos(d: ItemIn) -> dict:
    t = " ".join(_limpo(d.titulo).split())
    if not t:
        raise HTTPException(400, "Informe o título da pauta")
    return {"titulo": t, "descricao": _limpo(d.descricao), "extra": _limpo(d.extra)}


def _proxima_ordem(db: Session, gid: str) -> int:
    ult = db.query(PautaItem).filter_by(grupo=gid).order_by(PautaItem.ordem.desc()).first()
    return (ult.ordem + 1) if ult else 0


def _chave_nova(db: Session, gid: str) -> str:
    while True:
        k = secrets.token_hex(5)
        if not db.query(PautaItem).filter_by(grupo=gid, chave=k).first():
            return k


@router.post("/pautas/{gid}/itens")
def criar_item(gid: str, dados: ItemIn, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    it = PautaItem(grupo=gid, chave=_chave_nova(db, gid), ordem=_proxima_ordem(db, gid), **_campos(dados))
    db.add(it)
    g.editado = True
    db.commit()
    return {"k": it.chave, "t": it.titulo, "d": it.descricao, "x": it.extra, "usada": False}


@router.put("/pautas/{gid}/itens/{chave}")
def editar_item(gid: str, chave: str, dados: ItemIn, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    it = db.query(PautaItem).filter_by(grupo=gid, chave=chave).first()
    if not it:
        raise HTTPException(404, "Pauta não encontrada")
    for k, v in _campos(dados).items():
        setattr(it, k, v)
    g.editado = True
    db.commit()
    return {"ok": True}


@router.delete("/pautas/{gid}/itens/{chave}")
def apagar_item(gid: str, chave: str, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    it = db.query(PautaItem).filter_by(grupo=gid, chave=chave).first()
    if not it:
        raise HTTPException(404, "Pauta não encontrada")
    db.delete(it)
    db.query(PautaMarca).filter_by(grupo=gid, chave=chave).delete()
    g.editado = True
    db.commit()
    return {"ok": True}


# ---------- importar de arquivo ----------
_NUM = r"(?:\d{1,3}\s*[.)\-\u2013:]\s*)?"  # numeracao opcional antes do rotulo: "1.Titulo:"
RE_TIT = re.compile(r"^\s*" + _NUM + r"t[\u00edi]tulo(?:\s*/\s*legenda)?\s*:\s*(.*)$", re.I)
RE_TIT_M = re.compile(r"^[ \t]*" + _NUM + r"t[\u00edi]tulo(?:\s*/\s*legenda)?[ \t]*:", re.I | re.M)
RE_DES = re.compile(r"^\s*descri[\u00e7c][\u00e3a]o\s*:\s*(.*)$", re.I)
RE_SUB = re.compile(r"^\s*subt[\u00edi]tulo\s*:\s*(.*)$", re.I)
RE_CABEC = re.compile(r"^\s*(nome do cliente|ano|esta[\u00e7c][\u00e3a]o|per[\u00edi]odo( das publica[\u00e7c][\u00f5o]es)?|observa[\u00e7c][\u00f5o]es?( do cliente)?|dia|m[\u00eae]s|url|impulsionamento( mensal)?|verba|investimento)\s*:", re.I)
RE_LEG_FIXA = re.compile(r"^\s*legenda\s+fixa", re.I)


def _parse_bloco(txt: str) -> Optional[dict]:
    """Um bloco de texto -> {titulo, descricao, extra}. Entende "Titulo:", "Descricao:", "Subtitulo:" e, sem rotulos,
    usa a 1a linha como titulo e o resto como descricao."""
    titulo, t_extra, desc, extra, livre = None, [], [], [], []
    modo, viu_desc, t_fechado = None, False, False
    for l in txt.replace("\r", "").replace("\xa0", " ").split("\n"):
        l = l.rstrip()
        m = RE_TIT.match(l)
        if m:
            modo, rest = "t", m.group(1).strip()
            if rest:
                if titulo is None:
                    titulo = rest
                else:
                    t_extra.append(rest)
            continue
        m = RE_DES.match(l)
        if m:
            modo, viu_desc = "d", True
            if m.group(1).strip():
                desc.append(m.group(1).rstrip())
            continue
        if RE_SUB.match(l):
            modo = "x"
            extra.append(l.strip())
            continue
        if modo == "t":
            if not l.strip():
                t_fechado = titulo is not None  # linha em branco depois do titulo: o que vier e detalhe
            elif titulo is None:
                titulo = l.strip()
            elif not t_fechado:  # linha logo abaixo, sem branco: continuacao do titulo
                titulo += " " + l.strip()
            else:
                t_extra.append(l)
        elif modo == "d":
            desc.append(l)
        elif modo == "x":
            if l.strip():
                extra.append(l.strip())
        else:
            livre.append(l)
    if titulo is None:  # sem rotulo "Titulo:": a 1a linha com texto e o titulo
        while livre and not livre[0].strip():
            livre.pop(0)
        if not livre:
            return None
        titulo = livre.pop(0).strip()
        desc = livre + desc
    else:
        extra = [x for x in livre if x.strip()] + extra  # ex.: "Sugestao de Imagem: ..." antes do titulo
    if viu_desc:
        extra += [x.strip() for x in t_extra if x.strip()]
    else:
        desc = t_extra + desc
    t = " ".join(" ".join(titulo.split()).split())[:300]
    d = re.sub(r"\n{3,}", "\n\n", "\n".join(desc)).strip()[:6000]
    x = re.sub(r"\n{3,}", "\n\n", "\n".join(extra)).strip()[:1000]
    return {"titulo": t, "descricao": d, "extra": x} if t else None


def _dividir(bloco: str) -> List[str]:
    """Varias pautas na mesma celula (cada uma comecando em "Titulo:") viram varias; o texto antes do 1o fica na 1a."""
    ini = [m.start() for m in RE_TIT_M.finditer(bloco)]
    if len(ini) < 2:
        return [bloco]
    cortes = [0] + ini[1:] + [len(bloco)]
    return [bloco[cortes[n]:cortes[n + 1]] for n in range(len(cortes) - 1)]


def _blocos_texto(txt: str) -> List[str]:
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    if RE_TIT_M.search(txt):
        return _dividir(txt)
    por_linha = re.split(r"\n\s*(?:-{3,}|_{3,}|={3,}|\*{3,})\s*\n", txt)
    if len(por_linha) > 1:
        return por_linha
    return re.split(r"\n\s*\n\s*\n", txt)


def _blocos_docx(dados: bytes):
    """-> (blocos, legenda_fixa). Percorre todas as tabelas: cada linha com texto e uma pauta (ou varias, se a celula
    tiver varios "Titulo:"). Ignora cabecalhos (cliente, ano, mes, dia...) e guarda a "Legenda fixa", se houver."""
    if _docx is None:
        raise HTTPException(503, "Leitura de DOCX indisponível no servidor (falta o pacote python-docx)")
    try:
        doc = _docx.Document(io.BytesIO(dados))
    except Exception as e:
        raise HTTPException(400, "Não consegui abrir o arquivo. Ele é um DOCX válido?") from e
    blocos, legenda, pega = [], "", False
    for t in doc.tables:
        for row in t.rows:
            try:
                cels = row.cells
            except Exception:  # tabela com mesclagem irregular
                continue
            vistos, partes = set(), []
            for ci, c in enumerate(cels):
                if id(c._tc) in vistos:
                    continue
                vistos.add(id(c._tc))
                tx = c.text.strip()
                if tx and not (ci == 0 and len(cels) > 1 and len(tx) <= 12):  # col. 0 curta = no, "Artes", "DIA"...
                    partes.append(tx)
            if not partes:
                continue
            b = "\n".join(partes)
            if RE_LEG_FIXA.match(b):
                pega = True
                continue
            if pega:
                legenda, pega = b, False
                continue
            if RE_CABEC.match(b) or (len(b) < 15 and not RE_TIT_M.search(b)):
                continue
            blocos.extend(_dividir(b))
    if not blocos:
        blocos = _blocos_texto("\n".join(p.text for p in doc.paragraphs))
    return blocos, legenda


def extrair_pautas(nome: str, dados: bytes) -> List[dict]:
    ext = nome.lower().rsplit(".", 1)[-1] if "." in nome else ""
    legenda = ""
    if ext == "docx":
        blocos, legenda = _blocos_docx(dados)
    elif ext in ("txt", "md", "csv"):
        try:
            txt = dados.decode("utf-8-sig")
        except UnicodeDecodeError:
            txt = dados.decode("latin-1")
        blocos = _blocos_texto(txt)
    else:
        raise HTTPException(400, "Envie um arquivo .docx ou .txt")
    itens = []
    for b in blocos:
        p = _parse_bloco(b)
        if p:
            if legenda and not p["descricao"]:  # "Legenda fixa" do documento vale como descricao das pautas sem texto
                p["descricao"] = legenda[:6000]
            itens.append(p)
        if len(itens) >= MAX_ITENS_IMPORT:
            break
    return itens


@router.post("/pautas/importar/previa")
def importar_previa(arquivo: UploadFile = File(...), _: Usuario = Depends(so_admin)):
    dados = arquivo.file.read(MAX_ARQ + 1)
    if len(dados) > MAX_ARQ:
        raise HTTPException(413, "Arquivo grande demais (máximo 30 MB)")
    itens = extrair_pautas(arquivo.filename or "", dados)
    if not itens:
        raise HTTPException(422, "Não encontrei pautas nesse arquivo. Dica: cada pauta precisa de \"Título:\" e \"Descrição:\".")
    return {"itens": itens}


class ImportarIn(BaseModel):
    itens: List[ItemIn]
    substituir: bool = False


@router.post("/pautas/{gid}/importar")
def importar(gid: str, dados: ImportarIn, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    if not dados.itens:
        raise HTTPException(400, "Nenhuma pauta para importar")
    if len(dados.itens) > MAX_ITENS_IMPORT:
        raise HTTPException(413, f"Importe no máximo {MAX_ITENS_IMPORT} pautas por vez")
    campos = [_campos(i) for i in dados.itens]
    if dados.substituir:
        db.query(PautaItem).filter_by(grupo=gid).delete()
        db.query(PautaMarca).filter_by(grupo=gid).delete()
        ordem = 0
    else:
        ordem = _proxima_ordem(db, gid)
    usadas = {r.chave for r in db.query(PautaItem).filter_by(grupo=gid)}
    for c in campos:
        k = secrets.token_hex(5)
        while k in usadas:
            k = secrets.token_hex(5)
        usadas.add(k)
        db.add(PautaItem(grupo=gid, chave=k, ordem=ordem, **c))
        ordem += 1
    g.editado = True
    db.commit()
    return {"ok": True, "importadas": len(campos)}


# ---------- DOCX original + amarelo ----------
def gerar_docx(g: dict, marcas: dict) -> bytes:
    """Devolve o documento original; so mexe nas pautas cuja marca difere do que o arquivo ja tinha."""
    src = zipfile.ZipFile(DIR / "docs" / (g["id"] + ".docx"))
    xml = src.read("word/document.xml").decode("utf-8")
    ed, vistos = [], set()
    for i in g["itens"]:
        cur = marcas.get(i["k"], bool(i["u"]))
        if cur == bool(i["u"]):
            continue
        a = i["e"] if cur else i["r"]
        for n in range(0, len(a), 3):
            if a[n] not in vistos:
                vistos.add(a[n])
                ed.append(a[n:n + 3])
    ed.sort()
    partes, pos = [], 0
    for ini, fim, kind in ed:
        partes += [xml[pos:ini], HLX if kind == 0 else RPRW if kind == 1 else ""]
        pos = fim
    partes.append(xml[pos:])
    novo = "".join(partes).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for info in src.infolist():
            out.writestr(info, novo if info.filename == "word/document.xml" else src.read(info),
                         compress_type=info.compress_type)
    return buf.getvalue()


def _anexo(dados: bytes, nome: str, mime: str) -> Response:
    return Response(dados, media_type=mime, headers={
        "Content-Disposition": f"attachment; filename=\"pauta.docx\"; filename*=UTF-8''{quote(nome)}"})


def _limpa_xml(txt: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt or "")


def gerar_docx_novo(nome: str, itens: List[PautaItem], marcas: dict) -> bytes:
    """DOCX gerado do zero (clientes novos ou editados): pautas numeradas, as usadas em amarelo."""
    if _docx is None:
        raise HTTPException(503, "Exportação indisponível no servidor (falta o pacote python-docx)")
    d = _docx.Document()
    d.styles["Normal"].font.name = "Calibri"
    d.styles["Normal"].font.size = Pt(11)
    t = d.add_paragraph()
    t.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = t.add_run("Pauta de Publicações para Mídias Sociais")
    r.bold = True
    r.font.size = Pt(16)
    c = d.add_paragraph()
    c.add_run("Nome do cliente: ").bold = True
    c.add_run(_limpa_xml(nome))
    d.add_paragraph("As pautas já utilizadas aparecem marcadas em amarelo.")
    tb = d.add_table(rows=1, cols=2)
    tb.style = "Table Grid"
    for cel, tx in zip(tb.rows[0].cells, ("Nº", "Pauta")):
        cel.paragraphs[0].add_run(tx).bold = True
    for n, i in enumerate(itens, 1):
        usada = bool(marcas.get(i.chave))
        a, b = tb.add_row().cells
        a.paragraphs[0].add_run(str(n)).bold = True
        p = b.paragraphs[0]
        p.add_run("Título: ").bold = True
        rt = p.add_run(_limpa_xml(i.titulo))
        rt.bold = True
        corpo = []
        if i.descricao:
            q = b.add_paragraph()
            q.add_run("Descrição:").bold = True
            for linha in _limpa_xml(i.descricao).split("\n"):
                corpo.append(b.add_paragraph().add_run(linha))
        if i.extra:
            q = b.add_paragraph()
            corpo.append(q.add_run(_limpa_xml(i.extra)))
        if usada:
            for run in [rt] + corpo:
                run.font.highlight_color = WD_COLOR_INDEX.YELLOW
    for row in tb.rows:
        row.cells[0].width = Cm(1.4)
        row.cells[1].width = Cm(15.6)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _docx_do_grupo(g: PautaGrupo, itens: List[PautaItem], marcas: dict) -> bytes:
    arq = DIR / "docs" / (g.id + ".docx")
    if not g.editado and arq.exists() and itens and all(i.meta for i in itens):
        try:
            leg = {"id": g.id, "itens": []}
            for i in itens:
                m = json.loads(i.meta)
                leg["itens"].append({"k": i.chave, "u": m["u"], "e": m["e"], "r": m["r"]})
            return gerar_docx(leg, marcas)
        except Exception:
            log.exception("falha ao gerar o DOCX original de %s; usando o DOCX novo", g.id)
    return gerar_docx_novo(g.nome, itens, marcas)


def _nome(g) -> str:
    n = g["n"] if isinstance(g, dict) else g.nome
    return re.sub(r'[\\/:*?"<>|&]', "", n) + " - pauta marcada.docx"


@router.get("/pautas-todos.zip")
def baixar_todos(_: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for g in _grupos(db):
            itens = _itens(db, g.id)
            z.writestr(_nome(g), _docx_do_grupo(g, itens, _marcas(db, g.id, itens)))
    return Response(buf.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": "attachment; filename=\"pautas.zip\"; filename*=UTF-8\'\'" + quote("Pautas marcadas - todos os clientes.zip")})


@router.get("/pautas/{gid}/docx")
def baixar(gid: str, _: Usuario = Depends(so_admin), db: Session = Depends(get_db)):
    g = _grupo(db, gid)
    itens = _itens(db, gid)
    return _anexo(_docx_do_grupo(g, itens, _marcas(db, gid, itens)), _nome(g), DOCX_MIME)


# ---------- preferencias por login ----------
RE_CHAVE = re.compile(r"^[a-z0-9_-]{1,40}$")


class Pref(BaseModel):
    valor: Any


@router.get("/preferencias/{chave}")
def ler_pref(chave: str, u: Usuario = Depends(usuario_atual), db: Session = Depends(get_db)):
    if not RE_CHAVE.match(chave):
        raise HTTPException(400, "Chave invalida")
    r = db.query(Preferencia).filter_by(usuario_id=u.id, chave=chave).first()
    return {"valor": json.loads(r.valor) if r else None}


@router.put("/preferencias/{chave}")
def gravar_pref(chave: str, dados: Pref, u: Usuario = Depends(usuario_atual), db: Session = Depends(get_db)):
    if not RE_CHAVE.match(chave):
        raise HTTPException(400, "Chave invalida")
    txt = json.dumps(dados.valor, ensure_ascii=False)
    if len(txt) > 1_000_000:
        raise HTTPException(413, "Dados grandes demais")
    r = db.query(Preferencia).filter_by(usuario_id=u.id, chave=chave).first()
    if r:
        r.valor = txt
    else:
        db.add(Preferencia(usuario_id=u.id, chave=chave, valor=txt))
    db.commit()
    return {"ok": True}