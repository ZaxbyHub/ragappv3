"""Place names for checking bilateral headings in explicitly referenced files.

Derived from the public-domain IANA country table, with common aliases.
https://data.iana.org/time-zones/tzdb/iso3166.tab
Only check the names supplied in the heading. Never expand a search with this list.
"""

from __future__ import annotations

import re

_REGIONS = frozenset((
    "afghanistan|aland islands|albania|algeria|andorra|angola|anguilla|antarctica|antigua & barbuda|"
    "argentina|armenia|aruba|australia|austria|azerbaijan|bahamas|bahrain|bangladesh|barbados|"
    "belarus|belgium|belize|benin|bermuda|bhutan|bolivia|bosnia & herzegovina|botswana|bouvet island|"
    "brazil|britain|britain (uk)|british indian ocean territory|brunei|bulgaria|burkina faso|burundi|"
    "cambodia|cameroon|canada|cape verde|caribbean nl|cayman islands|central african rep.|chad|chile|"
    "china|christmas island|cocos (keeling) islands|colombia|comoros|congo (dem. rep.)|congo (rep.)|"
    "cook islands|costa rica|cote d'ivoire|croatia|cuba|curacao|cyprus|czech republic|czechia|"
    "denmark|djibouti|dominica|dominican republic|east timor|ecuador|egypt|el salvador|"
    "equatorial guinea|eritrea|estonia|eswatini|eswatini (swaziland)|ethiopia|eu|falkland islands|"
    "faroe islands|fiji|finland|france|french guiana|french polynesia|french s. terr.|gabon|gambia|"
    "georgia|germany|ghana|gibraltar|greece|greenland|grenada|guadeloupe|guam|guatemala|guernsey|"
    "guinea|guinea-bissau|guyana|haiti|heard island & mcdonald islands|honduras|hong kong|hungary|"
    "iceland|india|indonesia|iran|iraq|ireland|isle of man|israel|italy|jamaica|japan|jersey|jordan|"
    "kazakhstan|kenya|kiribati|korea (north)|korea (south)|kuwait|kyrgyzstan|laos|latvia|lebanon|"
    "lesotho|liberia|libya|liechtenstein|lithuania|luxembourg|macau|madagascar|malawi|malaysia|"
    "maldives|mali|malta|marshall islands|martinique|mauritania|mauritius|mayotte|mexico|micronesia|"
    "moldova|monaco|mongolia|montenegro|montserrat|morocco|mozambique|myanmar|myanmar (burma)|"
    "namibia|nauru|nepal|netherlands|new caledonia|new zealand|nicaragua|niger|nigeria|niue|"
    "norfolk island|north korea|north macedonia|northern mariana islands|norway|oman|pakistan|palau|"
    "palestine|panama|papua new guinea|paraguay|peru|philippines|pitcairn|poland|portugal|"
    "puerto rico|qatar|reunion|romania|russia|rwanda|samoa|samoa (american)|samoa (western)|"
    "san marino|sao tome & principe|saudi arabia|senegal|serbia|seychelles|sierra leone|singapore|"
    "slovakia|slovenia|solomon islands|somalia|south africa|"
    "south georgia & the south sandwich islands|south korea|south sudan|spain|sri lanka|"
    "st barthelemy|st helena|st kitts & nevis|st lucia|st maarten (dutch)|st martin (french)|"
    "st pierre & miquelon|st vincent|sudan|suriname|svalbard & jan mayen|sweden|switzerland|syria|"
    "taiwan|tajikistan|tanzania|thailand|togo|tokelau|tonga|trinidad & tobago|tunisia|turkey|"
    "turkmenistan|turks & caicos is|tuvalu|uganda|uk|ukraine|un|united arab emirates|united states|"
    "uruguay|us|us minor outlying islands|uzbekistan|vanuatu|vatican city|venezuela|vietnam|"
    "virgin islands (uk)|virgin islands (us)|wallis & futuna|western sahara|yemen|zambia|zimbabwe"
).split("|"))
_LABEL = r"(?:(?:bilateral|diplomatic|international|foreign|trade) )?(?:relations|ties)"
_REGION_PATTERN = "(?:" + "|".join(
    re.escape(region)
    for region in sorted(_REGIONS, key=lambda item: (-len(item), item))
) + ")"
_PAIR = re.compile(
    # Match known names whole so an internal hyphen cannot split a region.
    rf"(?:"
    rf"(?:the )?(?P<left>{_REGION_PATTERN}) {_LABEL} with "
    rf"(?:the )?(?P<right>{_REGION_PATTERN})"
    rf"|{_LABEL} between (?:the )?(?P<first>{_REGION_PATTERN}) and "
    rf"(?:the )?(?P<second>{_REGION_PATTERN})"
    rf"|(?:the )?(?P<a>{_REGION_PATTERN})(?: and | ?[-–—] ?)"
    rf"(?:the )?(?P<b>{_REGION_PATTERN}) {_LABEL}"
    rf")(?:[.!?])?"
)


# Place names can also be given names. A private heading must supply
# international context before it can stand in for a user's missing topic.
_INTERNATIONAL = re.compile(r"\b(?:bilateral|diplomatic|international|foreign|trade)\b")
_INSTITUTIONS = frozenset({"us", "uk", "eu", "un"})


def public_pair_heading(normalized: str) -> bool:
    """Recognize two complete public place names, without retaining file text."""
    match = _PAIR.fullmatch(normalized.strip(" #"))
    if match is None:
        return False
    left, right = (value for value in match.groups() if value is not None)
    if left == right or left not in _REGIONS or right not in _REGIONS:
        return False
    return bool(_INTERNATIONAL.search(normalized) or {left, right} & _INSTITUTIONS)
