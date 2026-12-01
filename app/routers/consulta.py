"""ETAPA 3 — Tela e API da consulta com RAG (simples e com embeddings)."""
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import GEMINI_API_KEY, GEMINI_EMBEDDING_MODEL, RAG_TOP_K
from app.database import get_db
from app.rag import embeddings
from app.rag.agente import consultar
from app.rag.documentos import montar_documentos
from app.rag.ia import ErroIA
from app.templating import render

router = APIRouter()

EXEMPLOS = [
    "Quanto tenho a pagar no total e quanto ainda está em aberto?",
    "Quais parcelas vencem em dezembro de 2026?",
    "Quanto foi gasto com combustível?",
    "Quanto gastei com encanamento?",
    "Qual fornecedor recebe mais dinheiro da empresa?",
    "Quais notas fiscais foram lançadas e de quais fornecedores?",
]


class Pergunta(BaseModel):
    pergunta: str = Field(min_length=3, max_length=500)
    modo: Literal["simples", "semantico", "comparar"] = "comparar"


def _status(db: Session) -> dict:
    return {
        "documentosNaBase": len(montar_documentos(db)),
        "topK": RAG_TOP_K,
        "modeloConfigurado": GEMINI_EMBEDDING_MODEL,
        **embeddings.status_indice(db),
    }


@router.get("/consulta")
def tela(request: Request, db: Session = Depends(get_db)):
    return render(request, "consulta.html", {
        "chave_configurada": bool(GEMINI_API_KEY),
        "exemplos": EXEMPLOS,
        "status": _status(db),
    })


@router.post("/api/consulta")
async def perguntar(dados: Pergunta, db: Session = Depends(get_db)):
    """Responde uma pergunta sobre o banco com RAG simples, semântico ou os dois."""
    resposta = await consultar(db, dados.pergunta, dados.modo)
    resposta["status"] = _status(db)
    return resposta


@router.get("/api/consulta/indice")
def indice(db: Session = Depends(get_db)):
    """Situação da base de conhecimento e do índice vetorial."""
    return _status(db)


@router.post("/api/consulta/reindexar")
async def reindexar(db: Session = Depends(get_db)):
    """Refaz os embeddings de todos os documentos."""
    try:
        resultado = await embeddings.indexar(db, montar_documentos(db), forcar=True)
    except ErroIA as erro:
        return JSONResponse(status_code=502, content={"detail": erro.mensagem})
    return {**resultado, "status": _status(db)}
