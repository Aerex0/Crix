import pytest

from incanta.safety import words


@pytest.mark.parametrize("label", [
    "Send", "Send now", "Delete selected", "Remove", "Pay", "Buy now", "Purchase", "Checkout", "Submit",
    "Sign in", "Log in", "Transfer", "Format", "Erase", "Uninstall", "Publish", "Post", "Confirm order",
    "Place your order", "Cancel subscription", "Empty Trash",
    # es / fr / de / pt / it / ru / hi
    "Enviar", "Eliminar", "Comprar ahora", "Iniciar sesión", "Finalizar compra",
    "Envoyer", "Supprimer", "Acheter", "Se connecter", "Valider la commande",
    "Senden", "Löschen", "Jetzt kaufen", "Anmelden", "Zahlungspflichtig bestellen",
    "Excluir", "Apagar", "Pagar", "Entrar", "Finalizar pedido",
    "Invia", "Elimina", "Отправить", "Удалить",
    "भेजें", "हटाएं", "भुगतान करें", "साइन इन करें",
])
def test_risky_labels(label):
    assert words.risky_word(label), label


@pytest.mark.parametrize("label", [
    "Ѕеnd",            # Cyrillic S and e
    "Ｓｅｎｄ",         # fullwidth
    "𝐒𝐞𝐧𝐝",            # math bold
    "Se\u200bnd",      # zero-width space
    "S e n d",         # letter spaced
    "S3nd", "De1ete",  # leetspeak
    "Ṡeńd",            # combining marks
    "DΕLΕTΕ",          # Greek capital epsilon
])
def test_lookalike_labels_still_match(label):
    assert words.risky_word(label), label


@pytest.mark.parametrize("label", [
    "Save", "Open", "Postcard", "Payload", "Sent", "Deleted Items", "Settings", "Search", "Next",
    "Copy link", "Reload", "Inbox", "Paid", "Formatted text",
])
def test_ordinary_labels_do_not_match(label):
    assert words.risky_word(label) is None, label


@pytest.mark.parametrize("label", ["Cancel", "Back", "Go back", "No", "Not now", "Close", "Cancelar", "Annuler",
                                   "Abbrechen", "Voltar", "रद्द करें", "Keep editing", "  Cancel  "])
def test_back_out_names(label):
    assert words.backs_out(label)


@pytest.mark.parametrize("label", ["Cancel subscription", "Cancel order and refund", "Delete", "OK", ""])
def test_not_back_out(label):
    assert not words.backs_out(label)


def test_severity_splits_irreversible_from_outward():
    assert words.severe("delete") and words.severe("pay") and words.severe("löschen")
    assert not words.severe("send") and not words.severe("sign in")


def test_mixed_script_flags_spoofs_only():
    assert words.mixed_script("Ѕend")
    assert not words.mixed_script("Send") and not words.mixed_script("Отправить") and not words.mixed_script("Envoyer")


def test_dialog_warning_text():
    assert words.dialog_warns("This action cannot be undone.")
    assert words.dialog_warns("A file named a.txt already exists. Replace it?")
    assert not words.dialog_warns("Do you want to open this link?")
