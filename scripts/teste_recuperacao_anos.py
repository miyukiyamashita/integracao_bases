"""Experimento somente leitura: 100 hits vs 200 hits deduplicados por (titulo, ano).
Coloque ao lado de matching_escala.py em scripts/ e execute a partir da raiz do projeto.
"""
import argparse
import csv
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import matching_escala as m


def buscar(es, registros, tamanho):
    buscas = []
    for titulo, ano in registros:
        consulta = m.consulta_es(titulo, ano)
        consulta['size'] = tamanho
        buscas.extend([{'index': m.INDICE_ELASTICSEARCH}, consulta])
    resposta = es.options(request_timeout=180).msearch(searches=buscas)['responses']
    if len(resposta) != len(registros):
        raise RuntimeError('Quantidade inesperada de respostas msearch')
    for r in resposta:
        if 'error' in r or r.get('timed_out') or 'hits' not in r:
            raise RuntimeError(f'Falha Elasticsearch: {str(r)[:500]}')
    return [r['hits']['hits'] for r in resposta]


def agrupar(hits, limite=100):
    """Agrupa por titulo e ano; preserva IDs vistos e melhor score/ordem.
    ATENÇÃO: IDs vistos nos primeiros 200 hits podem não ser todos os IDs do grupo.
    """
    grupos = {}
    for hit in hits:
        fonte = hit.get('_source', {})
        titulo, ano = fonte.get('titulo'), fonte.get('ano')
        if not titulo or ano is None:
            continue
        chave = (titulo, int(ano))
        if chave not in grupos:
            if len(grupos) >= limite:
                continue
            grupos[chave] = {'_source': {'titulo': titulo, 'ano': int(ano), 'ids': []},
                             '_score': hit.get('_score')}
        grupo = grupos[chave]
        for id_ in m.ids_do_documento(fonte):
            if str(id_) not in grupo['_source']['ids']:
                grupo['_source']['ids'].append(str(id_))
    return list(grupos.values())


def resumo(r):
    return (r['classificacao'], r['regra'], r['nota'],
            r['titulo_sucupira'], r['pares'][0][0] if r['pares'] else '')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--amostra', type=int, default=1000)
    ap.add_argument('--lote', type=int, default=20)
    ap.add_argument('--ano-inicio', type=int, default=2014)
    ap.add_argument('--ano-fim', type=int, default=2023)
    ap.add_argument('--saida', default='comparacao_recuperacao_anos.csv')
    args = ap.parse_args()
    if args.ano_inicio > args.ano_fim:
        ap.error('--ano-inicio deve ser <= --ano-fim')
    if args.amostra <= 0 or args.lote <= 0:
        ap.error('--amostra e --lote devem ser positivos')
    pg = m.conectar_postgresql()
    es = None
    try:
        pg.set_session(readonly=True, autocommit=True)
        # Amostra estratificada por ano, somente de títulos ainda pendentes.
        # Não depende da tabela de auditoria nem concentra a amostra em 2014.
        anos = list(range(args.ano_inicio, args.ano_fim + 1))
        if args.amostra % len(anos) != 0:
            raise ValueError('--amostra deve ser divisível pela quantidade de anos')
        por_ano = args.amostra // len(anos)
        registros = []
        with pg.cursor() as cur:
            for ano in anos:
                cur.execute(f"""
                    SELECT l.titulo_normalizado_v2, l.ano_normalizado
                    FROM {m.TABELA_LATTES} l
                    WHERE l.ano_normalizado = %s
                      AND l.titulo_normalizado_v2 IS NOT NULL
                      AND l.titulo_normalizado_v2 <> ''
                      AND NOT EXISTS (
                          SELECT 1 FROM {m.T_TITULOS} t
                          WHERE t.titulo_lattes = l.titulo_normalizado_v2
                            AND t.ano_lattes = l.ano_normalizado
                            AND t.classificacao <> 'ERRO'
                      )
                    ORDER BY md5(l.titulo_normalizado_v2 || ':' || l.ano_normalizado::text)
                    LIMIT %s
                """, (ano, por_ano))
                selecionados = cur.fetchall()
                print(f'Ano {ano}: {len(selecionados)}/{por_ano} títulos pendentes selecionados')
                if len(selecionados) != por_ano:
                    raise RuntimeError(f'Ano {ano}: amostra insuficiente; não continuar com amostra desbalanceada')
                registros.extend(selecionados)
        if not registros:
            raise RuntimeError('Nenhum título pendente disponível')
        es = m.conectar_elasticsearch()
        linhas = []
        tempo_100 = 0.0
        tempo_200 = 0.0
        for inicio in range(0, len(registros), args.lote):
            lote = registros[inicio:inicio + args.lote]
            t0 = time.perf_counter()
            atuais = buscar(es, lote, 100)
            tempo_100 += time.perf_counter() - t0
            t0 = time.perf_counter()
            ampliados = buscar(es, lote, 200)
            tempo_200 += time.perf_counter() - t0
            for (titulo, ano), hits100, hits200 in zip(lote, atuais, ampliados):
                grupos100 = agrupar(hits100)
                grupos200 = agrupar(hits200)
                # Avaliar ambos usando os MESMOS critérios do script de produção.
                r100 = m.avaliar_candidatos(titulo, ano, hits100)
                r200 = m.avaliar_candidatos(titulo, ano, grupos200)
                a, b = resumo(r100), resumo(r200)
                linhas.append({
                    'titulo_lattes': titulo, 'ano_lattes': ano,
                    'hits_100': len(hits100), 'distintos_100': len(grupos100),
                    'hits_200': len(hits200), 'distintos_200_limitados_100': len(grupos200),
                    'classificacao_100': a[0], 'classificacao_200': b[0],
                    'regra_100': a[1], 'regra_200': b[1],
                    'nota_100': round(a[2], 6), 'nota_200': round(b[2], 6),
                    'titulo_sucupira_100': a[3], 'titulo_sucupira_200': b[3],
                    'id_principal_100': a[4], 'id_principal_200': b[4],
                    'mudou_classificacao': a[0] != b[0],
                    'mudou_titulo_vencedor': a[3] != b[3],
                })
            print(f'Comparados {min(inicio + len(lote), len(registros))}/{len(registros)} títulos')
        with open(args.saida, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=list(linhas[0]))
            writer.writeheader()
            writer.writerows(linhas)
        print('\nRESULTADOS (mesmos títulos, duas buscas independentes)')
        print(f'Títulos: {len(linhas)}')
        print(f'Média grupos distintos / 100 hits: {sum(x["distintos_100"] for x in linhas)/len(linhas):.2f}')
        print(f'Média grupos distintos / 200 hits (limite 100): {sum(x["distintos_200_limitados_100"] for x in linhas)/len(linhas):.2f}')
        for campo in ('classificacao_100', 'classificacao_200'):
            print(campo, {c: sum(x[campo] == c for x in linhas) for c in ('MATCH', 'REVISAO', 'SEM_MATCH')})
        print(f'Tempo de busca 100 hits: {tempo_100:.2f}s')
        print(f'Tempo de busca 200 hits: {tempo_200:.2f}s')
        print('Mudanças de classificação:', sum(x['mudou_classificacao'] for x in linhas))
        print('Mudanças de título vencedor:', sum(x['mudou_titulo_vencedor'] for x in linhas))
        print('CSV:', args.saida)
        print('ATENÇÃO: IDs de grupos deduplicados são apenas os observados nos hits;')
        print('antes de usar em produção, completar IDs na nova_tabela_sucupira.')
    finally:
        if es is not None:
            es.close()
        pg.close()


if __name__ == '__main__':
    main()
