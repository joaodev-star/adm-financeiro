"""Acesso ao Gemini usado pelo RAG: cliente, ordem dos modelos e mensagens de erro."""
from datetime import date, datetime, timedelta, timezone

from google import genai
from google.genai import errors

from app.config import GEMINI_API_KEY, GEMINI_FALLBACK_MODELS, GEMINI_MODEL

# Erros em que vale tentar o próximo modelo da lista:
# 404 = modelo não existe, 429 = limite de uso, 500/503 = instabilidade do serviço.
CODIGOS_PARA_TENTAR_OUTRO = {404, 429, 500, 503}

_cliente: genai.Client | None = None
_FUSO_BRASILIA = timezone(timedelta(hours=-3))


class ErroIA(Exception):
    """Erro com mensagem pronta para mostrar ao usuário."""

    def __init__(self, mensagem: str) -> None:
        super().__init__(mensagem)
        self.mensagem = mensagem


def agora() -> datetime:
    """Data e hora de Brasília (o servidor da hospedagem roda em UTC)."""
    return datetime.now(_FUSO_BRASILIA).replace(tzinfo=None)


def hoje() -> date:
    return agora().date()


def obter_cliente() -> genai.Client:
    global _cliente
    if not GEMINI_API_KEY:
        raise ErroIA("Chave do Gemini não configurada (variável GEMINI_API_KEY).")
    if _cliente is None:
        _cliente = genai.Client(api_key=GEMINI_API_KEY)
    return _cliente


def modelos_geracao() -> list[str]:
    return list(dict.fromkeys([GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]))


def traduzir_erro(erro: errors.APIError | None, contexto: str = "do Gemini") -> ErroIA:
    if erro is None:
        return ErroIA(f"Não foi possível usar nenhum modelo {contexto}.")
    mensagem = (erro.message or "").lower()
    if erro.code in (401, 403) or (erro.code == 400 and "api key" in mensagem):
        return ErroIA("Chave do Gemini inválida ou sem permissão.")
    if erro.code == 404:
        return ErroIA(f"Nenhum modelo {contexto} configurado foi encontrado.")
    if erro.code == 429:
        return ErroIA("Limite de uso da API do Gemini atingido. Aguarde cerca de um minuto e tente novamente.")
    if erro.code >= 500:
        return ErroIA("O Gemini está indisponível no momento. Tente novamente em instantes.")
    return ErroIA(f"Erro na API do Gemini ({erro.code}): {erro.message}")
