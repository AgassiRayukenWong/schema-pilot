import json
import os
import re
from contextlib import ExitStack
from decimal import Decimal
from urllib.error import URLError
from urllib.request import Request, urlopen

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

DATABASES = ("shop", "reservations")

FRIENDLY_DATABASE_NAMES = {
    "shop": "Commandes",
    "reservations": "Réservations",
}

FRIENDLY_COLUMN_NAMES = {
    "room_name": "Chambre",
    "customer_name": "Client",
    "guest_name": "Voyageur",
    "full_name": "Voyageur",
    "reservation_count": "Réservations",
    "total_reservations": "Réservations",
    "order_count": "Commandes",
    "total_orders": "Commandes",
    "total_amount_eur": "Montant total",
    "total_spent_eur": "Dépenses",
    "amount_eur": "Montant",
    "check_in": "Arrivée",
}


def friendly_database_name(database):
    return FRIENDLY_DATABASE_NAMES.get(database, database)


def friendly_column_name(column):
    if column in FRIENDLY_COLUMN_NAMES:
        return FRIENDLY_COLUMN_NAMES[column]
    return column.replace("_", " ").capitalize()


def format_value(value, column):
    if value is None:
        return "non renseigné"
    if isinstance(value, Decimal):
        text = f"{value:.2f}" if column.endswith("_eur") else f"{value:g}"
        text = text.replace(".", ",")
        return f"{text} €" if column.endswith("_eur") else text
    return str(value)


def enrich_rows(connection, database, question, rows):
    """Ajoute les noms utiles quand le modèle ne sélectionne qu'un identifiant."""
    enriched = [dict(row) for row in rows]
    question_lower = question.casefold()

    lookups = []
    if enriched and database == "reservations" and "room_id" in enriched[0]:
        lookups.append(("room_id", "public.rooms", "room_name"))
    if enriched and database == "shop" and "customer_id" in enriched[0]:
        lookups.append(("customer_id", "public.customers", "customer_name"))

    for id_column, table, name_column in lookups:
        if name_column in enriched[0]:
            continue
        if id_column == "room_id" and not any(
            word in question_lower for word in ("chambre", "room")
        ):
            continue
        if id_column == "customer_id" and not any(
            word in question_lower for word in ("client", "customer")
        ):
            continue

        identifiers = {
            row[id_column]
            for row in enriched
            if row.get(id_column) is not None
        }
        if not identifiers:
            continue

        names = connection.execute(
            f"SELECT id, name FROM {table} WHERE id = ANY(%s)",
            (list(identifiers),),
        ).fetchall()
        names_by_id = {row["id"]: row["name"] for row in names}
        for row in enriched:
            identifier = row.get(id_column)
            if identifier in names_by_id:
                row[name_column] = names_by_id[identifier]

    return enriched


def format_rows_for_user(question, database, rows):
    """Transforme des lignes SQL en réponse lisible sans détails techniques."""
    if not rows:
        return "Je n’ai trouvé aucun résultat."

    records = [dict(row) for row in rows]
    question_lower = question.casefold()
    first = records[0]
    room_name = first.get("room_name") or first.get("name")
    reservation_count = next(
        (first.get(key) for key in (
            "reservation_count", "total_reservations", "count", "count_bookings"
        ) if key in first),
        None,
    )
    if (
        database == "reservations"
        and room_name is not None
        and reservation_count is not None
        and "chambre" in question_lower
        and "plus" in question_lower
    ):
        plural = "réservation" if reservation_count == 1 else "réservations"
        return (
            f"La chambre « {room_name} » a reçu le plus de {plural} "
            f"({format_value(reservation_count, 'reservation_count')})."
        )

    count_columns = (
        "total_orders", "order_count", "total_reservations", "reservation_count"
    )
    for column in count_columns:
        if column in first:
            label = "commandes" if "order" in column else "réservations"
            return f"Il y a {format_value(first[column], column)} {label}."

    if "total_amount_eur" in first:
        return (
            "Le montant total est de "
            f"{format_value(first['total_amount_eur'], 'total_amount_eur')}."
        )

    if "customer_name" in first and "total_spent_eur" in first:
        return (
            f"{first['customer_name']} est le client qui a le plus dépensé : "
            f"{format_value(first['total_spent_eur'], 'total_spent_eur')}."
        )

    lines = []
    for record in records:
        parts = []
        for column, value in record.items():
            if column.endswith("_id") and "id" not in question_lower:
                continue
            parts.append(
                f"{friendly_column_name(column)} : {format_value(value, column)}"
            )
        lines.append(" · ".join(parts) or "Résultat disponible.")
    return "\n".join(lines)


def format_answer(question, result_sets):
    if len(result_sets) == 1:
        database, rows = result_sets[0]
        return format_rows_for_user(question, database, rows)

    return "\n\n".join(
        f"{friendly_database_name(database)} :\n"
        f"{format_rows_for_user(question, database, rows)}"
        for database, rows in result_sets
    )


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


def filter_schemas(schemas, selection):
    """Limite les schémas aux tables et colonnes choisies par l'utilisateur."""
    if selection is None:
        return schemas

    filtered = {}
    for database, schema in schemas.items():
        database_selection = selection.get(database, {})
        selected_columns = {
            (table_name, column_name)
            for table_name, columns in database_selection.items()
            for column_name in columns
        }
        selected_tables = {table_name for table_name, _ in selected_columns}
        columns = [
            column
            for column in schema["columns"]
            if (column["table_name"], column["column_name"]) in selected_columns
        ]

        foreign_keys = []
        for foreign_key in schema["foreign_keys"]:
            referenced = re.search(
                r"REFERENCES\s+(?:public\.)?([A-Za-z_]\w*)",
                foreign_key["definition"],
                re.IGNORECASE,
            )
            if (
                foreign_key["table_name"] in selected_tables
                and referenced
                and referenced.group(1) in selected_tables
            ):
                foreign_keys.append(foreign_key)

        filtered[database] = {
            "description": (
                f"{schema.get('description', '')} "
                f"Périmètre autorisé : {', '.join(sorted(selected_tables)) or 'aucune table'}."
            ),
            "columns": columns,
            "foreign_keys": foreign_keys,
        }
    return filtered


def validate_query_scope(query, full_schema, selected_schema):
    """Refuse une requête qui sort du périmètre de tables ou colonnes choisi."""
    if not re.match(r"^\s*SELECT\b", query, re.IGNORECASE):
        raise ValueError("Seules les requêtes de lecture SELECT sont autorisées.")

    full_columns = {}
    selected_columns = {}
    for column in full_schema["columns"]:
        full_columns.setdefault(column["table_name"], set()).add(
            column["column_name"]
        )
    for column in selected_schema["columns"]:
        selected_columns.setdefault(column["table_name"], set()).add(
            column["column_name"]
        )

    allowed_tables = set(selected_columns)
    table_aliases = {}
    table_pattern = re.compile(
        r"\b(?:FROM|JOIN)\s+(?:public\.)?([A-Za-z_]\w*)"
        r"(?:\s+(?:AS\s+)?([A-Za-z_]\w*))?",
        re.IGNORECASE,
    )
    sql_keywords = {
        "as", "on", "where", "join", "left", "right", "inner", "outer",
        "full", "cross", "group", "order", "limit", "offset", "having",
        "union", "except", "intersect",
    }

    for match in table_pattern.finditer(query):
        table_name = match.group(1).lower()
        alias = (match.group(2) or "").lower()
        if table_name not in {table.lower() for table in allowed_tables}:
            raise ValueError(
                f"La requête utilise la table « {table_name} », qui n'est pas sélectionnée."
            )
        table_aliases[table_name] = table_name
        if alias and alias not in sql_keywords:
            table_aliases[alias] = table_name

    cleaned_query = re.sub(r"'(?:''|[^'])*'", "", query)
    for qualifier, column_name in re.findall(
        r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b", cleaned_query
    ):
        qualifier = qualifier.lower()
        column_name = column_name.lower()
        if qualifier == "public":
            continue
        table_name = table_aliases.get(qualifier)
        if table_name and column_name not in {
            column.lower() for column in selected_columns.get(table_name, set())
        }:
            raise ValueError(
                f"La colonne « {column_name} » n'est pas sélectionnée pour « {table_name} »."
            )

    excluded_columns = {
        column.lower()
        for table_name, columns in full_columns.items()
        if table_name in allowed_tables
        for column in columns - selected_columns.get(table_name, set())
    }
    for column_name in excluded_columns:
        if re.search(rf"\b{re.escape(column_name)}\b", cleaned_query, re.IGNORECASE):
            raise ValueError(
                f"La requête utilise la colonne « {column_name} », qui n'est pas sélectionnée."
            )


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
Le schéma fourni représente un périmètre volontairement choisi par l'utilisateur.
N'utilise jamais une table ou une colonne absente de ce schéma. Si elle est
nécessaire, demande à l'utilisateur d'élargir le périmètre.
Les anciennes réponses peuvent contenir des erreurs. Utilise l'historique
uniquement pour comprendre les références des questions de suivi.

Les exemples validés par l'utilisateur peuvent t'aider à interpréter
la demande et à construire le SQL. Utilise uniquement les exemples
pertinents et compatibles avec les schémas actuels.
La question actuelle et ses précisions priment sur les exemples.
Adapte les noms, dates et filtres à la demande actuelle.
Quand la question contient « Précision : », le texte qui suit est le choix
déjà donné par l'utilisateur. Applique ce choix directement et ne redemande
pas la même précision. « Montant dépensé » signifie trier les clients par la
somme de orders.amount_eur ; « Nombre de commandes » signifie les compter.

Le résultat sera montré à une personne qui ne connaît pas SQL.
N'utilise pas de clarification quand une interprétation raisonnable suffit.
Par exemple, « meilleur client » signifie par défaut le client qui a le plus
dépensé. Si une clarification est réellement indispensable, explique le
choix en langage courant et propose deux réponses concrètes que l'utilisateur
peut recopier, par exemple « montant dépensé » ou « nombre de commandes ».

N'affiche pas d'identifiants techniques si un nom lisible existe.
Pour une question sur la chambre qui a reçu le plus de réservations, sélectionne
obligatoirement public.rooms.name avec un alias room_name et compte les lignes
de public.bookings. Ne sélectionne pas seulement bookings.room_id.
Pour une question sur un client, sélectionne customers.name avec l'alias
customer_name plutôt que customer_id. Utilise des alias explicites pour les
compteurs, comme total_orders ou total_reservations, et pour les montants,
comme total_amount_eur ou total_spent_eur.

Réponds avec un objet JSON contenant exactement trois champs :
- "clarification" : null ou une question de clarification en français.
- "options" : une liste vide, ou 2 à 4 réponses courtes et mutuellement
  exclusives que l'utilisateur peut choisir pour répondre à la clarification.
- "queries" : un objet dont les clés sont des noms de bases et les valeurs
  sont les requêtes SQL à exécuter.

Génère au maximum une requête SELECT par base.
Utilise uniquement les tables, colonnes et clés étrangères du schéma de
la base concernée. Préfixe les tables avec public.
Si la question demande deux résultats indépendants, tu peux utiliser
une requête dans chaque base. Ne fais pas de jointure entre bases.
Si la demande est ambiguë ou impossible avec les schémas fournis,
renseigne "clarification", propose des "options" simples sans vocabulaire
technique et renvoie "queries": {}.
Quand aucune clarification n'est nécessaire, renvoie "clarification": null
et "options": [].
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
    options = plan.get("options", [])
    queries = plan.get("queries")

    if not isinstance(options, list) or len(options) > 4:
        raise ValueError("Les options de clarification sont invalides.")
    if any(not isinstance(option, str) or not option.strip() for option in options):
        raise ValueError("Chaque option de clarification doit être un texte.")
    options = [option.strip() for option in options]

    if clarification is not None:
        if not isinstance(clarification, str) or not clarification.strip():
            raise ValueError("La réponse de clarification est invalide.")
        if queries is not None and queries != {}:
            raise ValueError("Une clarification seule ne doit pas contenir de SQL.")
        if len(options) < 2:
            raise ValueError(
                "Une clarification doit proposer au moins deux options."
            )
        return clarification.strip(), {}, options

    if not isinstance(queries, dict):
        raise ValueError(
            "Ollama n'a fourni ni requête SQL valide ni question de clarification."
        )

    if not queries:
        raise ValueError("Ollama n'a proposé aucune requête.")
    if options:
        raise ValueError("Les options ne sont permises qu'avec une clarification.")

    for database, query in queries.items():
        if database not in schemas:
            raise ValueError(f"Base inconnue : {database}")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"Requête manquante pour {database}.")

    return None, queries, []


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
                    "reservations": (
                        "Hôtel. Les voyageurs sont dans public.guests, les chambres dans "
                        "public.rooms et les réservations dans public.bookings. "
                        "Pour parler d'une chambre, utilise rooms.name plutôt que rooms.id."
                    ),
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
                    clarification, queries, options = ask_ollama(
                        question, schemas, history, model
                    )
                except (URLError, TimeoutError, ValueError, KeyError) as error:
                    print(f"Erreur Ollama : {error}")
                    continue

                if clarification:
                    print(clarification)
                    print("Réponds en recopiant l'une des options proposées :")
                    for index, option in enumerate(options, start=1):
                        print(f"  {index}. {option}")
                else:
                    result_sets = []
                    for database, query in queries.items():
                        print(f"\nRequête générée [{friendly_database_name(database)}]\n{query}")
                        try:
                            rows = execute_query(connections[database], query)
                            rows = enrich_rows(
                                connections[database], database, question, rows
                            )
                        except psycopg.Error as error:
                            print(
                                f"[{friendly_database_name(database)}] "
                                f"Erreur PostgreSQL : {error}"
                            )
                            continue

                        result_sets.append((database, rows))

                    if result_sets:
                        print(f"\n{format_answer(question, result_sets)}")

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
