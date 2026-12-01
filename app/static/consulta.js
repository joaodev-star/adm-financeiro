"use strict";

// Consulta com RAG: envia a pergunta e mostra a resposta e os documentos recuperados.
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("form-consulta");
  const campo = $("pergunta");
  const botao = $("btn-perguntar");
  const textoBotao = $("btn-perguntar-texto");
  const iconeBotao = $("icone-perguntar");
  const caixaErro = $("erro-consulta");
  const area = $("area-resultado");
  const cartoes = $("cartoes-resultado");
  const statusIndice = $("status-indice");
  const botaoReindexar = $("btn-reindexar");

  const ICONES = { simples: "bi-fonts", semantico: "bi-diagram-3" };
  const CORES_TIPO = { CONTA: "text-bg-primary", PESSOA: "text-bg-info", CLASSIFICACAO: "text-bg-warning", RESUMO: "text-bg-dark" };

  /* ---------- Utilidades ---------- */

  function criar(tag, atributos = {}, ...filhos) {
    const el = document.createElement(tag);
    for (const [nome, valor] of Object.entries(atributos)) {
      if (valor === null || valor === undefined || valor === false) continue;
      if (nome === "classe") el.className = valor;
      else el.setAttribute(nome, valor);
    }
    for (const filho of filhos.flat()) {
      if (filho === null || filho === undefined || filho === false) continue;
      el.append(filho instanceof Node ? filho : String(filho));
    }
    return el;
  }

  function tempo(ms) {
    if (!ms) return "0 ms";
    return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1).replace(".", ",")} s`;
  }

  // Texto com **negrito** -> nós de texto e <strong> (sem innerHTML).
  function inline(texto) {
    const partes = String(texto).split(/(\*\*[^*]+\*\*)/g);
    return partes.filter(Boolean).map((p) =>
      p.startsWith("**") && p.endsWith("**") && p.length > 4 ? criar("strong", {}, p.slice(2, -2)) : document.createTextNode(p.replace(/\*\*/g, ""))
    );
  }

  // Markdown mínimo: parágrafos, listas com "- " ou "1. " e negrito.
  function markdown(texto) {
    const fragmento = document.createDocumentFragment();
    let lista = null;
    let tipoLista = "";
    for (const bruta of String(texto || "").split(/\r?\n/)) {
      const linha = bruta.trim();
      const item = /^([-*•]|\d+[.)])\s+(.*)$/.exec(linha);
      if (item) {
        const tipo = /^\d/.test(item[1]) ? "ol" : "ul";
        if (!lista || tipo !== tipoLista) {
          lista = criar(tipo, { classe: "mb-2" });
          tipoLista = tipo;
          fragmento.append(lista);
        }
        lista.append(criar("li", {}, inline(item[2])));
        continue;
      }
      lista = null;
      if (!linha) continue;
      const titulo = /^#{1,6}\s+(.*)$/.exec(linha);
      fragmento.append(criar("p", { classe: "mb-2" }, titulo ? criar("strong", {}, inline(titulo[1])) : inline(linha)));
    }
    return fragmento;
  }

  function mostrarErro(mensagem) {
    caixaErro.textContent = mensagem;
    caixaErro.hidden = false;
  }

  async function chamarApi(url, opcoes) {
    let resposta;
    try {
      resposta = await fetch(url, opcoes);
    } catch {
      throw new Error("Não foi possível falar com o servidor. Confira se ele está rodando.");
    }
    if (resposta.status === 401 || (resposta.redirected && new URL(resposta.url).pathname === "/login")) {
      window.location.href = "/login";
      throw new Error("Sua sessão expirou. Entre novamente.");
    }
    const corpo = await resposta.json().catch(() => null);
    if (!resposta.ok) {
      if (corpo && typeof corpo.detail === "string") throw new Error(corpo.detail);
      if (resposta.status === 422) throw new Error("Escreva uma pergunta entre 3 e 500 caracteres.");
      throw new Error(`O servidor respondeu com erro ${resposta.status}.`);
    }
    return corpo;
  }

  /* ---------- Status do índice ---------- */

  function atualizarStatus(s) {
    if (s) {
      statusIndice.dataset.documentos = s.documentosNaBase;
      statusIndice.dataset.indexados = s.indexados;
      statusIndice.dataset.modelo = s.modelo || s.modeloConfigurado || "";
      statusIndice.dataset.dimensoes = s.dimensoes || "";
      statusIndice.dataset.atualizado = s.atualizadoEm || "";
    }
    const d = statusIndice.dataset;
    let texto = `Base de conhecimento: ${d.documentos} documento(s) montados a partir do banco · `;
    if (Number(d.indexados) > 0) {
      texto += `Índice vetorial: ${d.indexados} embedding(s) (${d.modelo}, ${d.dimensoes} dimensões)`;
      if (d.atualizado) texto += `, atualizado em ${d.atualizado}`;
    } else {
      texto += "Índice vetorial ainda vazio: ele é criado na primeira busca semântica";
    }
    statusIndice.textContent = texto + ".";
  }

  botaoReindexar.addEventListener("click", async () => {
    botaoReindexar.disabled = true;
    const original = botaoReindexar.innerHTML;
    botaoReindexar.textContent = "Gerando embeddings…";
    try {
      const corpo = await chamarApi("/api/consulta/reindexar", { method: "POST" });
      atualizarStatus(corpo.status);
      botaoReindexar.textContent = `Índice refeito: ${corpo.novos} embedding(s) gerado(s)`;
      setTimeout(() => (botaoReindexar.innerHTML = original), 3000);
    } catch (erro) {
      mostrarErro(erro.message);
      botaoReindexar.innerHTML = original;
    } finally {
      botaoReindexar.disabled = false;
    }
  });

  /* ---------- Resultado ---------- */

  function colunas(qtd) {
    return qtd > 1 ? "col-lg-6" : "col-12";
  }

  function cartaoCarregando(modo, nome, qtd) {
    return criar(
      "div",
      { classe: colunas(qtd) },
      criar(
        "article",
        { classe: "card h-100 mb-0 cartao-rag" },
        criar("div", { classe: "card-header fw-semibold" }, criar("i", { classe: `bi ${ICONES[modo]} me-2` }), nome),
        criar(
          "div",
          { classe: "card-body d-flex align-items-center gap-2 text-body-secondary" },
          criar("span", { classe: "spinner-border spinner-border-sm", "aria-hidden": "true" }),
          modo === "semantico" ? "Gerando embeddings, buscando por similaridade e escrevendo a resposta…" : "Buscando por palavras-chave e escrevendo a resposta…"
        )
      )
    );
  }

  function blocoDetalhes(r) {
    const d = r.detalhes || {};
    if (r.modo === "simples") {
      const termos = d.termos || [];
      return criar(
        "div",
        { classe: "small mb-3" },
        criar("span", { classe: "text-body-secondary me-1" }, "Termos buscados:"),
        termos.length ? termos.map((t) => criar("span", { classe: "badge text-bg-light border me-1 fw-normal" }, t)) : "nenhum"
      );
    }
    if (!d.modeloEmbedding) return null;
    return criar(
      "div",
      { classe: "small text-body-secondary mb-3" },
      `Embedding: ${d.modeloEmbedding} · ${d.dimensoes} dimensões · ${d.documentosIndexados} documento(s) no índice`,
      d.embeddingsNovos ? ` · ${d.embeddingsNovos} embedding(s) novo(s) nesta consulta` : ""
    );
  }

  function listaDocumentos(r) {
    const docs = r.documentos || [];
    const titulo = criar(
      "h3",
      { classe: "h6 mt-3 mb-2" },
      `Documentos recuperados (${docs.length})`,
      criar("span", { classe: "fw-normal small text-body-secondary ms-2" }, r.modo === "simples" ? "nota BM25" : "similaridade de cosseno")
    );
    if (!docs.length) return [titulo, criar("p", { classe: "small text-body-secondary mb-0" }, "Nenhum documento recuperado.")];
    const lista = criar(
      "ol",
      { classe: "list-unstyled mb-0 lista-docs" },
      docs.map((doc, i) =>
        criar(
          "li",
          {},
          criar(
            "details",
            {},
            criar(
              "summary",
              {},
              criar("span", { classe: "posicao" }, `${i + 1}`),
              criar(
                "span",
                { classe: "doc-info" },
                criar("span", { classe: `badge ${CORES_TIPO[doc.tipo] || "text-bg-secondary"} me-1` }, doc.tipoRotulo),
                criar("span", { classe: "doc-titulo" }, doc.titulo)
              ),
              criar(
                "span",
                { classe: "doc-nota" },
                criar("span", { classe: "barra", "aria-hidden": "true" }, criar("span", { style: `width:${Math.round(doc.notaRelativa * 100)}%` })),
                criar("span", { classe: "valor" }, doc.notaRotulo)
              )
            ),
            criar(
              "div",
              { classe: "doc-texto" },
              criar("pre", {}, doc.texto),
              doc.link ? criar("a", { href: doc.link, classe: "small" }, "Abrir no sistema") : null
            )
          )
        )
      )
    );
    return [titulo, lista];
  }

  function cartaoResultado(r, qtd) {
    const tempos = criar(
      "span",
      { classe: "small text-body-secondary fw-normal" },
      `busca ${tempo(r.tempoBuscaMs)}`,
      r.tempoRespostaMs ? ` · resposta ${tempo(r.tempoRespostaMs)}` : ""
    );
    const corpo = criar("div", { classe: "card-body" });
    corpo.append(blocoDetalhes(r) || "");
    corpo.append(criar("h3", { classe: "h6 mb-2" }, "Resposta do agente"));
    if (r.erro) {
      corpo.append(criar("div", { classe: "alert alert-danger mb-2" }, r.erro));
    }
    if (r.resposta) {
      corpo.append(criar("div", { classe: "resposta-llm" }, markdown(r.resposta)));
    }
    const d = r.detalhes || {};
    if (r.modeloLLM) {
      corpo.append(criar("p", { classe: "small text-body-secondary mb-0" }, criar("i", { classe: "bi bi-stars me-1" }), `Resposta elaborada por ${r.modeloLLM}`));
    } else if (d.llmAcionado === false) {
      corpo.append(criar("p", { classe: "small text-body-secondary mb-0" }, "LLM não acionado: nenhum documento recuperado."));
    }
    corpo.append(...listaDocumentos(r));

    return criar(
      "div",
      { classe: colunas(qtd) },
      criar(
        "article",
        { classe: `card h-100 mb-0 cartao-rag cartao-${r.modo}` },
        criar(
          "div",
          { classe: "card-header d-flex flex-wrap justify-content-between align-items-center gap-2" },
          criar(
            "div",
            {},
            criar("div", { classe: "fw-semibold" }, criar("i", { classe: `bi ${ICONES[r.modo]} me-2` }), r.nome),
            criar("div", { classe: "small text-muted" }, r.metodo)
          ),
          tempos
        ),
        corpo
      )
    );
  }

  function modoEscolhido() {
    const marcado = form.querySelector("input[name=modo]:checked");
    return marcado ? marcado.value : "comparar";
  }

  function carregando(ativo) {
    botao.disabled = ativo;
    botao.setAttribute("aria-busy", String(ativo));
    textoBotao.textContent = ativo ? "Consultando…" : "Perguntar";
    iconeBotao.className = ativo ? "spinner-border spinner-border-sm" : "bi bi-send";
  }

  async function perguntar() {
    const pergunta = campo.value.trim();
    caixaErro.hidden = true;
    if (pergunta.length < 3) {
      mostrarErro("Escreva uma pergunta (mínimo de 3 caracteres).");
      campo.focus();
      return;
    }
    const modo = modoEscolhido();
    const modos = modo === "comparar" ? ["simples", "semantico"] : [modo];
    const nomes = { simples: "RAG Simples", semantico: "RAG Semântico" };

    $("resultado-pergunta").textContent = pergunta;
    $("resultado-quando").textContent = "";
    cartoes.replaceChildren(...modos.map((m) => cartaoCarregando(m, nomes[m], modos.length)));
    area.hidden = false;
    carregando(true);
    try {
      const corpo = await chamarApi("/api/consulta", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pergunta, modo }),
      });
      $("resultado-pergunta").textContent = corpo.pergunta;
      $("resultado-quando").textContent = `Consulta feita em ${corpo.geradoEm}`;
      cartoes.replaceChildren(...modos.filter((m) => corpo.resultados[m]).map((m) => cartaoResultado(corpo.resultados[m], modos.length)));
      atualizarStatus(corpo.status);
    } catch (erro) {
      area.hidden = true;
      mostrarErro(erro.message);
    } finally {
      carregando(false);
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    perguntar();
  });
  campo.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!botao.disabled) perguntar();
    }
  });
  document.querySelectorAll(".chip-exemplo").forEach((chip) =>
    chip.addEventListener("click", () => {
      campo.value = chip.textContent.trim();
      campo.focus();
    })
  );

  atualizarStatus();
})();
