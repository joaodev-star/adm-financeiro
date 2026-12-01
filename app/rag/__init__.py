"""ETAPA 3 — Consulta ao banco de dados com RAG (Retrieval-Augmented Generation).

Fluxo do agente de consulta:
1. RECUPERAR: busca na base de conhecimento os documentos mais relevantes
   - RAG simples: por palavras-chave (ranking BM25);
   - RAG semântico: por significado (embeddings do Gemini + similaridade de cosseno);
2. AUMENTAR: monta o contexto com os documentos encontrados;
3. GERAR: o Gemini elabora a resposta usando somente esse contexto.
"""
