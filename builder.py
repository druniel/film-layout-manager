from __future__ import annotations
from typing import TYPE_CHECKING
import data_types as dt
import random

if TYPE_CHECKING:
    import networkx as nx

def _build_flow_graph(films: list[dt.Film], category_rules: list[dt.CategoryRule], capacities: dict[str, int], film_to_col: dict | None = None, spacing: int = 0) -> nx.DiGraph:
    if film_to_col is None:
        film_to_col = {}
        
    import networkx as nx
    G = nx.DiGraph()
    cat_to_col = {rule.name: idx for idx, rule in enumerate(category_rules)}
    open_cats: set[str] = set()
    
    for rule in category_rules:
        cap = capacities.get(rule.name, 0)
        if cap > 0:
            cat_node = f"C_{rule.name}"
            G.add_node(cat_node)
            G.add_edge(cat_node, "T", capacity=capacities.get(rule.name, 0), weight=0) #propojení uzlu dané kategorie > s uzlem spotřebitele; kapacita = kolik max filmů může z kategorie ke spotřebiteli odtéct - kapacita je max 10 popř míň; váha znamená, kolik stojí poslat jednu jednotku, 0 = neutrální
            open_cats.add(rule.name)
    
    candidate_count = 0
    
    if open_cats:
        for film in films:
            if not film.categories:
                continue

            original_columns = film_to_col.get(film.id, ())
            valid_edges: list[tuple[str, int]] = []

            for cat_name in film.categories:
                if cat_name not in open_cats:
                    continue
                col_idx = cat_to_col.get(cat_name)
                if col_idx is None:
                    continue
                if spacing and any(abs(col_idx - c) < spacing for c in original_columns):
                    continue

                match cat_name:
                    case "Plná velikost 1" | "Plná velikost 2" | "Plná velikost 3": edge_weight = -90
                    case "Náš výběr": edge_weight = -80
                    case "Originální produkce": edge_weight = -70
                    case "Pro děti" | "Komedie": edge_weight = -60
                    case "Obsah zdarma": edge_weight = -50
                    case "Seriály": edge_weight = -40
                    case "Rodinné filmy" | "Misijní filmy" | "Poutnické filmy": edge_weight = -30
                    case _: edge_weight = 0

                valid_edges.append((f"C_{cat_name}", edge_weight))

            if not valid_edges: # film se nikam nevejde, uzel ani hrany vůbec nevzniknou
                continue

            candidate_count += 1
            movie_node = f"M_{film.id}"
            G.add_node(movie_node)

            match film.priority:
                case 1: weight = -10**50
                case 2: weight = -10**45
                case 3: weight = -10**40
                case 4: weight = -10**35
                case _: weight = -10**30

            if original_columns:
                weight //= 10**25

            G.add_edge("S", movie_node, capacity=1, weight=weight)
            for cat_node, edge_weight in valid_edges:
                G.add_edge(movie_node, cat_node, capacity=1, weight=edge_weight)

    G.add_node("S", demand=-candidate_count)
    G.add_node("T", demand=candidate_count)
    G.add_edge("S", "T", capacity=candidate_count, weight=0)
    return G

def _extract_flow_results(flow_dict, films, category_rules, table, id_table, cat_counts, used_films, film_to_col):
    if not flow_dict: return
    cat_to_col = {rule.name: idx for idx, rule in enumerate(category_rules)} # rychlé zjištění čísla sloupce dle názvu kategorie
    
    for film in films:
        movie_node = f"M_{film.id}"
        for target_node, flow_value in flow_dict.get(movie_node, {}).items(): # flow_dict.get vrátí cíle a objem (např. {'C_Drama': 1, 'C_Náš výběr': 0})
            if flow_value > 0 and target_node.startswith("C_"): # pokud film protekl do daného uzlu, je to to co hledáme
                cat_name = target_node.removeprefix("C_")
                col_idx = cat_to_col[cat_name] #zjistí index kategorie v tabulce
                row_idx = None
                
                for r in range(category_rules[col_idx].capacity): # hledá první volný řádek v daném sloupci
                    if id_table[r][col_idx] is None:
                        row_idx = r
                        break
                
                if row_idx is not None:
                    table[row_idx][col_idx] = film.title
                    id_table[row_idx][col_idx] = film.id
                    cat_counts[cat_name] += 1
                    used_films.add(film.id)
                    film_to_col.setdefault(film.id, []).append(col_idx) #pokud film v tomto sledovacím dictu neexistuje, vytvoří nový klíč a k němu list. pak vloží do listu číslo kategorie; číslo sloupce pro rozestupy

def generate_layout(films: list[dt.Film], category_rules: list[dt.CategoryRule]) -> dt.LayoutResult:
    table = [["" for _ in range(len(category_rules))] for _ in range(dt.MAX_ROWS)]
    id_table: list[list[int | None]] = [[None for _ in range(len(category_rules))] for _ in range(dt.MAX_ROWS)]
    cat_counts = {rule.name: 0 for rule in category_rules}
    capacities = {rule.name: rule.capacity for rule in category_rules} # Na začátku je kapacita rovna pravidlům
    used_films = set()
    film_to_col = {}
    unassigned_films = []
    shuffled_films = list(films) # vytvoří nezávislou kopii
    random.shuffle(shuffled_films)
    shuffled_films.sort(key=lambda f: f.priority)
    G = _build_flow_graph(shuffled_films, category_rules, capacities, film_to_col, spacing=0)
    
    if G.nodes["T"]["demand"] > 0:
        try:
            import networkx as nx
            flow_dict = nx.min_cost_flow(G)
        except Exception as e:
            raise RuntimeError(f"Chyba v NetworkX (Fáze 1): {e}")

        _extract_flow_results(flow_dict, shuffled_films, category_rules, table, id_table, cat_counts, used_films, film_to_col)
    
    for f in shuffled_films:
        if f.id not in used_films:
            if not f.categories:
                unassigned_films.append((f, "Film nemá v Excelu přiřazenou žádnou kategorii"))
            else:
                unassigned_films.append((f, "Kapacita vhodných kategorií je plná"))
    
    message = f"Úspěšně přiřazeno {len(used_films)} unikátních filmů do {sum(cat_counts.values())} okýnek."
    return dt.LayoutResult(table, id_table, cat_counts, used_films, unassigned_films, message)

def refill_empty_slots(layout: dt.LayoutResult, films: list[dt.Film], category_rules: list[dt.CategoryRule]) -> dt.LayoutResult:
    total_capacity = sum(rule.capacity for rule in category_rules)
    film_to_col = {}
    
    if (total_capacity - layout.total_placed) <= 0:
        layout.message = "Není co doplňovat, všechna místa jsou plná."
        return layout
    
    for row in layout.id_table: # Z ID tabulky získáme aktuální informace o tom, ve kterých sloupcích už filmy leží
        for c_idx, film_id in enumerate(row):
            if film_id is not None:
                film_to_col.setdefault(film_id, []).append(c_idx)
    
    if any(len(cols) > dt.MAX_OCCURRENCES for cols in film_to_col.values()):
        raise ValueError("Kritická chyba: Vstupní rozvržení porušuje pravidlo maximálně 2 výskytů na film.")
    
    remaining_caps = {rule.name: rule.capacity - layout.category_counts.get(rule.name, 0) for rule in category_rules}
    if not any(cap > 0 for cap in remaining_caps.values()):
        layout.message = "Není co doplňovat, všechna místa jsou plná."
        return layout

    eligible_films = [f for f in films if f.categories and len(film_to_col.get(f.id, ())) < dt.MAX_OCCURRENCES]
    random.shuffle(eligible_films)
    G = _build_flow_graph(eligible_films, category_rules, remaining_caps, film_to_col, spacing=dt.MIN_SPACING)

    films_before = layout.total_placed
    if G.nodes["T"]["demand"] > 0:
        try:
            import networkx as nx
            flow_dict = nx.min_cost_flow(G)
        except Exception as e:
            raise RuntimeError(f"Chyba v NetworkX (Fáze 2): {e}")
        _extract_flow_results(flow_dict, eligible_films, category_rules, layout.result_table, layout.id_table, layout.category_counts, layout.used_films, film_to_col)
    films_after = layout.total_placed
    layout.message = f"Úspěšně doplněno {films_after - films_before} filmů z rebufferu."
    return layout