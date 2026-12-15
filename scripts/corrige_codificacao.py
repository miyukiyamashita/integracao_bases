
import argparse
import os
import sys
import time
from datetime import datetime

import psycopg2
from psycopg2 import errors
from psycopg2.extras import execute_values
from dotenv import load_dotenv

import ftfy


load_dotenv()


NORMALIZACAO_SQL = "integracao.normalizar_titulo_v2({})"
NORMALIZACAO_PY = None

CONFIG = {
    "lattes": {
        "nova_tabela": "public.nova_tabela_lattes",
        "opostas": "public.nova_tabela_sucupira",
        "outro_lado": "sucupira",
        "indice": "idx_nova_lattes_titulo_ano",
        "origem": "public.artigos_lattes_limpos",
        "col_id": "id",
        "col_titulo": "titulo",
        "col_ano": "ano_normalizado",
    },
    "sucupira": {
        "nova_tabela": "public.nova_tabela_sucupira",
        "opostas": "public.nova_tabela_lattes",
        "outro_lado": "lattes",
        "indice": "idx_nova_sucupira_titulo_ano",
        "origem": None,        # TODO (talvez integracao.sucupira_artigos)
        "col_id": None,        # TODO
        "col_titulo": None,    # TODO
        "col_ano": None,       # TODO
    },
}

ANO_TOLERANCIA = 1
LIMIAR_VERIFICACAO = 0.99
SCHEMA_SAIDA = "integracao"
APP_NAME = "corrige_codificacao"
CONNECT_TIMEOUT = int(os.getenv("PG_CONNECT_TIMEOUT", "15"))   # segundos


def log(msg=""):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def nomes(lado):
    return {
        "log": f"{SCHEMA_SAIDA}.correcao_codificacao_{lado}",
        "bkp": f"{SCHEMA_SAIDA}.bkp_{lado}_nova_tabela",
    }


def validar_config(lado):
    cfg = CONFIG[lado]
    faltando = [k for k in ("origem", "col_id", "col_titulo", "col_ano")
                if not cfg.get(k)]
    if faltando:
        raise SystemExit(
            f"Configuração incompleta para '{lado}': preencha "
            f"{', '.join(faltando)} em CONFIG no topo do script."
        )
    if not NORMALIZACAO_SQL and not NORMALIZACAO_PY:
        raise SystemExit("Informe NORMALIZACAO_SQL ou NORMALIZACAO_PY.")
    if NORMALIZACAO_SQL and "{}" not in NORMALIZACAO_SQL:
        raise SystemExit("NORMALIZACAO_SQL precisa conter {} no lugar do título.")
    return cfg


def conectar(timeout_lock):
    host = os.getenv("POSTGRES_HOST")
    port = os.getenv("POSTGRES_PORT")
    banco = os.getenv("POSTGRES_DATABASE")
    log(f"Conectando a {host}:{port}/{banco} (limite {CONNECT_TIMEOUT}s)...")

    try:
        conexao = psycopg2.connect(
            host=host,
            port=port,
            database=banco,
            user=os.getenv("POSTGRES_USER"),
            password=os.getenv("POSTGRES_PASSWORD"),
            connect_timeout=CONNECT_TIMEOUT,
            application_name=APP_NAME,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=6,
            options=f"-c lock_timeout={int(timeout_lock * 1000)}",
        )
    except psycopg2.OperationalError as erro:
        log("FALHA ao conectar: " + str(erro).strip().splitlines()[0])
        log(f"Se você acessa o banco por túnel SSH, confira se ele está ativo "
            f"(ex.: lsof -i :{port}) e tente de novo.")
        raise SystemExit(1)

    cursor = conexao.cursor()
    cursor.execute("SELECT pg_backend_pid()")
    pid = cursor.fetchone()[0]
    conexao.commit()
    cursor.close()
    log(f"Conectado (pid da sessão: {pid}, application_name={APP_NAME}).")
    return conexao


def quem_segura(conexao, tabela):
    """Lista as sessões que seguram trava relevante na tabela."""
    cursor = conexao.cursor()
    cursor.execute("""
        SELECT a.pid, a.application_name, a.state, l.mode,
               now() - a.xact_start AS transacao_aberta_ha
        FROM pg_locks l
        JOIN pg_stat_activity a ON a.pid = l.pid
        WHERE l.relation = %s::regclass
          AND l.pid <> pg_backend_pid()
          AND l.granted
          AND l.mode NOT IN ('AccessShareLock', 'RowShareLock')
        ORDER BY a.xact_start
    """, (tabela,))
    linhas = cursor.fetchall()
    conexao.rollback()
    cursor.close()

    if not linhas:
        log(f"  Nenhuma sessão segura trava de escrita em {tabela} agora.")
        return
    log(f"  Sessões que seguram {tabela}:")
    for pid, app, estado, modo, aberta in linhas:
        log(f"    pid={pid} programa={app or '-'} estado={estado} "
            f"trava={modo} transação aberta há {aberta}")
    log("  Se for o pgAdmin ou um programa seu parado, encerre com "
        "SELECT pg_terminate_backend(<pid>); e rode de novo.")


def avisar_transacoes_abertas(conexao):
    cursor = conexao.cursor()
    cursor.execute("""
        SELECT pid, application_name, state, now() - xact_start
        FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND xact_start IS NOT NULL
          AND now() - xact_start > interval '10 minutes'
        ORDER BY xact_start
    """)
    linhas = cursor.fetchall()
    conexao.rollback()
    cursor.close()
    if linhas:
        log("Atenção: transações abertas há mais de 10 min (podem segurar travas):")
        for pid, app, estado, tempo in linhas:
            log(f"  pid={pid} programa={app or '-'} estado={estado} aberta há {tempo}")


def rodar(conexao, titulo, sql, params=None, tabela=None, mostrar_linhas=False):
    """Executa uma instrução com log de início/fim e tratamento de trava."""
    cursor = conexao.cursor()
    log(f"{titulo}...")
    inicio = time.perf_counter()
    try:
        cursor.execute(sql, params)
    except errors.LockNotAvailable:
        conexao.rollback()
        log(f"TRAVA: não consegui acesso à tabela dentro do limite de espera "
            f"(lock_timeout). Nada foi alterado.")
        if tabela:
            quem_segura(conexao, tabela)
        raise SystemExit(1)

    extra = ""
    if mostrar_linhas and cursor.rowcount is not None and cursor.rowcount >= 0:
        extra = f", {cursor.rowcount:,} linhas"
    log(f"{titulo}: ok ({time.perf_counter() - inicio:.1f}s{extra})")
    return cursor


def tipo_ids(conexao, tabela):
    cursor = conexao.cursor()
    cursor.execute(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = %s::regclass AND attname = 'ids' AND NOT attisdropped",
        (tabela,),
    )
    linha = cursor.fetchone()
    conexao.commit()
    cursor.close()
    if not linha or not linha[0].endswith("[]"):
        raise SystemExit(f"A coluna 'ids' de {tabela} precisa ser um array.")
    return linha[0]


def criar_log(conexao, lado):
    n = nomes(lado)
    cursor = conexao.cursor()
    cursor.execute(f"""
        CREATE SCHEMA IF NOT EXISTS {SCHEMA_SAIDA};
        CREATE TABLE IF NOT EXISTS {n['log']} (
            id               text PRIMARY KEY,
            ano              integer,
            titulo_original  text NOT NULL,
            titulo_corrigido text NOT NULL,
            norm_antigo      text,
            norm_novo        text,
            aplicado         boolean NOT NULL DEFAULT false,
            criado_em        timestamptz NOT NULL DEFAULT now()
        );
    """)
    conexao.commit()
    cursor.close()


def garantir_indice(conexao, tabela, nome):
    """Cria o índice (título normalizado, ano) só se ainda não existir."""
    schema, tab = tabela.split(".")
    cursor = conexao.cursor()
    cursor.execute(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = %s AND tablename = %s",
        (schema, tab),
    )
    existentes = [d for (d,) in cursor.fetchall()]
    conexao.commit()
    cursor.close()

    if any("(titulo_normalizado_v2, ano_normalizado" in d for d in existentes):
        log(f"Índice (titulo_normalizado_v2, ano_normalizado) já existe em {tabela}.")
        return

    rodar(
        conexao,
        f"Criando índice em {tabela} (pode levar alguns minutos)",
        f"CREATE INDEX IF NOT EXISTS {nome} "
        f"ON {tabela} (titulo_normalizado_v2, ano_normalizado)",
        tabela=tabela,
    ).close()
    conexao.commit()



def diagnostico(conexao, lado, cfg):
    n = nomes(lado)
    log("=== DIAGNÓSTICO ===")
    avisar_transacoes_abertas(conexao)
    quem_segura(conexao, cfg["nova_tabela"])

    cursor = conexao.cursor()
    cursor.execute("SELECT to_regclass(%s)", (n["log"],))
    existe_log = cursor.fetchone()[0] is not None
    conexao.commit()

    if existe_log:
        cursor.execute(
            f"SELECT count(*), count(*) FILTER (WHERE aplicado), "
            f"count(*) FILTER (WHERE norm_novo <> norm_antigo) FROM {n['log']}"
        )
        total, aplicados, com_efeito = cursor.fetchone()
        conexao.commit()
        log(f"Log {n['log']}: {total:,} títulos | {com_efeito:,} mudam a "
            f"normalização | {aplicados:,} já aplicados")
    else:
        log(f"Log {n['log']} ainda não existe (rode sem --sem-deteccao).")

    for tabela in (cfg["nova_tabela"], cfg["opostas"]):
        schema, tab = tabela.split(".")
        cursor.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname=%s AND tablename=%s",
            (schema, tab),
        )
        tem = any("(titulo_normalizado_v2, ano_normalizado" in d
                  for (d,) in cursor.fetchall())
        conexao.commit()
        log(f"Índice (titulo_normalizado_v2, ano_normalizado) em {tabela}: "
            f"{'sim' if tem else 'NÃO (será criado ao rodar)'}")
    cursor.close()
    log("=== FIM DO DIAGNÓSTICO (nada foi alterado) ===")


def detectar_e_corrigir(conexao, lado, cfg):
    n = nomes(lado)
    log(f"Detecção: varrendo {cfg['origem']} atrás de mojibake "
        f"(costuma levar vários minutos)...")
    inicio = time.perf_counter()

    consulta = f"""
        SELECT o.{cfg['col_id']}::text, ({cfg['col_ano']})::int, o.{cfg['col_titulo']}
        FROM {cfg['origem']} o
        WHERE o.{cfg['col_titulo']} IS NOT NULL
          AND (o.{cfg['col_titulo']} ~ '[ÃÂ]'
               OR position(chr(65533) in o.{cfg['col_titulo']}) > 0)
          AND NOT EXISTS (
              SELECT 1 FROM {n['log']} l WHERE l.id = o.{cfg['col_id']}::text
          )
    """

    cursor = conexao.cursor(name="varredura_mojibake")
    cursor.itersize = 20000
    cursor.execute(consulta)

    linhas = []
    examinados = 0
    com_substituicao = 0

    for id_, ano, titulo in cursor:
        examinados += 1
        if "\ufffd" in titulo:
            com_substituicao += 1
        corrigido = ftfy.fix_encoding(titulo)
        if corrigido != titulo and "\ufffd" not in corrigido:
            linhas.append((id_, ano, titulo, corrigido))
        if examinados % 50000 == 0:
            log(f"  {examinados:,} candidatos examinados | "
                f"{len(linhas):,} corrigidos")

    cursor.close()
    conexao.commit()

    log(f"Detecção: ok ({time.perf_counter() - inicio:.1f}s) | "
        f"examinados {examinados:,} | corrigidos {len(linhas):,} | "
        f"com � (sem conserto): {com_substituicao:,}")

    if not linhas:
        return

    cursor = conexao.cursor()
    log(f"Gravando {len(linhas):,} correções no log...")
    if NORMALIZACAO_PY:
        linhas = [
            (i, a, t, c, NORMALIZACAO_PY(t), NORMALIZACAO_PY(c))
            for i, a, t, c in linhas
        ]
        execute_values(
            cursor,
            f"INSERT INTO {n['log']} (id, ano, titulo_original, titulo_corrigido, "
            f"norm_antigo, norm_novo) VALUES %s ON CONFLICT DO NOTHING",
            linhas, page_size=2000,
        )
    else:
        execute_values(
            cursor,
            f"INSERT INTO {n['log']} (id, ano, titulo_original, titulo_corrigido) "
            f"VALUES %s ON CONFLICT DO NOTHING",
            linhas, page_size=2000,
        )
        cursor.execute(
            f"UPDATE {n['log']} SET "
            f"norm_antigo = {NORMALIZACAO_SQL.replace('{}', 'titulo_original')}, "
            f"norm_novo = {NORMALIZACAO_SQL.replace('{}', 'titulo_corrigido')} "
            f"WHERE norm_antigo IS NULL"
        )
    conexao.commit()
    cursor.close()
    log("Log gravado.")



def analisar(conexao, lado, cfg, n_exemplos, calcular_ganho):
    n = nomes(lado)
    nova = cfg["nova_tabela"]

    garantir_indice(conexao, nova, cfg["indice"])

    cursor = conexao.cursor()
    cursor.execute(
        f"SELECT count(*), count(*) FILTER (WHERE norm_novo <> norm_antigo) "
        f"FROM {n['log']} WHERE NOT aplicado"
    )
    total, com_efeito = cursor.fetchone()
    conexao.commit()

    cursor.close()
    rodar(conexao, "Removendo verificação anterior desta sessão",
          "DROP TABLE IF EXISTS tmp_verif").close()


    rodar(
        conexao,
        f"Verificando ids em {nova}",
        f"""
        CREATE TEMP TABLE tmp_verif AS
        SELECT DISTINCT l.id, l.ano, l.norm_antigo, l.norm_novo
        FROM {n['log']} l
        JOIN {nova} t
          ON t.titulo_normalizado_v2 = l.norm_antigo
         AND t.ano_normalizado = l.ano
        WHERE NOT l.aplicado
          AND l.norm_novo <> l.norm_antigo
          AND l.id = ANY (t.ids::text[])
        """,
        tabela=nova,
    ).close()
    conexao.commit()

    cursor = conexao.cursor()
    cursor.execute("ANALYZE tmp_verif")
    cursor.execute("SELECT count(*) FROM tmp_verif")
    verificados = cursor.fetchone()[0]
    conexao.commit()

    ganho = None
    if calcular_ganho:
        garantir_indice(
            conexao, cfg["opostas"], CONFIG[cfg["outro_lado"]]["indice"]
        )
        c = rodar(
            conexao,
            "Calculando ganho na outra base (consulta pesada)",
            f"""
            SELECT count(*) FROM tmp_verif v
            WHERE EXISTS (
                SELECT 1 FROM {cfg['opostas']} o
                WHERE o.titulo_normalizado_v2 = v.norm_novo
                  AND o.ano_normalizado BETWEEN v.ano - {ANO_TOLERANCIA}
                                            AND v.ano + {ANO_TOLERANCIA}
            )
            """,
        )
        ganho = c.fetchone()[0]
        conexao.commit()
        c.close()

    print()
    print("=" * 65)
    print(f"ANÁLISE ({lado})")
    print("=" * 65)
    print(f"Títulos corrigidos pendentes de aplicação : {total:,}")
    print(f"  que mudam o título normalizado          : {com_efeito:,}")
    print(f"  verificados em {nova} : {verificados:,}"
          + (f" ({verificados / com_efeito:.1%})" if com_efeito else ""))
    if ganho is None:
        print("  ganho na outra base                     : não calculado")
    else:
        print(f"  passam a ter título igual na outra base : {ganho:,} "
              f"(tolerância de ano ±{ANO_TOLERANCIA})")

    if com_efeito and verificados < com_efeito:
        cursor.execute(f"""
            SELECT l.id, l.ano, l.norm_antigo
            FROM {n['log']} l
            WHERE NOT l.aplicado AND l.norm_novo <> l.norm_antigo
              AND NOT EXISTS (SELECT 1 FROM tmp_verif v WHERE v.id = l.id)
            LIMIT 5
        """)
        print()
        print(f"Não verificados: {com_efeito - verificados:,} (ids que não estão "
              f"hoje no grupo antigo; NÃO serão movidos). Exemplos:")
        for id_, ano, norm in cursor.fetchall():
            print(f"  id={id_} ano={ano} norm={norm[:80]}")
        conexao.commit()

    if com_efeito and verificados / com_efeito < LIMIAR_VERIFICACAO:
        print()
        print(f"ATENÇÃO: a configuração reproduz só "
              f"{verificados / com_efeito:.1%} da tabela deduplicada "
              f"(meta: {LIMIAR_VERIFICACAO:.0%}). Revise NORMALIZACAO_*, col_ano "
              f"ou a tabela de origem antes de aplicar.")

    cursor.execute(f"""
        SELECT titulo_original, titulo_corrigido, norm_novo
        FROM {n['log']}
        WHERE NOT aplicado AND norm_novo <> norm_antigo
        ORDER BY random() LIMIT %s
    """, (n_exemplos,))
    exemplos = cursor.fetchall()
    conexao.commit()
    if exemplos:
        print()
        print("Exemplos (aleatórios):")
        for original, corrigido, norm in exemplos:
            print(f"  antes : {original[:100]}")
            print(f"  depois: {corrigido[:100]}")
            print(f"  norm  : {norm[:100]}")
            print()

    cursor.close()
    return com_efeito, verificados


def aplicar(conexao, lado, cfg):
    n = nomes(lado)
    nova = cfg["nova_tabela"]
    tipo = tipo_ids(conexao, nova)

    try:
        rodar(
            conexao,
            f"Bloqueando {nova} contra escritas durante a correção",
            f"LOCK TABLE {nova} IN SHARE ROW EXCLUSIVE MODE",
            tabela=nova,
        ).close()

        rodar(conexao, "Preparando grupos antigos e novos", f"""
            CREATE TEMP TABLE tmp_antigo ON COMMIT DROP AS
            SELECT norm_antigo AS titulo, ano, array_agg(id) AS ids
            FROM tmp_verif GROUP BY norm_antigo, ano;

            CREATE TEMP TABLE tmp_novo ON COMMIT DROP AS
            SELECT norm_novo AS titulo, ano, array_agg(id)::{tipo} AS ids
            FROM tmp_verif GROUP BY norm_novo, ano;
        """).close()

        rodar(conexao, "Criando tabela de backup (se não existir)", f"""
            CREATE TABLE IF NOT EXISTS {n['bkp']} AS
            SELECT t.*, now() AS backup_em FROM {nova} t WHERE false
        """).close()

        rodar(conexao, "Salvando backup dos grupos afetados", f"""
            INSERT INTO {n['bkp']}
            SELECT t.*, now() FROM {nova} t
            WHERE EXISTS (SELECT 1 FROM tmp_antigo a
                          WHERE a.titulo = t.titulo_normalizado_v2
                            AND a.ano = t.ano_normalizado)
               OR EXISTS (SELECT 1 FROM tmp_novo b
                          WHERE b.titulo = t.titulo_normalizado_v2
                            AND b.ano = t.ano_normalizado)
        """, mostrar_linhas=True).close()

        rodar(conexao, "Tirando ids dos grupos antigos", f"""
            UPDATE {nova} t
            SET ids = ARRAY(SELECT x FROM unnest(t.ids) AS x
                            WHERE x::text <> ALL (a.ids))
            FROM tmp_antigo a
            WHERE t.titulo_normalizado_v2 = a.titulo
              AND t.ano_normalizado = a.ano
        """, mostrar_linhas=True).close()

        rodar(conexao, "Removendo grupos antigos que ficaram vazios", f"""
            DELETE FROM {nova} t USING tmp_antigo a
            WHERE t.titulo_normalizado_v2 = a.titulo
              AND t.ano_normalizado = a.ano
              AND cardinality(t.ids) = 0
        """, mostrar_linhas=True).close()

        rodar(conexao, "Ampliando grupos que já existiam com o título corrigido", f"""
            UPDATE {nova} t
            SET ids = t.ids || ARRAY(SELECT i FROM unnest(b.ids) AS i
                                     WHERE NOT (i = ANY (t.ids)))
            FROM tmp_novo b
            WHERE t.titulo_normalizado_v2 = b.titulo
              AND t.ano_normalizado = b.ano
        """, mostrar_linhas=True).close()

        rodar(conexao, "Criando grupos novos", f"""
            INSERT INTO {nova} (titulo_normalizado_v2, ano_normalizado, ids)
            SELECT b.titulo, b.ano, b.ids FROM tmp_novo b
            WHERE NOT EXISTS (SELECT 1 FROM {nova} t
                              WHERE t.titulo_normalizado_v2 = b.titulo
                                AND t.ano_normalizado = b.ano)
        """, mostrar_linhas=True).close()

        cursor = rodar(conexao, "Conferindo se todos os ids ficaram no grupo novo", f"""
            SELECT count(*) FROM tmp_verif l
            WHERE NOT EXISTS (
                SELECT 1 FROM {nova} t
                WHERE t.titulo_normalizado_v2 = l.norm_novo
                  AND t.ano_normalizado = l.ano
                  AND l.id = ANY (t.ids::text[]))
        """)
        faltando = cursor.fetchone()[0]
        cursor.close()
        if faltando:
            raise RuntimeError(
                f"{faltando} ids não ficaram no grupo corrigido; desfazendo."
            )

        rodar(conexao, "Marcando o log como aplicado", f"""
            UPDATE {n['log']} SET aplicado = true
            WHERE id IN (SELECT id FROM tmp_verif)
        """, mostrar_linhas=True).close()

        conexao.commit()
        log("Transação concluída.")

    except SystemExit:
        raise
    except Exception:
        conexao.rollback()
        log(f"ERRO: transação desfeita, nada foi alterado em {nova}.")
        raise


def main():
    parser = argparse.ArgumentParser(description="Corrige mojibake nos títulos")
    parser.add_argument("--lado", required=True, choices=["lattes", "sucupira"])
    parser.add_argument("--aplicar", action="store_true",
                        help="altera a tabela deduplicada (padrão: só analisa)")
    parser.add_argument("--diagnostico", action="store_true",
                        help="testa conexão, índices, travas e log; não altera nada")
    parser.add_argument("--sem-deteccao", action="store_true",
                        help="não varre a origem de novo; usa o log existente")
    parser.add_argument("--sem-ganho", action="store_true",
                        help="não calcula o ganho na outra base (consulta pesada)")
    parser.add_argument("--forcar", action="store_true",
                        help="aplica mesmo abaixo do limiar de verificação")
    parser.add_argument("--exemplos", type=int, default=10)
    parser.add_argument("--timeout-lock", type=float, default=60,
                        help="segundos esperando uma trava antes de desistir")
    args = parser.parse_args()

    log(f"Início: lado={args.lado} aplicar={args.aplicar} "
        f"sem_deteccao={args.sem_deteccao} sem_ganho={args.sem_ganho}")

    cfg = validar_config(args.lado)
    conexao = conectar(args.timeout_lock)

    try:
        criar_log(conexao, args.lado)

        if args.diagnostico:
            diagnostico(conexao, args.lado, cfg)
            return

        avisar_transacoes_abertas(conexao)

        if not args.sem_deteccao:
            detectar_e_corrigir(conexao, args.lado, cfg)

        com_efeito, verificados = analisar(
            conexao, args.lado, cfg, args.exemplos, not args.sem_ganho
        )

        if not args.aplicar:
            log(f"Nada foi alterado em {cfg['nova_tabela']} "
                f"(rode com --aplicar para aplicar).")
            return

        if not verificados:
            log("Nada a aplicar.")
            return

        if verificados / com_efeito < LIMIAR_VERIFICACAO and not args.forcar:
            raise SystemExit(
                "Aplicação bloqueada: a configuração não reproduz a tabela "
                "deduplicada (use --forcar só se souber o motivo)."
            )

        resposta = input(
            f"Mover {verificados:,} ids em {cfg['nova_tabela']}? Digite SIM: "
        )
        if resposta.strip() != "SIM":
            log("Cancelado.")
            return

        aplicar(conexao, args.lado, cfg)

        if args.lado == "sucupira":
            log("Lembrete: reindexe o Elasticsearch (sucupira_camada2_v1), pois "
                "os títulos da Sucupira mudaram.")

    except (KeyboardInterrupt, errors.QueryCanceled):
        conexao.rollback()
        log("Interrompido. Nada foi aplicado nesta execução.")
    finally:
        conexao.close()
        log("Conexão encerrada.")


if __name__ == "__main__":
    main()
