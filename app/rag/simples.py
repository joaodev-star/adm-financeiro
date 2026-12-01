"""RAG SIMPLES: recuperação por palavras-chave, sem vetores.

1. A pergunta é quebrada em palavras; acentos, maiúsculas e palavras vazias
   ("de", "qual", "quanto"...) são descartados e plurais viram singular.
2. Cada documento recebe uma nota BM25 (o mesmo cálculo de buscadores
   clássicos): pesa mais o termo que aparece mais vezes no documento e que é
   raro no restante da base.
3. Os documentos com maior nota vão para o contexto do LLM.

A limitação é proposital para comparar com o RAG semântico: aqui só são
encontrados documentos que contêm as mesmas palavras da pergunta.
"""
import math
import re
from collections import Counter

from app.rag.documentos import Documento
from app.utils import sem_acento

_K1 = 1.5
_B = 0.75

STOPWORDS = set(
    """
    a ao aos as ate com como da das de dela dele deles do dos e ela ele eles em entre era essa esse esta este
    eu foi foram ha isso isto ja la mais mas me mesmo meu meus minha minhas muito na nas nao nem no nos nossa
    nosso o os ou para pela pelas pelo pelos por qual quais quando quanta quantas quanto quantos que quem se
    sem ser seu seus so sobre sua suas tambem te tem temos tenho ter teve tinha um uma umas uns voce voces
    esta estao estou sao sera seria pode podem posso fazer faz feito existe existem algum alguma alguns
    algumas todo toda todos todas cada lista listar mostre mostrar me diga informe quero saber gostaria
    sistema banco dados registro registros
    """.split()
)


def _singular(token: str) -> str:
    """Stemmer leve de português: só tira plurais comuns."""
    if len(token) <= 3 or token.isdigit():
        return token
    if token.endswith("coes"):
        return token[:-4] + "cao"
    if token.endswith(("oes", "aes")):
        return token[:-3] + "ao"
    if token.endswith("ais"):
        return token[:-3] + "al"
    if token.endswith("eis"):
        return token[:-3] + "el"
    if token.endswith("ns"):
        return token[:-2] + "m"
    if token.endswith("es") and len(token) > 4 and token[-3] in "rzl":
        return token[:-2]
    if token.endswith("s"):
        return token[:-1]
    return token


def tokenizar(texto: str, remover_stopwords: bool = True) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", sem_acento(texto).lower())
    resultado = []
    for token in tokens:
        if remover_stopwords and (token in STOPWORDS or len(token) < 2):
            continue
        resultado.append(_singular(token))
        if token.isdigit() and len(token) > 1 and token.startswith("0"):
            resultado.append(str(int(token)))  # "000018733" também casa com "18733"
    return resultado


def buscar(
    pergunta: str, documentos: list[Documento], top_k: int
) -> tuple[list[str], list[tuple[Documento, float]]]:
    """Devolve (termos usados, [(documento, nota BM25)]) em ordem de relevância."""
    termos = list(dict.fromkeys(tokenizar(pergunta)))
    if not termos or not documentos:
        return termos, []

    # O título conta duas vezes: um termo no título pesa mais.
    tokens_docs = [tokenizar(f"{d.titulo} {d.titulo} {d.texto}", remover_stopwords=False) for d in documentos]
    frequencias = [Counter(tokens) for tokens in tokens_docs]
    tamanho_medio = sum(len(t) for t in tokens_docs) / len(tokens_docs) or 1
    total = len(documentos)

    idf = {}
    for termo in termos:
        com_termo = sum(1 for f in frequencias if termo in f)
        idf[termo] = math.log(1 + (total - com_termo + 0.5) / (com_termo + 0.5))

    notas = []
    for documento, freq, tokens in zip(documentos, frequencias, tokens_docs):
        nota = 0.0
        for termo in termos:
            tf = freq.get(termo, 0)
            if tf:
                nota += idf[termo] * tf * (_K1 + 1) / (tf + _K1 * (1 - _B + _B * len(tokens) / tamanho_medio))
        if nota > 0:
            notas.append((documento, nota))

    notas.sort(key=lambda x: x[1], reverse=True)
    return termos, notas[:top_k]
