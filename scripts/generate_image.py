#!/usr/bin/env python3
"""Generate a provisional AI image for a recipe, with a "Generado con IA" watermark.

Usage:
    uv run --group imagenes python scripts/generate_image.py <slug>             # one recipe
    uv run --group imagenes python scripts/generate_image.py --missing          # every main recipe without `imagen`
    uv run --group imagenes python scripts/generate_image.py <slug> --dry-run   # print the prompt, generate nothing
    uv run --group imagenes python scripts/generate_image.py <slug> --force --seed 12 --prompt "..."

The heavy dependencies (mflux/MLX, Apple Silicon only) are in the optional
`imagenes` dependency group of pyproject.toml, pinned in uv.lock. It is not a
default group, so the CI workflow (`uv run --locked`) and the pre-commit hook
never install it: --group imagenes is needed only to run this script.

What it does, per recipe:
  1. Picks the prompt: --prompt if given, else the hand-written one in
     scripts/image-prompts.yaml (by slug) plus the common photo style, else
     an automatic one from title + ingredients (less faithful; a warning is shown).
  2. Generates the image locally with FLUX.1 schnell (4-bit, via mflux).
  3. Stamps the watermark into the pixels and saves imagenes/<slug>-ia.jpg.
  4. Sets `imagen: imagenes/<slug>-ia.jpg` in recetas/<slug>.yaml.

The "-ia" suffix is the convention that marks a generated image. A photo of
the user's own (any other `imagen`, local or URL) is NEVER overwritten: such
recipes are skipped. An existing -ia image is only regenerated with --force.

The model (~9 GB) is downloaded on first use to ~/.cache/huggingface.
Each image takes ~100 s and uses all the memory of a 16 GB Mac: close other
apps while it runs.
"""
import argparse
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
RECIPES_DIR = ROOT / "recetas"
IMAGES_DIR = ROOT / "imagenes"

# Community pre-quantized (4-bit) copy of FLUX.1 schnell, Apache 2.0, not gated.
# The official black-forest-labs repo requires a Hugging Face login.
MODEL = "madroid/flux.1-schnell-mflux-4bit"
BASE_MODEL = "schnell"
WIDTH, HEIGHT, STEPS = 1024, 768, 4
JPEG_QUALITY = 88
WATERMARK_TEXT = "Generado con IA"
AI_SUFFIX = "-ia"

PROMPTS_FILE = ROOT / "scripts" / "image-prompts.yaml"
# Appended to every hand-written prompt (which only describes the plated dish).
PHOTO_STYLE = "Professional food photography, soft natural window light, shallow depth of field, appetizing"
# Used by the automatic fallback prompt.
STYLE = (
    "Professional food photography, soft natural window light, shallow depth of field, "
    "rustic table, appetizing, served for two people"
)

# Ingredients that say nothing about how the dish looks.
BORING = {"sal", "pimienta", "agua", "aceite", "aceite de oliva", "sal y pimienta", "pimienta negra"}
UNITS = (
    r"g|kg|ml|l|cl|cucharadas?|cucharillas?|cucharaditas?|cdas?|cdtas?|dientes?|ud|uds|"
    r"unidades?|latas?|botes?|rebanadas?|lonchas?|ramitas?|hojas?|puñados?|pizcas?|chorritos?|tazas?|vasos?"
)


def load_recipe(slug):
    path = RECIPES_DIR / f"{slug}.yaml"
    if not path.exists():
        sys.exit(f"No existe la receta {path.relative_to(ROOT)}")
    return path, yaml.safe_load(path.read_text(encoding="utf-8"))


def flat_ingredients(recipe):
    """Ingredient texts in order, whether the list is flat or grouped."""
    out = []
    for item in recipe.get("ingredientes") or []:
        if "grupo" in item:
            out.extend(i.get("texto", "") for i in item.get("items") or [])
        else:
            out.append(item.get("texto", ""))
    return out


def clean_ingredient(text):
    """'2 pechugas de pollo pequeñas (unos 300 g)' -> 'pechugas de pollo pequeñas'."""
    t = re.sub(r"\(.*?\)", "", str(text)).split(":")[0].split(",")[0].strip().lower()
    t = re.sub(rf"^[\d½¼¾⅓⅔/.,\s-]*(?:(?:{UNITS})\b\.?)?\s*(?:de |del )?", "", t).strip()
    return t


def load_prompts():
    """slug -> hand-written prompt; warns about entries whose recipe no longer exists."""
    if not PROMPTS_FILE.exists():
        return {}
    prompts = yaml.safe_load(PROMPTS_FILE.read_text(encoding="utf-8")) or {}
    for slug in prompts:
        if not (RECIPES_DIR / f"{slug}.yaml").exists():
            print(f"AVISO: {PROMPTS_FILE.name} tiene un prompt para '{slug}', que no existe en recetas/", file=sys.stderr)
    return prompts


def build_prompt(slug, recipe, prompts):
    """Return (prompt, curated): the hand-written prompt if there is one, else the automatic one."""
    if slug in prompts:
        return f"{str(prompts[slug]).strip().rstrip('.')}. {PHOTO_STYLE}.", True
    return auto_prompt(recipe), False


def auto_prompt(recipe):
    names = []
    for text in flat_ingredients(recipe):
        name = clean_ingredient(text)
        if name and not name.startswith("opcional") and name not in BORING and name not in names:
            names.append(name)
    main = ", ".join(names[:8])
    return f"{STYLE}. Plated dish: {recipe['titulo']}. Visible ingredients: {main}."


def current_image(recipe):
    return recipe.get("imagen") or ""


def is_ai_image(imagen):
    return Path(imagen).stem.endswith(AI_SUFFIX)


def should_skip(recipe, force):
    """Return a reason to skip, or None."""
    imagen = current_image(recipe)
    if imagen and not is_ai_image(imagen):
        return f"ya tiene imagen propia o externa ({imagen})"
    if imagen and not force:
        return f"ya tiene imagen generada ({imagen}); usa --force para regenerarla"
    return None


def find_mflux():
    exe = shutil.which("mflux-generate") or str(Path(sys.executable).parent / "mflux-generate")
    if not Path(exe).exists():
        sys.exit("No encuentro mflux-generate. Ejecuta el script con `uv run --group imagenes python scripts/generate_image.py`.")
    return exe


def generate_raw(prompt, seed, out_png):
    cmd = [
        find_mflux(), "--model", MODEL, "--base-model", BASE_MODEL,
        "--steps", str(STEPS), "--width", str(WIDTH), "--height", str(HEIGHT),
        "--prompt", prompt, "--output", str(out_png),
    ]
    if seed is not None:
        cmd += ["--seed", str(seed)]
    subprocess.run(cmd, check=True)


def stamp_watermark(src, dst):
    im = Image.open(src).convert("RGB")
    w, h = im.size
    size = max(18, h // 28)
    font = None
    for p in ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/SFNS.ttf"):
        try:
            font = ImageFont.truetype(p, size)
            break
        except OSError:
            pass
    font = font or ImageFont.load_default()
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    l, t, r, b = d.textbbox((0, 0), WATERMARK_TEXT, font=font)
    pad = size // 2
    x, y = w - (r - l) - 3 * pad, h - (b - t) - 3 * pad
    d.rounded_rectangle((x - pad, y - pad, x + (r - l) + pad, y + (b - t) + pad),
                        radius=pad, fill=(0, 0, 0, 150))
    d.text((x - l, y - t), WATERMARK_TEXT, font=font, fill=(255, 255, 255, 235))
    out = Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")
    out.save(dst, "JPEG", quality=JPEG_QUALITY)


def set_imagen_key(path, value):
    """Set `imagen:` with a text edit so the rest of the YAML keeps its formatting."""
    text = path.read_text(encoding="utf-8")
    line = f"imagen: {value}"
    if re.search(r"^imagen:.*$", text, flags=re.M):
        text = re.sub(r"^imagen:.*$", line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + "\n" + line + "\n"
    path.write_text(text, encoding="utf-8")


def process(slug, args, prompts):
    path, recipe = load_recipe(slug)
    reason = should_skip(recipe, args.force)
    if reason:
        print(f"- {slug}: omitida, {reason}")
        return False
    if args.prompt:
        prompt, curated = args.prompt, True
    else:
        prompt, curated = build_prompt(slug, recipe, prompts)
    note = "" if curated else "  (AUTOMÁTICO: añade uno a image-prompts.yaml)"
    print(f"- {slug}{note}\n  prompt: {prompt}")
    if args.dry_run:
        return False
    IMAGES_DIR.mkdir(exist_ok=True)
    target = IMAGES_DIR / f"{slug}{AI_SUFFIX}.jpg"
    start = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "raw.png"
        generate_raw(prompt, args.seed, raw)
        stamp_watermark(raw, target)
    set_imagen_key(path, f"imagenes/{target.name}")
    print(f"  listo en {time.time() - start:.0f} s -> {target.relative_to(ROOT)}")
    return True


def missing_slugs():
    slugs = []
    for path in sorted(RECIPES_DIR.glob("*.yaml")):
        recipe = yaml.safe_load(path.read_text(encoding="utf-8"))
        # Variants inherit the main recipe's image on the site.
        if not recipe.get("imagen") and not recipe.get("variante_de"):
            slugs.append(path.stem)
    return slugs


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("slug", nargs="?", help="slug de la receta (nombre del fichero sin .yaml)")
    ap.add_argument("--missing", action="store_true", help="todas las recetas principales sin imagen")
    ap.add_argument("--force", action="store_true", help="regenera una imagen -ia existente")
    ap.add_argument("--seed", type=int, help="semilla, para repetir o variar el resultado")
    ap.add_argument("--prompt", help="prompt propio (solo con un slug)")
    ap.add_argument("--dry-run", action="store_true", help="solo muestra el prompt")
    args = ap.parse_args()

    if bool(args.slug) == bool(args.missing):
        ap.error("indica un slug o --missing (uno de los dos)")
    if args.prompt and args.missing:
        ap.error("--prompt solo se puede usar con un slug")

    slugs = missing_slugs() if args.missing else [args.slug]
    prompts = load_prompts()
    done = failed = 0
    for slug in slugs:
        try:
            done += process(slug, args, prompts)
        except subprocess.CalledProcessError as e:
            failed += 1
            print(f"  ERROR generando {slug}: {e}", file=sys.stderr)
    print(f"\n{done} imagen(es) generada(s)" + (f", {failed} con error" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
