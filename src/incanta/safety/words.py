"""Risk words in UI labels, read the way a person reads them.

The safety gate asks before pressing anything whose label says Send, Delete,
Pay, Sign in... in any of the languages below, whatever risk the model put on
the step. Labels are hostile input (a web page picks its own button names), so
every label is read several ways before matching:

  * NFKC + casefold, invisible characters dropped (fullwidth ``Ｓｅｎｄ``,
    math-bold ``𝐒𝐞𝐧𝐝``, ``Se\u200bnd``)
  * without combining marks (``Ṡeńd``)
  * Cyrillic and Greek letters drawn like Latin ones taken as Latin (``Ѕеnd``)
  * letter-spaced words joined (``S e n d``)
  * digits used as letters taken as letters (``S3nd``, ``De1ete``)

Extra readings can only add matches, never remove one, so a homoglyph trick
costs the user one more confirmation at worst.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

# Zero-width and format characters a label can hide inside a word.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]"
)

# Letters from other scripts that render like Latin ones. Applied to a copy
# only, so real Russian or Greek words still match as themselves.
_LOOKALIKE = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "і": "i", "ї": "i", "ј": "j", "к": "k",
    "м": "m", "н": "h", "о": "o", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x",
    "ѕ": "s", "ԁ": "d", "ԛ": "q", "ԝ": "w", "һ": "h", "ӏ": "l", "ɑ": "a", "ɡ": "g",
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o",
    "ρ": "p", "τ": "t", "υ": "u", "χ": "x", "ϲ": "c", "ϳ": "j", "ł": "l", "ı": "i",
})
_LEET = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "$": "s", "@": "a"})
_MIXED_WORD = re.compile(r"\w*(?:[a-z][0-9$@]|[0-9$@][a-z])\w*")
_SPACED = re.compile(r"\b(?:\w[ .·_-]){2,}\w\b")

# English: the action forms only (verb, -s, -ing, noun), never a longer word
# that merely starts the same way ("postcard", "payload", "deleterious").
_EN = (
    r"send|sends|sending|resend|submit|submits|submitting|submission|"
    r"delete|deletes|deleting|deletion|remove|removes|removing|removal|erase|erasing|wipe|wiping|"
    r"discard|discarding|destroy|purge|empty\s+(?:the\s+)?(?:trash|bin)|permanently|"
    r"pay|pays|paying|payment|payments|pay\s+now|buy|buys|buying|buy\s+now|purchase|purchases|purchasing|"
    r"checkout|check\s+out|place\s+(?:an?\s+|the\s+|your\s+|my\s+)?order|order\s+now|"
    r"confirm\s+(?:the\s+|your\s+|my\s+)?(?:order|purchase|payment|transfer|booking)|book\s+now|donate|"
    r"transfer|transfers|transferring|wire|withdraw|"
    r"sign[\s-]*in|signing\s+in|log[\s-]*in|logging\s+in|login|sign[\s-]*up|register|"
    r"format|formatting|factory\s+reset|reset\s+all|overwrite|replace\s+all|"
    r"uninstall|uninstalls|uninstalling|deactivate|close\s+(?:my\s+|the\s+)?account|delete\s+account|"
    r"revoke|terminate|unsubscribe|"
    r"publish|publishes|publishing|post|posts|posting|tweet|reply\s+all|"
    r"cancel(?:l?ing)?\s+(?:my\s+|the\s+|your\s+)?(?:subscription|membership|plan|order|account)"
)
_ES = (
    r"enviar|envía|envia|envíe|mandar|borrar|borra|eliminar|elimina|quitar|pagar|paga|pago|comprar|compra|"
    r"compra\s+ahora|finalizar\s+compra|realizar\s+pedido|confirmar\s+(?:pedido|compra|pago)|publicar|"
    r"transferir|transferencia|formatear|desinstalar|iniciar\s+sesión|acceder|vaciar\s+papelera"
)
_FR = (
    r"envoyer|envoie|envoyez|supprimer|supprime|supprimez|effacer|retirer|payer|paiement|acheter|achetez|"
    r"commander|valider\s+la\s+commande|publier|transférer|virement|formater|désinstaller|"
    r"se\s+connecter|connexion|soumettre|vider\s+la\s+corbeille"
)
_DE = (
    r"senden|absenden|abschicken|versenden|löschen|lösche|entfernen|bezahlen|zahlen|zahlung|kaufen|"
    r"jetzt\s+kaufen|bestellen|zahlungspflichtig\s+bestellen|kaufen\s+und\s+bezahlen|veröffentlichen|"
    r"überweisen|überweisung|formatieren|deinstallieren|anmelden|einloggen|einreichen|papierkorb\s+leeren"
)
_PT = (
    r"enviar|envie|apagar|apague|excluir|exclua|remover|pagar|pague|pagamento|comprar|compre|"
    r"finalizar\s+compra|finalizar\s+pedido|publicar|transferir|transferência|formatar|desinstalar|"
    r"entrar|iniciar\s+sessão|fazer\s+login|submeter|esvaziar\s+lixeira"
)
_IT = (
    r"invia|inviare|elimina|eliminare|cancella|cancellare|rimuovi|paga|pagare|acquista|compra|"
    r"pubblica|trasferisci|accedi|disinstalla"
)
_RU = r"отправить|отправь|удалить|удали|оплатить|оплата|купить|опубликовать|перевести|войти|форматировать"
# Scripts without \b word breaks in practice: plain substrings (stems).
_PLAIN = (
    "भेज|हटा|मिटा|डिलीट|खरीद|ख़रीद|भुगतान|सबमिट|पोस्ट कर|प्रकाशित|लॉग इन|लॉगिन|साइन इन|ट्रांसफ़र|ट्रांसफर|"
    "अनइंस्टॉल|फ़ॉर्मेट|फॉर्मेट|ऑर्डर कर|"  # hi
    "发送|删除|购买|付款|支付|发布|转账|提交|登录|"  # zh
    "送信|削除|購入|支払|投稿|送金|ログイン|"  # ja
    "보내|전송|삭제|구매|결제|게시|송금|로그인"  # ko
)

RISKY = re.compile(rf"\b(?:{_EN}|{_ES}|{_FR}|{_DE}|{_PT}|{_IT}|{_RU})\b", re.I)
RISKY_PLAIN = re.compile(_PLAIN)

# Words that make a step irreversible or costly rather than merely outward:
# these confirm at HIGH risk (countdown cancels on timeout).
SEVERE = re.compile(
    r"\b(?:delet\w*|eras\w*|wipe|purge|destroy|permanently|empty\s+(?:the\s+)?(?:trash|bin)|"
    r"pay\w*|buy\w*|purchas\w*|checkout|check\s+out|order\s+now|place\s+\w*\s*order|transfer\w*|wire|withdraw|"
    r"format\w*|factory\s+reset|uninstall\w*|deactivate|close\s+\w*\s*account|overwrite|revoke|terminate|"
    r"borrar|eliminar|pagar|comprar|supprimer|payer|acheter|löschen|bezahlen|kaufen|überweisen|apagar|excluir|"
    r"pagamento|удалить|оплатить|купить)\b|हटा|मिटा|डिलीट|भुगतान|खरीद|删除|购买|付款|支付|转账|削除|購入|삭제|결제",
    re.I,
)

# Button names that back out. Whole-name matches only: "Cancel" backs out,
# "Cancel subscription" does not.
BACKS_OUT = re.compile(
    r"^(?:cancel|back|go\s+back|no|not\s+now|close|dismiss|never\s*mind|keep\b.*|stay|undo|"
    r"cancelar|volver|atrás|regresar|cerrar|annuler|retour|non|fermer|abbrechen|zurück|nein|schließen|"
    r"voltar|não|fechar|annulla|indietro|chiudi|отмена|назад|нет|закрыть|"
    r"रद्द करें|रद्द|वापस|वापस जाएं|नहीं|बंद करें|取消|返回|关闭|キャンセル|戻る|閉じる|취소|뒤로|닫기)$",
    re.I,
)

# Dialog text that makes its default button dangerous even when the button
# just says OK / Yes / Continue.
DIALOG_WARNING = re.compile(
    r"\b(?:cannot\s+be\s+undone|can'?t\s+be\s+undone|irreversible|permanently|already\s+exists|"
    r"will\s+be\s+(?:lost|deleted|removed|charged|sent|published)|are\s+you\s+sure)\b",
    re.I,
)


def normalize(text: str) -> str:
    """Compatibility forms folded, case folded, invisible characters dropped."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text or "")).casefold()


def strip_marks(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if unicodedata.category(c) != "Mn"))


@lru_cache(maxsize=4096)
def readings(text: str) -> tuple[str, ...]:
    """Every way the label is read before matching (deduplicated, ordered)."""
    n = normalize(text)
    if not n:
        return ()
    s = strip_marks(n)
    out = [n, s, s.translate(_LOOKALIKE)]
    joined = _SPACED.sub(lambda m: re.sub(r"[ .·_-]", "", m.group(0)), out[-1])
    out.append(joined)
    out.append(_MIXED_WORD.sub(lambda m: m.group(0).translate(_LEET), joined))
    seen: dict[str, None] = {}
    for r in out:
        seen.setdefault(r, None)
    return tuple(seen)


def risky_word(text: str | None) -> str | None:
    """The first risk word found in ``text`` under any reading, or None."""
    if not text:
        return None
    for r in readings(text):
        m = RISKY.search(r) or RISKY_PLAIN.search(r)
        if m:
            return m.group(0)
    return None


def severe(text: str | None) -> bool:
    return bool(text) and any(SEVERE.search(r) for r in readings(text))


def backs_out(name: str | None) -> bool:
    """True for a button whose whole name backs out of a dialog (Cancel, Back...)."""
    if not name:
        return False
    first = readings(name)
    return bool(first) and any(BACKS_OUT.match(r.strip(" .…!")) for r in first[:3])


def dialog_warns(text: str | None) -> bool:
    return bool(text) and any(DIALOG_WARNING.search(r) for r in readings(text))


def _script(ch: str) -> str:
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return "?"
    return name.split(" ", 1)[0]


def mixed_script(text: str | None) -> bool:
    """A single word mixing Latin letters with Cyrillic or Greek ones.

    Real labels almost never do this; a lookalike spoof ("Ѕend") always does.
    """
    if not text:
        return False
    for word in re.findall(r"\w+", normalize(text)):
        scripts = {_script(c) for c in word if c.isalpha()}
        if "LATIN" in scripts and scripts & {"CYRILLIC", "GREEK"}:
            return True
    return False
