"""Buduje events.json i music.json dla apki Weeb Radar z dumpu bazy artifactu.

Użycie: python3 tools/build_feed.py <katalog_db> <katalog_klonu_weeb-radar>
<katalog_db> to out_dir z ArtifactData list (db/events/<id>.json, db/music/<id>.json)
oraz opcjonalnie ArtifactData get config/watch (db/config/watch.json) -> watch.json dla skanera.
Dopisuje też minione eventy do archive.json (archiwum dla „Byłem” w apce; nic z niego nie znika).
"""
import datetime
import glob
import json
import os
import sys
import urllib.parse

DB, OUT = sys.argv[1], sys.argv[2]
now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load(col, drop=("want", "hidden", "version")):
    out = []
    for f in sorted(glob.glob(f"{DB}/{col}/*.json")):
        d = json.load(open(f))
        if isinstance(d.get("data"), dict):
            d = d["data"]
        d = {k: v for k, v in d.items() if k not in drop}
        d["id"] = urllib.parse.unquote(os.path.basename(f)[:-5])  # dump spells a leading -/+ as %2D/%2B
        out.append(d)
    return out


# Awex chce od razu widzieć, na którym konwencie gra Vocafest: dopisek w tytule,
# gdy Vocafest jest w line-upie (tylko potwierdzony udział, nie „grali tu kiedyś”).
SHOUT = ("Vocafest",)


def shout(e):
    lineup = " ".join(e.get("lineup") or []).lower()
    head = f"{e.get('artist', '')} {e.get('title', '')}".lower()
    for name in SHOUT:
        if name.lower() in lineup and name.lower() not in head:
            e["title"] = f"{e['title']} · z {name}!" if e.get("title") else f"z {name}!"
    return e


evs = [shout(e) for e in load("events")]
assert len(evs) >= 10, "podejrzanie mało wydarzeń — nie publikuję"
assert all(e.get("id") and e.get("artist") for e in evs)
songs = sorted(load("music"), key=lambda s: s.get("released", ""), reverse=True)
# Syntezatory głosu (Miku, Teto, 可不…) to instrumenty: piosenka zostaje tylko wtedy, gdy jej twórca
# jest obserwowany (Awex, 2026-11-07). Lista i reguła: tools/synths.py w repo weeb-radar.
sys.path.insert(0, f"{OUT}/tools")
from synths import followed_terms, synth_only  # noqa: E402

_wpath = f"{DB}/config/watch.json" if os.path.exists(f"{DB}/config/watch.json") else f"{OUT}/watch.json"
_w = json.load(open(_wpath))
_w = _w["data"] if isinstance(_w.get("data"), dict) else _w
_ids = json.load(open(f"{OUT}/tools/ids.json")) if os.path.exists(f"{OUT}/tools/ids.json") else {}
_followed = followed_terms(_w.get("artists", []), _ids)
assert len(_followed) >= 50, "pusta lista obserwowanych — nie filtruję syntezatorów na ślepo"
_before = len(songs)
songs = [s for s in songs if not synth_only(s, _followed)]
synth_dropped = _before - len(songs)
assert all(s.get("id") and s.get("title") and s.get("artist") for s in songs)
json.dump({"updated": now, "events": evs}, open(f"{OUT}/events.json", "w"), ensure_ascii=False, indent=1)
json.dump({"updated": now, "songs": songs}, open(f"{OUT}/music.json", "w"), ensure_ascii=False, indent=1)
# Lista artystów dla nocnego skanera API (tools/scan.py w repo weeb-radar).
watch = f"{DB}/config/watch.json"
if os.path.exists(watch):
    w = json.load(open(watch))
    w = w.get("data", w) if isinstance(w.get("data"), dict) else w
    if len(w.get("artists", [])) >= 50:
        json.dump({k: w[k] for k in ("artists", "cons", "raves", "updatedAt") if k in w},
                  open(f"{OUT}/watch.json", "w"), ensure_ascii=False, indent=1)
# Archiwum minionych eventów (apka: „Byłem” wybierane z listy). Nic z niego nie znika,
# więc koncert zostaje do wyszukania, nawet gdy skan usunie go z bazy po 60 dniach.
today = datetime.date.today().isoformat()
ARCH_KEYS = ("artist", "title", "kind", "region", "tier", "dateStart", "dateEnd", "stops", "lineup", "url")


def ends(e):
    dates = [e.get("dateEnd") or "", e.get("dateStart") or ""] + [s.get("date") or "" for s in e.get("stops", [])]
    return max(dates)


arch_path = f"{OUT}/archive.json"
arch = {}
if os.path.exists(arch_path):
    arch = {e["id"]: shout(e) for e in json.load(open(arch_path)).get("events", []) if e.get("id")}
added = 0
for e in evs:
    if e.get("dateStart") and ends(e) < today and not (e.get("note") or "").startswith("ODWOŁANE"):
        added += e["id"] not in arch
        arch[e["id"]] = {"id": e["id"], **{k: e[k] for k in ARCH_KEYS if e.get(k) not in (None, "", [])}}
arch_list = sorted(arch.values(), key=lambda e: e.get("dateStart", ""), reverse=True)
json.dump({"updated": now, "events": arch_list}, open(arch_path, "w"), ensure_ascii=False, indent=1)
print(len(evs), "wydarzeń,", len(songs), "kawałków,", len(arch_list), f"w archiwum (+{added}),",
      synth_dropped, "pominiętych (sam syntezator, twórca nieobserwowany)")
