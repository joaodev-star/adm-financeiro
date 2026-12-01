"""RAG SEMÂNTICO: recuperação por significado com embeddings do Gemini.

1. INDEXAÇÃO: cada documento da base de conhecimento vira um vetor de números
   (embedding) que representa o seu significado. Os vetores ficam guardados na
   tabela rag_embeddings, junto com um hash do texto: só documentos novos ou
   alterados geram embedding de novo.
2. BUSCA: a pergunta também vira um vetor e é comparada com todos os
   documentos pela similaridade de cosseno (1 = mesmo sentido, 0 = sem relação).
3. Os documentos mais parecidos vão para o contexto do LLM.

Por comparar significados, encontra "combustível" em uma nota de óleo diesel
ou "reforma" em uma compra de canos, mesmo sem as palavras serem iguais.
"""
import asyncio
import hashlib
import json
import logging
import math
import operator
from collections import Counter
from typing import Dict, List, Optional, Tuple

from google.genai import errors, types
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import GEMINI_EMBEDDING_FALLBACK, GEMINI_EMBEDDING_MODEL, RAG_DIMENSOES
from app.models import RagEmbedding
from app.rag.documentos import Documento
from app.rag.ia import CODIGOS_PARA_TENTAR_OUTRO, ErroIA, agora, obter_cliente, traduzir_erro

logger = logging.getLogger("adm_financeiro.rag")

_LOTE = 50  # documentos por requisição de embedding
_trava = asyncio.Lock()  # evita duas indexações ao mesmo tempo


def _usa_task_type(modelo: str) -> bool:
    """O gemini-embedding-001 recebe o tipo de tarefa na configuração;
    o gemini-embedding-2 recebe o tipo de tarefa escrito no próprio texto."""
    return modelo.startswith(("gemini-embedding-001", "text-embedding"))


def _normalizar(vetor: List[float]) -> List[float]:
    norma = math.sqrt(sum(x * x for x in vetor))
    return [x / norma for x in vetor] if norma else list(vetor)


def cosseno(a: List[float], b: List[float]) -> float:
    """Os vetores já estão normalizados, então o cosseno é o produto escalar."""
    return sum(map(operator.mul, a, b))


def _hash(documento: Documento, modelo: str) -> str:
    base = f"{modelo}|{RAG_DIMENSOES}|{documento.conteudo}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


async def _gerar_embeddings(
    modelo: str, textos: List[str], titulos: List[Optional[str]], consulta: bool
) -> List[List[float]]:
    cliente = obter_cliente()
    vetores: List[List[float]] = []
    for inicio in range(0, len(textos), _LOTE):
        lote = textos[inicio : inicio + _LOTE]
        lote_titulos = titulos[inicio : inicio + _LOTE]
        if _usa_task_type(modelo):
            entradas = lote
            config = types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY" if consulta else "RETRIEVAL_DOCUMENT",
                output_dimensionality=RAG_DIMENSOES,
            )
        else:
            if consulta:
                entradas = [f"task: question answering | query: {t}" for t in lote]
            else:
                entradas = [f"title: {ti or 'none'} | text: {t}" for t, ti in zip(lote, lote_titulos)]
            config = types.EmbedContentConfig(output_dimensionality=RAG_DIMENSOES)

        # Um Content por texto: assim cada texto gera o seu próprio vetor.
        conteudos = [types.Content(parts=[types.Part(text=t)]) for t in entradas]
        resposta = await cliente.aio.models.embed_content(model=modelo, contents=conteudos, config=config)
        embeddings = resposta.embeddings or []
        if len(embeddings) != len(lote):
            raise ErroIA("O Gemini devolveu uma quantidade inesperada de embeddings.")
        vetores.extend(_normalizar(list(e.values or [])) for e in embeddings)
    return vetores


def _modelo_do_indice(db: Session) -> Optional[str]:
    modelos = Counter(db.scalars(select(RagEmbedding.modelo)))
    return modelos.most_common(1)[0][0] if modelos else None


async def _sincronizar(db: Session, documentos: List[Documento], modelo: str, forcar: bool) -> int:
    """Gera embeddings só do que é novo ou mudou; remove o que não existe mais."""
    existentes: Dict[str, RagEmbedding] = {r.chave: r for r in db.scalars(select(RagEmbedding))}
    atuais = {d.chave for d in documentos}
    for chave, registro in existentes.items():
        if chave not in atuais:
            db.delete(registro)

    pendentes: List[Tuple[Documento, str]] = []
    for documento in documentos:
        novo_hash = _hash(documento, modelo)
        registro = existentes.get(documento.chave)
        if forcar or registro is None or registro.hash != novo_hash:
            pendentes.append((documento, novo_hash))

    if pendentes:
        vetores = await _gerar_embeddings(
            modelo, [d.conteudo for d, _ in pendentes], [d.titulo for d, _ in pendentes], consulta=False
        )
        momento = agora()
        for (documento, novo_hash), vetor in zip(pendentes, vetores):
            registro = existentes.get(documento.chave)
            if registro is None:
                registro = RagEmbedding(chave=documento.chave)
                db.add(registro)
            registro.tipo = documento.tipo
            registro.hash = novo_hash
            registro.modelo = modelo
            registro.dimensoes = len(vetor)
            registro.vetor = json.dumps([round(x, 6) for x in vetor])
            registro.atualizado_em = momento
    db.commit()
    return len(pendentes)


def _modelos_configurados() -> List[str]:
    return list(dict.fromkeys([GEMINI_EMBEDDING_MODEL, *GEMINI_EMBEDDING_FALLBACK]))


def _ordem_modelos(db: Session) -> List[str]:
    """Começa pelo modelo que já está no índice, para não refazer tudo à toa."""
    modelos = _modelos_configurados()
    atual = _modelo_do_indice(db)
    if atual in modelos:
        modelos = [atual] + [m for m in modelos if m != atual]
    return modelos


def _erro_final(erro: Optional[errors.APIError]) -> ErroIA:
    if erro is not None and erro.code == 404:
        return ErroIA("Nenhum modelo de embedding configurado foi encontrado. Ajuste GEMINI_EMBEDDING_MODEL.")
    return traduzir_erro(erro, "de embedding")


async def indexar(db: Session, documentos: List[Documento], forcar: bool = False) -> Dict[str, object]:
    """Atualiza o índice vetorial sem fazer busca (botão "Atualizar índice")."""
    async with _trava:
        ultimo_erro = None
        # Ao refazer tudo, volta a tentar primeiro o modelo configurado.
        modelos = _modelos_configurados() if forcar else _ordem_modelos(db)
        for modelo in modelos:
            try:
                novos = await _sincronizar(db, documentos, modelo, forcar)
                return {"modelo": modelo, "novos": novos}
            except errors.APIError as erro:
                db.rollback()
                logger.warning("Falha no embedding %s: %s %s", modelo, erro.code, erro.message)
                if erro.code in CODIGOS_PARA_TENTAR_OUTRO:
                    ultimo_erro = erro
                    continue
                raise traduzir_erro(erro, "de embedding") from erro
            except Exception:
                db.rollback()
                raise
        raise _erro_final(ultimo_erro)


async def buscar(
    db: Session, pergunta: str, documentos: List[Documento], top_k: int
) -> Dict[str, object]:
    """Atualiza o índice, gera o embedding da pergunta e ordena por similaridade."""
    async with _trava:
        ultimo_erro = None
        for modelo in _ordem_modelos(db):
            try:
                novos = await _sincronizar(db, documentos, modelo, forcar=False)
                [vetor_pergunta] = await _gerar_embeddings(modelo, [pergunta], [None], consulta=True)
            except errors.APIError as erro:
                db.rollback()
                logger.warning("Falha no embedding %s: %s %s", modelo, erro.code, erro.message)
                if erro.code in CODIGOS_PARA_TENTAR_OUTRO:
                    ultimo_erro = erro
                    continue
                raise traduzir_erro(erro, "de embedding") from erro
            except Exception:
                db.rollback()
                raise

            indice = {r.chave: json.loads(r.vetor) for r in db.scalars(select(RagEmbedding))}
            notas = [(d, cosseno(vetor_pergunta, indice[d.chave])) for d in documentos if d.chave in indice]
            notas.sort(key=lambda x: x[1], reverse=True)
            return {
                "modelo": modelo,
                "dimensoes": len(vetor_pergunta),
                "novos": novos,
                "indexados": len(indice),
                "resultados": notas[:top_k],
            }
        raise _erro_final(ultimo_erro)


def status_indice(db: Session) -> Dict[str, object]:
    registros = list(db.scalars(select(RagEmbedding)))
    if not registros:
        return {"indexados": 0, "modelo": None, "dimensoes": None, "atualizadoEm": None}
    ultimo = max(r.atualizado_em for r in registros)
    return {
        "indexados": len(registros),
        "modelo": Counter(r.modelo for r in registros).most_common(1)[0][0],
        "dimensoes": registros[0].dimensoes,
        "atualizadoEm": ultimo.strftime("%d/%m/%Y %H:%M"),
    }
