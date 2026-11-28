#!/usr/bin/env python3
"""Find the recipes in recetas/ most similar to a candidate recipe.

Usage:
    uv run python scripts/find_similar.py <candidate.yaml> [--top 5] [--json]
    uv run python scripts/find_similar.py --evaluate     # do variants find their main recipe?
    uv run python scripts/find_similar.py --status       # evaluate + log check: should we move to phase 2?

The candidate is a draft YAML with the same schema as a recipe (only
`titulo`, `tags` and `ingredientes` are needed). Similarity is lexical, no
external services: IDF-weighted Jaccard over ingredient words, plus Jaccard
over title words and tags. Ingredients present in most recipes (salt, oil...)
weigh little on their own because of the IDF.

The score only ranks candidates; the add / variant / discard decision is made
by reading the top matches (see the receta-adaptada skill).

`--status` reads scripts/similar-log.yaml (one entry per check made by the
skill) and prints whether the lexical approach is still enough or phase 2
(local embeddings) is worth considering. The thresholds are the constants
below; tune them here and in the log header together.

Needs PyYAML (declared in pyproject.toml; run it with uv run).
"""
import argparse
import json
import math
import re
import sys
import unicodedata
from pathlib import Path

try:
    import yaml
except ImportError:
    print("Missing PyYAML. Run this script with: uv run python <script>", file=sys.stderr)
    sys.exit(1)

W_INGREDIENTS, W_TITLE, W_TAGS = 0.55, 0.30, 0.15

# Phase 2 criteria (any one is enough to recommend it).
MAX_LEXICAL_MISSES = 3        # candidates where a related recipe was NOT in the top 5
MIN_ENTRIES_FOR_RATIO = 10    # the ratio below only counts from this many log entries
MAX_MISS_RATIO = 0.15
MAX_FALSE_POSITIVES = 3       # high score but it was not really similar
MAX_RECIPES = 100
MAX_VARIANTS_OUT_OF_TOP3 = 1  # variants whose main recipe is not in their top 3

DEFAULT_LOG = Path("scripts/similar-log.yaml")

# Words that carry no identity: quantities, units, connectors, prep verbs.
STOPWORDS = set("""
a al con de del el la las los lo un una unos unas y o en para por sin se su sus
g kg ml l cl dl cucharilla cucharillas cucharada cucharadas taza tazas vaso
diente dientes pizca pizcas puñado rama ramas hoja hojas lata latas bote botes
paquete sobre unidad unidades trozo trozos rodaja rodajas loncha lonchas
mediano mediana medianos medianas grande grandes pequeno pequena pequenos
pequenas fresco fresca frescos frescas picado picada picados picadas troceado
troceada troceados troceadas cortado cortada rallado rallada entero entera
enteros enteras cocido cocida cocidos cocidas escurrido escurrida escurridos
neto netos aproximadamente unos unas gusto necesario necesaria opcional
al-gusto o-similar cada total
""".split())


def strip_accents(text):
    return "".join(
        c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn"
    )


def stem(word):
    """Very light Spanish plural stemming so 'tomates' matches 'tomate'."""
    if len(word) > 4 and word.endswith("es"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s"):
        return word[:-1]
    return word


def tokens(text):
    text = strip_accents(str(text).lower())
    # drop parenthesised asides ("(unos 500 g)") and numbers/fractions
    text = re.sub(r"\([^)]*\)", " ", text)
    words = re.findall(r"[a-z]+", text)
    result = set()
    for w in words:
        if w in STOPWORDS or len(w) < 3:
            continue
        result.add(stem(w))
    return result


def flatten_ingredients(items):
    """Yield every ingredient dict, expanding `grupo`/`items` groups."""
    for item in items or []:
        if isinstance(item, dict) and "items" in item:
            yield from flatten_ingredients(item["items"])
        elif isinstance(item, dict):
            yield item
        else:
            yield {"texto": str(item)}


def ingredient_tokens(recipe):
    result = set()
    for ing in flatten_ingredients(recipe.get("ingredientes")):
        if ing.get("ingrediente"):
            result |= tokens(ing["ingrediente"].replace("-", " "))
        result |= tokens(ing.get("texto", ""))
    return result


def tag_tokens(recipe):
    return {strip_accents(str(t).lower()) for t in recipe.get("tags") or []}


def load(path):
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else None


def load_corpus(folder):
    corpus = []
    for path in sorted(folder.glob("*.yaml")):
        data = load(path)
        if data is None:
            print(f"warning: skipping {path.name} (not a recipe)", file=sys.stderr)
            continue
        corpus.append((path.stem, data))
    return corpus


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def weighted_jaccard(a, b, idf):
    if not a or not b:
        return 0.0
    inter = sum(idf.get(t, 1.0) for t in a & b)
    union = sum(idf.get(t, 1.0) for t in a | b)
    return inter / union if union else 0.0


def rank(candidate, corpus):
    """Return all (slug, data) of `corpus` scored against `candidate`, best first."""
    ing_sets = [ingredient_tokens(d) for _, d in corpus]
    n = len(corpus)
    df = {}
    for s in ing_sets:
        for t in s:
            df[t] = df.get(t, 0) + 1
    # IDF over ingredient words: common pantry words weigh little.
    idf = {t: math.log((n + 1) / (c + 0.5)) + 0.1 for t, c in df.items()}

    cand_ing = ingredient_tokens(candidate)
    cand_title = tokens(candidate.get("titulo", ""))
    cand_tags = tag_tokens(candidate)

    results = []
    for (slug, data), ing in zip(corpus, ing_sets):
        s_ing = weighted_jaccard(cand_ing, ing, idf)
        s_title = jaccard(cand_title, tokens(data.get("titulo", "")))
        s_tags = jaccard(cand_tags, tag_tokens(data))
        common = (cand_ing & ing)
        results.append({
            "slug": slug,
            "titulo": data.get("titulo", slug),
            "score": round(W_INGREDIENTS * s_ing + W_TITLE * s_title + W_TAGS * s_tags, 3),
            "ingredientes": round(s_ing, 2),
            "titulo_sim": round(s_title, 2),
            "tags": round(s_tags, 2),
            "kcal_racion": data.get("kcal_racion"),
            "variante_de": data.get("variante_de"),
            # words present in most recipes (salt, oil...) say nothing
            "ingredientes_comunes": sorted(t for t in common if df.get(t, 0) <= n * 0.4),
        })
    results.sort(key=lambda r: r["score"], reverse=True)
    return results


def evaluate(corpus):
    """For every variant, rank the rest of the recipes and see where its main one lands."""
    rows = []
    for slug, data in corpus:
        main = data.get("variante_de")
        if not main:
            continue
        others = [(s, d) for s, d in corpus if s != slug]
        ranking = [r["slug"] for r in rank(data, others)]
        position = ranking.index(main) + 1 if main in ranking else None
        rows.append({"variante": slug, "principal": main, "posicion": position})
    return rows


def print_evaluation(rows):
    if not rows:
        print("No hay variantes en el repositorio: nada que evaluar.")
        return
    ok = sum(1 for r in rows if r["posicion"] == 1)
    print(f"Variantes cuya principal sale la primera: {ok}/{len(rows)}")
    for r in rows:
        mark = "ok " if r["posicion"] == 1 else "!! "
        print(f"  {mark}{r['variante']} -> {r['principal']} (posición {r['posicion']})")


def status(corpus, log_path):
    rows = evaluate(corpus)
    print_evaluation(rows)
    print()

    entries = []
    if log_path.exists():
        data = yaml.safe_load(log_path.read_text(encoding="utf-8")) or {}
        entries = data.get("entradas") or []
    else:
        print(f"(no existe {log_path}; se cuenta como registro vacío)")

    total = len(entries)
    misses = sum(1 for e in entries if e.get("fallo_lexico"))
    false_pos = sum(1 for e in entries if e.get("falso_positivo"))
    ratio = misses / total if total else 0.0
    out_of_top3 = sum(1 for r in rows if r["posicion"] is None or r["posicion"] > 3)

    print(f"Recetas: {len(corpus)} (umbral {MAX_RECIPES})")
    print(f"Comprobaciones registradas: {total}")
    print(f"Fallos léxicos: {misses} (umbral {MAX_LEXICAL_MISSES})"
          + (f", {ratio:.0%} del total (umbral {MAX_MISS_RATIO:.0%})" if total >= MIN_ENTRIES_FOR_RATIO else
             f", el porcentaje cuenta desde {MIN_ENTRIES_FOR_RATIO} comprobaciones"))
    print(f"Falsos positivos: {false_pos} (umbral {MAX_FALSE_POSITIVES})")
    print(f"Variantes con la principal fuera del top 3: {out_of_top3} (umbral {MAX_VARIANTS_OUT_OF_TOP3})")
    print()

    reasons = []
    if misses >= MAX_LEXICAL_MISSES:
        reasons.append(f"{misses} fallos léxicos acumulados")
    if total >= MIN_ENTRIES_FOR_RATIO and ratio > MAX_MISS_RATIO:
        reasons.append(f"{ratio:.0%} de las comprobaciones con fallo")
    if false_pos >= MAX_FALSE_POSITIVES:
        reasons.append(f"{false_pos} falsos positivos")
    if len(corpus) >= MAX_RECIPES:
        reasons.append(f"el repositorio llega a {len(corpus)} recetas")
    if out_of_top3 > MAX_VARIANTS_OUT_OF_TOP3:
        reasons.append(f"{out_of_top3} variantes no encuentran a su principal en el top 3")

    if reasons:
        print("RECOMENDAR FASE 2: sí. Motivos: " + "; ".join(reasons) + ".")
    else:
        print("RECOMENDAR FASE 2: no, la búsqueda léxica sigue bastando.")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("candidate", nargs="?", type=Path, help="draft or existing recipe YAML")
    parser.add_argument("--recipes", type=Path, default=Path("recetas"))
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--top", type=int, default=5)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--evaluate", action="store_true",
                        help="check that every variant finds its main recipe")
    parser.add_argument("--status", action="store_true",
                        help="evaluate + log check, recommend phase 2 or not")
    args = parser.parse_args()

    corpus = load_corpus(args.recipes)

    if args.status:
        status(corpus, args.log)
        return
    if args.evaluate:
        print_evaluation(evaluate(corpus))
        return
    if args.candidate is None:
        parser.error("give a candidate YAML, or use --evaluate / --status")

    candidate = load(args.candidate)
    if candidate is None:
        print(f"Cannot read {args.candidate} as a recipe", file=sys.stderr)
        sys.exit(1)

    # an existing recipe passed as candidate must not match itself
    corpus = [(s, d) for s, d in corpus if (args.recipes / f"{s}.yaml").resolve() != args.candidate.resolve()]
    if not corpus:
        print("No recipes to compare against.", file=sys.stderr)
        sys.exit(0)

    results = rank(candidate, corpus)[: args.top]

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return

    print(f"Candidata: {candidate.get('titulo', args.candidate.name)} "
          f"({candidate.get('kcal_racion', '?')} kcal/ración)")
    print(f"Comparada con {len(corpus)} recetas. Más parecidas:\n")
    for r in results:
        extra = f"  [variante de {r['variante_de']}]" if r["variante_de"] else ""
        print(f"{r['score']:.2f}  {r['slug']}  ({r['kcal_racion']} kcal){extra}")
        print(f"      ingredientes {r['ingredientes']:.2f} · título {r['titulo_sim']:.2f} · tags {r['tags']:.2f}")
        if r["ingredientes_comunes"]:
            print(f"      en común: {', '.join(r['ingredientes_comunes'])}")


if __name__ == "__main__":
    main()
