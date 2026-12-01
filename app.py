import json
import os
from contextlib import ExitStack
from urllib.error import URLError
from urllib.request import Request, urlopen

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

DATABASES = ("shop", "reservations")


def read_schema(connection):
    columns = connection.execute("""
        SELECT table_name, column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = 'public'
        ORDER BY table_name, ordinal_position
    """).fetchall()

    foreign_keys = connection.execute("""
        SELECT
            conrelid::regclass::text AS table_name,
            pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE contype = 'f'
          AND connamespace = 'public'::regnamespace
          AND has_table_privilege(conrelid, 'SELECT')
          AND has_table_privilege(confrelid, 'SELECT')
        ORDER BY conrelid::regclass::text, conname
    """).fetchall()

    return {"columns": columns, "foreign_keys": foreign_keys}


def ask_ollama(question, schemas, history, model, examples=None):
    instructions = """
Tu es SchemaPilot, un assistant PostgreSQL.
Choisis une ou plusieurs bases en utilisant leur description et leur schéma.
Par exemple, le mot « boutique » désigne la base shop. Il n'a pas besoin
d'apparaître dans un nom de table. Utilise ensuite les tables et colonnes
de la base choisie pour construire la requête.
Les schémas du message actuel sont lus directement depuis PostgreSQL.
Vérifie les tables et colonnes fournies avant de conclure qu'il manque une donnée.
Si le schéma permet de répondre, génère le SQL sans demander de confirmation.
Les anciennes réponses peuvent contenir des erreurs. Utilise l'historique
uniquement pour comprendre les références des questions de suivi.

Les exemples validés par l'utilisateur peuvent t'aider à interpréter
la demande et à construire le SQL. Utilise uniquement les exemples
pertinents et compatibles avec les schémas actuels.
La question actuelle et ses précisions priment sur les exemples.
Adapte les noms, dates et filtres à la demande actuelle.

Réponds avec un objet JSON contenant exactement deux champs :
- "clarification" : null ou une question de clarification en français.
- "queries" : un objet dont les clés sont des noms de bases et les valeurs
  sont les requêtes SQL à exécuter.

Génère au maximum une requête SELECT par base.
Utilise uniquement les tables, colonnes et clés étrangères du schéma de
la base concernée. Préfixe les tables avec public.
Si la question demande deux résultats indépendants, tu peux utiliser
une requête dans chaque base. Ne fais pas de jointure entre bases.
Si la demande est ambiguë ou impossible avec les schémas fournis,
renseigne "clarification" et renvoie "queries": {}.
Renvoie les requêtes sous forme de texte SQL brut, sans balises Markdown.
""".strip()

    payload = {
        "model": model,
        "stream": False,
        "format": "json",
        "messages": [
            {"role": "system", "content": instructions},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "question": question,
                        "schemas": schemas,
                        "history": history,
                        "examples_validated_by_user": examples or [],
                    },
                    ensure_ascii=False,
                ),
            },
        ],
    }

    request = Request(
        "http://127.0.0.1:11434/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with urlopen(request, timeout=120) as response:
        result = json.load(response)

    return parse_plan(result["message"]["content"], schemas)


def parse_plan(content, schemas):
    plan = json.loads(content)
    if not isinstance(plan, dict):
        raise ValueError("Ollama doit renvoyer un objet JSON.")

    clarification = plan.get("clarification")
    queries = plan.get("queries")

    if clarification is not None:
        if not isinstance(clarification, str) or not clarification.strip():
            raise ValueError("La réponse de clarification est invalide.")
        if queries is not None and queries != {}:
            raise ValueError("Une clarification seule ne doit pas contenir de SQL.")
        return clarification.strip(), {}

    if not isinstance(queries, dict):
        raise ValueError(
            "Ollama n'a fourni ni requête SQL valide ni question de clarification."
        )

    if not queries:
        raise ValueError("Ollama n'a proposé aucune requête.")

    for database, query in queries.items():
        if database not in schemas:
            raise ValueError(f"Base inconnue : {database}")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"Requête manquante pour {database}.")

    return None, queries


def execute_query(connection, query):
    with connection.transaction():
        connection.execute("SET TRANSACTION READ ONLY")
        connection.execute("SET LOCAL statement_timeout = '3s'")

        with connection.cursor(name="schema_pilot_results") as cursor:
            cursor.execute(query)
            return cursor.fetchmany(20)


def main():
    load_dotenv()

    try:
        database_url = os.environ["DATABASE_URL"]
        model = os.environ["OLLAMA_MODEL"]
    except KeyError as error:
        raise SystemExit(f"Variable manquante dans .env : {error}") from error

    try:
        with ExitStack() as stack:
            connections = {}
            schemas = {}

            for database in DATABASES:
                connection = stack.enter_context(
                    psycopg.connect(
                        database_url,
                        dbname=database,
                        autocommit=True,
                        row_factory=dict_row,
                    )
                )
                schema = read_schema(connection)
                if not schema["columns"]:
                    raise ValueError(f"Aucune colonne visible dans {database}.public.")

                connections[database] = connection
                descriptions = {
                    "shop": (
                        "Boutique. Les noms des clients sont dans public.customers.name. "
                        "Les montants des commandes en euros sont dans public.orders.amount_eur. "
                        "Pour calculer les dépenses d'un client, relie orders.customer_id à "
                        "customers.id, filtre sur customers.name et additionne orders.amount_eur."
                    ),
                    "reservations": "Hôtel : voyageurs, chambres et réservations.",
                }
                schemas[database] = {
                    "description": descriptions[database],
                    **schema,
                }

            history = []
            print("SchemaPilot | Bases : shop, reservations | /quit pour quitter")

            while True:
                question = input("\nSchemaPilot > ").strip()
                if question.lower() == "/quit":
                    break
                if not question:
                    continue

                try:
                    clarification, queries = ask_ollama(
                        question, schemas, history, model
                    )
                except (URLError, TimeoutError, ValueError, KeyError) as error:
                    print(f"Erreur Ollama : {error}")
                    continue

                if clarification:
                    print(clarification)
                else:
                    for database, query in queries.items():
                        print(f"\nSQL exécuté [{database}]\n{query}")
                        try:
                            rows = execute_query(connections[database], query)
                        except psycopg.Error as error:
                            print(f"[{database}] Erreur PostgreSQL : {error}")
                            continue

                        print(f"\nRésultat [{database}]")
                        if not rows:
                            print("Aucun résultat.")
                        for row in rows:
                            print(row)

                history.append(
                    {"question": question, "clarification": clarification}
                )
                history = history[-4:]

    except (EOFError, KeyboardInterrupt):
        print()
    except (psycopg.Error, ValueError) as error:
        raise SystemExit(f"Erreur au démarrage : {error}") from error


if __name__ == "__main__":
    main()