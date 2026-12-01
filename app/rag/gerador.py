"""Etapa de GERAÇÃO do RAG: o Gemini escreve a resposta a partir do contexto."""
import logging

from google.genai import errors, types

from app.rag.documentos import Documento
from app.rag.ia import CODIGOS_PARA_TENTAR_OUTRO, ErroIA, hoje, modelos_geracao, obter_cliente, traduzir_erro
from app.utils import data_br

logger = logging.getLogger("adm_financeiro.rag")

INSTRUCAO_SISTEMA = """Você é o agente de consulta do Projeto Adm-Financeiro, um sistema de contas a pagar e a receber de uma empresa do agronegócio.

Regras:
- Responda em português do Brasil usando SOMENTE as informações do CONTEXTO, que são registros recuperados do banco de dados.
- Se o contexto não tiver a informação pedida, diga claramente que não a encontrou nos registros recuperados e sugira como reformular a pergunta. Nunca invente nomes, valores, datas ou IDs.
- Prefira os totais que já aparecem calculados no contexto (documentos de resumo). Se precisar somar, confira a conta.
- Registros INATIVOS foram excluídos logicamente: deixe-os fora de totais e listas, a menos que a pergunta peça por eles.
- Cite os IDs dos registros usados, por exemplo "conta ID 3" ou "pessoa ID 4".
- Escreva valores como R$ 1.234,56 e datas como DD/MM/AAAA.
- Comece com a resposta direta em uma ou duas frases. Depois, se ajudar, detalhe em tópicos curtos (linhas começando com "- "). Use **negrito** só para destacar valores e nomes importantes. Não use tabelas nem títulos."""

NOMES_METODO = {
    "simples": "RAG simples (busca por palavras-chave com ranking BM25)",
    "semantico": "RAG semântico (busca por significado com embeddings e similaridade de cosseno)",
}


def montar_prompt(pergunta: str, modo: str, encontrados: list[tuple[Documento, float]]) -> str:
    blocos = [
        f"### Documento {posicao} — {documento.chave} — relevância {nota:.3f}\n{documento.conteudo}"
        for posicao, (documento, nota) in enumerate(encontrados, start=1)
    ]
    contexto = "\n\n".join(blocos) if blocos else "(nenhum documento recuperado)"
    return (
        f"Data de hoje: {data_br(hoje())}.\n"
        f"Método de recuperação: {NOMES_METODO.get(modo, modo)}.\n\n"
        f"CONTEXTO ({len(encontrados)} documento(s) recuperado(s) do banco de dados, do mais relevante para o menos relevante):\n\n"
        f"{contexto}\n\n"
        f"PERGUNTA DO USUÁRIO: {pergunta}"
    )


async def gerar_resposta(pergunta: str, modo: str, encontrados: list[tuple[Documento, float]]) -> tuple[str, str]:
    """Devolve (texto da resposta, modelo usado)."""
    cliente = obter_cliente()
    config = types.GenerateContentConfig(
        system_instruction=INSTRUCAO_SISTEMA,
        temperature=0.2,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    prompt = montar_prompt(pergunta, modo, encontrados)

    ultimo_erro: errors.APIError | None = None
    for modelo in modelos_geracao():
        try:
            resposta = await cliente.aio.models.generate_content(model=modelo, contents=prompt, config=config)
        except errors.APIError as erro:
            logger.warning("Falha no modelo %s: %s %s", modelo, erro.code, erro.message)
            if erro.code in CODIGOS_PARA_TENTAR_OUTRO:
                ultimo_erro = erro
                continue
            raise traduzir_erro(erro) from erro
        texto = (resposta.text or "").strip()
        if not texto:
            raise ErroIA("O Gemini não devolveu uma resposta. Tente novamente.")
        return texto, modelo
    raise traduzir_erro(ultimo_erro)
