"""Nocny skaner Weeb Radar: sprawdza WSZYSTKICH artystów z watch.json w darmowych API.

Wynik trafia do candidates/*.json. To tylko kandydaci: rutyna skanu (Sonnet) czyta je,
weryfikuje i dopiero wtedy zapisuje do bazy. Skrypt nic nie wie o bazie poza tym,
co jest już w opublikowanych events.json i music.json, więc pomija tylko to, co tam jest.

Źródła (wszystkie bez klucza):
  muzyka:   iTunes Search (sklep JP), MusicBrainz release-groups, VocaDB songs
  koncerty: Songkick (kalendarz artysty, adres z relacji MusicBrainz), VocaDB release events
  Japonia:  Songkick + VocaDB (JP i KR)

Uruchomienie: python3 tools/scan.py [--limit N] [--only music,concerts,japan]
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from synths import followed_terms, is_synth_entry, synth_only  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "candidates"
IDS = ROOT / "tools" / "ids.json"
UA_API = "WeebRadar/1.0 (https://github.com/Alexsydfq/weeb-radar)"
UA_WEB = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"

TODAY = dt.date.today()
MUSIC_FROM = TODAY - dt.timedelta(days=14)
MUSIC_TO = TODAY + dt.timedelta(days=30)
ASIA = {"JP", "KR"}  # zakładka „Japonia i Korea”
EUROPE = set(
    "AL AD AT BY BE BA BG HR CY CZ DK EE FI FR DE GR HU IS IE IT XK LV LI LT LU MT MD MC ME NL MK NO PL PT RO "
    "SM RS SK SI ES SE CH UA GB UK VA".split()
)
COUNTRY_CC = {
    "united kingdom": "UK", "uk": "UK", "england": "UK", "scotland": "UK", "wales": "UK", "germany": "DE",
    "france": "FR", "spain": "ES", "italy": "IT", "netherlands": "NL", "belgium": "BE", "poland": "PL",
    "czech republic": "CZ", "czechia": "CZ", "austria": "AT", "switzerland": "CH", "hungary": "HU",
    "sweden": "SE", "norway": "NO", "denmark": "DK", "finland": "FI", "ireland": "IE", "portugal": "PT",
    "slovakia": "SK", "slovenia": "SI", "croatia": "HR", "romania": "RO", "bulgaria": "BG", "greece": "GR",
    "lithuania": "LT", "latvia": "LV", "estonia": "EE", "luxembourg": "LU", "serbia": "RS", "japan": "JP",
    "south korea": "KR", "korea": "KR", "republic of korea": "KR", "korea, republic of": "KR",
    "ukraine": "UA", "iceland": "IS", "malta": "MT", "cyprus": "CY",
}
DROP_PAREN = re.compile(r"dowoln|japońsk|wokalist|^vo\.|^cv|festiwal|konwent", re.I)

# Limit czasu: workflow ma 75 min, więc po tylu sekundach wątki przestają brać kolejnych artystów
# i zapisują to, co już mają (wcześniej przekroczenie godziny kasowało cały przebieg bez wyniku).
BUDGET = int(__import__("os").environ.get("SCAN_BUDGET", "3000"))
STARTED = time.time()
skipped: dict[str, int] = {}
timing: dict[str, int] = {}

errors: list[str] = []
stats: dict[str, int] = {}
lock = threading.Lock()


def bump(key: str, n: int = 1) -> None:
    with lock:
        stats[key] = stats.get(key, 0) + n


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").casefold()
    return re.sub(r"[\s\-_.,'’!?*~☆★♡♪:/()\[\]「」『』【】]+", "", s)


def terms_for(entry: str) -> list[str]:
    """'柊マグネタイト (Hiiragi Magnetite)' -> ['柊マグネタイト', 'Hiiragi Magnetite']."""
    out: list[str] = []
    for part in entry.split(" / "):
        m = re.match(r"(.+?)\s*\((.+)\)\s*$", part.strip())
        base, paren = (m.group(1), m.group(2)) if m else (part.strip(), "")
        out.append(base.strip())
        if paren and "," not in paren and not DROP_PAREN.search(paren):
            out.append(paren.strip())
    seen, res = set(), []
    for t in out:
        if t and norm(t) not in seen and len(norm(t)) >= 2:
            seen.add(norm(t))
            res.append(t)
    return res


SPLIT = re.compile(r"\s*(?:&|,|、|×|\bx\b|\bfeat\.?|\bft\.?|\bwith\b|\band\b|\bvs\.?|/|\+)\s*", re.I)


def matches(name: str, terms: list[str]) -> bool:
    """Czy wśród wykonawców jest dokładnie ten artysta (nie „Cult of Luna” dla „*Luna”)."""
    names = {norm(x) for x in SPLIT.split(name or "") if x} | {norm(name)}
    return any(norm(t) and norm(t) in names for t in terms)


class Http:
    """Prosty klient z odstępem między zapytaniami do jednego hosta."""

    def __init__(self, gap: float, ua: str = UA_API):
        self.gap, self.ua, self.last = gap, ua, 0.0
        self.lock = threading.Lock()

    def get(self, url: str, js: bool = True, tries: int = 3):
        for attempt in range(tries):
            with self.lock:
                wait = self.last + self.gap - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            req = urllib.request.Request(url, headers={
                "User-Agent": self.ua, "Accept": "application/json" if js else "text/html", "Accept-Language": "en"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    body = r.read().decode("utf-8", "replace")
                    return json.loads(body) if js else body
            except urllib.error.HTTPError as e:
                if e.code in (429, 503) and attempt < tries - 1:
                    # MusicBrainz odpowiada 503, gdy idziemy za szybko: zwalniamy na stałe
                    # (do 3 s) zamiast czekać 10–20 s na każdym artyście.
                    with self.lock:
                        self.gap = min(self.gap * 1.5, 3.0)
                    time.sleep(3 * (attempt + 1))
                    continue
                if e.code in (404, 410):
                    return None
                raise
            except Exception:  # noqa: BLE001
                if attempt < tries - 1:
                    time.sleep(3)
                    continue
                raise
        return None


itunes = Http(3.1)
mb = Http(1.1)
vocadb = Http(0.4)
songkick = Http(1.0, UA_WEB)
eventernote = Http(1.5, UA_WEB)
q = urllib.parse.quote


def safe(label: str, fn, *a):
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001
        with lock:
            if len(errors) < 80:
                errors.append(f"{label}: {type(e).__name__} {str(e)[:120]}")
        bump("errors")
        return None


# ---------- muzyka ----------

def itunes_releases(entry: str, terms: list[str]) -> list[dict]:
    res = []
    for kind in ("album",):  # single są w sklepie jako „<tytuł> - Single”
        url = (f"https://itunes.apple.com/search?term={q(terms[0])}&entity={kind}&attribute=artistTerm"
               f"&country=JP&limit=50")
        data = itunes.get(url) or {}
        bump("itunes_calls")
        for r in data.get("results", []):
            d = (r.get("releaseDate") or "")[:10]
            if not d or not (MUSIC_FROM.isoformat() <= d <= MUSIC_TO.isoformat()):
                continue
            if not matches(r.get("artistName", ""), terms):
                continue
            title = r.get("collectionName") if kind == "album" else r.get("trackName")
            res.append({
                "watch": entry, "artist": r.get("artistName"), "title": title, "released": d,
                "kind": "singiel" if kind == "song" or "Single" in (title or "") else ("EP" if " - EP" in (title or "") else "album"),
                "url": r.get("collectionViewUrl") or r.get("trackViewUrl"), "source": "itunes",
            })
    return res


def mb_releases(entry: str, terms: list[str]) -> list[dict]:
    names = " OR ".join(f'artist:"{t}"' for t in terms[:2])
    query = f"({names}) AND firstreleasedate:[{MUSIC_FROM} TO {MUSIC_TO}]"
    data = mb.get(f"https://musicbrainz.org/ws/2/release-group?fmt=json&limit=25&query={q(query)}") or {}
    bump("mb_calls")
    res = []
    for rg in data.get("release-groups", []):
        credit = "".join(c.get("name", "") + c.get("joinphrase", "") for c in rg.get("artist-credit", []))
        d = rg.get("first-release-date") or ""
        if len(d) < 10 or not matches(credit, terms) or rg.get("score", 0) < 80:
            continue
        res.append({
            "watch": entry, "artist": credit, "title": rg.get("title"), "released": d,
            "kind": {"Single": "singiel", "EP": "EP"}.get(rg.get("primary-type"), "album"),
            "url": f"https://musicbrainz.org/release-group/{rg['id']}", "source": "musicbrainz",
        })
    return res


def vocadb_names(a: dict) -> list[str]:
    """Wszystkie zapisy nazwy (japoński, romaji, angielski), żeby filtr syntezatorów
    rozpoznał „なきそ feat. 初音ミク” jako obserwowanego NAKISO."""
    names = {a.get("name") or ""} | {n.get("value") or "" for n in a.get("names", [])}
    names |= {x.strip() for x in (a.get("additionalNames") or "").split(",")}
    return sorted(n for n in names if n)


def vocadb_id(entry: str, terms: list[str], ids: dict) -> int | None:
    rec = ids.setdefault(entry, {})
    if rec.get("vocadb") and "names" not in rec:
        data = vocadb.get(f"https://vocadb.net/api/artists/{rec['vocadb']}?fields=Names") or {}
        bump("vocadb_calls")
        rec["names"] = vocadb_names(data) if data.get("id") else []
    if "vocadb" in rec:
        return rec["vocadb"]
    found = None
    for t in terms[:2]:
        data = vocadb.get(f"https://vocadb.net/api/artists?query={q(t)}&maxResults=3&nameMatchMode=Exact"
                          f"&fields=Names") or {}
        bump("vocadb_calls")
        for a in data.get("items", []):
            # Głosy syntezatorów (Miku, Teto…) mają tysiące cudzych piosenek, więc je pomijamy.
            if a.get("artistType") in ("Producer", "CoverArtist", "Circle", "OtherGroup", "Band", "Utaite",
                                       "Vocalist", "Unknown", "OtherIndividual"):
                found = a["id"]
                rec["names"] = vocadb_names(a)
                break
        if found:
            break
    rec["vocadb"] = found
    return found


def vocadb_songs(entry: str, terms: list[str], ids: dict) -> list[dict]:
    aid = vocadb_id(entry, terms, ids)
    if not aid:
        return []
    url = (f"https://vocadb.net/api/songs?artistId[]={aid}&afterDate={MUSIC_FROM}&sort=PublishDate"
           f"&maxResults=20&fields=PVs&songTypes=Original,Remix,Cover,MusicPV&artistParticipationStatus=Everything")
    data = vocadb.get(url) or {}
    bump("vocadb_calls")
    res = []
    for s in data.get("items", []):
        d = (s.get("publishDate") or "")[:10]
        if not d or not (MUSIC_FROM.isoformat() <= d <= MUSIC_TO.isoformat()):
            continue
        pv = next((p.get("url") for p in s.get("pvs", []) if p.get("service") == "Youtube" and p.get("pvType") == "Original"), None)
        res.append({
            "watch": entry, "artist": s.get("artistString"), "title": s.get("defaultName") or s.get("name"),
            "released": d, "kind": "cover" if s.get("songType") == "Cover" else "singiel",
            "url": pv or f"https://vocadb.net/S/{s['id']}", "source": "vocadb",
        })
    return res


# ---------- koncerty ----------

def mb_songkick(entry: str, terms: list[str], ids: dict) -> str | None:
    rec = ids.setdefault(entry, {})
    if rec.get("lock"):  # ręcznie zablokowane złe dopasowanie
        return rec.get("songkick")
    # 30–39 dni (rozrzut po nazwie), żeby wszyscy artyści nie wygasali tej samej nocy
    keep = 30 + sum(map(ord, entry)) % 10
    if "songkick" in rec and rec.get("checked", "") >= (TODAY - dt.timedelta(days=keep)).isoformat():
        return rec["songkick"]
    sk = None
    mbid = rec.get("mbid")
    if not mbid:
        names = " OR ".join(f'artist:"{t}"' for t in terms[:2])
        data = mb.get(f"https://musicbrainz.org/ws/2/artist?fmt=json&limit=5&query={q(names)}") or {}
        bump("mb_calls")
        for a in data.get("artists", []):
            names = [a.get("name", "")] + [x.get("name", "") for x in a.get("aliases", [])]
            if a.get("score", 0) >= 90 and any(matches(n, terms) for n in names):
                mbid = a["id"]
                break
        rec["mbid"] = mbid
    if mbid:
        data = mb.get(f"https://musicbrainz.org/ws/2/artist/{mbid}?fmt=json&inc=url-rels") or {}
        bump("mb_calls")
        for rel in data.get("relations", []):
            u = (rel.get("url") or {}).get("resource", "")
            m = re.search(r"songkick\.com/artists/(\d+[^/?#]*)", u)
            if m:
                sk = m.group(1)
            if "bandsintown.com" in u:
                rec["bandsintown"] = u
    if not sk:
        sk = songkick_search(terms)
    rec["songkick"] = sk
    rec["checked"] = TODAY.isoformat()
    return sk


def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def songkick_search(terms: list[str]) -> str | None:
    """Songkick nie ma otwartego API, ale wyszukiwarka zwraca linki /artists/<id>-<slug>."""
    for t in terms[:2]:
        want = slug(t)
        if len(want) < 2:
            continue
        page = songkick.get(f"https://www.songkick.com/search?query={q(t)}&type=artists", js=False)
        bump("songkick_calls")
        for m in re.finditer(r'href="/artists/(\d+)-([^"/?]+)', page or ""):
            if m.group(2) == want:
                return f"{m.group(1)}-{m.group(2)}"
    return None


def cc_of(addr: dict) -> str:
    c = (addr or {}).get("addressCountry") or ""
    if isinstance(c, dict):
        c = c.get("name", "")
    c = c.strip()
    if len(c) == 2:
        return "UK" if c.upper() == "GB" else c.upper()
    return COUNTRY_CC.get(c.lower(), c[:20])


def songkick_events(entry: str, sk: str) -> list[dict]:
    page = songkick.get(f"https://www.songkick.com/artists/{sk}/calendar", js=False)
    bump("songkick_calls")
    if not page:
        return []
    res = []
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        for e in data if isinstance(data, list) else [data]:
            if "Event" not in str(e.get("@type")):
                continue
            d = (e.get("startDate") or "")[:10]
            if not d or d < TODAY.isoformat():
                continue
            loc = e.get("location") or {}
            if isinstance(loc, list):
                loc = loc[0] if loc else {}
            addr = loc.get("address") or {}
            cc = cc_of(addr)
            if cc not in EUROPE and cc not in ASIA:
                continue
            res.append({
                "watch": entry, "name": html.unescape(e.get("name", "")), "date": d,
                "dateEnd": (e.get("endDate") or "")[:10] or None, "city": addr.get("addressLocality"),
                "cc": cc, "venue": loc.get("name"), "url": (e.get("url") or "").split("?")[0], "source": "songkick",
            })
    return res


def eventernote_events(entry: str, terms: list[str]) -> list[dict]:
    page = eventernote.get(f"https://www.eventernote.com/events/search?keyword={q(terms[0])}", js=False)
    bump("eventernote_calls")
    if not page:
        return []
    res = []
    for block in re.split(r'<li class="clearfix">', page)[1:]:
        title = re.search(r"<h4><a href=\"(/events/\d+)\"[^>]*>([^<]+)", block)
        date = re.search(r"(\d{4}-\d{2}-\d{2})", block)
        if not title or not date or date.group(1) < TODAY.isoformat():
            continue
        place = re.search(r'<a href="/places/\d+"[^>]*>([^<]+)', block)
        res.append({
            "watch": entry, "name": html.unescape(title.group(2)), "date": date.group(1),
            "city": None, "cc": "JP", "venue": html.unescape(place.group(1)) if place else None,
            "url": "https://www.eventernote.com" + title.group(1), "source": "eventernote",
        })
    return res


def vocadb_events() -> list[dict]:
    url = (f"https://vocadb.net/api/releaseEvents?afterDate={TODAY}&beforeDate={TODAY + dt.timedelta(days=365)}"
           f"&sort=Date&maxResults=100&fields=Venue,WebLinks&category=Unspecified")
    res = []
    for cat in ("Concert", "Convention", "Club", "Festival"):
        data = vocadb.get(url.replace("Unspecified", cat)) or {}
        bump("vocadb_calls")
        for e in data.get("items", []):
            v = e.get("venue") or {}
            addr = v.get("address") or {}
            cc = (v.get("addressCountryCode") or "").upper()
            res.append({
                "watch": None, "name": e.get("name"), "date": (e.get("date") or "")[:10],
                "dateEnd": (e.get("endDate") or "")[:10] or None, "city": e.get("venueName") or v.get("name"),
                "cc": "UK" if cc == "GB" else cc, "category": cat,
                "url": next((w.get("url") for w in e.get("webLinks", [])), f"https://vocadb.net/E/{e['id']}"),
                "source": "vocadb",
            })
    return res


# ---------- porównanie z feedem ----------

def load_feed():
    ev = json.loads((ROOT / "events.json").read_text()).get("events", [])
    songs = json.loads((ROOT / "music.json").read_text()).get("songs", [])
    return ev, songs


def known_song(c: dict, songs: list[dict]) -> bool:
    """Czy kandydat już jest w music.json. Skan zapisuje tytuły po romanizacji („Shinka” zamiast
    „シンカ”), więc sam tytuł nie wystarcza: liczy się też ten sam link albo ten sam artysta i dzień."""
    if c.get("url") and any(c["url"] == s.get("url") for s in songs):
        return True
    t = norm(re.sub(r"\s*-\s*(Single|EP)$", "", c["title"] or ""))
    if any(t and (t in norm(s.get("title")) or norm(s.get("title")) in t) and
           (matches(s.get("artist", ""), [c["artist"] or ""]) or matches(c["artist"] or "", [s.get("artist", "")]))
           for s in songs):
        return True
    return False


def drop_known_songs(cands: list[dict], songs: list[dict]) -> list[dict]:
    """Odrzuca znane kawałki. Gdy tytuł się nie zgadza, ale artysta z listy wydał tego dnia
    tyle samo (albo więcej) kawałków, ile jest jego kandydatów z tego dnia, to są te same."""
    left = [c for c in cands if not known_song(c, songs)]
    groups: dict[tuple, list[dict]] = {}
    for c in left:
        groups.setdefault((c.get("watch") or c["artist"], c["released"]), []).append(c)
    out = []
    for (watch, day), group in groups.items():
        terms = terms_for(watch) + [group[0]["artist"] or ""]
        have = [s for s in songs if s.get("released") == day and
                (matches(s.get("artist", ""), terms) or any(matches(s.get("artist", ""), [x]) for x in terms))]
        # dwa sklepy potrafią podać ten sam kawałek pod dwiema nazwami — liczymy unikalne tytuły kandydatów
        if not have or len(have) < len({norm(g["title"])[:8] for g in group}):
            out.extend(group)
    return out


def load_reject() -> list[str]:
    """tools/reject.json: ręcznie odrzuceni kandydaci (fragment linku albo nazwy), żeby nie wracali co noc."""
    f = ROOT / "tools" / "reject.json"
    if not f.exists():
        return []
    return [norm(x) for x in json.loads(f.read_text()).get("items", []) if x]


def rejected(c: dict, rej: list[str]) -> bool:
    hay = norm(" ".join(str(c.get(k) or "") for k in ("url", "name", "title", "venue", "city")))
    return any(r and r in hay for r in rej)


ONLINE = re.compile(r"ニコニコ動画|niconico|youtube|オンライン|online|配信", re.I)


def event_dates(e: dict) -> tuple[str, str]:
    ds = [d for d in [e.get("dateStart"), e.get("dateEnd")] + [s.get("date") for s in e.get("stops", [])] if d]
    return (min(ds), max(ds)) if ds else ("", "")


def known_event(c: dict, events: list[dict]) -> bool:
    who = [c.get("watch") or "", c.get("name") or ""]
    terms = terms_for(who[0]) or [who[1]]
    for e in events:
        if c.get("url") and c["url"] in (e.get("url"), e.get("tickets")):
            return True
        # Artysta grający na festiwalu/konwencie siedzi w line-upie albo tytule imprezy.
        crowd = [e.get("artist", ""), e.get("title", "")] + list(e.get("lineup") or [])
        in_crowd = any(matches(x, terms) for x in crowd) or any(
            norm(t) and len(norm(t)) >= 4 and norm(t) in norm(" ".join(crowd)) for t in terms)
        if not (in_crowd or norm(e.get("artist", "")) in norm(who[1])):
            continue
        dates = {e.get("dateStart"), e.get("dateEnd")} | {s.get("date") for s in e.get("stops", [])}
        cities = {norm(s.get("city", "")) for s in e.get("stops", [])}
        if c["date"] in dates or (c.get("city") and norm(c["city"]) in cities):
            return True
        lo, hi = event_dates(e)
        if lo and lo <= c["date"] <= (hi or lo):
            return True
    return False


def dedupe(items: list[dict], key) -> list[dict]:
    seen, out = {}, []
    for it in items:
        k = key(it)
        if k in seen:
            src = seen[k]
            if it["source"] not in src["source"]:
                src["source"] += "+" + it["source"]
            continue
        seen[k] = it
        out.append(it)
    return out


def cap(items: list[dict], n: int = 5) -> list[dict]:
    """Najwyżej n najnowszych pozycji na artystę z jednego źródła (zalew 12 piosenek z jednego dnia nic nie daje)."""
    per: dict[str, int] = {}
    out = []
    for it in sorted(items, key=lambda m: m["released"], reverse=True):
        per[it["watch"]] = per.get(it["watch"], 0) + 1
        if per[it["watch"]] <= n:
            out.append(it)
    return out


def run_pool(label: str, entries: list[str], fn) -> list[dict]:
    """Każde źródło ma własny wątek, więc limity hostów nie blokują się nawzajem."""
    res: list[dict] = []

    def worker():
        t0 = time.time()
        for i, e in enumerate(entries):
            if time.time() - STARTED > BUDGET:
                with lock:
                    skipped[label] = len(entries) - i
                break
            r = safe(f"{label} {e}", fn, e, terms_for(e))
            if r:
                with lock:
                    res.extend(r)
        with lock:
            timing[label] = int(time.time() - t0)
        print(f"{label}: gotowe w {timing[label]} s", flush=True)
    t = threading.Thread(target=worker, name=label)
    t.start()
    return t, res


# Orkiestrowe serie z muzyką z gier i anime: nie ma ich na liście artystów,
# więc Songkick szuka ich osobno (sama wyszukiwarka, bez MusicBrainz).
ORCHESTRAL = [
    "NieR:Orchestra Concert", "NieR Orchestra", "Distant Worlds", "Final Symphony", "Video Games Live",
    "The Legend of Zelda: Symphony of the Goddesses", "Kingdom Hearts Orchestra", "Joe Hisaishi",
    "Studio Ghibli in Concert", "Anime Symphony", "Pokémon Symphonic Evolutions", "Monster Hunter Orchestra",
    "Genshin Impact Concert", "Dragon Quest Symphony", "Persona Concert", "Final Fantasy VII Rebirth Orchestra",
    "Undertale Concert", "Hiroyuki Sawano", "Yoko Shimomura", "Nobuo Uematsu", "Keiichi Okabe",
    "Game Music Festival", "Candlelight Anime",
    "Frieren: Beyond Journey's End / Frieren Film Concert", "Evan Call",
]


def orchestral_songkick(entry: str, terms: list[str], ids: dict) -> str | None:
    rec = ids.setdefault(entry, {})
    if rec.get("lock") or ("songkick" in rec and rec.get("checked", "") >= (TODAY - dt.timedelta(days=30)).isoformat()):
        return rec.get("songkick")
    rec["songkick"] = songkick_search(terms)
    rec["checked"] = TODAY.isoformat()
    return rec["songkick"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="music,concerts,japan")
    args = ap.parse_args()
    only = set(args.only.split(","))
    watch = json.loads((ROOT / "watch.json").read_text())
    artists = [a for a in watch["artists"] if "(CV:" not in a]
    if args.limit:
        artists = artists[: args.limit]
    # Syntezatory (Miku, Teto, 可不…) to instrumenty: premier szukamy tylko u obserwowanych twórców.
    # Pierwsza setka (najczęściej słuchani) zawsze na początku, reszta rotuje co dzień,
    # żeby przy limicie czasu pomijani byli co noc inni artyści.
    head, tail = artists[:100], artists[100:]
    if tail:
        k = TODAY.toordinal() * 37 % len(tail)
        artists = head + tail[k:] + tail[:k]
    music_artists = [a for a in artists if not is_synth_entry(a)]
    ids = json.loads(IDS.read_text()) if IDS.exists() else {}
    events, songs = load_feed()
    rej = load_reject()
    OUT.mkdir(exist_ok=True)
    started = time.time()

    threads = []
    if "music" in only:
        threads.append(("itunes",) + run_pool("itunes", music_artists, itunes_releases))
        threads.append(("mb_music",) + run_pool("mb", music_artists, mb_releases))
        threads.append(("vocadb",) + run_pool("vocadb", music_artists, lambda e, t: vocadb_songs(e, t, ids)))
    if "concerts" in only or "japan" in only:
        def sk_fn(e, t):
            if e in ORCHESTRAL:
                sk = orchestral_songkick(e, t, ids)
                return [dict(x, kind="symfoniczny") for x in songkick_events(e, sk)] if sk else []
            sk = mb_songkick(e, t, ids)
            return songkick_events(e, sk) if sk else []
        # MusicBrainz jest wspólny z muzyką, więc Songkick idzie po muzyce w tym samym limicie.
        threads.append(("songkick",) + run_pool("songkick", artists + ORCHESTRAL, sk_fn))
    for _, t, _ in threads:
        t.join()
    got = {name: res for name, _, res in threads}

    summary = {"generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "artists": len(artists), "seconds": int(time.time() - started)}

    if "music" in only:
        music = cap(got["itunes"]) + cap(got["mb_music"]) + cap(got["vocadb"])
        music = dedupe(music, lambda m: (norm(m["artist"])[:12], norm(re.sub(r"\s*-\s*(Single|EP)$", "", m["title"] or ""))))
        followed = followed_terms(watch["artists"], ids)
        music = [m for m in music if not synth_only(m, followed)]
        fresh = [m for m in drop_known_songs(music, songs) if not rejected(m, rej)]
        fresh.sort(key=lambda m: m["released"], reverse=True)
        write("music", fresh, f"Premiery {MUSIC_FROM}..{MUSIC_TO} artystów z watch.json, których nie ma w music.json")
        summary["music"] = {"found": len(music), "new": len(fresh)}
    if "concerts" in only or "japan" in only:
        sk = got.get("songkick", [])
        sk = dedupe(sk, lambda e: (norm(e["watch"]), e["date"], norm(e.get("city") or "")))
        eu = [e for e in sk if e["cc"] not in ASIA]
        jp = [e for e in sk if e["cc"] in ASIA] + got.get("eventernote", [])
        voc = safe("vocadb events", vocadb_events) or []
        voc_eu = [e for e in voc if e["cc"] in EUROPE]
        jp += [e for e in voc if e["cc"] in ASIA and e["category"] in ("Concert", "Festival")]  # bez klubów i targów doujin
        if "concerts" in only:
            fresh = [e for e in eu + voc_eu if not known_event(e, events) and not rejected(e, rej)]
            fresh.sort(key=lambda e: e["date"])
            write("concerts", fresh, "Koncerty w Europie (Songkick, VocaDB; kind=symfoniczny to orkiestrowe serie z gier/anime), których nie ma w events.json")
            summary["concerts"] = {"found": len(eu) + len(voc_eu), "new": len(fresh)}
        if "japan" in only:
            jp = dedupe(jp, lambda e: (norm(e["name"])[:30], e["date"]))
            fresh = [e for e in jp if not known_event(e, events) and not rejected(e, rej)
                     and not ONLINE.search(e.get("city") or "")]  # internetowe 投稿祭 to nie lajwy
            fresh.sort(key=lambda e: e["date"])
            write("japan", fresh, "Lajwy w Japonii i Korei (Songkick, VocaDB), których nie ma w events.json")
            summary["japan"] = {"found": len(jp), "new": len(fresh)}
    summary["calls"] = stats
    summary["timing"] = timing
    summary["skipped"] = skipped  # artyści pominięci przez limit czasu (na wątek)
    summary["errors"] = errors
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    IDS.write_text(json.dumps(ids, ensure_ascii=False, indent=1, sort_keys=True))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


def write(name: str, items: list[dict], about: str) -> None:
    doc = {"generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "about": about,
           "count": len(items), "items": items}
    (OUT / f"{name}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1))
    for it in items[:15]:
        print(name, "|", json.dumps(it, ensure_ascii=False)[:220])


if __name__ == "__main__":
    sys.exit(main())
