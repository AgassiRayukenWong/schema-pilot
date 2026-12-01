import json
import os
import queue
import re
import sqlite3
import threading
import tkinter as tk
from contextlib import closing
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from uuid import uuid4

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

from app import (
    ask_ollama,
    enrich_rows,
    filter_schemas,
    format_answer,
    friendly_database_name,
    read_schema,
    validate_query_scope,
)


DATABASES = {
    "shop": (
        "Boutique : clients, commandes et montants en euros. "
        "Pour calculer les dépenses d'un client, relie orders.customer_id "
        "à customers.id, filtre sur customers.name et additionne orders.amount_eur."
        " "
        "Le nom enregistré peut être un prénom seul, comme Karim. "
        "Recherche le nom donné dans customers.name. Demande une précision "
        "uniquement si plusieurs clients correspondent. "
    ),
    "reservations": (
        "Hôtel : voyageurs, chambres et réservations. "
        "Relie bookings.room_id à rooms.id pour compter les réservations par chambre. "
        "Pour identifier une chambre dans la réponse, affiche rooms.name. "
        "Si une chambre est nommée, filtre sur rooms.name. "
        "Pour une question combinée avec la boutique, applique les filtres "
        "clients à shop et les filtres chambres à reservations. "
    ),
}

FEEDBACK_PATH = Path(__file__).with_name("feedback.sqlite3")
BACKGROUND = "#f3f5fa"
INK = "#152238"
ACCENT = "#254fc2"

def find_feedback_examples(question, schemas):
    if not FEEDBACK_PATH.exists():
        return []

    def words(text):
        return set(re.findall(r"\w+", text.casefold()))

    question_words = words(question)
    examples = []

    with closing(sqlite3.connect(FEEDBACK_PATH)) as connection:
        table_exists = connection.execute("""
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'feedback'
        """).fetchone()

        if not table_exists:
            return []

        records = connection.execute("""
            SELECT question, queries_json
            FROM feedback
            WHERE rating = 'like'
            ORDER BY updated_at DESC, rowid DESC
            LIMIT 100
        """).fetchall()

    for previous_question, queries_json in records:
        previous_words = words(previous_question)
        common = question_words & previous_words
        score = len(common) / max(len(question_words | previous_words), 1)
        if len(common) < 2 or score < 0.25:
            continue

        queries = json.loads(queries_json)
        if not queries or any(database not in schemas for database in queries):
            continue

        examples.append((score, {"question": previous_question, "queries": queries}))

    examples.sort(key=lambda item: item[0], reverse=True)
    return [example for _, example in examples[:3]]


def load_schemas():
    database_url = os.environ["DATABASE_URL"]
    schemas = {}
    for database, description in DATABASES.items():
        with psycopg.connect(
            database_url,
            dbname=database,
            autocommit=True,
            connect_timeout=5,
            row_factory=dict_row,
        ) as connection:
            schemas[database] = {
                "description": description,
                **read_schema(connection),
            }
    return schemas


def answer_question(question, history, selection=None):
    database_url = os.environ["DATABASE_URL"]
    model = os.environ["OLLAMA_MODEL"]

    full_schemas = load_schemas()
    schemas = filter_schemas(full_schemas, selection)
    if not any(schema["columns"] for schema in schemas.values()):
        return (
            "Le périmètre est vide. Sélectionne au moins une table et une colonne.",
            {},
            None,
            [],
        )

    examples = find_feedback_examples(question, schemas)
    clarification, queries, options = ask_ollama(
        question, schemas, history, model, examples=examples
    )
    if clarification:
        return clarification, queries, clarification, options

    result_sets = []
    errors = []
    for database, query in queries.items():
        try:
            validate_query_scope(query, full_schemas[database], schemas[database])
            with psycopg.connect(
                database_url,
                dbname=database,
                connect_timeout=5,
                row_factory=dict_row,
            ) as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SET LOCAL statement_timeout = '3s'")

                with connection.cursor(name="schema_pilot_gui_results") as cursor:
                    cursor.execute(query)
                    rows = cursor.fetchmany(20)
                rows = enrich_rows(connection, database, question, rows)
        except ValueError as error:
            errors.append(
                f"{friendly_database_name(database)} : le périmètre actuel ne contient "
                "pas toutes les informations nécessaires. Sélectionne la table ou "
                "la colonne manquante dans le bouton Périmètre."
            )
            continue
        except psycopg.Error:
            errors.append(
                f"{friendly_database_name(database)} : je n’ai pas pu lire les données. "
                "Vérifie que PostgreSQL est démarré."
            )
            continue

        result_sets.append((database, rows))

    answer = format_answer(question, result_sets) if result_sets else "Je n’ai trouvé aucun résultat."
    if errors:
        answer = f"{answer}\n\n" + "\n".join(errors)
    return answer, queries, None, []


def save_feedback(response_id, question, answer, queries, rating):
    with closing(sqlite3.connect(FEEDBACK_PATH)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS feedback (
                response_id TEXT PRIMARY KEY,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                queries_json TEXT NOT NULL,
                rating TEXT NOT NULL CHECK (rating IN ('like', 'dislike')),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            INSERT INTO feedback (response_id, question, answer, queries_json, rating)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(response_id) DO UPDATE SET
                rating = excluded.rating,
                updated_at = CURRENT_TIMESTAMP
        """, (response_id, question, answer, json.dumps(queries, ensure_ascii=False), rating))


class SchemaPilotChat:
    def __init__(self, root):
        self.root = root
        self.history = []
        self.pending = queue.Queue()
        self.busy = False
        self.scope_selection = None

        root.title("SchemaPilot")
        root.geometry("820x660")
        root.minsize(480, 400)
        root.configure(background=BACKGROUND)

        header = tk.Frame(root, background=INK, padx=20, pady=14)
        header.pack(fill="x")
        tk.Label(
            header, text="SchemaPilot", font=("Segoe UI", 20, "bold"),
            background=INK, foreground="white",
        ).pack(anchor="w")

        panel = tk.Frame(root, background=BACKGROUND)
        panel.pack(fill="both", expand=True, padx=14, pady=(12, 0))

        self.canvas = tk.Canvas(panel, background=BACKGROUND, highlightthickness=0)
        scrollbar = ttk.Scrollbar(panel, orient="vertical", command=self.canvas.yview)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.configure(yscrollcommand=scrollbar.set)

        self.messages = tk.Frame(self.canvas, background=BACKGROUND)
        window_id = self.canvas.create_window((0, 0), window=self.messages, anchor="nw")
        self.messages.bind("<Configure>", self.scroll_to_bottom)
        self.canvas.bind(
            "<Configure>",
            lambda event: self.canvas.itemconfigure(window_id, width=event.width),
        )

        composer = ttk.Frame(root, padding=14)
        composer.pack(fill="x")

        self.status = tk.StringVar(value="Prêt")
        ttk.Label(composer, textvariable=self.status).pack(anchor="w", pady=(0, 6))

        toolbar = ttk.Frame(composer)
        toolbar.pack(fill="x", pady=(0, 6))
        self.scope_button = ttk.Button(
            toolbar,
            text="Périmètre : tout le schéma",
            command=self.open_scope_selector,
        )
        self.scope_button.pack(side="left")

        self.entry = ttk.Entry(composer, font=("Segoe UI", 12))
        self.entry.pack(side="left", fill="x", expand=True, ipady=6)
        self.entry.bind("<Return>", self.send)

        self.send_button = ttk.Button(composer, text="Envoyer", command=self.send)
        self.send_button.pack(side="left", padx=(8, 0))
        self.entry.focus_set()

        self.add_message(
            "SchemaPilot",
            "Pose une question sur les commandes ou les réservations.",
        )

    def scroll_to_bottom(self, _event):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self.canvas.yview_moveto(1)

    def selected_scope_summary(self, selection):
        tables = sum(len(table_columns) for table_columns in selection.values())
        columns = sum(
            len(columns)
            for table_columns in selection.values()
            for columns in table_columns.values()
        )
        return f"Périmètre : {tables} table(s) / {columns} colonne(s)"

    def open_scope_selector(self):
        if self.busy:
            return

        try:
            schemas = load_schemas()
        except (KeyError, psycopg.Error) as error:
            messagebox.showerror(
                "Périmètre indisponible",
                f"Impossible de lire la structure des bases : {error}",
                parent=self.root,
            )
            return

        if self.scope_selection is None:
            self.scope_selection = {
                database: {
                    table_name: [
                        column["column_name"]
                        for column in schema["columns"]
                        if column["table_name"] == table_name
                    ]
                    for table_name in sorted(
                        {column["table_name"] for column in schema["columns"]}
                    )
                }
                for database, schema in schemas.items()
            }

        dialog = tk.Toplevel(self.root)
        dialog.title("Périmètre d’analyse")
        dialog.geometry("620x600")
        dialog.minsize(500, 420)
        dialog.transient(self.root)

        ttk.Label(
            dialog,
            text=(
                "Choisis les tables et colonnes que SchemaPilot pourra utiliser. "
                "Les éléments décochés seront exclus des requêtes."
            ),
            wraplength=570,
            justify="left",
        ).pack(anchor="w", padx=14, pady=(14, 8))

        notebook = ttk.Notebook(dialog)
        notebook.pack(fill="both", expand=True, padx=14, pady=(0, 10))

        table_vars = {}
        column_vars = {}

        def set_table(database, table_name):
            value = table_vars[database][table_name].get()
            for variable in column_vars[database][table_name].values():
                variable.set(value)

        def sync_table(database, table_name):
            variables = column_vars[database][table_name].values()
            table_vars[database][table_name].set(
                bool(variables) and all(variable.get() for variable in variables)
            )

        for database, schema in schemas.items():
            tab = ttk.Frame(notebook, padding=10)
            notebook.add(tab, text=friendly_database_name(database))
            table_vars[database] = {}
            column_vars[database] = {}

            tables = sorted({column["table_name"] for column in schema["columns"]})
            for table_name in tables:
                table_frame = ttk.LabelFrame(tab, text=table_name, padding=8)
                table_frame.pack(fill="x", pady=(0, 8))

                selected_columns = set(
                    self.scope_selection.get(database, {}).get(table_name, [])
                )
                table_var = tk.BooleanVar(
                    value=bool(selected_columns)
                    and selected_columns == {
                        column["column_name"]
                        for column in schema["columns"]
                        if column["table_name"] == table_name
                    }
                )
                table_vars[database][table_name] = table_var
                ttk.Checkbutton(
                    table_frame,
                    text="Sélectionner toute la table",
                    variable=table_var,
                    command=lambda db=database, table=table_name: set_table(db, table),
                ).pack(anchor="w")

                column_vars[database][table_name] = {}
                for column in schema["columns"]:
                    if column["table_name"] != table_name:
                        continue
                    column_var = tk.BooleanVar(
                        value=column["column_name"] in selected_columns
                    )
                    column_vars[database][table_name][column["column_name"]] = column_var
                    ttk.Checkbutton(
                        table_frame,
                        text=f"{column['column_name']} ({column['data_type']})",
                        variable=column_var,
                        command=lambda db=database, table=table_name: sync_table(db, table),
                    ).pack(anchor="w", padx=(22, 0))

        actions = ttk.Frame(dialog, padding=(14, 0, 14, 14))
        actions.pack(fill="x")

        def set_all(value):
            for database in column_vars:
                for table_name, variables in column_vars[database].items():
                    table_vars[database][table_name].set(value)
                    for variable in variables.values():
                        variable.set(value)

        def apply_selection():
            self.scope_selection = {
                database: {
                    table_name: [
                        column_name
                        for column_name, variable in variables.items()
                        if variable.get()
                    ]
                    for table_name, variables in tables.items()
                    if any(variable.get() for variable in variables.values())
                }
                for database, tables in column_vars.items()
            }
            self.scope_button.configure(
                text=self.selected_scope_summary(self.scope_selection)
            )
            self.history = []
            self.status.set("Périmètre mis à jour")
            dialog.destroy()

        ttk.Button(actions, text="Tout sélectionner", command=lambda: set_all(True)).pack(
            side="left"
        )
        ttk.Button(actions, text="Tout désélectionner", command=lambda: set_all(False)).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(actions, text="Annuler", command=dialog.destroy).pack(
            side="right", padx=(6, 0)
        )
        ttk.Button(actions, text="Appliquer", command=apply_selection).pack(side="right")

        dialog.grab_set()

    def add_message(self, author, text):
        color = "#e5edff" if author == "Toi" else "white"
        card = tk.Frame(self.messages, background=color, padx=14, pady=10)
        card.pack(fill="x", padx=(0, 8), pady=(0, 10))

        tk.Label(
            card, text=author, background=color, foreground=ACCENT,
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w")

        body = self.add_selectable_text(card, text, color, auto_size=True)
        body.pack(fill="x", pady=(4, 0))
        return card

    def add_selectable_text(self, parent, text, background, auto_size=False):
        estimated_lines = max(
            1,
            sum(max(1, (len(line) + 54) // 55) for line in text.splitlines()),
        ) if text else 1
        body = tk.Text(
            parent,
            wrap="word",
            height=estimated_lines if auto_size else 1,
            background=background,
            foreground=INK,
            font=("Segoe UI", 11),
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            padx=0,
            pady=0,
            exportselection=False,
        )
        body.insert("1.0", text)
        body.bind("<KeyPress>", self.handle_text_key)
        return body

    def handle_text_key(self, event):
        if event.state & 0x4 and event.keysym.lower() == "c":
            return self.copy_selection(event)
        if event.state & 0x4 and event.keysym.lower() == "a":
            event.widget.tag_add("sel", "1.0", "end-1c")
            return "break"
        return "break"

    def copy_selection(self, event):
        try:
            selected = event.widget.get("sel.first", "sel.last")
        except tk.TclError:
            return "break"
        self.copy_text(selected)
        return "break"

    def add_answer(self, question, answer, queries, options):
        card = self.add_message("SchemaPilot", answer)

        if options:
            prompt = tk.Label(
                card,
                text="Choisis une réponse :",
                background="white",
                foreground=INK,
                font=("Segoe UI", 10, "bold"),
                anchor="w",
            )
            prompt.pack(fill="x", pady=(10, 4))

            choices = ttk.Frame(card)
            choices.pack(fill="x")
            for option in options:
                ttk.Button(
                    choices,
                    text=option,
                    command=lambda value=option: self.send_option(question, value),
                ).pack(side="left", padx=(0, 6))

            return

        actions = ttk.Frame(card)
        actions.pack(fill="x", pady=(10, 0))

        response_id = uuid4().hex
        feedback_status = tk.StringVar()

        def rate(rating):
            try:
                save_feedback(response_id, question, answer, queries, rating)
            except sqlite3.Error as error:
                messagebox.showerror("Avis non enregistré", str(error), parent=self.root)
                return

            label = "Réponse utile" if rating == "like" else "Réponse incorrecte"
            feedback_status.set(f"{label} · avis enregistré")

            if rating == "dislike":
                correction = simpledialog.askstring(
                    "Corriger la réponse",
                    "Qu’est-ce qui est incorrect ?",
                    parent=self.root,
                )
                if correction and correction.strip():
                    self.entry.delete(0, "end")
                    self.entry.insert(
                        0, f"{question} — Précision : {correction.strip()}"
                    )
                    self.entry.focus_set()

        ttk.Button(
            actions, text="✓ Utile", command=lambda: rate("like"),
        ).pack(side="left")
        ttk.Button(
            actions, text="✕ Incorrect", command=lambda: rate("dislike"),
        ).pack(side="left", padx=6)
        ttk.Label(actions, textvariable=feedback_status).pack(side="left")

        if queries:
            ttk.Button(
                actions, text="Voir le SQL", command=lambda: self.show_sql(queries),
            ).pack(side="right")

    def copy_text(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()
        self.status.set("Texte copié")
        self.root.after(2000, lambda: self.status.set("Prêt"))

    def send_option(self, question, option):
        if self.busy:
            return
        clarified_question = f"{question} — Précision : {option}"
        self.entry.delete(0, "end")
        self.entry.insert(0, clarified_question)
        self.send()

    def show_sql(self, queries):
        window = tk.Toplevel(self.root)
        window.title("SQL généré")
        window.geometry("650x340")

        code = self.add_selectable_text(window, "", "white")
        code.configure(padx=12, pady=12)
        code.pack(fill="both", expand=True)
        sql_text = "\n\n".join(
            f"[{database}]\n{query}" for database, query in queries.items()
        )
        code.insert("1.0", sql_text)

    def send(self, _event=None):
        question = self.entry.get().strip()
        if self.busy or not question:
            return

        self.busy = True
        self.entry.delete(0, "end")
        self.send_button.configure(state="disabled")
        self.status.set("SchemaPilot interroge les données…")
        self.add_message("Toi", question)

        history = [] if " — Précision : " in question else list(self.history)

        threading.Thread(
            target=self.run_question,
            args=(question, history, self.scope_selection),
            daemon=True,
        ).start()

        self.root.after(75, self.poll_result)

    def run_question(self, question, history, selection):
        try:
            answer, queries, clarification, options = answer_question(
                question, history, selection
            )
        except Exception as error:
            self.pending.put((question, str(error), None, None, []))
        else:
            self.pending.put((question, answer, queries, clarification, options))

    def poll_result(self):
        try:
            question, answer, queries, clarification, options = self.pending.get_nowait()
        except queue.Empty:
            self.root.after(75, self.poll_result)
            return

        self.busy = False
        self.send_button.configure(state="normal")
        self.status.set("Prêt")
        self.entry.focus_set()

        if queries is None:
            self.add_message("Erreur", answer)
            return

        self.add_answer(question, answer, queries, options)
        self.history.append({"question": question, "clarification": clarification})
        self.history = self.history[-4:]


if __name__ == "__main__":
    load_dotenv()
    root = tk.Tk()
    SchemaPilotChat(root)
    root.mainloop()
