"""Adaptateur `mlx-lm` : une requête et des passages vers un classement (`rerank`).

Septième emploi de `mlx-lm`, et le second qui ne génère rien. Le modèle est un
modèle de langage à qui l'on demande, pour chaque paire, si le passage répond ;
le score est la probabilité du « yes » face au « no » au dernier jeton — soit la
sigmoïde de l'écart de leurs logits. Un seul passage avant par paire, aucune
boucle d'échantillonnage.

L'invite est celle de la fiche, et elle vit dans les `options` du manifeste —
préfixe système, gabarit de la paire, suffixe qui ouvre et referme un `<think>`
vide, jetons de réponse. Vérifié : rendue par le `chat_template.jinja` publié
avec les poids, l'invite est identique au caractère près à celle composée ici.

**Ce qui a été vérifié, et contre quoi.** Sur les trois paires de la fiche, en
fp32, ce fichier rend 7,605 / −12,194 / 7,356 de logit, et le code de référence
de la fiche sous PyTorch fp32 rend 7,597 / −12,192 / 7,356. La fiche imprime
−11,375 pour la seconde paire : c'est un autre calcul — sa granularité est celle
du bf16 —, pas une autre invite. En bf16 sur MLX, l'écart à la référence fp32
reste sous 0,1 de logit.

Seul l'état caché du dernier jeton est projeté sur le vocabulaire : projeter la
séquence entière coûterait 150 000 logits par jeton pour n'en lire que deux.
"""

import json
import math
import time
from typing import Any

from ecurie_runtime.workers.base import (
    InferRequest,
    InferResult,
    ProgressFn,
    WorkerError,
    main,
)
from ecurie_runtime.workers.mlx_lm import MlxLmBase

DOCUMENTS_MAX = 100
SORTIE_JSON = "ranking.json"
# Ce qu'il faut au moins laisser au passage une fois la consigne et la requête
# posées : en dessous, le modèle jugerait une paire dont le document n'est plus
# qu'un mot, et le classement mesurerait la troncature.
DOCUMENT_MIN_JETONS = 16


def lire_documents(brut: Any) -> list[str]:
    if not isinstance(brut, list) or not brut:
        raise WorkerError("`documents` doit être une liste non vide de passages")
    if len(brut) > DOCUMENTS_MAX:
        raise WorkerError(
            f"`documents` : {len(brut)} passages, le contrat en accepte {DOCUMENTS_MAX}"
        )
    documents: list[str] = []
    for index, document in enumerate(brut):
        if not isinstance(document, str) or not document.strip():
            raise WorkerError(f"`documents[{index}]` est vide ou n'est pas une chaîne")
        documents.append(document)
    return documents


def sigmoide(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def classer(logits: list[float], top_k: int | None) -> list[dict[str, Any]]:
    """Du plus pertinent au moins pertinent ; à égalité, l'ordre reçu."""
    lignes = [
        {"index": i, "score": round(sigmoide(x), 6), "logit": round(x, 4)}
        for i, x in enumerate(logits)
    ]
    lignes.sort(key=lambda ligne: (-ligne["logit"], ligne["index"]))
    return lignes[:top_k] if top_k else lignes


class MlxLmRerankWorker(MlxLmBase):
    """Reclassement : un passage avant par paire, deux logits lus."""

    name = "mlx-lm-rerank"

    def __init__(self) -> None:
        super().__init__()
        self._oui: int | None = None
        self._non: int | None = None

    def load(self, variant: dict[str, Any]) -> dict[str, Any]:
        annonce = super().load(variant)
        manquantes = [
            cle
            for cle in ("prefix", "suffix", "pair_template", "yes_token", "no_token")
            if not self._options.get(cle)
        ]
        if manquantes:
            raise WorkerError(
                f"options du manifeste manquantes : {', '.join(manquantes)} — l'invite d'un "
                "reclasseur est celle de son entraînement, et la deviner changerait les scores "
                "sans rien casser"
            )
        hf = self._hf()
        ids: dict[str, int] = {}
        for cle in ("yes_token", "no_token"):
            jeton = str(self._options[cle])
            encodé = hf.encode(jeton, add_special_tokens=False)
            if len(encodé) != 1:
                raise WorkerError(f"`{cle}` = {jeton!r} n'est pas un jeton unique : {encodé}")
            ids[cle] = int(encodé[0])
        self._oui, self._non = ids["yes_token"], ids["no_token"]
        return annonce

    def unload(self) -> None:
        self._oui = self._non = None
        super().unload()

    def _hf(self) -> Any:
        return getattr(self._tokenizer, "_tokenizer", self._tokenizer)

    def infer(self, request: InferRequest, progress: ProgressFn) -> InferResult:
        if self._model is None or self._runtime is None or self._oui is None:
            raise WorkerError("modèle non chargé")
        requete = request.get("query")
        if not isinstance(requete, str) or not requete.strip():
            raise WorkerError("`query` est vide")
        documents = lire_documents(request.get("documents"))
        instruction = str(self.reglage(request, "instruction", "") or "").strip()
        if not instruction:
            raise WorkerError(
                "aucune consigne : ni `instruction` dans le job, ni défaut au manifeste — "
                "le gabarit de ce modèle n'a pas de forme sans elle"
            )
        top_k = request.get("top_k")
        top_k = int(top_k) if top_k is not None else None
        plafond = int(self.reglage(request, "max_tokens", 1024))

        hf = self._hf()
        prefixe = hf.encode(str(self._options["prefix"]), add_special_tokens=False)
        suffixe = hf.encode(str(self._options["suffix"]), add_special_tokens=False)
        gabarit = str(self._options["pair_template"])
        tete = hf.encode(
            gabarit.format(instruction=instruction, query=requete, document=""),
            add_special_tokens=False,
        )
        place = plafond - len(prefixe) - len(suffixe)
        if place - len(tete) < DOCUMENT_MIN_JETONS:
            raise WorkerError(
                f"la consigne et la requête occupent {len(prefixe) + len(tete) + len(suffixe)} "
                f"jetons sur {plafond} : il ne reste pas {DOCUMENT_MIN_JETONS} jetons au passage. "
                "Raccourcir la requête ou relever `max_tokens`."
            )

        mx = self._runtime.mx
        mx.reset_peak_memory()
        début = time.monotonic()
        logits: list[float] = []
        lus: list[int] = []
        coupés: list[bool] = []
        for index, document in enumerate(documents):
            # La paire entière est tokenisée d'un bloc, comme dans la fiche : le
            # premier mot du passage se fond avec l'espace qui le précède, et le
            # tokeniser à part changerait ce jeton-là.
            corps = hf.encode(
                gabarit.format(instruction=instruction, query=requete, document=document),
                add_special_tokens=False,
            )
            coupés.append(len(corps) > place)
            ids = prefixe + corps[:place] + suffixe
            lus.append(len(ids))
            logits.append(self._ecart(ids))
            progress(5 + int(88 * (index + 1) / len(documents)), "lecture des paires")

        classement = classer(logits, top_k)
        document = {
            "query": requete,
            "instruction": instruction,
            "max_tokens": plafond,
            "documents": [
                {
                    "index": i,
                    "score": round(sigmoide(x), 6),
                    "logit": round(x, 4),
                    "tokens": lus[i],
                    "truncated": coupés[i],
                }
                for i, x in enumerate(logits)
            ],
            "ranking": [ligne["index"] for ligne in classer(logits, None)],
            "versions": self._versions(),
        }
        progress(95, "écriture")
        (request.output_dir / SORTIE_JSON).write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )
        return InferResult(
            output={
                "report": SORTIE_JSON,
                "ranking": classement,
                "truncated": sum(coupés),
            },
            metrics={
                "pairs": len(documents),
                "tokens": sum(lus),
                "seconds": round(time.monotonic() - début, 3),
                "peak_memory_bytes": self.peak_memory_bytes(),
            },
        )

    def _ecart(self, ids: list[int]) -> float:
        """Logit du « yes » moins logit du « no », au dernier jeton."""
        mx = self._runtime.mx
        modele = self._model
        cachés = modele.model(mx.array([ids]))[:, -1:, :]
        if getattr(modele.args, "tie_word_embeddings", False):
            sortie = modele.model.embed_tokens.as_linear(cachés)
        else:
            sortie = modele.lm_head(cachés)
        dernier = sortie[0, -1].astype(mx.float32)
        écart = dernier[self._oui] - dernier[self._non]
        mx.eval(écart)
        return float(écart.item())


if __name__ == "__main__":
    raise SystemExit(main(MlxLmRerankWorker))
