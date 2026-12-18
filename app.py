"""Lupa – okno prehliadača zákaziek (pywebview).

Databázu otvára len na čítanie. Na disku so zákazkami nič nemení.
"""
import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import webview

import config
import db
import dbcopy
import editor
import nahlad
import nastroje
import obsah
import thumbs
import winstate

if getattr(sys, "frozen", False):
    UI_DIR = Path(getattr(sys, "_MEIPASS", config.APP_DIR)) / "ui"
else:
    UI_DIR = Path(__file__).resolve().parent / "ui"

FILE_COLS = "f.id, f.name, f.ftype, f.path, f.size, f.created, f.modified, f.owner, p.rel_path AS folder"
SEARCH_LIMIT = 2000  # max. počet riadkov vo výsledku
STALE_HOURS = 24     # posledný sken starší → v stavovom riadku oranžovo
TL_MAX_SUBOROV = 400   # nástrojový list: najviac toľko programov naraz
QUICK_LINES = 5000    # rýchly náhľad (medzerník): najviac toľko riadkov
QUICK_BYTES = 1_500_000
SIMILAR_LIMIT = 60   # počet podobných výkresov vo výsledku
SIMILAR_MIN = 0.3    # slabšie zhody sa neukazujú


def _like_escape(s: str) -> str:
    return s.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _term_to_like(term: str) -> str:
    """Hľadané slovo -> LIKE vzor.

    Bez zástupných znakov = časť názvu ('3674' -> '%3674%').
    So '*' / '?' = celý názov ('cnc_vyk*.pdf' -> 'cnc!_vyk%.pdf').
    """
    if "*" in term or "?" in term:
        return _like_escape(term).replace("*", "%").replace("?", "_")
    return f"%{_like_escape(term)}%"


class Api:
    """Metódy volané z JS cez window.pywebview.api.*

    Atribúty začínajúce '_' pywebview do JS nevystavuje.
    """

    def __init__(self, db_path: Path):
        self._db_path = db_path           # DB na sieti (L:\_Nastroje\lupa\lupa.db) – len sa z nej kopíruje
        self._copy = dbcopy.LocalCopy(db_path)
        self._idx = None                  # (značka DB, ViewIndex, cesty) – podobné výkresy
        self._idx_lock = threading.Lock()
        self._cols = (None, "")           # (kópia DB, stĺpce súborov) – stará DB nemá files.target
        self._doclists = (None, False)    # (kópia DB, má tabuľku doclists) – CNC listy podľa obsahu
        self._links = (None, [])          # (kópia DB, odkazy .lnk) – „Odkazujú sem“

    def _file_cols(self) -> str:
        """Stĺpce súborov pre UI; files.target (cieľ .lnk) má len DB od skenera 1.3.2."""
        path = self._copy.path()
        if self._cols[0] != path:
            has = any(r["name"] == "target" for r in self._q("PRAGMA table_info(files)"))
            self._cols = (path, FILE_COLS + (", f.target" if has else ", NULL AS target"))
        return self._cols[1]

    def _has_doclists(self) -> bool:
        """DB od skenera 1.3.9 má tabuľku doclists (CNC listy podľa obsahu Wordu / Excelu)."""
        path = self._copy.path()
        if self._doclists[0] != path:
            has = bool(self._q("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'doclists'"))
            self._doclists = (path, has)
        return self._doclists[1]

    def _q(self, sql: str, args=()) -> list[dict]:
        # Dotazy idú do lokálnej kópie (dbcopy) – cez sieť je SQLite ~40× pomalšie.
        # Spojenie len na dobu dotazu, aby sa stará kópia dala po obnovení zmazať.
        path = self._copy.path()
        if not path:
            return []
        try:
            con = db.open_ro(path)
        except sqlite3.Error as e:  # do UI s cestou, aby bolo jasné, čo sa nedá otvoriť
            raise RuntimeError(f"databáza {path} sa nedá otvoriť ({e})") from e
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()

    # --- lokálna kópia DB (štart) ------------------------------------------
    def prepare_db(self) -> dict:
        """Pri štarte: skopíruje DB zo siete, ak sa zmenila. Priebeh cez db_progress()."""
        t = time.perf_counter()
        path = self._copy.prepare()
        return {"ok": path is not None, "offline": self._copy.offline,
                "seconds": round(time.perf_counter() - t, 1)}

    def db_progress(self) -> dict | None:
        p = self._copy.progress
        return {"done": p[0], "total": p[1]} if p else None

    def whoami(self) -> dict:
        """Prihlásený používateľ Windows a jeho tvar vo files.owner (pohľady „Moje …“).
        owner = '' – používateľ v DB žiadne súbory nemá."""
        import getpass
        try:
            user = getpass.getuser()
        except Exception:
            user = ""
        # presná zhoda cez index files(owner); meno z Windows môže mať iné veľké písmená ako v DB
        for cand in dict.fromkeys([user, user.lower(), user.upper(), user.capitalize()]):
            if cand and self._q("SELECT 1 FROM files WHERE owner = ? LIMIT 1", (cand,)):
                return {"user": user, "owner": cand}
        return {"user": user, "owner": ""}

    def check_updates(self) -> dict:
        """Volá UI pravidelne: značka aktuálnej kópie DB (zmena = skener zverejnil novú DB,
        kópia sa medzitým urobila na pozadí) a nová verzia Lupy na L:\\_Nastroje\\lupa (spúšťač)."""
        path = self._copy.path()
        return {"db": path.name if path else None, "offline": self._copy.offline,
                "app": _new_app_version()}

    # --- údaje pre UI ------------------------------------------------------
    def get_start(self) -> dict:
        """Parametre z príkazového riadku (napr. z NC Nástrojov): `--hladat <text>` = hneď vyhľadať."""
        return {"hladat": start_hladat(sys.argv)}

    def get_meta(self) -> dict:
        types = [
            {"key": k, "label": label, "bg": bg, "fg": fg}
            for k, (label, _exts, bg, fg) in config.FILE_TYPES.items()
        ]
        key, label, bg, fg = config.OTHER_TYPE
        types.append({"key": key, "label": label, "bg": bg, "fg": fg})
        last = self._q("SELECT finished, mode, files_seen, errors FROM scan_log ORDER BY id DESC LIMIT 1")
        # lupa_scan.json vedľa DB sa zapisuje pri každom skene (aj bez zmien) – presnejší čas
        try:
            st = json.loads(self._db_path.with_name("lupa_scan.json").read_text(encoding="utf-8"))
            if not last or st.get("finished", 0) > last[0]["finished"]:
                last = [{"finished": st["finished"], "errors": st.get("errors", 0)}]
        except (OSError, ValueError, KeyError):
            pass
        counts = self._q(
            "SELECT (SELECT COUNT(*) FROM customers) AS customers, (SELECT COUNT(*) FROM jobs) AS jobs,"
            " (SELECT COUNT(*) FROM files) AS files"
        )
        if counts:
            try:  # stará DB tabuľku prints nemá
                counts[0].update(self._q(
                    "SELECT (SELECT COUNT(*) FROM prints WHERE views IS NOT NULL) AS prints,"
                    " (SELECT COUNT(*) FROM files WHERE ftype = 'PDF') AS pdfs")[0])
            except Exception:
                pass
        return {
            "version": config.VERSION,
            "completeness": [n for n, _t, _e in config.COMPLETENESS],
            "root": str(config.ROOT),
            "db": str(self._db_path),
            "db_ok": self._copy.current is not None,
            "offline": self._copy.offline,     # L:\ nedostupný – údaje z poslednej lokálnej kópie
            "types": types,
            "last_scan": last[0] if last else None,
            "counts": counts[0] if counts else None,
            "stale_hours": STALE_HOURS,
            "bell_days": config.BELL_DAYS,
        }

    def get_tree(self) -> list[dict]:
        """Zákazníci so zákazkami (bez priečinkov – tie sa načítajú pri rozbalení)."""
        customers = self._q("SELECT id, name, path FROM customers ORDER BY name COLLATE NOCASE")
        # changed = posledná zmena v zákazke (menu zákaziek: novšie skôr, rok pri zákazke)
        has_lc = any(r["name"] == "last_change" for r in self._q("PRAGMA table_info(jobs)"))
        jobs = self._q(
            "SELECT j.id, j.customer_id, j.name, j.path,"
            f" {'COALESCE(j.last_change, j.dir_mtime)' if has_lc else 'j.dir_mtime'} AS changed,"
            " (SELECT COUNT(*) FROM positions p WHERE p.job_id = j.id AND p.rel_path <> '') AS subdirs"
            " FROM jobs j ORDER BY j.name COLLATE NOCASE"
        )
        # kontrola úplnosti: typy a prípony súborov v každej zákazke
        # LIST = CNC list (config.list_sql); PDF, ktoré je CNC listom, nie je výkres („PDF“)
        jtypes: dict[int, set] = {}
        jexts: dict[int, set] = {}
        lst, largs = config.list_sql("f", self._has_doclists())
        for r in self._q(f"SELECT f.job_id, f.ftype, f.ext, {lst} AS lst FROM files f"
                         " GROUP BY f.job_id, f.ftype, f.ext, lst", largs):
            t = jtypes.setdefault(r["job_id"], set())
            if r["lst"]:
                t.add("LIST")
            if not (r["lst"] and r["ftype"] == "PDF"):
                t.add(r["ftype"])
            jexts.setdefault(r["job_id"], set()).add(r["ext"])
        by_cust: dict[int, list] = {}
        for j in jobs:
            j["missing"] = config.missing_parts(jtypes.get(j["id"], set()), jexts.get(j["id"], set()))
            by_cust.setdefault(j.pop("customer_id"), []).append(j)
        linked = self._linked_jobs()
        odladene = self._odladene_jobs()
        for j in jobs:
            if j["id"] in linked:
                j["linked"] = True
            if j["id"] in odladene:
                j["odl"], j["odl_cas"] = odladene[j["id"]]
            if "NC" in jtypes.get(j["id"], ()):
                j["has_nc"] = True                       # sivý štítok „Odladené 0“ pri zákazke s NC bez odladeného programu
        for c in customers:
            c["jobs"] = by_cust.get(c["id"], [])
        return customers

    def get_positions(self, job_id: int) -> list[dict]:
        """Priečinky zákazky (rel_path, počet súborov priamo v nich)."""
        return self._q(
            "SELECT p.id, p.name, p.rel_path, p.path,"
            " (SELECT COUNT(*) FROM files f WHERE f.position_id = p.id) AS files"
            " FROM positions p WHERE p.job_id = ? AND p.rel_path <> ''"
            " ORDER BY p.rel_path COLLATE NOCASE",
            (job_id,),
        )

    def get_customer_positions(self, cust_id: int) -> dict:
        """Priečinky všetkých zákaziek zákazníka naraz {job_id: [pozície]} – pre „Rozbaliť všetko“."""
        rows = self._q(
            "SELECT p.job_id, p.id, p.name, p.rel_path, p.path,"
            " (SELECT COUNT(*) FROM files f WHERE f.position_id = p.id) AS files"
            " FROM positions p JOIN jobs j ON j.id = p.job_id"
            " WHERE j.customer_id = ? AND p.rel_path <> ''"
            " ORDER BY p.rel_path COLLATE NOCASE",
            (cust_id,),
        )
        out: dict[str, list] = {}
        for r in rows:
            out.setdefault(str(r.pop("job_id")), []).append(r)
        return out

    def get_job(self, job_id: int) -> dict | None:
        rows = self._q(
            "SELECT j.id, j.name, j.path, c.name AS customer FROM jobs j"
            " JOIN customers c ON c.id = j.customer_id WHERE j.id = ?",
            (job_id,),
        )
        return rows[0] if rows else None

    def get_owners(self, params: dict | None = None) -> list[dict]:
        """Vlastníci s počtom súborov – vo vybranej zákazke / u zákazníka, inak v celom koreni."""
        p = params or {}
        where, args = "", ()
        if p.get("job_id"):
            where, args = " WHERE job_id = ?", (p["job_id"],)
        elif p.get("customer_id"):
            where, args = " WHERE customer_id = ?", (p["customer_id"],)
        return self._q(
            f"SELECT owner, COUNT(*) AS n FROM files{where} GROUP BY owner ORDER BY owner COLLATE NOCASE", args
        )

    def locate(self, path: str) -> dict:
        """Kde je cesta (cieľ odkazu .lnk) v strome: súbor, priečinok zákazky alebo zákazník.
        Ak cesta v DB nie je (napr. preskakovaný súbor), berie sa najbližší nadradený priečinok.

        Vracia {'ok', 'job_id', 'rel', 'file_id', 'cust_id', 'exact'} alebo {'ok': False, 'error'}.
        """
        if not path:
            return {"ok": False, "error": "Cieľ odkazu sa nepodarilo zistiť."}
        f = self._q("SELECT f.id, f.job_id, p.rel_path FROM files f JOIN positions p ON p.id = f.position_id"
                    " WHERE f.path = ? COLLATE NOCASE LIMIT 1", (path,))
        if f:
            return {"ok": True, "job_id": f[0]["job_id"], "rel": f[0]["rel_path"], "file_id": f[0]["id"],
                    "exact": True}
        cur = path.rstrip("\\")
        while cur:
            pos = self._q("SELECT job_id, rel_path FROM positions WHERE path = ? COLLATE NOCASE LIMIT 1", (cur,))
            if pos:
                return {"ok": True, "job_id": pos[0]["job_id"], "rel": pos[0]["rel_path"], "file_id": None,
                        "exact": cur == path.rstrip("\\")}
            c = self._q("SELECT id FROM customers WHERE path = ? COLLATE NOCASE LIMIT 1", (cur,))
            if c:
                return {"ok": True, "cust_id": c[0]["id"], "exact": cur == path.rstrip("\\")}
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        if not os.path.exists(path):
            return {"ok": False, "error": f"Cieľ odkazu neexistuje:\n{path}"}
        return {"ok": False, "error": f"Cieľ odkazu nie je v Lupe (mimo zákaziek):\n{path}"}

    def _link_index(self) -> list[dict]:
        """Všetky odkazy .lnk so známym cieľom a zákazkou, do ktorej cieľ patrí – raz na kópiu DB.
        Odkazov je málo (tisíce); dotaz cez LIKE na všetky súbory pri každom kliknutí by bol pomalý.
        Položka: file_id, src (zákazka s odkazom), rel (jej priečinok), target, dst (zákazka cieľa / None)."""
        path = self._copy.path()
        if self._links[0] != path:
            links = []
            if "f.target" in self._file_cols():   # stará DB stĺpec target nemá
                jobs = {r["path"].lower().rstrip("\\"): r["id"] for r in self._q("SELECT id, path FROM jobs")}
                for r in self._q("SELECT f.id, f.job_id, f.target, p.rel_path FROM files f"
                                 " JOIN positions p ON p.id = f.position_id"
                                 " WHERE f.target IS NOT NULL AND f.target <> ''"):
                    # zákazka cieľa = najbližší nadradený priečinok, ktorý je zákazkou
                    cur, dst = r["target"].lower().rstrip("\\"), None
                    while cur:
                        dst = jobs.get(cur)
                        parent = os.path.dirname(cur)
                        if dst is not None or parent == cur:
                            break
                        cur = parent
                    links.append({"file_id": r["id"], "src": r["job_id"], "rel": r["rel_path"],
                                  "target": r["target"], "dst": dst})
            self._links = (path, links)
        return self._links[1]

    # --- zoznam nástrojov zákazky / priečinka (nástrojový list do textu) ---------------------------
    def _tl_vyber(self, p: dict) -> tuple[str, list]:
        """FROM + WHERE: NC súbory zákazky (job_id), voliteľne len priečinok `rel` a pod ním, voliteľne len odladené."""
        where = ["f.job_id = ?", "f.ftype = 'NC'", "f.size <= ?"]
        args = [int(p.get("job_id") or 0), config.OBSAH_MAX_MB * 1048576]
        rel = p.get("rel") or ""
        if rel:
            where.append("(p.rel_path = ? OR p.rel_path LIKE ? ESCAPE '!')")
            args += [rel, _like_escape(rel) + chr(92) + "%"]
        if p.get("odladene"):
            odl, oargs = config.ODLADENE.sql("p")
            where.append(odl)
            args += oargs
        return " FROM files f JOIN positions p ON p.id = f.position_id WHERE " + " AND ".join(where), args

    def tools_list_estimate(self, params: dict) -> dict:
        """Koľko programov (a MB) sa prečíta pre nástrojový list; `odl_files` = koľko z rozsahu je odladených."""
        p = params or {}
        if not p.get("job_id"):
            return {"ok": False, "error": "Vyber zákazku alebo priečinok v zákazke."}
        base, args = self._tl_vyber(p)
        r = self._q("SELECT COUNT(*) AS n, COALESCE(SUM(f.size), 0) AS b" + base, args)
        vsetky, vargs = self._tl_vyber({**p, "odladene": False})
        odl, oargs = self._tl_vyber({**p, "odladene": True})
        n_vsetky = self._q("SELECT COUNT(*) AS n" + vsetky, vargs)[0]["n"]
        n_odl = self._q("SELECT COUNT(*) AS n" + odl, oargs)[0]["n"]
        return {"ok": True, "files": r[0]["n"], "mb": round(r[0]["b"] / 1048576, 1), "odl_files": n_odl,
                "all_files": n_vsetky, "max_files": TL_MAX_SUBOROV}

    def tools_list_build(self, params: dict) -> dict:
        """Nástrojový list ako text (nastroje.zostav_text): prečíta NC súbory rozsahu vo vláknach a spojí ich nástroje."""
        p = params or {}
        if not p.get("job_id"):
            return {"ok": False, "error": "Vyber zákazku alebo priečinok v zákazke."}
        base, args = self._tl_vyber(p)
        subory = self._q("SELECT f.id, f.name, f.ext, f.path, p.rel_path AS folder" + base + " ORDER BY p.rel_path, f.name", args)
        if len(subory) > TL_MAX_SUBOROV:
            return {"ok": False, "error": f"Rozsah je príliš veľký ({len(subory)} programov, najviac {TL_MAX_SUBOROV}) – "
                                          "vyber priečinok stroja alebo zapni „len odladené“."}
        info = self._q("SELECT j.name AS job, c.name AS customer FROM jobs j JOIN customers c ON c.id = j.customer_id"
                       " WHERE j.id = ?", (int(p["job_id"]),))
        zaklad = info[0] if info else {"job": "", "customer": ""}

        podla_stroja = bool(p.get("podla_stroja"))

        def stroj_programu(f):
            """Stroj z hlavičky programu – rovnako ako štítky strojov pri zákazke (stroje.machines)."""
            import stroje
            raw, znak = stroje.read_head(f["path"])
            return (stroje.short_name(raw) or raw) if raw else znak or config.MACHINE_EXTS.get(f["ext"]) or ""

        def nacitaj(f):
            try:
                with open(f["path"], "rb") as fh:
                    return {"nazov": f["name"], "priecinok": f["folder"], "stroj": stroj_programu(f) if podla_stroja else "",
                            "nastroje": nastroje.parsuj(obsah.dekoduj(fh.read()))["nastroje"], "chyba": ""}
            except OSError as e:
                return {"nazov": f["name"], "priecinok": f["folder"], "nastroje": [],
                        "chyba": f"súbor sa nedá prečítať: {e.strerror or e}"}

        with ThreadPoolExecutor(max_workers=config.OBSAH_VLAKNA) as ex:
            programy = list(ex.map(nacitaj, subory))
        hlavicka = [("Zákazník", zaklad["customer"]), ("Zákazka", zaklad["job"])]
        if p.get("rel"):
            hlavicka.append(("Priečinok", p["rel"]))
        hlavicka.append(("Programy", ("len odladené, " if p.get("odladene") else "") + f"{len(programy)}"))
        hlavicka.append(("Dátum", time.strftime("%d.%m.%Y %H:%M")))
        suhrn = bool(p.get("suhrn"))
        polozky: dict = {}   # {riadok textu: názov nástroja} – klik na riadok súhrnu = hľadať v obsahu
        tex = (nastroje.zostav_suhrn(hlavicka, programy, podla_stroja, polozky) if suhrn
               else nastroje.zostav_text(hlavicka, programy))
        navrh = re.sub(r"[^\w.-]+", "_", f"nastroje_{'suhrn_' if suhrn else ''}{'stroje_' if suhrn and podla_stroja else ''}{zaklad['job']}"
                       + (f"_{p['rel']}" if p.get("rel") else "")) + ".txt"
        return {"ok": True, "text": tex, "programov": len(programy), "chyb": sum(1 for x in programy if x["chyba"]),
                "nazov_suboru": navrh, "polozky": {str(k): v for k, v in polozky.items()}}

    def save_text_file(self, text: str, nazov: str) -> dict:
        """Uložiť ako text: dialóg Uložiť (predvolene Plocha – na L: Lupa nezapisuje), súbor sa po uložení otvorí."""
        win = getattr(self, "_window", None)
        if win is None:
            return {"ok": False, "error": "Okno nie je dostupné."}
        domov = Path.home()
        adresar = domov / "Desktop" if (domov / "Desktop").is_dir() else domov
        try:
            vyber = win.create_file_dialog(webview.FileDialog.SAVE, directory=str(adresar), save_filename=nazov,
                                           file_types=("Textový súbor (*.txt)",))
            if not vyber:
                return {"ok": False, "cancel": True}
            cesta = vyber if isinstance(vyber, str) else vyber[0]
            Path(cesta).write_text(text, encoding="utf-8-sig")        # BOM: Poznámkový blok otvorí diakritiku správne
            os.startfile(cesta)
            return {"ok": True, "path": cesta}
        except OSError as e:
            return {"ok": False, "error": f"Súbor sa nepodarilo uložiť: {e.strerror or e}"}

    def _odladene_jobs(self) -> dict[int, tuple[int, float | None]]:
        """Zákazky, ktoré majú aspoň jeden NC súbor v priečinku odlad* (odladene.py) -> počet takých programov
        a čas zmeny najnovšieho z nich (značka pri zákazke v strome aj v hlavičke). Jeden dopyt na celú databázu
        pri načítaní stromu."""
        cond, args = config.ODLADENE.sql("p")
        return {r["job_id"]: (r["n"], r["cas"]) for r in self._q(
            "SELECT f.job_id, COUNT(*) AS n, MAX(f.modified) AS cas FROM files f JOIN positions p ON p.id = f.position_id"
            f" WHERE f.ftype = 'NC' AND {cond} GROUP BY f.job_id", args)}

    def get_doc_preview(self, file_id: int, page: int = 0, sheet: int = 0) -> dict:
        """Rýchly náhľad (medzerník) PDF, Wordu a Excelu (nahlad.py). PDF: strana `page` ako PNG; .docx: odseky a tabuľky;
        .xlsx: list `sheet` ako tabuľka; staré .doc / .xls: náhľad z Windows (prvá strana), ak je."""
        rows = self._q("SELECT name, path, ftype, ext FROM files WHERE id = ?", (file_id,))
        if not rows:
            return {"ok": False, "error": "Súbor nie je v databáze."}
        f = rows[0]
        zaklad = {"ok": True, "name": f["name"], "path": f["path"], "ftype": f["ftype"]}
        ext = f["ext"]
        try:
            if f["ftype"] == "PDF":
                png, n = nahlad.pdf_strana(f["path"], int(page))
                return {**zaklad, "kind": "pdf", "pages": n, "page": max(0, min(int(page), n - 1)),
                        "src": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}
            if f["ftype"] == "OBR":                                 # obrázok / sken: PyMuPDF (aj viacstranové TIFF)
                try:
                    png, n = nahlad.pdf_strana(f["path"], int(page), nahlad.SIRKA_OBRAZKA)
                    return {**zaklad, "kind": "obrazok", "pages": n, "page": max(0, min(int(page), n - 1)),
                            "src": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}
                except Exception:                  # webp, heic… PyMuPDF nepozná: náhľad z Windows
                    r = thumbs.get_thumb(f["path"], f["ftype"], "l")
                    if r["ok"] and r.get("kind") != "icon":
                        data = Path(r.pop("file")).read_bytes()
                        return {**zaklad, "kind": "obrazok", "pages": 1, "page": 0,
                                "src": "data:image/png;base64," + base64.b64encode(data).decode("ascii")}
                    return {"ok": False, "error": "Tento formát obrázka nemá rýchly náhľad – otvor súbor."}
            if ext in ("docx", "docm"):
                return {**zaklad, "kind": "word", **nahlad.word(f["path"])}
            if ext in ("xlsx", "xlsm"):
                return {**zaklad, "kind": "excel", **nahlad.excel(f["path"], int(sheet))}
            if f["ftype"] in ("DOC", "XLS"):                       # starý binárny formát: náhľad z Windows
                r = thumbs.get_thumb(f["path"], f["ftype"], "l")
                if r["ok"] and r.get("kind") != "icon":            # všeobecná ikona typu nie je náhľad
                    data = Path(r.pop("file")).read_bytes()
                    return {**zaklad, "kind": "obrazok", "src": "data:image/png;base64," + base64.b64encode(data).decode("ascii")}
                return {"ok": False, "error": "Starý formát (.doc / .xls) – náhľad nie je k dispozícii, otvor súbor."}
        except Exception as e:                                   # náhľad nikdy nezhodí okno
            return {"ok": False, "error": f"Náhľad sa nepodarilo vytvoriť: {e}"}
        return {"ok": False, "error": "Rýchly náhľad je pre NC programy, textové súbory, PDF, Word a Excel."}

    def get_text_preview(self, file_id: int, line: int | None = None) -> dict:
        """Rýchly náhľad (medzerník) textového súboru: NC program alebo txt, prvých QUICK_LINES riadkov.
        S `line` (nález z hľadania v obsahu) sa číta celý súbor a vráti sa okno QUICK_LINES riadkov okolo nálezu;
        `first` = číslo prvého vráteného riadku (od 1)."""
        rows = self._q("SELECT name, path, ftype, ext FROM files WHERE id = ?", (file_id,))
        if not rows:
            return {"ok": False, "error": "Súbor nie je v databáze."}
        f = rows[0]
        if f["ftype"] != "NC" and f["ext"] not in thumbs.TEXT_EXTS:
            return {"ok": False, "error": "Rýchly náhľad je len pre NC programy a textové súbory."}
        try:
            limit_b = config.OBSAH_MAX_MB * 1048576 if line else QUICK_BYTES
            with open(f["path"], "rb") as fh:
                raw = fh.read(limit_b + 1)
        except OSError as e:
            return {"ok": False, "error": f"Súbor sa nedá prečítať: {e.strerror or e}"}
        orezane = len(raw) > limit_b
        lines = obsah.dekoduj(raw[:limit_b]).splitlines()
        first = 1
        if line and line > QUICK_LINES // 2:
            first = max(1, min(int(line) - QUICK_LINES // 2, max(1, len(lines) - QUICK_LINES + 1)))
        okno = lines[first - 1:first - 1 + QUICK_LINES]
        if first > 1 or first - 1 + len(okno) < len(lines):
            orezane = True
        return {"ok": True, "name": f["name"], "path": f["path"], "ftype": f["ftype"], "lines": okno, "first": first,
                "more": orezane, "limit": QUICK_LINES}

    def _linked_jobs(self) -> set[int]:
        """Zákazky s odkazom na inú zákazku alebo s odkazom z inej (ikonka v strome)."""
        out = set()
        for k in self._link_index():
            if k["dst"] is not None and k["dst"] != k["src"]:
                out.add(k["src"])
                out.add(k["dst"])
        return out

    def get_links(self, job_id: int) -> dict:
        """Odkazy .lnk zákazky oboma smermi, po zákazkách (novšie prvé):
        to   – kam vedú odkazy z tejto zákazky: {job_id | None (mimo zákaziek), target, links}
        from – zákazky s odkazom sem: {job_id, file_id, rel (skok priamo na odkaz), links}"""
        to: dict = {}
        frm: dict = {}
        for k in self._link_index():
            if k["src"] == job_id and k["dst"] != job_id:
                key = k["dst"] if k["dst"] is not None else "?" + k["target"].lower()
                h = to.get(key)
                if h:
                    h["links"] += 1
                else:
                    to[key] = {"job_id": k["dst"], "target": k["target"], "links": 1}
            elif k["dst"] == job_id and k["src"] != job_id:
                h = frm.get(k["src"])
                if h:
                    h["links"] += 1
                else:
                    frm[k["src"]] = {"job_id": k["src"], "file_id": k["file_id"], "rel": k["rel"], "links": 1}
        ids = {h["job_id"] for h in [*to.values(), *frm.values()] if h["job_id"] is not None}
        changed = {}
        if ids:
            marks = ",".join("?" * len(ids))
            for r in self._q(f"SELECT * FROM jobs WHERE id IN ({marks})", tuple(ids)):
                changed[r["id"]] = r.get("last_change") or r.get("dir_mtime")
        for h in [*to.values(), *frm.values()]:
            h["changed"] = changed.get(h["job_id"])
        order = lambda h: -(h["changed"] or 0)
        return {"to": sorted(to.values(), key=order), "from": sorted(frm.values(), key=order)}

    def open_content_search(self, ctx: dict | None = None) -> dict:
        """Tlačidlo / Ctrl+Shift+F / menu stromu: okno Hľadať v obsahu programov (ak je otvorené, len ho ukáže
        a nastaví výber). ctx = {customer_id, job_id, text} z výberu v strome."""
        win = getattr(self, "_obsah_win", None)
        if win is not None:
            try:
                win.restore()
                win.show()
                oapi = getattr(win, "_obsah_api", None)
                if oapi is not None and ctx:
                    oapi.set_context(ctx)
                    win.evaluate_js("aplikujKontext && aplikujKontext()")
                return {"ok": True}
            except Exception:
                self._obsah_win = None
        win = create_obsah_window(self, ctx or {})
        self._obsah_win = win
        win.events.closed += lambda: setattr(self, "_obsah_win", None)
        return {"ok": True}

    def _zavri_dcerske_okna(self):
        """Hlavné okno sa zavrelo: ostatné okná Lupy (hľadanie v obsahu, nastavenia) sa zavrú s ním."""
        for nazov in ("_obsah_win", "_settings_win"):
            win = getattr(self, nazov, None)
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
                setattr(self, nazov, None)

    def open_settings(self) -> dict:
        """Koliesko: okno Nastavenia (druhé okno; ak je otvorené, len ho ukáže)."""
        win = getattr(self, "_settings_win", None)
        if win is not None:
            try:
                win.restore()
                win.show()
                return {"ok": True}
            except Exception:
                self._settings_win = None
        win = create_settings_window(from_tray=False, parent=getattr(self, "_window", None))
        self._settings_win = win
        win.events.closed += lambda: setattr(self, "_settings_win", None)
        return {"ok": True}

    def get_about(self) -> dict:
        """Okno O programe: verzia a zostavenie, cesty (koreň, DB na disku, lokálna kópia), veľkosť DB."""
        build = None
        if getattr(sys, "frozen", False):   # exe: version.txt vedľa (verzia+čas zostavenia)
            try:
                build = (Path(sys.executable).parent / "version.txt").read_text(encoding="utf-8-sig").strip()
            except OSError:
                pass
        try:
            size = self._db_path.stat().st_size
        except OSError:
            size = None
        local = self._copy.path()
        return {"version": config.VERSION, "build": build, "root": str(config.ROOT),
                "db": str(self._db_path), "db_size": size, "local": str(local) if local else None,
                "ini": str(config.INI_PATH)}

    def get_new_jobs(self, days: float = 1) -> dict:
        """Zvonček za posledných `days` dní:
        jobs    – Nové: zákazka pribudla (vytvorenie priečinka, kto ho založil); ok = False –
                  DB od staršieho skenera ešte nemá jobs.created
        started – Začaté: v zákazke vznikol PRVÝ programový súbor (HMC, PPF, CNC list, odkaz .lnk
                  na staré heslo) – čas a vlastník toho súboru = kto zákazku robí. Ďalší HMC
                  v rozrobenej zákazke ju znova neukáže. files.created/owner má aj stará DB."""
        since = time.time() - float(days) * 86400
        ok = any(r["name"] == "created" for r in self._q("PRAGMA table_info(jobs)"))
        jobs = self._q(
            "SELECT j.id, j.name, j.created, j.added_by, c.name AS customer FROM jobs j"
            " JOIN customers c ON c.id = j.customer_id"
            " WHERE j.created >= ? ORDER BY j.created DESC LIMIT 300", (since,)) if ok else []
        return {"ok": ok, "jobs": jobs, "started": self._started_jobs(since)}

    def _started_jobs(self, since: float) -> list[dict]:
        lst, largs = config.list_sql("f", self._has_doclists())
        start = f"(f.ftype IN ('HMC', 'ECAM') OR f.ext = 'lnk' OR {lst})"
        # 1. programové súbory vytvorené v okne (created ako prvá podmienka – väčšinu riadkov odreže)
        rows = self._q(
            "SELECT f.id AS file_id, f.job_id, f.name AS file, f.ftype, f.ext, f.created, f.owner,"
            f" p.rel_path AS rel, {lst} AS lst FROM files f JOIN positions p ON p.id = f.position_id"
            f" WHERE f.created >= ? AND {start}", (*largs, since, *largs))
        first: dict[int, dict] = {}
        for r in rows:
            if r["job_id"] not in first or r["created"] < first[r["job_id"]]["created"]:
                first[r["job_id"]] = r
        if not first:
            return []
        # 2. zákazky, kde taký súbor vznikol už skôr = rozrobené, nie začaté (index files(job_id))
        ids = list(first)
        older = set()
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            older |= {r["job_id"] for r in self._q(
                f"SELECT DISTINCT f.job_id FROM files f WHERE f.job_id IN ({','.join('?' * len(part))})"
                f" AND f.created < ? AND {start}", (*part, since, *largs))}
        out = [r for jid, r in first.items() if jid not in older]
        if not out:
            return []
        out.sort(key=lambda r: -r["created"])
        out = out[:300]
        names = {r["id"]: r for r in self._q(
            "SELECT j.id, j.name, c.name AS customer FROM jobs j JOIN customers c ON c.id = j.customer_id"
            f" WHERE j.id IN ({','.join('?' * len(out))})", tuple(r["job_id"] for r in out))}
        res = []
        for r in out:
            j = names.get(r["job_id"])
            if not j:
                continue
            kind = "LNK" if r["ext"] == "lnk" else "LIST" if r["lst"] else r["ftype"]
            res.append({"id": r["job_id"], "name": j["name"], "customer": j["customer"],
                        "created": r["created"], "owner": r["owner"], "file_id": r["file_id"],
                        "file": r["file"], "rel": r["rel"], "kind": kind})
        return res

    def get_machines(self, job_id: int, rel: str = "") -> dict:
        """Štítky za úplnosťou pre vybraný priečinok zákazky (rel '' = celá zákazka):
        machines – stroje (stroje.py): hlavičky NC programov, mená a obsah CNC listov, aj ciele
                   odkazov .lnk na staré heslá – len v priečinku a jeho podpriečinkoch
        missing  – úplnosť priečinka (None pri celej zákazke): jeho súbory s podpriečinkami
                   + súbory priamo v nadradených priečinkoch (spoločný model / výkres v koreni)."""
        import stroje
        rel = rel or ""
        under = lambda r: not rel or r == rel or r.startswith(rel + "\\")   # noqa: E731
        sel = ("SELECT f.name, f.ext, f.path, f.size, f.modified, f.ftype, p.rel_path AS rel FROM files f"
               " JOIN positions p ON p.id = f.position_id"
               " WHERE f.job_id = ? AND f.ftype IN ('NC', 'XLS', 'PDF', 'DOC')")

        def split(rows):
            rows.sort(key=lambda r: -(r["modified"] or 0))   # najnovšie prvé (limity v stroje.py)
            return [r for r in rows if r["ftype"] == "NC"], [r for r in rows if r["ftype"] != "NC"]

        links, seen = [], set()
        for k in self._link_index():
            if (k["src"] != job_id or k["dst"] in (None, job_id) or not under(k["rel"])
                    or k["target"].lower() in seen):
                continue
            seen.add(k["target"].lower())
            t = k["target"].rstrip("\\")
            like = t.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "\\%"
            rows = self._q(sel + " AND (f.path = ? COLLATE NOCASE OR f.path LIKE ? ESCAPE '!')",
                           (k["dst"], t, like))
            if rows:
                links.append((t, *split(rows)))
        own = [r for r in self._q(sel, (job_id,)) if under(r["rel"])]
        return {"machines": stroje.job_machines(split(own), links),
                "missing": self._dir_missing(job_id, rel) if rel else None}

    def _dir_missing(self, job_id: int, rel: str) -> list[str]:
        """Úplnosť priečinka: súbory v ňom a v podpriečinkoch + priamo v nadradených priečinkoch
        (rovnaké pravidlo ako get_tree – CNC list nie je výkres)."""
        parts = rel.split("\\")
        above = {"\\".join(parts[:i]) for i in range(len(parts))}   # '', 'ON000', 'ON000\\00055'…
        lst, largs = config.list_sql("f", self._has_doclists())
        types, exts = set(), set()
        for r in self._q(f"SELECT p.rel_path AS rel, f.ftype, f.ext, {lst} AS lst FROM files f"
                         " JOIN positions p ON p.id = f.position_id WHERE f.job_id = ?"
                         " GROUP BY p.rel_path, f.ftype, f.ext, lst", (*largs, job_id)):
            if not (r["rel"] in above or r["rel"] == rel or r["rel"].startswith(rel + "\\")):
                continue
            if r["lst"]:
                types.add("LIST")
            if not (r["lst"] and r["ftype"] == "PDF"):
                types.add(r["ftype"])
            exts.add(r["ext"])
        return config.missing_parts(types, exts)

    def copy_text(self, text: str) -> dict:
        """Do schránky Windows (clipboard API prehliadača v okne nemusí byť povolené)."""
        try:
            import win32clipboard
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
            finally:
                win32clipboard.CloseClipboard()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": f"Kopírovanie zlyhalo: {e}"}

    def part_hits(self, q: str) -> list[dict]:
        """Diely pre menu pod poľom hľadania: názvy výkresov / modelov / NC programov (PDF, MODEL, NC) podľa časti názvu,
        bez prípony a bez písmena revízie na konci ('19604-06A' a '19604-06B' = diel '19604-06'). Jeden diel = jeden
        riadok: {diel, jobs: [job_id], zakaziek, zmena}. Najprv diely, ktorých názov začína hľadaným textom, potom novšie."""
        q = (q or "").strip()
        if len(q) < 4:
            return []
        rows = self._q("SELECT f.name, f.job_id, f.modified FROM files f WHERE f.ftype IN ('PDF', 'MODEL', 'NC')"
                       " AND f.name LIKE ? ESCAPE '!' LIMIT 5000", (f"%{_like_escape(q)}%",))
        diely: dict[str, dict] = {}
        for r in rows:
            zaklad = r["name"].rsplit(".", 1)[0] if "." in r["name"] else r["name"]
            diel = re.sub(r"(?<=\d)[A-Za-z]$", "", zaklad.strip())
            if not diel:
                continue
            d = diely.setdefault(diel.upper(), {"diel": diel, "jobs": {}, "zmena": 0})
            d["jobs"][r["job_id"]] = max(d["jobs"].get(r["job_id"], 0), r["modified"] or 0)
            d["zmena"] = max(d["zmena"], r["modified"] or 0)
        ql = q.lower()
        out = sorted(diely.values(), key=lambda d: (not d["diel"].lower().startswith(ql), -d["zmena"]))[:20]
        return [{"diel": d["diel"], "zakaziek": len(d["jobs"]), "zmena": d["zmena"],
                 "jobs": [j for j, _ in sorted(d["jobs"].items(), key=lambda kv: -kv[1])[:40]]} for d in out]

    def search(self, params: dict) -> dict:
        """Hľadanie + filtre.

        params: q (text, slová sa AND-ujú), owner ('' = všetci), types (zoznam kľúčov,
        prázdny/None = všetky), scope ('job' = výber v strome | 'all'),
        customer_id (vybraný zákazník), job_id, rel (priečinok v zákazke),
        lists (True = len CNC listy, config.list_sql).
        """
        q = (params.get("q") or "").strip()
        owner = params.get("owner") or ""
        types = params.get("types")
        scope = params.get("scope") or "job"
        cust_id = params.get("customer_id")
        job_id = params.get("job_id")
        rel = params.get("rel") or ""

        where: list[str] = []
        args: list = []
        if scope == "job":
            if not job_id and not cust_id:
                return {"rows": [], "total": 0, "limit": SEARCH_LIMIT}
            if not job_id:
                where.append("f.customer_id = ?")
                args.append(cust_id)
            else:
                where.append("f.job_id = ?")
                args.append(job_id)
            if job_id and rel:
                where.append("(p.rel_path = ? OR p.rel_path LIKE ? ESCAPE '!')")
                args += [rel, _like_escape(rel) + "\\%"]
        for term in q.split():
            where.append("f.name LIKE ? ESCAPE '!'")
            args.append(_term_to_like(term))
        if owner:
            where.append("f.owner = ?")
            args.append(owner)
        if types:
            where.append(f"f.ftype IN ({','.join('?' * len(types))})")
            args += list(types)
        if params.get("lists"):
            lst, largs = config.list_sql("f", self._has_doclists())
            where.append(lst)
            args += largs
        if params.get("odladene"):
            odl, oargs = config.ODLADENE.sql("p")
            where.append(odl)
            args += oargs

        base = (
            " FROM files f JOIN positions p ON p.id = f.position_id"
            " JOIN jobs j ON j.id = f.job_id JOIN customers c ON c.id = f.customer_id"
            + (" WHERE " + " AND ".join(where) if where else "")
        )
        total = self._q("SELECT COUNT(*) AS n" + base, args)
        rows = self._q(
            f"SELECT {self._file_cols()}, f.job_id, j.name AS job, c.name AS customer"
            + base + " ORDER BY f.modified DESC LIMIT ?",
            args + [SEARCH_LIMIT],
        )
        for r in rows:
            r["odl"] = config.ODLADENE.je_odladene(r.get("folder"))      # značka „odladený“ pri NC súboroch
        return {"rows": rows, "total": total[0]["n"] if total else 0, "limit": SEARCH_LIMIT}

    # --- podobné výkresy ----------------------------------------------------
    def _prints_index(self):
        """Index odtlačkov (odtlacky.ViewIndex, cesty) – v pamäti, znova sa načíta po výmene DB."""
        import odtlacky
        stamp = (self._copy.path(), odtlacky.VERSION)  # meno kópie sa mení s každou verziou DB
        with self._idx_lock:
            if self._idx and self._idx[0] == stamp:
                return self._idx[1], self._idx[2]
            rows = self._q("SELECT path, views FROM prints WHERE views IS NOT NULL AND version = ?",
                           (odtlacky.VERSION,))
            idx = odtlacky.ViewIndex([r["views"] for r in rows])
            paths = [r["path"] for r in rows]
            self._idx = (stamp, idx, paths)
            return idx, paths

    def similar(self, file_id: int, owner: str = "") -> dict:
        """Najpodobnejšie výkresy k PDF. Prvý riadok je hľadaný výkres (query=True).

        Vracia {'ok', 'rows' (s 'sim' 0..1), 'indexed' (počet výkresov s odtlačkom)} alebo {'ok': False, 'error'}.
        """
        import odtlacky
        if not self._copy.path():
            return {"ok": False, "error": "Databáza neexistuje."}
        me = self._q("SELECT path, ftype FROM files WHERE id = ?", (file_id,))
        if not me or me[0]["ftype"] != "PDF":
            return {"ok": False, "error": "Podobné výkresy sa hľadajú len k PDF."}
        path = me[0]["path"]
        try:
            pr = self._q("SELECT views, version FROM prints WHERE path = ?", (path,))
        except Exception:  # DB zo staršieho skenera – tabuľka prints chýba
            return {"ok": False, "error": "Databáza ešte nemá odtlačky výkresov – treba novší skener (lupa-sken.exe)."}
        if not pr or pr[0]["version"] != odtlacky.VERSION:
            return {"ok": False, "error": "Tento výkres ešte nemá odtlačok – skener ho spracuje "
                                          "pri niektorom z ďalších skenov."}
        if pr[0]["views"] is None:
            return {"ok": False, "error": "Z tohto PDF sa odtlačok nedá urobiť (prázdne alebo poškodené)."}
        try:
            idx, paths = self._prints_index()
        except Exception as e:  # napr. chýba numpy
            return {"ok": False, "error": f"Podobné výkresy nie sú k dispozícii: {e}"}
        # kandidátov viac, filter vlastníka sa uplatní až na riadkoch súborov
        k = SIMILAR_LIMIT * (5 if owner else 1) + 1
        scores, info = idx.search_ex(pr[0]["views"], k)   # info = dôvod zhody (stĺpec Podobnosť)
        order = scores.argsort()[::-1][:k]
        info = {paths[i]: d for i, d in info.items()}
        sim = {paths[i]: float(scores[i]) for i in order if scores[i] >= SIMILAR_MIN and paths[i] != path}
        sim[path] = 1.0
        rows = []
        keys = list(sim)
        for a in range(0, len(keys), 500):   # SQLite má limit počtu parametrov
            part = keys[a:a + 500]
            rows += self._q(
                f"SELECT {self._file_cols()}, f.job_id, j.name AS job, c.name AS customer"
                " FROM files f JOIN positions p ON p.id = f.position_id"
                " JOIN jobs j ON j.id = f.job_id JOIN customers c ON c.id = f.customer_id"
                f" WHERE f.path IN ({','.join('?' * len(part))})", part)
        for r in rows:
            r["sim"] = sim[r["path"]]
            r["sim_info"] = info.get(r["path"])
            r["query"] = r["id"] == file_id
        rows = [r for r in rows if r["query"] or not owner or r["owner"] == owner]
        rows.sort(key=lambda r: (not r["query"], -r["sim"]))
        return {"ok": True, "rows": rows[:SIMILAR_LIMIT + 1], "indexed": idx.n}

    # --- akcie -------------------------------------------------------------
    def _known_file(self, file_id: int) -> str | None:
        rows = self._q("SELECT path FROM files WHERE id = ?", (file_id,))
        return rows[0]["path"] if rows else None

    def get_thumb(self, file_id: int, size: str = "l") -> dict:
        """Náhľad súboru ako data URI (PNG) – z cache alebo novo vygenerovaný.

        size: 'l' = detail, 's' = galéria. Pri NC/txt vráti text.
        """
        rows = self._q("SELECT path, ftype, ext FROM files WHERE id = ?", (file_id,))
        if not rows:
            return {"ok": False, "error": "Súbor nie je v databáze."}
        f = rows[0]
        if f["ftype"] == "NC" or f["ext"] in thumbs.TEXT_EXTS:
            return thumbs.get_text(f["path"], 30 if size == "s" else thumbs.TEXT_MAX_LINES)
        r = thumbs.get_thumb(f["path"], f["ftype"], size)
        if r["ok"]:
            data = Path(r.pop("file")).read_bytes()
            r["src"] = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
        return r

    def open_file(self, file_id: int) -> dict:
        path = self._known_file(file_id)
        if not path:
            return {"ok": False, "error": "Súbor nie je v databáze."}
        if not os.path.exists(path):
            return {"ok": False, "error": f"Súbor už neexistuje:\n{path}"}
        try:
            os.startfile(path)
            return {"ok": True}
        except OSError as e:
            return {"ok": False, "error": str(e)}

    def get_tools(self, file_id: int) -> dict:
        """Nástroje NC programu pre detail súboru (nastroje.py). Posledný prečítaný súbor je v pamäti, čítanie beží
        na vlákne volania z UI. Veľké súbory (nad config.OBSAH_MAX_MB) sa nečítajú."""
        path = self._known_file(file_id)
        if not path:
            return {"ok": False, "error": "Súbor nie je v databáze."}
        try:
            st = os.stat(path)
            if st.st_size > config.OBSAH_MAX_MB * 1048576:
                return {"ok": False, "error": f"Súbor je príliš veľký na čítanie nástrojov (nad {config.OBSAH_MAX_MB} MB)."}
            key = (path, st.st_mtime_ns, st.st_size)
            cache = getattr(self, "_tools_cache", None)
            if cache is None or cache[0] != key:
                with open(path, "rb") as f:
                    cache = (key, nastroje.parsuj(obsah.dekoduj(f.read())))
                self._tools_cache = cache
        except OSError as e:
            return {"ok": False, "error": f"Súbor sa nedá prečítať: {e.strerror or e}"}
        return {"ok": True, **cache[1]}

    def open_in_editor(self, file_id: int, line: int | None = None) -> dict:
        """NC program v NC Editore (od verzie 2026.11.26-11 aj na riadku `line`). Bez NC Editora sa súbor otvorí
        predvoleným programom; `line` v odpovedi = kurzor sa nastaví na riadok."""
        path = self._known_file(file_id)
        if not path:
            return {"ok": False, "error": "Súbor nie je v databáze."}
        if not os.path.exists(path):
            return {"ok": False, "error": f"Súbor už neexistuje:\n{path}"}
        r = editor.otvor(path, line)
        if r["ok"]:
            return r
        res = self.open_file(file_id)
        return {**res, "fallback": True, "note": r["error"]}

    def compare_in_editor(self, ids: list, lines: list | None = None) -> dict:
        """Dva súbory (poradie = A vľavo, B vpravo) do porovnania v NC Editore. Rôzne prípony = upozornenie `warn`
        (porovnanie sa aj tak otvorí). lines = voliteľné riadky nálezov, kde sa kurzor nastaví."""
        ids = [int(i) for i in (ids or [])]
        if len(ids) != 2 or ids[0] == ids[1]:
            return {"ok": False, "error": "Vyber dva rôzne súbory."}
        paths = [self._known_file(i) for i in ids]
        for p in paths:
            if not p or not os.path.exists(p):
                return {"ok": False, "error": f"Súbor neexistuje alebo nie je v databáze:\n{p or '?'}"}
        if os.path.normcase(paths[0]) == os.path.normcase(paths[1]):
            return {"ok": False, "error": "Vyber dva rôzne súbory."}
        ln = list(lines or [None, None]) + [None, None]
        r = editor.otvor_porovnanie(paths[0], paths[1], ln[0], ln[1])
        if r.get("ok"):
            e1, e2 = (os.path.splitext(p)[1].lower() for p in paths)
            if e1 != e2:
                r["warn"] = (f"Pozor: porovnávaš rôzne typy programov ({e1 or '?'} a {e2 or '?'}) – porovnanie rôznych "
                             "riadení zvyčajne nedáva zmysel.")
        return r

    def compare_with_debugged(self, file_id: int) -> dict:
        """NC program ↔ odladená verzia: v tej istej zákazke hľadá program s rovnakým menom (inak rovnakým menom bez
        prípony) v priečinku odlad*. Jediný nález = porovnanie v NC Editore (A = tento, B = odladený); viac nálezov =
        `vyber` (UI sa opýta a zavolá compare_in_editor)."""
        r = self._q("SELECT f.id, f.name, f.job_id, f.ftype, p.rel_path AS folder FROM files f"
                    " JOIN positions p ON p.id = f.position_id WHERE f.id = ?", (int(file_id),))
        if not r or r[0]["ftype"] != "NC":
            return {"ok": False, "error": "Porovnanie s odladenou verziou je len pre NC programy."}
        f = r[0]
        if config.ODLADENE.je_odladene(f["folder"]):
            return {"ok": False, "error": "Tento program je už v odladenom priečinku."}
        odl, oargs = config.ODLADENE.sql("p")
        kand = self._q("SELECT f.id, f.name, p.rel_path AS folder FROM files f JOIN positions p ON p.id = f.position_id"
                       f" WHERE f.job_id = ? AND f.ftype = 'NC' AND f.id <> ? AND {odl} ORDER BY f.modified DESC",
                       [f["job_id"], f["id"], *oargs])
        nazov, stem = f["name"].casefold(), Path(f["name"]).stem.casefold()
        zhody = ([k for k in kand if k["name"].casefold() == nazov]
                 or [k for k in kand if Path(k["name"]).stem.casefold() == stem])
        if not zhody:
            return {"ok": False, "error": "V zákazke sa nenašiel odladený program s rovnakým menom (priečinok odladené alebo Zo stroja)."}
        if len(zhody) > 1:
            return {"ok": True, "vyber": [{"id": k["id"], "name": k["name"], "folder": k["folder"]} for k in zhody]}
        res = self.compare_in_editor([f["id"], zhody[0]["id"]])
        return {**res, "b": zhody[0]["name"], "folder": zhody[0]["folder"]}

    def open_folder(self, file_id: int | None = None, folder: str | None = None) -> dict:
        """Otvorí Prieskumník – pri súbore ho v priečinku označí."""
        if file_id is not None:
            path = self._known_file(file_id)
            if not path or not os.path.exists(path):
                return {"ok": False, "error": "Súbor neexistuje."}
            subprocess.Popen(["explorer", "/select,", path])
            return {"ok": True}
        if folder:
            known = self._q(
                "SELECT 1 FROM positions WHERE path = ? UNION SELECT 1 FROM jobs WHERE path = ?"
                " UNION SELECT 1 FROM customers WHERE path = ?",
                (folder, folder, folder),
            )
            if not known or not os.path.isdir(folder):
                return {"ok": False, "error": "Priečinok neexistuje."}
            os.startfile(folder)
            return {"ok": True}
        return {"ok": False, "error": "Nič na otvorenie."}

    def _tc_exe(self) -> str | None:
        return config.najdi_tc()

    def tc_dostupny(self) -> bool:
        return self._tc_exe() is not None

    def tree_dblclick(self) -> str:
        """Nastavenie dvojkliku v strome: tc | prieskumnik | nic."""
        v = config._ini.get("tree_dblclick", "tc").strip().lower()
        return v if v in ("tc", "prieskumnik", "nic") else "tc"

    def open_in_tc(self, file_id: int | None = None, folder: str | None = None) -> dict:
        """Otvorí priečinok v Total Commanderi v novej záložke (/O = bežiaci TC, /T = nová záložka).
        Pri súbore dá TC kurzor na súbor. Panel: lupa.ini tc_panel = aktivny | lavy | pravy."""
        exe = self._tc_exe()
        if not exe:
            return {"ok": False, "error": "Total Commander sa nenašiel (cestu nastav v Nastaveniach)."}
        if file_id is not None:
            path = self._known_file(file_id)
            if not path or not os.path.exists(path):
                return {"ok": False, "error": "Súbor neexistuje."}
        elif folder:
            known = self._q(
                "SELECT 1 FROM positions WHERE path = ? UNION SELECT 1 FROM jobs WHERE path = ?"
                " UNION SELECT 1 FROM customers WHERE path = ?",
                (folder, folder, folder),
            )
            if not known or not os.path.isdir(folder):
                return {"ok": False, "error": "Priečinok neexistuje."}
            path = folder
        else:
            return {"ok": False, "error": "Nič na otvorenie."}
        volba = {"lavy": "/L=", "pravy": "/R="}.get(config._ini.get("tc_panel", "aktivny").strip().lower())
        # TC chce /L="cesta" (úvodzovky okolo hodnoty); bez voľby panela /S = aktívny panel
        cmd = f'"{exe}" /O /T ' + (f'{volba}"{path}"' if volba else f'/S "{path}"')
        try:
            subprocess.Popen(cmd, cwd=os.path.dirname(exe))
        except OSError as e:
            return {"ok": False, "error": f"Total Commander sa nepodarilo spustiť: {e}"}
        return {"ok": True}


WEB_STORAGE = config.LOCAL_DIR / "webview"


def _obsah_vyber(p: dict) -> tuple[str, list]:
    """FROM + WHERE pre hľadanie v obsahu: skupiny (prípony), zákazník / zákazka, obdobie, vlastník.
    Veľkostný limit sa pridáva zvlášť (preskočené súbory sa len počítajú)."""
    zname = {k: ex for k, _, ex in config.OBSAH_SKUPINY}
    exts = sorted({e for k in (p.get("groups") or []) for e in zname.get(k, [])})
    where, args = [f"f.ext IN ({','.join('?' * len(exts))})" if exts else "0"], list(exts)
    if p.get("job_id"):
        where.append("f.job_id = ?")
        args.append(int(p["job_id"]))
    elif p.get("customer_id"):
        where.append("f.customer_id = ?")
        args.append(int(p["customer_id"]))
    elif (p.get("scope_text") or "").strip():
        for slovo in p["scope_text"].split():
            where.append("(c.name LIKE ? ESCAPE '!' OR j.name LIKE ? ESCAPE '!')")
            args += [f"%{_like_escape(slovo)}%"] * 2
    try:
        dni = float(p.get("days") or 0)
    except (TypeError, ValueError):
        dni = 0
    if dni > 0:
        where.append("f.modified >= ?")
        args.append(time.time() - dni * 86400)
    if p.get("owner"):
        where.append("f.owner = ?")
        args.append(p["owner"])
    if p.get("odladene"):                                  # len programy v priečinku odlad* (odladene.py)
        odl, oargs = config.ODLADENE.sql("p")
        where.append(odl)
        args += oargs
    base = (" FROM files f JOIN positions p ON p.id = f.position_id JOIN jobs j ON j.id = f.job_id"
            " JOIN customers c ON c.id = f.customer_id WHERE " + " AND ".join(where))
    return base, args


class ObsahApi:
    """API okna „Hľadať v obsahu programov“ (ui/obsah.html). Dáta berie z hlavného Api (lokálna kópia DB)."""

    def __init__(self, main: "Api", ctx: dict):
        self._main, self._ctx = main, ctx or {}
        self._run = None
        self._window = None

    def get_init(self) -> dict:
        return {"groups": [{"key": k, "label": lab, "exts": ex} for k, lab, ex in config.OBSAH_SKUPINY],
                "ctx": self._ctx, "max_mb": config.OBSAH_MAX_MB, "max_hits": config.OBSAH_MAX_NALEZOV,
                "per_file": config.OBSAH_NA_SUBOR, "confirm_mb": config.OBSAH_POTVRDIT_MB,
                "confirm_files": config.OBSAH_POTVRDIT_SUBOROV,
                "owner": (self._main.whoami() or {}).get("owner", "")}

    def set_context(self, ctx: dict) -> dict:
        """Hlavné okno poslalo nový výber (okno hľadania je už otvorené)."""
        self._ctx = ctx or {}
        return self._ctx

    def suggest(self, q: str) -> list[dict]:
        """Návrhy pod poľom Zákazník / zákazka: zákazníci a zákazky podľa časti názvu."""
        q = (q or "").strip()
        if len(q) < 2:
            return []
        like = f"%{_like_escape(q)}%"
        out = [{"label": r["name"], "customer_id": r["id"], "job_id": None, "kind": "zákazník"} for r in
               self._main._q("SELECT id, name FROM customers WHERE name LIKE ? ESCAPE '!' ORDER BY name LIMIT 6",
                             (like,))]
        out += [{"label": f'{r["customer"]} \\ {r["name"]}', "customer_id": r["customer_id"], "job_id": r["id"],
                 "kind": "zákazka"} for r in self._main._q(
            "SELECT j.id, j.name, j.customer_id, c.name AS customer FROM jobs j JOIN customers c ON c.id = j.customer_id"
            " WHERE j.name LIKE ? ESCAPE '!' ORDER BY j.last_change DESC LIMIT 8", (like,))]
        return out

    def estimate(self, params: dict) -> dict:
        """Koľko súborov a MB sa bude čítať (a koľko sa preskočí pre veľkosť) – pred štartom."""
        base, args = _obsah_vyber(params or {})
        lim = config.OBSAH_MAX_MB * 1048576
        r = self._main._q("SELECT COUNT(*) AS n, COALESCE(SUM(f.size), 0) AS b" + base + " AND f.size <= ?",
                          args + [lim])
        big = self._main._q("SELECT COUNT(*) AS n" + base + " AND f.size > ?", args + [lim])
        n, b = (r[0]["n"], r[0]["b"]) if r else (0, 0)
        mb = round(b / 1048576, 1)
        return {"files": n, "mb": mb, "skipped": big[0]["n"] if big else 0,
                "confirm": mb > config.OBSAH_POTVRDIT_MB or n > config.OBSAH_POTVRDIT_SUBOROV}

    def start(self, params: dict) -> dict:
        p = params or {}
        text = (p.get("q") or "").strip()
        if not text:
            return {"ok": False, "error": "Zadaj hľadaný text."}
        try:
            rx = obsah.preloz_dopyt(text, bool(p.get("regex")), bool(p.get("case")))
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        base, args = _obsah_vyber(p)
        subory = self._main._q(
            "SELECT f.id, f.name, f.path, f.size, f.job_id, j.name AS job, c.name AS customer, p.rel_path AS folder"
            + base + " AND f.size <= ? ORDER BY f.modified DESC", args + [config.OBSAH_MAX_MB * 1048576])
        if self._run is not None:
            self._run.stop()
        self._run = obsah.Hladanie(subory, rx, max_nalezov=config.OBSAH_MAX_NALEZOV, na_subor=config.OBSAH_NA_SUBOR,
                                   vlakna=config.OBSAH_VLAKNA)
        self._run.start()
        return {"ok": True, "total": len(subory)}

    def poll(self, since: int = 0) -> dict:
        if self._run is None:
            return {"hits": [], "next": 0, "done": True, "total": 0, "scanned": 0, "errors": 0, "stopped": False,
                    "limit": False, "files_with_hits": 0, "seconds": 0}
        return self._run.stav(int(since or 0))

    def stop(self):
        if self._run is not None:
            self._run.stop()

    def context(self, file_id: int, line: int, around: int = 5) -> dict:
        """Riadky okolo nálezu (panel pod zoznamom). Posledný prečítaný súbor sa drží v pamäti – pohyb medzi nálezmi
        v tom istom súbore je hneď. Chyba čítania = {'ok': False, 'error'}, hľadanie to nezastaví."""
        path = self._main._known_file(int(file_id))
        if not path:
            return {"ok": False, "error": "Súbor nie je v databáze."}
        try:
            st = os.stat(path)
            key = (path, st.st_mtime_ns, st.st_size)
            if getattr(self, "_ctx_cache", (None, None))[0] != key:
                with open(path, "rb") as f:
                    self._ctx_cache = (key, obsah.dekoduj(f.read()))
        except OSError as e:
            return {"ok": False, "error": f"Súbor sa nedá prečítať: {e.strerror or e}"}
        return {"ok": True, "path": path, **obsah.kontext(self._ctx_cache[1], int(line), max(0, min(int(around), 30)))}

    def open_file(self, file_id: int) -> dict:
        return self._main.open_file(file_id)

    def open_in_editor(self, file_id: int, line: int | None = None) -> dict:
        return self._main.open_in_editor(file_id, line)

    def compare_in_editor(self, ids: list, lines: list | None = None) -> dict:
        return self._main.compare_in_editor(ids, lines)

    def preview(self, file_id: int, line: int | None = None) -> dict:
        """Rýchly náhľad programu (medzerník) na nájdenom riadku."""
        return self._main.get_text_preview(file_id, line)

    def open_folder(self, file_id: int) -> dict:
        return self._main.open_folder(file_id=file_id)

    def open_in_tc(self, file_id: int) -> dict:
        return self._main.open_in_tc(file_id=file_id)

    def tc_dostupny(self) -> bool:
        return self._main.tc_dostupny()

    def show_in_tree(self, file_id: int) -> dict:
        """Ukáže súbor v strome hlavného okna Lupy (a vyvolá ho do popredia)."""
        r = self._main._q("SELECT f.id, f.job_id, p.rel_path AS folder FROM files f JOIN positions p"
                          " ON p.id = f.position_id WHERE f.id = ?", (int(file_id),))
        win = getattr(self._main, "_window", None)
        if not r or win is None:
            return {"ok": False, "error": "Súbor sa v Lupe nedá ukázať."}
        try:
            win.restore()
            win.show()
            win.evaluate_js("revealFile(%s, false)" % json.dumps(
                {"id": r[0]["id"], "job_id": r[0]["job_id"], "folder": r[0]["folder"], "target": None}))
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    def copy_text(self, text: str) -> dict:
        return self._main.copy_text(text)

    def close(self):
        self.stop()
        if self._window:
            self._window.destroy()


def create_obsah_window(main: "Api", ctx: dict):
    """Samostatné okno hľadania v obsahu programov (pamätá si polohu)."""
    oapi = ObsahApi(main, ctx)
    win = webview.create_window(
        f"Lupa {config.VERSION} – Hľadať v obsahu programov", str(UI_DIR / "obsah.html"), js_api=oapi,
        width=1180, height=760, min_size=(820, 520), background_color="#eef1f5", hidden=True)
    oapi._window = win
    win._obsah_api = oapi
    win.events.closed += oapi.stop
    parent = getattr(main, "_window", None)
    winstate.attach(win, "obsah", center_on=parent)
    winstate.show_centered(win, "obsah", parent)   # poloha: stred hlavného okna Lupy
    return win


def _new_app_version() -> str | None:
    """Verzia Lupy v L:\\_Nastroje\\lupa\\app, ak je iná ako spustená (len pri spustení cez spúšťač –
    beží kópia v %LOCALAPPDATA%, vedľa nej je jej version.txt). Inak None."""
    if not (getattr(sys, "frozen", False) and os.environ.get("LUPA_HOME")):
        return None
    try:
        mine = (Path(sys.executable).parent / "version.txt").read_text(encoding="utf-8-sig").strip()
        src = (Path(os.environ["LUPA_HOME"]) / "app" / "version.txt").read_text(encoding="utf-8-sig").strip()
    except OSError:  # L:\ nedostupný – nič nehlásiť
        return None
    return src if src and src != mine else None


class SettingsApi:
    """API okna Nastavenia (ui/nastavenia.html) – lupa.ini cez nastavenia.py.
    from_tray = otvorené z ikony skenu (Lupa.exe --nastavenia) – smie meniť vždy."""

    def __init__(self, from_tray: bool):
        self._from_tray = from_tray
        self._window = None

    def get(self) -> dict:
        import nastavenia
        d = nastavenia.read(config.INI_PATH, self._from_tray)
        d["version"] = config.VERSION
        d["from_tray"] = self._from_tray
        return d

    def save(self, values: dict, rules: dict) -> dict:
        import nastavenia
        return nastavenia.save(config.INI_PATH, values or {}, rules or {}, self._from_tray)

    def vyber_exe(self) -> dict:
        """Dialóg Otvoriť pre cestu k programu (Total Commander)."""
        if not self._window:
            return {"ok": False, "error": "Okno nie je dostupné."}
        try:
            vyber = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=False,
                                                    file_types=("Program (*.exe)", "Všetky súbory (*.*)"))
        except Exception as e:  # noqa: BLE001 – dialóg nesmie zhodiť okno
            return {"ok": False, "error": str(e)}
        if not vyber:
            return {"ok": False, "cancel": True}
        return {"ok": True, "path": vyber if isinstance(vyber, str) else vyber[0]}

    def open_ini(self) -> dict:
        """Otvorí lupa.ini v predvolenom editore (pokročilé nastavenia, komentáre)."""
        try:
            os.startfile(config.INI_PATH)
            return {"ok": True}
        except OSError as e:
            return {"ok": False, "error": str(e)}

    def close(self):
        if self._window:
            self._window.destroy()


def create_settings_window(from_tray: bool, parent=None):
    """Okno Nastavenia (samostatné, pamätá si veľkosť). S `parent` (hlavné okno Lupy) sa otvorí vycentrované
    v jeho strede; bez neho (štart z ikony skenu, hlavné okno neexistuje) na naposledy použitom mieste."""
    sapi = SettingsApi(from_tray)
    win = webview.create_window(
        f"Lupa {config.VERSION} – Nastavenia", str(UI_DIR / "nastavenia.html"), js_api=sapi,
        width=860, height=820, min_size=(640, 480), background_color="#eef1f5",
        hidden=parent is not None)   # druhé okno za behu: before_show prebehne skôr, než sa dá napojiť
    sapi._window = win
    winstate.attach(win, "nastavenia", center_on=parent)
    if parent is not None:
        winstate.show_centered(win, "nastavenia", parent)   # poloha: stred hlavného okna Lupy
    return win


def clear_web_cache(storage: Path = WEB_STORAGE):
    """Zmaže HTTP cache WebView2 (nie localStorage s nastaveniami).

    pywebview servíruje UI vždy z rovnakej adresy (127.0.0.1:42001), takže po aktualizácii
    by WebView2 mohol použiť starý app.js / style.css z cache.
    """
    for sub in ("Cache", "Code Cache", "GPUCache"):
        for base in storage.glob("EBWebView/*/"):
            shutil.rmtree(base / sub, ignore_errors=True)


def start_hladat(argv: list[str]) -> str:
    """Text za `--hladat` (do ďalšieho `--parametra`; viac slov bez úvodzoviek sa spojí), inak ''."""
    if "--hladat" not in argv:
        return ""
    slova = []
    for a in argv[argv.index("--hladat") + 1:]:
        if a.startswith("--"):
            break
        slova.append(a)
    return " ".join(slova).strip()


def _volny_port(preferovany: int = 42001) -> int:
    """Port pre UI server pywebview. Pri private_mode=False je pevný (42001), aby sa pamätal localStorage;
    ak ho už drží iná Lupa (alebo okno Nastavenia), druhá by ostala bez servera – UI bez CSS a skriptov."""
    import socket
    for port in (preferovany, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    return preferovany


_MUTEX = None


def _uz_bezi() -> bool:
    """True, ak už beží iná Lupa (hlavné okno); vtedy jej okno vyvolá do popredia."""
    global _MUTEX
    if os.name != "nt":
        return False
    import ctypes
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    k32.CreateMutexW.restype = ctypes.c_void_p
    _MUTEX = k32.CreateMutexW(None, False, "Local\\NC_Lupa_hlavne_okno")
    if k32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
        return False
    najdene = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(hwnd, buf, 256)
        t = buf.value
        if re.match(r"^Lupa \d", t) and "Nastavenia" not in t and u32.IsWindowVisible(hwnd):
            najdene.append(hwnd)
        return True

    u32.EnumWindows(cb, 0)
    for hwnd in najdene:
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.SetForegroundWindow(hwnd)
    return True


def main():
    if "--nastavenia" in sys.argv:   # z ikony skenu: len okno Nastavenia
        clear_web_cache()
        create_settings_window(from_tray=True)
        webview.start(debug="--debug" in sys.argv, private_mode=False, storage_path=str(WEB_STORAGE),
                      http_port=_volny_port())
        return
    # Druhý štart nepustíme (rovnaké dáta, port aj cache) – len vyvoláme okno bežiacej Lupy.
    # Výnimka: --hladat potrebuje nové okno (bežiaca Lupa parameter nedostane).
    if _uz_bezi() and not start_hladat(sys.argv):
        return
    clear_web_cache()
    api = Api(config.DB_PATH)
    window = webview.create_window(
        f"Lupa {config.VERSION}",
        str(UI_DIR / "index.html"),
        js_api=api,
        width=1440,
        height=900,
        min_size=(900, 560),
        background_color="#eef1f5",
    )
    winstate.attach(window, "main")
    api._window = window
    window.events.closed += api._zavri_dcerske_okna      # zavretie hlavného okna zavrie aj hľadanie v obsahu a nastavenia
    # private_mode=False, aby sa pamätali nastavenia UI (šírky panelov) medzi spusteniami
    webview.start(
        debug="--debug" in sys.argv,
        private_mode=False,
        storage_path=str(WEB_STORAGE),
        http_port=_volny_port(),
    )


if __name__ == "__main__":
    main()
