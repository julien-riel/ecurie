"""Adaptateur `mlx-lm` : des passages de texte vers des vecteurs (`text-embed`).

Sixième emploi de `mlx-lm`, et le premier qui ne génère rien : un passage avant
par texte, l'état caché du **dernier jeton**, normé. C'est la convention des
encodeurs nés d'un modèle de langage — Qwen3-Embedding en tête —, et tout ce qui
la distingue d'un modèle à l'autre vit dans les `options` du manifeste plutôt
qu'ici : le gabarit de la requête, le jeton de fin sur lequel on agrège.

**Trois faits mesurés décident de ce fichier.**

*Le checkpoint n'a pas de préfixe.* Qwen3-Embedding est publié en `Qwen3Model`,
pas en `Qwen3ForCausalLM` : ses clés sont `layers.0…` là où `mlx-lm` attend
`model.layers.0…`, et `load()` refuse « 310 parameters not in model ». Le
chargement ajoute le préfixe, puis charge en `strict` : un poids manquant ou en
trop lève, plutôt que de laisser une couche à ses valeurs d'initialisation.

*L'agrégation se fait sur un jeton que le texte ne contient pas.* Le tokenizer
de la fiche ajoute `<|endoftext|>` en fin de séquence, et c'est son état caché
qui sert de vecteur. Un tokenizer dont le post-traitement changerait ferait
agréger sur le dernier mot, sans rien casser. Le jeton de fin est donc ajouté
ici, nommé par le manifeste, et la troncature lui garde sa place.

*Un passage par passe avant.* Pas de remplissage, donc pas de masque à
reconstruire ni de question de remplissage à gauche ou à droite : le vecteur
est celui que rendrait le passage seul. Vérifié contre la fiche : en fp32, les
quatre cosinus de son exemple tombent à 10⁻³ près (0,7646, 0,1413, 0,1356,
0,6005 contre 0,7646, 0,1414, 0,1355, 0,6000) ; en bf16, à 3·10⁻³.
"""

import json
import math
import time
from pathlib import Path
from typing import Any

from ecurie_runtime.workers.base import (
    InferRequest,
    InferResult,
    ProgressFn,
    WorkerError,
    main,
)
from ecurie_runtime.workers.mlx_lm import MlxLmBase, import_runtime

SORTIE_JSON = "embeddings.json"

# Le gabarit de requête par défaut est celui de Qwen3-Embedding : sans espace
# après « Query: », comme dans la fiche. Une espace de plus change les vecteurs.
GABARIT_REQUETE = "Instruct: {instruction}\nQuery:{text}"
TEXTES_MAX = 64


def lire_textes(brut: Any) -> list[str]:
    """La liste `texts`, refusée plutôt que réparée quand elle est mal formée."""
    if not isinstance(brut, list) or not brut:
        raise WorkerError("`texts` doit être une liste non vide de passages")
    if len(brut) > TEXTES_MAX:
        raise WorkerError(f"`texts` : {len(brut)} passages, le contrat en accepte {TEXTES_MAX}")
    textes: list[str] = []
    for index, texte in enumerate(brut):
        if not isinstance(texte, str) or not texte.strip():
            raise WorkerError(f"`texts[{index}]` est vide ou n'est pas une chaîne")
        textes.append(texte)
    return textes


def formater_requete(gabarit: str, instruction: str, texte: str) -> str:
    """La requête telle que le modèle l'a vue à l'entraînement.

    Sans consigne, le texte part nu : un gabarit rempli d'une consigne vide
    (« Instruct: \\nQuery:… ») n'est la convention d'aucun modèle.
    """
    if not instruction.strip():
        return texte
    return gabarit.format(instruction=instruction.strip(), text=texte)


def cosinus(a: list[float], b: list[float]) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)))


def _classes_avec_prefixe(get_classes: Any) -> Any:
    """Les classes de `mlx-lm`, dont `sanitize` rajoute le préfixe `model.`."""

    def classes(config: dict) -> Any:
        modele, arguments = get_classes(config)

        class AvecPrefixe(modele):  # type: ignore[misc, valid-type]
            def sanitize(self, poids: dict) -> dict:
                préfixés = {
                    (k if k.startswith(("model.", "lm_head")) else f"model.{k}"): v
                    for k, v in poids.items()
                }
                return super().sanitize(préfixés)

        return AvecPrefixe, arguments

    return classes


class MlxLmEmbedWorker(MlxLmBase):
    """Empreinte sémantique : un vecteur par passage, et une requête facultative."""

    name = "mlx-lm-embed"

    def __init__(self) -> None:
        super().__init__()
        self._hf: Any = None
        self._fin: int | None = None
        self._nom_fin = ""

    def load(self, variant: dict[str, Any]) -> dict[str, Any]:
        runtime = self._import_runtime()
        chemin = Path(str(variant.get("weights_path") or "").strip())
        if not str(chemin) or not chemin.is_dir():
            raise WorkerError(
                f"poids introuvables : {chemin} — le superviseur transmet un chemin local "
                "déjà vérifié, un worker ne télécharge jamais"
            )
        self._defaults = dict(variant.get("defaults") or {})
        self._options = dict(variant.get("options") or {})

        from mlx_lm.utils import _get_classes, load_model, load_tokenizer

        try:
            modele, _ = load_model(
                chemin, strict=True, get_model_classes=_classes_avec_prefixe(_get_classes)
            )
        except ValueError as exc:
            raise WorkerError(f"poids incompatibles avec l'architecture déclarée : {exc}") from exc
        tokenizer = load_tokenizer(chemin)
        hf = getattr(tokenizer, "_tokenizer", tokenizer)

        nom_fin = str(self._options.get("end_token") or "").strip()
        if not nom_fin:
            raise WorkerError(
                "le manifeste ne nomme pas `options.end_token` : l'agrégation par le dernier "
                "jeton porterait sur le dernier mot du passage, sans rien signaler"
            )
        fin = hf.convert_tokens_to_ids(nom_fin)
        if fin is None or fin == getattr(hf, "unk_token_id", None):
            raise WorkerError(f"jeton de fin inconnu du tokenizer : {nom_fin!r}")

        self._runtime = runtime
        self._model = modele
        self._tokenizer = tokenizer
        self._hf = hf
        self._fin = int(fin)
        self._nom_fin = nom_fin
        self._peak_load = self._pic_mlx() or 0
        return {**self.annonce(), "versions": self._versions()}

    def unload(self) -> None:
        self._hf = None
        self._fin = None
        super().unload()

    def infer(self, request: InferRequest, progress: ProgressFn) -> InferResult:
        if self._model is None or self._runtime is None or self._fin is None:
            raise WorkerError("modèle non chargé")
        textes = lire_textes(request.get("texts"))
        requete = request.get("query")
        if requete is not None and (not isinstance(requete, str) or not requete.strip()):
            raise WorkerError("`query` est fourni mais vide")
        instruction = str(self.reglage(request, "instruction", "") or "")
        textes_requetes = bool(self.reglage(request, "texts_are_queries", False))
        plafond = int(self.reglage(request, "max_tokens", 512))
        if plafond < 2:
            raise WorkerError("`max_tokens` doit laisser la place au jeton de fin")
        normaliser = bool(self.reglage(request, "normalize", True))
        gabarit = str(self._options.get("query_template") or GABARIT_REQUETE)

        mx = self._runtime.mx
        mx.reset_peak_memory()
        début = time.monotonic()

        entrées = [
            formater_requete(gabarit, instruction, t) if textes_requetes else t for t in textes
        ]
        if requete is not None:
            entrées.append(formater_requete(gabarit, instruction, requete))

        encodés: list[dict[str, Any]] = []
        for index, texte in enumerate(entrées):
            vecteur, jetons, coupé = self._encoder(texte, plafond)
            encodés.append({"tokens": jetons, "truncated": coupé, "vector": vecteur})
            progress(5 + int(85 * (index + 1) / len(entrées)), "encodage")

        vecteurs_bruts = [e["vector"] for e in encodés]
        if normaliser:
            for e in encodés:
                n = math.sqrt(sum(x * x for x in e["vector"])) or 1.0
                e["vector"] = [x / n for x in e["vector"]]

        passages = encodés[: len(textes)]
        requete_encodée = encodés[len(textes)] if requete is not None else None
        similarites = (
            [cosinus(vecteurs_bruts[-1], v) for v in vecteurs_bruts[: len(textes)]]
            if requete is not None
            else None
        )
        dimensions = len(passages[0]["vector"])
        tronqués = sum(1 for e in passages if e["truncated"])

        document = {
            "pooling": "last-token",
            "end_token": self._nom_fin,
            "normalized": normaliser,
            "dimensions": dimensions,
            "instruction": instruction.strip(),
            "texts_are_queries": textes_requetes,
            "query_template": gabarit,
            "max_tokens": plafond,
            "texts": [{"index": i, **e} for i, e in enumerate(passages)],
            "query": requete_encodée,
            "versions": self._versions(),
        }
        progress(94, "écriture")
        (request.output_dir / SORTIE_JSON).write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )

        sortie: dict[str, Any] = {
            "embeddings": SORTIE_JSON,
            "dimensions": dimensions,
            "count": len(textes),
            "truncated": tronqués,
        }
        if similarites is not None:
            sortie["similarities"] = [round(s, 6) for s in similarites]
        return InferResult(
            output=sortie,
            metrics={
                "tokens": sum(e["tokens"] for e in encodés),
                "seconds": round(time.monotonic() - début, 3),
                "peak_memory_bytes": self.peak_memory_bytes(),
            },
        )

    def _encoder(self, texte: str, plafond: int) -> tuple[list[float], int, bool]:
        """Un passage avant, l'état caché du jeton de fin, en float32."""
        mx = self._runtime.mx
        ids = list(self._hf(texte, add_special_tokens=False)["input_ids"])
        coupé = len(ids) > plafond - 1
        ids = ids[: plafond - 1] + [self._fin]
        cachés = self._model.model(mx.array([ids]))
        vecteur = cachés[0, -1].astype(mx.float32)
        mx.eval(vecteur)
        return vecteur.tolist(), len(ids), coupé


# `import_runtime` est réexporté pour les tests qui le remplacent.
__all__ = ["MlxLmEmbedWorker", "import_runtime"]

if __name__ == "__main__":
    raise SystemExit(main(MlxLmEmbedWorker))
