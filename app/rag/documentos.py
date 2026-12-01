"""Base de conhecimento do RAG: transforma os registros do banco em documentos de texto.

Cada conta, pessoa e classificação vira um documento. Além deles há quatro
documentos de resumo com totais já calculados (geral, vencimentos por mês,
valores por classificação e valores por pessoa), para que perguntas como
"quanto tenho a pagar?" tenham a resposta pronta no contexto, sem depender
de o LLM somar valores.

Os documentos são montados a cada consulta, então refletem sempre o banco atual.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import STATUS_ATIVO, Classificacao, MovimentoContas, ParcelaContas, Pessoa
from app.rag.ia import hoje as hoje_brasilia
from app.utils import data_br, formatar_documento, moeda, normalizar, rotulo_documento

MESES = [
    "janeiro", "fevereiro", "março", "abril", "maio", "junho",
    "julho", "agosto", "setembro", "outubro", "novembro", "dezembro",
]
LIMITE_ITENS = 40  # itens listados por documento; o resto vira "e mais N"
LIMITE_TEXTO = 6000  # caracteres por documento (o embedding aceita ~2.000 tokens)
ZERO = Decimal("0.00")

# Subcategorias do enunciado: ajudam a busca a ligar "combustível" à MANUTENÇÃO E OPERAÇÃO etc.
SUBCATEGORIAS = {
    normalizar(nome): itens
    for nome, itens in {
        "INSUMOS AGRÍCOLAS": "Sementes; Fertilizantes; Defensivos Agrícolas; Corretivos",
        "MANUTENÇÃO E OPERAÇÃO": "Combustíveis e Lubrificantes; Peças, Parafusos, Componentes Mecânicos; "
        "Manutenção de Máquinas e Equipamentos; Pneus, Filtros, Correias; Ferramentas e Utensílios",
        "RECURSOS HUMANOS": "Mão de Obra Temporária; Salários e Encargos",
        "SERVIÇOS OPERACIONAIS": "Frete e Transporte; Colheita Terceirizada; Secagem e Armazenagem; "
        "Pulverização e Aplicação",
        "INFRAESTRUTURA E UTILIDADES": "Energia Elétrica; Arrendamento de Terras; Construções e Reformas; "
        "Materiais de Construção",
        "ADMINISTRATIVAS": "Honorários (Contábeis, Advocatícios, Agronômicos); Despesas Bancárias e Financeiras",
        "SEGUROS E PROTEÇÃO": "Seguro Agrícola; Seguro de Ativos (Máquinas/Veículos); Seguro Prestamista",
        "IMPOSTOS E TAXAS": "ITR, IPTU, IPVA, INCRA-CCIR",
        "INVESTIMENTOS": "Aquisição de Máquinas e Implementos; Aquisição de Veículos; Aquisição de Imóveis; "
        "Infraestrutura Rural",
    }.items()
}

TIPOS_DOCUMENTO = {"CONTA": "Conta", "PESSOA": "Pessoa", "CLASSIFICACAO": "Classificação", "RESUMO": "Resumo"}
ROTULO_PESSOA = {"FORNECEDOR": "Fornecedor", "CLIENTE": "Cliente", "FATURADO": "Faturado"}


@dataclass
class Documento:
    chave: str  # ex.: "conta:3"
    tipo: str  # CONTA, PESSOA, CLASSIFICACAO ou RESUMO
    titulo: str
    texto: str
    link: str

    @property
    def conteudo(self) -> str:
        """Texto completo usado na busca, no embedding e no contexto do LLM."""
        conteudo = f"{self.titulo}\n{self.texto}"
        if len(conteudo) > LIMITE_TEXTO:
            conteudo = conteudo[: LIMITE_TEXTO - 30].rstrip() + "\n[texto resumido]"
        return conteudo


# ------------------------------------------------------------------ utilidades

def _mes_ano(dia: date) -> str:
    return f"{MESES[dia.month - 1]} de {dia.year}"


def _decimal(valor) -> Decimal:
    return Decimal(str(valor or 0)).quantize(Decimal("0.01"))


def _aberta(p: ParcelaContas) -> bool:
    return (p.situacao or "ABERTA").upper().startswith("ABERT")


def _saldo_parcela(p: ParcelaContas) -> Decimal:
    return _decimal(p.valor_parcela) if _aberta(p) else ZERO


def _saldo(m: MovimentoContas) -> Decimal:
    return sum((_saldo_parcela(p) for p in m.parcelas), ZERO)


def _situacao(p: ParcelaContas, dia: date) -> str:
    if not _aberta(p):
        return f"situação {p.situacao}"
    if p.data_vencimento < dia:
        return "ABERTA e VENCIDA (em atraso)"
    if p.data_vencimento == dia:
        return "ABERTA, vence hoje"
    return "ABERTA, a vencer"


def _documento_pessoa_txt(p: Pessoa) -> str:
    if not p.documento:
        return "documento não informado"
    return f"{rotulo_documento(p.documento)} {formatar_documento(p.documento)}"


def _limitar(itens: list[str], limite: int = LIMITE_ITENS) -> list[str]:
    if len(itens) <= limite:
        return itens
    return itens[:limite] + [f"… e mais {len(itens) - limite} item(ns)."]


def _tipo_conta(m: MovimentoContas) -> str:
    return "a pagar" if m.tipo == "APAGAR" else "a receber"


def _resumo_conta(m: MovimentoContas) -> str:
    """Linha curta que identifica uma conta dentro de outros documentos."""
    partes = [f"conta ID {m.id} ({_tipo_conta(m)}"]
    if m.numero_nota_fiscal:
        partes.append(f", NF {m.numero_nota_fiscal}")
    if m.data_emissao:
        partes.append(f", emissão {data_br(m.data_emissao)}")
    partes.append(f", {m.pessoa.razao_social}, total {moeda(m.valor_total)}, saldo em aberto {moeda(_saldo(m))}")
    classificacoes = ", ".join(c.descricao for c in m.classificacoes)
    if classificacoes:
        partes.append(f", classificação {classificacoes}")
    partes.append(")")
    return "".join(partes)


def _totais(contas) -> tuple[int, Decimal, Decimal]:
    lista = list(contas)
    return len(lista), sum((_decimal(m.valor_total) for m in lista), ZERO), sum((_saldo(m) for m in lista), ZERO)


def _link_conta(m: MovimentoContas) -> str:
    return f"/contas/{'pagar' if m.tipo == 'APAGAR' else 'receber'}/{m.id}"


# ------------------------------------------------------------------ documentos

def _documento_conta(m: MovimentoContas, dia: date) -> Documento:
    if m.tipo == "APAGAR":
        nome_tipo, papel = "Conta a pagar (despesa)", "Fornecedor"
    else:
        nome_tipo, papel = "Conta a receber (receita)", "Cliente"
    titulo = f"{nome_tipo} ID {m.id}"
    if m.numero_nota_fiscal:
        titulo += f" · nota fiscal {m.numero_nota_fiscal}"
    titulo += f" · {m.pessoa.razao_social}"

    linhas = [
        "Status do lançamento: "
        + ("ATIVO." if m.status == STATUS_ATIVO else "INATIVO (excluído logicamente; não entra nos totais)."),
        f"Origem do lançamento: {'nota fiscal lida com IA' if m.origem == 'NOTA_FISCAL' else 'cadastro manual'}.",
    ]
    if m.numero_nota_fiscal:
        numero = m.numero_nota_fiscal.strip()
        sem_zeros = str(int(numero)) if numero.isdigit() else None
        extra = f" (sem zeros à esquerda: {sem_zeros})" if sem_zeros and sem_zeros != numero else ""
        linhas.append(f"Nota fiscal nº {numero}{extra}.")
    else:
        linhas.append("Nota fiscal: não informada.")
    if m.data_emissao:
        linhas.append(f"Data de emissão: {data_br(m.data_emissao)} ({_mes_ano(m.data_emissao)}).")

    p = m.pessoa
    fantasia = f"; nome fantasia {p.fantasia}" if p.fantasia else ""
    linhas.append(f"{papel}: {p.razao_social} ({_documento_pessoa_txt(p)}{fantasia}; pessoa ID {p.id}).")
    if m.faturado:
        linhas.append(f"Faturado: {m.faturado.razao_social} ({_documento_pessoa_txt(m.faturado)}; pessoa ID {m.faturado.id}).")
    else:
        linhas.append("Faturado: não informado.")
    if m.classificacoes:
        linhas.append("Classificação: " + "; ".join(f"{c.descricao} (classificação ID {c.id})" for c in m.classificacoes) + ".")
    if m.descricao:
        descricao = m.descricao if len(m.descricao) <= 800 else m.descricao[:800] + "…"
        linhas.append(f"Produtos / descrição: {descricao}.")

    linhas.append(f"Valor total: {moeda(m.valor_total)}.")
    parcelas = sorted(m.parcelas, key=lambda x: (x.data_vencimento, x.id or 0))
    linhas.append(f"Parcelas ({len(parcelas)}):")
    for parcela in parcelas:
        linhas.append(
            f"- Parcela {parcela.identificacao}: vencimento {data_br(parcela.data_vencimento)} "
            f"({_mes_ano(parcela.data_vencimento)}), valor {moeda(parcela.valor_parcela)}, {_situacao(parcela, dia)}."
        )
    linhas.append(f"Saldo em aberto da conta: {moeda(_saldo(m))}.")
    return Documento(f"conta:{m.id}", "CONTA", titulo, "\n".join(linhas), _link_conta(m))


def _documento_pessoa(p: Pessoa, contas: list[MovimentoContas]) -> Documento:
    rotulo = ROTULO_PESSOA.get(p.tipo, p.tipo.title())
    titulo = f"{rotulo} ID {p.id} · {p.razao_social}"
    linhas = [
        f"Cadastro de pessoa do tipo {p.tipo}. "
        + ("Status: ATIVO." if p.status == STATUS_ATIVO else "Status: INATIVO (excluída logicamente)."),
        f"Razão social / nome: {p.razao_social}.",
        f"Nome fantasia: {p.fantasia or 'não informado'}.",
        f"Documento: {_documento_pessoa_txt(p)}" + (f" (somente números: {p.documento})." if p.documento else "."),
    ]
    if p.email:
        linhas.append(f"E-mail: {p.email}.")
    if p.telefone:
        linhas.append(f"Telefone: {p.telefone}.")

    ativas = [m for m in contas if m.status == STATUS_ATIVO]
    papel = rotulo.lower()
    if not ativas:
        linhas.append(f"Nenhuma conta ativa vinculada a esta pessoa como {papel}.")
    else:
        for tipo, nome in (("APAGAR", "a pagar"), ("ARECEBER", "a receber")):
            qtd, total, saldo = _totais(m for m in ativas if m.tipo == tipo)
            if qtd:
                linhas.append(
                    f"Contas {nome} ativas em que aparece como {papel}: {qtd}, "
                    f"valor total {moeda(total)}, saldo em aberto {moeda(saldo)}."
                )
        linhas.append("Contas vinculadas:")
        linhas.extend(_limitar([f"- {_resumo_conta(m)}" for m in ativas]))
    inativas = len(contas) - len(ativas)
    if inativas:
        linhas.append(f"Contas inativas vinculadas (não entram nos totais): {inativas}.")
    return Documento(f"pessoa:{p.id}", "PESSOA", titulo, "\n".join(linhas), f"/pessoas/{p.tipo.lower()}/{p.id}/editar")


def _documento_classificacao(c: Classificacao, contas: list[MovimentoContas]) -> Documento:
    titulo = f"Classificação de {c.tipo} ID {c.id} · {c.descricao}"
    linhas = [
        f"Tipo de {c.tipo.lower()} cadastrado: {c.descricao}. "
        + ("Status: ATIVO." if c.status == STATUS_ATIVO else "Status: INATIVO (excluída logicamente)."),
    ]
    subcategorias = SUBCATEGORIAS.get(normalizar(c.descricao)) if c.tipo == "DESPESA" else None
    if subcategorias:
        linhas.append(f"Abrange: {subcategorias}.")
    ativas = [m for m in contas if m.status == STATUS_ATIVO]
    if ativas:
        qtd, total, saldo = _totais(ativas)
        linhas.append(f"Usada em {qtd} conta(s) ativa(s), valor total {moeda(total)}, saldo em aberto {moeda(saldo)}.")
        linhas.append("Contas com esta classificação:")
        linhas.extend(_limitar([f"- {_resumo_conta(m)}" for m in ativas]))
    else:
        linhas.append("Nenhuma conta ativa usa esta classificação.")
    return Documento(
        f"classificacao:{c.id}", "CLASSIFICACAO", titulo, "\n".join(linhas),
        f"/classificacao/{c.tipo.lower()}/{c.id}/editar",
    )


def _resumo_geral(contas, pessoas, classificacoes, dia: date) -> Documento:
    ativas = [m for m in contas if m.status == STATUS_ATIVO]
    linhas = [f"Situação do sistema em {data_br(dia)} (somente lançamentos ATIVOS)."]
    saldos = {}
    for tipo, nome in (("APAGAR", "Contas a pagar (despesas)"), ("ARECEBER", "Contas a receber (receitas)")):
        do_tipo = [m for m in ativas if m.tipo == tipo]
        qtd, total, saldo = _totais(do_tipo)
        saldos[tipo] = saldo
        linhas.append(
            f"{nome}: {qtd} lançamento(s), valor total {moeda(total)}, "
            f"já quitado {moeda(total - saldo)}, saldo em aberto {moeda(saldo)}."
        )
        if do_tipo:
            maior = max(do_tipo, key=lambda m: _decimal(m.valor_total))
            linhas.append(f"Maior conta {_tipo_conta(maior)}: {_resumo_conta(maior)}.")
    linhas.append(
        f"Saldo previsto (a receber em aberto menos a pagar em aberto): {moeda(saldos['ARECEBER'] - saldos['APAGAR'])}."
    )

    abertas = [(p, m) for m in ativas for p in m.parcelas if _aberta(p)]
    linhas.append(f"Parcelas em aberto: {len(abertas)}, somando {moeda(sum((_saldo_parcela(p) for p, _ in abertas), ZERO))}.")
    vencidas = sorted((x for x in abertas if x[0].data_vencimento < dia), key=lambda x: x[0].data_vencimento)
    if vencidas:
        linhas.append(
            f"Parcelas VENCIDAS (em atraso, vencimento antes de {data_br(dia)}): {len(vencidas)}, "
            f"somando {moeda(sum((_saldo_parcela(p) for p, _ in vencidas), ZERO))}:"
        )
        linhas.extend(_limitar([
            f"- conta ID {m.id} ({_tipo_conta(m)}, {m.pessoa.razao_social}), parcela {p.identificacao}, "
            f"vencida em {data_br(p.data_vencimento)}, valor {moeda(p.valor_parcela)}"
            for p, m in vencidas
        ], 15))
    else:
        linhas.append("Não há parcelas vencidas em aberto.")
    for tipo, nome in (("APAGAR", "a pagar"), ("ARECEBER", "a receber")):
        futuras = sorted((x for x in abertas if x[1].tipo == tipo and x[0].data_vencimento >= dia), key=lambda x: x[0].data_vencimento)
        if futuras:
            p, m = futuras[0]
            linhas.append(
                f"Próximo vencimento {nome}: {data_br(p.data_vencimento)}, conta ID {m.id} "
                f"({m.pessoa.razao_social}), parcela {p.identificacao}, valor {moeda(p.valor_parcela)}."
            )

    def contar(lista, condicao) -> int:
        return sum(1 for item in lista if condicao(item))

    linhas.append(
        "Cadastros ativos: "
        f"{contar(pessoas, lambda p: p.status == STATUS_ATIVO and p.tipo == 'FORNECEDOR')} fornecedor(es), "
        f"{contar(pessoas, lambda p: p.status == STATUS_ATIVO and p.tipo == 'CLIENTE')} cliente(s), "
        f"{contar(pessoas, lambda p: p.status == STATUS_ATIVO and p.tipo == 'FATURADO')} faturado(s), "
        f"{contar(classificacoes, lambda c: c.status == STATUS_ATIVO and c.tipo == 'DESPESA')} tipo(s) de despesa e "
        f"{contar(classificacoes, lambda c: c.status == STATUS_ATIVO and c.tipo == 'RECEITA')} tipo(s) de receita."
    )
    linhas.append(
        f"Registros inativos (excluídos logicamente): {contar(pessoas, lambda p: p.status != STATUS_ATIVO)} pessoa(s), "
        f"{contar(classificacoes, lambda c: c.status != STATUS_ATIVO)} classificação(ões) e "
        f"{contar(contas, lambda m: m.status != STATUS_ATIVO)} conta(s)."
    )
    return Documento("resumo:geral", "RESUMO", "Resumo geral das contas a pagar e a receber", "\n".join(linhas), "/")


def _resumo_vencimentos(contas, dia: date) -> Documento:
    por_mes = defaultdict(lambda: {"APAGAR": [], "ARECEBER": []})
    for m in contas:
        if m.status == STATUS_ATIVO:
            for p in m.parcelas:
                por_mes[(p.data_vencimento.year, p.data_vencimento.month)][m.tipo].append((p, m))
    linhas = [f"Parcelas das contas ativas agrupadas pelo mês de vencimento (situação em {data_br(dia)})."]
    if not por_mes:
        linhas.append("Não há parcelas cadastradas.")
    for ano, mes in sorted(por_mes):
        grupo = por_mes[(ano, mes)]
        linhas.append(f"{MESES[mes - 1].capitalize()} de {ano} ({mes:02d}/{ano}):")
        for tipo, nome in (("APAGAR", "a pagar"), ("ARECEBER", "a receber")):
            itens = sorted(grupo[tipo], key=lambda x: x[0].data_vencimento)
            if not itens:
                continue
            total = sum((_decimal(p.valor_parcela) for p, _ in itens), ZERO)
            aberto = sum((_saldo_parcela(p) for p, _ in itens), ZERO)
            linhas.append(f"- {nome}: {len(itens)} parcela(s), valor {moeda(total)}, em aberto {moeda(aberto)}:")
            linhas.extend(_limitar([
                f"  · {data_br(p.data_vencimento)} — conta ID {m.id} ({m.pessoa.razao_social}"
                + (f", NF {m.numero_nota_fiscal}" if m.numero_nota_fiscal else "")
                + f"), parcela {p.identificacao}, valor {moeda(p.valor_parcela)}, {_situacao(p, dia)}"
                for p, m in itens
            ], 20))
    return Documento("resumo:vencimentos", "RESUMO", "Vencimentos das parcelas por mês", "\n".join(linhas), "/")


def _ranking(titulo: str, grupos: dict, sem_valor: list[str]) -> list[str]:
    linhas = [titulo]
    ordenados = sorted(grupos.items(), key=lambda x: sum((_decimal(m.valor_total) for m in x[1]), ZERO), reverse=True)
    if not ordenados:
        linhas.append("- nenhum lançamento.")
    for posicao, (nome, lista) in enumerate(ordenados[:LIMITE_ITENS], start=1):
        qtd, total, saldo = _totais(lista)
        ids = ", ".join(str(m.id) for m in lista[:10])
        linhas.append(f"{posicao}. {nome}: {moeda(total)} em {qtd} conta(s) (IDs {ids}), saldo em aberto {moeda(saldo)}.")
    if sem_valor:
        linhas.append("Sem lançamentos ativos: " + ", ".join(sem_valor[:LIMITE_ITENS]) + ".")
    return linhas


def _resumo_classificacoes(contas, classificacoes) -> Documento:
    ativas = [m for m in contas if m.status == STATUS_ATIVO]
    linhas = [
        "Valores por classificação (somente contas ativas). "
        "Uma conta com mais de uma classificação entra com o valor total em cada uma delas."
    ]
    for tipo, tipo_classificacao, titulo in (
        ("APAGAR", "DESPESA", "Despesas (contas a pagar) por classificação, do maior para o menor valor:"),
        ("ARECEBER", "RECEITA", "Receitas (contas a receber) por classificação, do maior para o menor valor:"),
    ):
        grupos = defaultdict(list)
        for m in ativas:
            if m.tipo == tipo:
                for c in m.classificacoes:
                    grupos[c.descricao].append(m)
        sem_valor = sorted(
            c.descricao for c in classificacoes
            if c.status == STATUS_ATIVO and c.tipo == tipo_classificacao and c.descricao not in grupos
        )
        linhas.extend(_ranking(titulo, grupos, sem_valor))
    return Documento("resumo:classificacoes", "RESUMO", "Gastos e receitas por classificação", "\n".join(linhas), "/")


def _resumo_pessoas(contas) -> Documento:
    ativas = [m for m in contas if m.status == STATUS_ATIVO]
    fornecedores, clientes, faturados = defaultdict(list), defaultdict(list), defaultdict(list)
    for m in ativas:
        nome = f"{m.pessoa.razao_social} (pessoa ID {m.pessoa.id})"
        (fornecedores if m.tipo == "APAGAR" else clientes)[nome].append(m)
        if m.faturado:
            faturados[f"{m.faturado.razao_social} (pessoa ID {m.faturado.id})"].append(m)
    linhas = ["Valores por pessoa (somente contas ativas)."]
    linhas.extend(_ranking("Fornecedores (contas a pagar), do maior para o menor valor:", fornecedores, []))
    linhas.extend(_ranking("Clientes (contas a receber), do maior para o menor valor:", clientes, []))
    linhas.extend(_ranking("Faturados (pessoas para quem as notas foram emitidas):", faturados, []))
    return Documento("resumo:pessoas", "RESUMO", "Valores por fornecedor, cliente e faturado", "\n".join(linhas), "/")


# ------------------------------------------------------------------ montagem

def montar_documentos(db: Session, dia: date | None = None) -> list[Documento]:
    """Lê o banco e devolve todos os documentos da base de conhecimento."""
    dia = dia or hoje_brasilia()
    contas = list(db.scalars(
        select(MovimentoContas)
        .options(
            selectinload(MovimentoContas.pessoa),
            selectinload(MovimentoContas.faturado),
            selectinload(MovimentoContas.classificacoes),
            selectinload(MovimentoContas.parcelas),
        )
        .order_by(MovimentoContas.id)
    ))
    pessoas = list(db.scalars(select(Pessoa).order_by(Pessoa.id)))
    classificacoes = list(db.scalars(select(Classificacao).order_by(Classificacao.id)))

    por_pessoa, por_faturado, por_classificacao = defaultdict(list), defaultdict(list), defaultdict(list)
    for m in contas:
        por_pessoa[m.pessoa_id].append(m)
        if m.faturado_id:
            por_faturado[m.faturado_id].append(m)
        for c in m.classificacoes:
            por_classificacao[c.id].append(m)

    documentos = [
        _resumo_geral(contas, pessoas, classificacoes, dia),
        _resumo_vencimentos(contas, dia),
        _resumo_classificacoes(contas, classificacoes),
        _resumo_pessoas(contas),
    ]
    documentos += [_documento_conta(m, dia) for m in contas]
    for p in pessoas:
        documentos.append(_documento_pessoa(p, por_faturado[p.id] if p.tipo == "FATURADO" else por_pessoa[p.id]))
    documentos += [_documento_classificacao(c, por_classificacao[c.id]) for c in classificacoes]
    return documentos
