"""Nástroje NC programu v Lupe: parser je v spoločnom balíku `nc_parsery` (nc_parsery/nastroje.py, kod_nastroja.py), tu ostáva
len text Nástrojového listu (zoznam nástrojov zákazky / priečinka). Formáty, ktoré parser číta: Heidenhain (`TOOL CALL`), Sinumerik
(`T="…"` + M6 / `TC(`, `TLCH1` v archíve `.WPD`), Fanuc / Mazak (`T73020801 M6`, hlavička `.EIA`), NTX (`G0T…(názov)`); kódy nástrojov
sa dekódujú na typ, priemer a polomer.
"""
import nc_parsery_cesta  # noqa: F401 – pridá priečinok balíka nc_parsery do sys.path
from nc_parsery.nastroje import MAX_NASTROJOV, parsuj, rozpoznaj  # noqa: F401 – re-export (app.py, testy)


def _rozmery(x: dict) -> str:
    casti = [("D", "d"), ("r", "r"), ("r2 ", "r2"), ("Lc", "lc"), ("L", "l"), ("LL", "ll")]
    return " ".join(f"{p}{x[k]}" for p, k in casti if x.get(k))


def _kluc_cisla(cislo: str):
    return (0, int(cislo), "") if cislo and cislo.isdigit() else (1, 0, cislo or "")


def _zhrn(programy: list[dict]) -> list[dict]:
    """Nástroje programov bez opakovania: rovnaké číslo T + názov = jeden nástroj; `programy` = v koľkých programoch sa volá."""
    zhrn: dict[tuple, dict] = {}
    for p in programy:
        videne = set()
        for x in p.get("nastroje") or []:
            nazov = x.get("nazov") or ("" if x.get("cislo") else x.get("t", ""))
            kluc = (x.get("cislo") or "", nazov)
            z = zhrn.setdefault(kluc, {"cislo": kluc[0], "nazov": nazov, "rozmery": _rozmery(x), "programy": 0})
            if kluc not in videne:
                videne.add(kluc)
                z["programy"] += 1
    return sorted(zhrn.values(), key=lambda z: (_kluc_cisla(z["cislo"]), z["nazov"].lower()))


def _riadky_suhrnu(riadky: list[dict]) -> list[tuple[str, str]]:
    """[(riadok textu, názov nástroja)] – názov slúži na hľadanie v obsahu programov (klik v okne)."""
    w = max(len(z["cislo"]) for z in riadky)
    wn = max(len(z["nazov"]) for z in riadky)
    out = []
    for z in riadky:
        c = ("T" + z["cislo"]).ljust(w + 1) if w else ""
        out.append((("  " + c + "  " + z["nazov"].ljust(wn) + ("  " + z["rozmery"] if z["rozmery"] else "")
                    + f"  ({z['programy']}×)").rstrip(), z["nazov"]))
    return out


def zostav_suhrn(hlavicka: list[tuple[str, str]], programy: list[dict], podla_stroja: bool = False,
                 polozky: dict | None = None) -> str:
    """Súhrn nástrojov zákazky bez opakovania: jeden riadok na nástroj (číslo T + názov, rozmery) a za ním koľko
    programov ho volá; zoradené podľa čísla T (Siemens bez čísla na konci). S `podla_stroja` je pod každým strojom
    (programy[i]['stroj'], z hlavičky programu; bez neho „Neznámy stroj“) vlastný zoznam – nástroj sa môže opakovať
    v rôznych strojoch, v rámci stroja nie. `polozky` (ak je dict) sa naplní {index riadku v texte: názov nástroja}."""
    def pridaj(riadky_nastrojov):
        for riadok, nazov in riadky_nastrojov:
            if polozky is not None and nazov:
                polozky[len(out)] = nazov
            out.append(riadok)

    sirka = max((len(k) for k, _ in hlavicka), default=0)
    out = ["Nástroje zákazky (súhrn bez opakovania" + (", podľa stroja)" if podla_stroja else ")")]
    out += [f"{k.ljust(sirka)} : {v}" for k, v in hlavicka]
    out.append("")
    if podla_stroja:
        skupiny: dict[str, list[dict]] = {}
        for p in programy:
            skupiny.setdefault(p.get("stroj") or "Neznámy stroj", []).append(p)
        # neznámy stroj na koniec, ostatné podľa názvu
        poradie = sorted(skupiny, key=lambda k: (k == "Neznámy stroj", k.lower()))
        for k in poradie:
            riadky = _zhrn(skupiny[k])
            n = len(skupiny[k])
            out.append(f"{k} · {n} {'program' if n == 1 else 'programy' if 2 <= n <= 4 else 'programov'}"
                       f" · {len(riadky)} {'nástroj' if len(riadky) == 1 else 'nástroje' if 2 <= len(riadky) <= 4 else 'nástrojov'}")
            if riadky:
                pridaj(_riadky_suhrnu(riadky))
            else:
                out.append("  (v programoch sa nenašli volania nástrojov)")
            out.append("")
        out.append(f"Spolu {len(poradie)} strojov, {len(programy)} programov. (N×) = v koľkých programoch stroja sa nástroj volá.")
        return "\n".join(out) + "\n"
    riadky = _zhrn(programy)
    if not riadky:
        out.append("  (v programoch sa nenašli volania nástrojov)")
        return "\n".join(out) + "\n"
    pridaj(_riadky_suhrnu(riadky))
    out += ["", f"Spolu {len(riadky)} rôznych nástrojov v {len(programy)} programoch. (N×) = v koľkých programoch sa nástroj volá."]
    return "\n".join(out) + "\n"


def zostav_text(hlavicka: list[tuple[str, str]], programy: list[dict]) -> str:
    """Nástrojový list ako text: zarovnaná hlavička (`Zákazka  : …`), prázdny riadok a programy; pod každým programom
    riadok na nástroj – číslo T a za ním názov (Siemens bez čísla = len názov). Poradie nástrojov = poradie prvého volania.
    hlavicka = [(názov, hodnota)], programy = [{'nazov', 'priecinok', 'nastroje': [...], 'chyba': ''}]."""
    sirka = max((len(k) for k, _ in hlavicka), default=0)
    out = ["Nástrojový list"]
    out += [f"{k.ljust(sirka)} : {v}" for k, v in hlavicka]
    for p in programy:
        out += ["", p["nazov"] + (f"   [{p['priecinok']}]" if p.get("priecinok") else "")]
        n = p.get("nastroje") or []
        if p.get("chyba"):
            out.append(f"  ({p['chyba']})")
            continue
        if not n:
            out.append("  (v programe sa nenašli volania nástrojov)")
            continue
        cisla = [("T" + x["cislo"]) if x.get("cislo") else "" for x in n]
        w = max(len(c) for c in cisla)
        for c, x in zip(cisla, n):
            nazov = x.get("nazov") or ("" if x.get("cislo") else x.get("t", ""))
            out.append(("  " + (c.ljust(w) + "  " if w else "") + nazov).rstrip())
    return "\n".join(out) + "\n"
