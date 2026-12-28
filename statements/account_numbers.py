"""IBANs are recognized, but never stored, logged or returned in full.

What remains is the last four characters and a keyed hash. A plain hash would
not protect them: there are few enough valid IBANs to try them all.
"""

import hashlib
import hmac
import re

from django.conf import settings

# Length per country, from the IBAN registry.
IBAN_LENGTHS = {
    'AD': 24, 'AE': 23, 'AL': 28, 'AT': 20, 'AZ': 28, 'BA': 20, 'BE': 16, 'BG': 22, 'BH': 22, 'BI': 27,
    'BR': 29, 'BY': 28, 'CH': 21, 'CR': 22, 'CY': 28, 'CZ': 24, 'DE': 22, 'DJ': 27, 'DK': 18, 'DO': 28,
    'EE': 20, 'EG': 29, 'ES': 24, 'FI': 18, 'FK': 18, 'FO': 18, 'FR': 27, 'GB': 22, 'GE': 22, 'GI': 23,
    'GL': 18, 'GR': 27, 'GT': 28, 'HN': 28, 'HR': 21, 'HU': 28, 'IE': 22, 'IL': 23, 'IQ': 23, 'IS': 26,
    'IT': 27, 'JO': 30, 'KW': 30, 'KZ': 20, 'LB': 28, 'LC': 32, 'LI': 21, 'LT': 20, 'LU': 20, 'LV': 21,
    'LY': 25, 'MC': 27, 'MD': 24, 'ME': 22, 'MK': 19, 'MN': 20, 'MR': 27, 'MT': 31, 'MU': 30, 'NI': 28,
    'NL': 18, 'NO': 15, 'OM': 23, 'PK': 24, 'PL': 28, 'PS': 29, 'PT': 25, 'QA': 29, 'RO': 24, 'RS': 22,
    'RU': 33, 'SA': 24, 'SC': 31, 'SD': 18, 'SE': 24, 'SI': 19, 'SK': 24, 'SM': 27, 'SO': 23, 'ST': 25,
    'SV': 28, 'TL': 23, 'TN': 24, 'TR': 26, 'UA': 29, 'VA': 22, 'VG': 24, 'XK': 20, 'YE': 30,
}

# The start of a possible IBAN: country and check digits, maybe with separators.
# These include the dashes and invisible characters that PDFs like to contain.
SEPARATOR = r'[\s.\u00ad\u200b-\u200d\u2010-\u2015\u2060\ufeff-]'
SEPARATORS = re.compile(SEPARATOR)
IBAN_START = re.compile(rf'[A-Za-z]{{2}}{SEPARATOR}?\d{SEPARATOR}?\d')

# Stricter, because without a valid checksum "No 12345…" would look the same.
MISREAD_START = re.compile(r'(?:(?<![A-Za-z0-9])|(?<=IBAN))[A-Z]{2}[0-9]{2}')
BLOCK = re.compile(rf'{SEPARATOR}*([A-Za-z0-9]+)')


def normalize_iban(value):
    """The IBAN without spaces, or None if it is not a valid one."""
    if not isinstance(value, str):
        return None
    iban = SEPARATORS.sub('', value).upper()
    if not re.fullmatch(r'[A-Z]{2}[0-9]{2}[A-Z0-9]+', iban) or len(iban) != IBAN_LENGTHS.get(iban[:2]):
        return None
    digits = ''.join(str(int(character, 36)) for character in iban[4:] + iban[:4])
    return iban if int(digits) % 97 == 1 else None


def hash_iban(user_id, iban):
    """Keyed, and different for every user, so accounts cannot be linked
    between users."""
    return hmac.new(
        settings.ACCOUNT_NUMBER_KEY.encode(), f'{user_id}:{iban}'.encode(), hashlib.sha256
    ).hexdigest()


def mask_ibans(text):
    """Replace every IBAN in a text with its last four characters."""
    return _mask_misread_ibans(_mask_valid_ibans(text))


def _mask_valid_ibans(text):
    parts, position = [], 0
    while (match := IBAN_START.search(text, position)) is not None:
        length = IBAN_LENGTHS.get(match.group()[:2].upper(), 0)
        end, count = match.start(), 0
        while end < len(text) and count < length:
            count += not SEPARATORS.match(text[end])
            end += 1
        iban = normalize_iban(text[match.start():end]) if length else None
        if iban is None:
            parts.append(text[position:match.start() + 1])
            position = match.start() + 1
        else:
            parts.append(f'{text[position:match.start()]}…{iban[-4:]}')
            position = end
    return ''.join(parts) + text[position:]


def _mask_misread_ibans(text):
    """One wrong digit makes the checksum fail, but the rest is still the number."""
    parts, position = [], 0
    for match in MISREAD_START.finditer(text):
        if match.start() < position:
            continue
        end = _misread_iban_end(text, match)
        if end is not None:
            last4 = SEPARATORS.sub('', text[match.start():end])[-4:]
            parts.append(f'{text[position:match.start()]}…{last4}')
            position = end
    return ''.join(parts) + text[position:]


def _misread_iban_end(text, start):
    """Where something that looks like an IBAN ends, or None if it does not.

    Up to two characters may be missing or too many.
    """
    length = IBAN_LENGTHS.get(start.group()[:2])
    if length is None:
        return None
    ends, position, count = {}, start.end(), 4
    while (block := BLOCK.match(text, position)) is not None:
        size = len(block.group(1))
        if count + size > length + 2:
            if not ends:  # Something else follows without a space.
                ends[length] = block.start(1) + length - count
            break
        count += size
        position = block.end()
        if count >= length - 2:
            ends[count] = position
        if size < 3:  # Only the last block is this short. Dates are not blocks.
            break
    if not ends:
        return None
    end = ends[min(ends, key=lambda count: abs(count - length))]
    number = SEPARATORS.sub('', text[start.end():end])
    # ZZZ marks a SEPA creditor identifier, which is not an account number.
    if number.startswith('ZZZ') or sum(map(str.isdigit, number)) < 0.68 * len(number):
        return None
    return end
