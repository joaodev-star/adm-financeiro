"""Agente de consulta: RECUPERAR -> AUMENTAR (contexto) -> GERAR (Gemini)."""
import asyncio
import time

from sqlalchemy.orm import Session

from app.config import RAG_TOP_K
from app.rag import embeddings, simples
from app.rag.documentos import TIPOS_DOCUMENTO, Documento, montar_documentos
from app.rag.gerador import gerar_resposta
from app.rag.ia import ErroIA, agora

MODOS = {
    "simples": {"nome": "RAG Simples", "metodo": "Busca por palavras-chave (ranking BM25)"},
    "semantico": {"nome": "RAG Semântico", "metodo": "Busca por significado (embeddings + similaridade de cosseno)"},
}


def _ms(inicio: float) -> int:
    return int((time.perf_counter() - inicio) * 1000)


def _documentos_json(encontrados: list[tuple[Documento, float]], modo: str) -> list[dict]:
    maior = max((nota for _, nota in encontrados), default=0) or 1
    casas = 3 if modo == "semantico" else 2
    return [
        {
            "chave": d.chave,
            "tipo": d.tipo,
            "tipoRotulo": TIPOS_DOCUMENTO.get(d.tipo, d.tipo),
            "titulo": d.titulo,
            "texto": d.texto,
            "link": d.link,
            "nota": round(nota, 4),
            "notaRotulo": f"{nota:.{casas}f}".replace(".", ","),
            "notaRelativa": round(max(nota, 0) / maior, 3),
        }
        for d, nota in encontrados
    ]


def _resultado_base(modo: str) -> dict:
    return {
        "modo": modo, **MODOS[modo], "resposta": None, "modeloLLM": None, "documentos": [],
        "detalhes": {}, "tempoBuscaMs": 0, "tempoRespostaMs": 0, "erro": None,
    }


async def _rag_simples(pergunta: str, documentos: list[Documento]) -> dict:
    resultado = _resultado_base("simples")
    inicio = time.perf_counter()
    termos, encontrados = simples.buscar(pergunta, documentos, RAG_TOP_K)
    resultado["tempoBuscaMs"] = _ms(inicio)
    resultado["documentos"] = _documentos_json(encontrados, "simples")
    resultado["detalhes"] = {"termos": termos, "documentosNaBase": len(documentos)}

    if not encontrados:
        if termos:
            resultado["resposta"] = (
                "Não encontrei nenhum registro que contenha as palavras-chave da pergunta "
                f"({', '.join(termos)}). A busca simples só acha textos com as mesmas palavras: "
                "tente usar nomes, números de nota ou categorias como aparecem no sistema, "
                "ou use o RAG semântico, que entende sinônimos."
            )
        else:
            resultado["resposta"] = "A pergunta não tem palavras-chave para buscar. Tente ser mais específico."
        resultado["detalhes"]["llmAcionado"] = False
        return resultado

    inicio = time.perf_counter()
    try:
        resultado["resposta"], resultado["modeloLLM"] = await gerar_resposta(pergunta, "simples", encontrados)
    except ErroIA as erro:
        resultado["erro"] = erro.mensagem
    resultado["tempoRespostaMs"] = _ms(inicio)
    resultado["detalhes"]["llmAcionado"] = True
    return resultado


async def _rag_semantico(db: Session, pergunta: str, documentos: list[Documento]) -> dict:
    resultado = _resultado_base("semantico")
    inicio = time.perf_counter()
    try:
        busca = await embeddings.buscar(db, pergunta, documentos, RAG_TOP_K)
    except ErroIA as erro:
        resultado["erro"] = erro.mensagem
        resultado["tempoBuscaMs"] = _ms(inicio)
        return resultado
    resultado["tempoBuscaMs"] = _ms(inicio)
    encontrados = busca["resultados"]
    resultado["documentos"] = _documentos_json(encontrados, "semantico")
    resultado["detalhes"] = {
        "modeloEmbedding": busca["modelo"],
        "dimensoes": busca["dimensoes"],
        "documentosIndexados": busca["indexados"],
        "embeddingsNovos": busca["novos"],
        "llmAcionado": True,
    }
    inicio = time.perf_counter()
    try:
        resultado["resposta"], resultado["modeloLLM"] = await gerar_resposta(pergunta, "semantico", encontrados)
    except ErroIA as erro:
        resultado["erro"] = erro.mensagem
    resultado["tempoRespostaMs"] = _ms(inicio)
    return resultado


async def consultar(db: Session, pergunta: str, modo: str) -> dict:
    pergunta = " ".join(pergunta.split())
    documentos = montar_documentos(db)
    tarefas = []
    if modo in ("simples", "comparar"):
        tarefas.append(_rag_simples(pergunta, documentos))
    if modo in ("semantico", "comparar"):
        tarefas.append(_rag_semantico(db, pergunta, documentos))
    resultados = await asyncio.gather(*tarefas)
    return {
        "pergunta": pergunta,
        "modo": modo,
        "geradoEm": agora().strftime("%d/%m/%Y %H:%M"),
        "resultados": {r["modo"]: r for r in resultados},
    }
