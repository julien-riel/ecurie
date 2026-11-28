"""Empreinte de texte et reclassement — ce qui se vérifie sans poids et sans mlx.

Deux capacités, un runtime, et les pièces qui tiennent en code pur : le câblage
(runtime, capacité) → adaptateur, la forme exacte de la requête, le refus des
entrées mal formées, et l'ordre du classement. La fidélité des vecteurs et des
scores, elle, demande les poids : elle a été vérifiée contre le code de
référence des fiches (voir l'en-tête de chaque adaptateur) et vit dans
`ecurie bench`.

Ils tournent en CI, sans Apple Silicon : rien ici n'importe mlx, pas plus que
les adaptateurs au niveau de leur module.
"""

import pytest
from ecurie_runtime.envs import worker_module
from ecurie_runtime.workers.base import WorkerError
from ecurie_runtime.workers.mlx_lm_embed import (
    GABARIT_REQUETE,
    TEXTES_MAX,
    MlxLmEmbedWorker,
    cosinus,
    formater_requete,
    lire_textes,
)
from ecurie_runtime.workers.mlx_lm_rerank import (
    DOCUMENTS_MAX,
    MlxLmRerankWorker,
    classer,
    lire_documents,
    sigmoide,
)


def test_les_deux_capacites_sont_servies_par_leur_adaptateur():
    assert worker_module("mlx-lm", "text-embed") == "ecurie_runtime.workers.mlx_lm_embed"
    assert worker_module("mlx-lm", "rerank") == "ecurie_runtime.workers.mlx_lm_rerank"


def test_les_adaptateurs_s_instancient_sans_mlx():
    assert MlxLmEmbedWorker().name == "mlx-lm-embed"
    assert MlxLmRerankWorker().name == "mlx-lm-rerank"


# --- text-embed -----------------------------------------------------------------


def test_la_requete_suit_le_gabarit_de_la_fiche_au_caractere_pres():
    # Sans espace après « Query: » : c'est la forme de la fiche, et une espace
    # de plus change les vecteurs sans rien casser.
    assert (
        formater_requete(GABARIT_REQUETE, "Find answers", "What is MLX?")
        == "Instruct: Find answers\nQuery:What is MLX?"
    )


def test_sans_consigne_la_requete_part_nue():
    assert formater_requete(GABARIT_REQUETE, "  ", "What is MLX?") == "What is MLX?"


@pytest.mark.parametrize(
    "brut",
    [None, [], "un seul passage", ["ok", ""], ["ok", 3], ["ok", "   "]],
)
def test_une_liste_de_passages_mal_formee_est_refusee(brut):
    with pytest.raises(WorkerError):
        lire_textes(brut)


def test_le_plafond_de_passages_est_celui_du_contrat():
    assert lire_textes(["a"] * TEXTES_MAX) == ["a"] * TEXTES_MAX
    with pytest.raises(WorkerError, match=str(TEXTES_MAX)):
        lire_textes(["a"] * (TEXTES_MAX + 1))


def test_le_cosinus_ne_depend_pas_de_la_norme():
    assert cosinus([1.0, 0.0], [3.0, 0.0]) == pytest.approx(1.0)
    assert cosinus([1.0, 0.0], [0.0, 2.0]) == pytest.approx(0.0)
    assert cosinus([0.0, 0.0], [1.0, 0.0]) == 0.0


# --- rerank -----------------------------------------------------------------------


def test_le_score_est_la_sigmoide_de_l_ecart_sans_debordement():
    assert sigmoide(0.0) == pytest.approx(0.5)
    assert sigmoide(7.6) == pytest.approx(0.9995, abs=1e-4)
    # Un écart très négatif ne doit pas lever OverflowError dans exp().
    assert sigmoide(-1000.0) == 0.0
    assert sigmoide(1000.0) == 1.0


def test_le_classement_va_du_plus_pertinent_au_moins_pertinent():
    lignes = classer([-11.4, 7.6, -1.2], None)
    assert [ligne["index"] for ligne in lignes] == [1, 2, 0]
    assert lignes[0]["score"] > lignes[1]["score"] > lignes[2]["score"]


def test_a_egalite_l_ordre_recu_departage():
    # Deux scores saturés à 1 : c'est le logit qui trie, puis l'index.
    assert [ligne["index"] for ligne in classer([30.0, 30.0, 31.0], None)] == [2, 0, 1]


def test_top_k_ne_garde_que_les_premiers():
    assert [ligne["index"] for ligne in classer([0.1, 0.3, 0.2], 2)] == [1, 2]


@pytest.mark.parametrize("brut", [None, [], "texte", ["ok", ""], [1]])
def test_une_liste_de_documents_mal_formee_est_refusee(brut):
    with pytest.raises(WorkerError):
        lire_documents(brut)


def test_le_plafond_de_documents_est_celui_du_contrat():
    with pytest.raises(WorkerError, match=str(DOCUMENTS_MAX)):
        lire_documents(["a"] * (DOCUMENTS_MAX + 1))
