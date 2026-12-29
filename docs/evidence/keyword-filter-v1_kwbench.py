# keyword-filter-v1 benchmark — FuriPhone FLX1 (aarch64) vs host
# Mirrors the shipped path: nip51.mute_state_match word rung (lowercase
# substring pass, then normalize_text second pass), plus rejected-alternatives
# (regex word-boundary, pure-python Aho-Corasick) for the perf-budget section.
import json, os, random, re, sys, time, unicodedata
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from textnorm import normalize_text

rnd = random.Random(1337)

# ---- word lists -----------------------------------------------------------
LATIN_WORDS = [
    "spam", "scam", "giveaway", "crypto pump", "free money", "click here",
    "subscribe now", "dm for price", "fakefans01", "fakehub02", "xxx", "nude",
    "nudes", "fake tape03", "escort", "kinky", "bdsm", "orgy", "fakebadword04",
    "naughtyfake05", "rape", "rapist", "molest", "creepfake06", "negro", "fag",
    "retard", "spic", "kike", "coon", "shockfake07", "slut", "badfake08", "cunt",
]
AR_WORDS = ["مثابر", "خبيث", "استغلال", "احتيال", "فيكبادو", "مواقع",
            "تحرش", "قمار", "مخدرات", "نوشيفاك"]
def make_words(n):
    words = []
    i = 0
    while len(words) < n:
        base = LATIN_WORDS[i % len(LATIN_WORDS)]
        w = base if i < len(LATIN_WORDS) else f"{base}{i}"
        if w not in words:
            words.append(w)
        i += 1
    j = 0
    while len(words) < n + len(AR_WORDS):
        base = AR_WORDS[j % len(AR_WORDS)]
        w = base if j < len(AR_WORDS) else f"{base}{j}"
        if w not in words:
            words.append(w)
        j += 1
    return sorted(words)

# ---- corpus ---------------------------------------------------------------
EN_SNIPPETS = [
    "Just shipped a new release of the app after three weeks of work.",
    "The weather in Sarasota is perfect today, took the kids to the beach.",
    "Check out this article on systemd user services and lingering.",
    "class pass assessment — substring false positive probe for ass hell tit.",
    "Nostr relay operators should rate limit registration per NIP-13.",
    "Made sourdough again; the crumb finally opened up this time.",
    "buy!!! now spam probe with punctuation attached to catch token matchers.",
    "GTK4 libadwaita list rows finally scroll smoothly on mobile.",
]
AR_SNIPPETS = [
    "منشور عادي عن البرميات الحرة ومصدرها المفتوح.",
    "هذا منشور يحتوي على كلمة مُثابر مع التشكيل لاختبار التطبيع.",
    "المثابر على العمل مفتاح النجاح — صيغة ال التعريف.",
    "وبالمثابر تصل إلى الهدف — سلسلة بادئات موصولة.",
    "منشور عن الاحتيال المالي وكيفية تجنبه.",
    "يكتب المستخدم عن لينكس وهندسة البرمجيات هذا الأسبوع.",
]
def make_events(n):
    evs = []
    for i in range(n):
        if i % 4 == 0:
            body = " ".join(rnd.choice(AR_SNIPPETS) for _ in range(2))
        else:
            body = " ".join(rnd.choice(EN_SNIPPETS) for _ in range(3))
        evs.append({"id": f"{i:064x}", "pubkey": "a" * 64, "kind": 1,
                    "content": body[:600], "tags": []})
    return evs

# ---- shipped path (mirrors mute_state_match word rung) --------------------
def shipped_match(words, ev):
    content = (ev.get("content") or "").lower()
    for word in words:
        if word and word in content:
            return word
    norm_content = normalize_text(ev.get("content") or "")
    for word in words:                      # production re-normalizes words
        nword = normalize_text(word)        # per event — measured as-is
        if nword and nword in norm_content:
            return word
    return None

def shipped_match_prewarm(words, ev, norm_words):
    content = (ev.get("content") or "").lower()
    for word in words:
        if word and word in content:
            return word
    norm_content = normalize_text(ev.get("content") or "")
    for word, nword in norm_words:
        if nword and nword in norm_content:
            return word
    return None

# ---- rejected alternative: regex word-boundary ----------------------------
def regex_match(words, ev):
    pat = "|".join(re.escape(w) for w in words)
    return re.search(pat, ev.get("content") or "")

def regex_wb_match(words, ev):
    parts = []
    for w in words:
        if re.search(r"[\u0600-\u06ff]", w):
            parts.append(re.escape(w))               # Arabic: substring
        else:
            parts.append(r"(?<!\w)" + re.escape(w) + r"(?!\w)")
    return re.search("|".join(parts), ev.get("content") or "", re.IGNORECASE)

# ---- rejected alternative: pure-python Aho-Corasick -----------------------
class AC:
    def __init__(self, words):
        self.go, self.fail, self.out = [{}], [0], [set()]
        for w in words:
            s = 0
            for ch in w:
                nxt = self.go[s].get(ch)
                if nxt is None:
                    nxt = len(self.go)
                    self.go.append({}); self.fail.append(0); self.out.append(set())
                    self.go[s][ch] = nxt
                s = nxt
            self.out[s].add(w)
        from collections import deque
        q = deque()
        for ch, s in self.go[0].items():
            q.append(s)
        while q:
            r = q.popleft()
            for ch, s in self.go[r].items():
                q.append(s)
                f = self.fail[r]
                while f and ch not in self.go[f]:
                    f = self.fail[f]
                self.fail[s] = self.go[f].get(ch, 0) if f or ch in self.go[f] else 0
                self.out[s] |= self.out[self.fail[s]]
    def search(self, text):
        s = 0
        for ch in text:
            while s and ch not in self.go[s]:
                s = self.fail[s]
            s = self.go[s].get(ch, 0)
            if self.out[s]:
                return next(iter(self.out[s]))
        return None

def bench(fn, evs, reps=1):
    t0 = time.perf_counter()
    hits = 0
    for _ in range(reps):
        for ev in evs:
            if fn(ev):
                hits += 1
    return (time.perf_counter() - t0) / reps, hits

def main():
    evs = make_events(200)
    avg_len = sum(len(e["content"]) for e in evs) / len(evs)
    out = {"avg_content_len": round(avg_len, 1), "n_events": len(evs),
           "python": sys.version.split()[0], "results": {}}
    for n in (100, 500, 1500):
        words = make_words(n)
        norm_words = [(w, normalize_text(w)) for w in words]
        ac = AC(words)
        res = {}
        dt, h = bench(lambda e: shipped_match(words, e), evs, 3)
        res["shipped_per_event_ms"] = round(dt / len(evs) * 1000, 3)
        res["shipped_hits"] = h
        dt, h = bench(lambda e: shipped_match_prewarm(words, e, norm_words), evs, 3)
        res["shipped_prewarm_per_event_ms"] = round(dt / len(evs) * 1000, 3)
        dt, _ = bench(lambda e: regex_match(words, e), evs, 3)
        res["regex_alt_per_event_ms"] = round(dt / len(evs) * 1000, 3)
        dt, _ = bench(lambda e: regex_wb_match(words, e), evs, 3)
        res["regex_wb_per_event_ms"] = round(dt / len(evs) * 1000, 3)
        dt, _ = bench(lambda e: ac.search((e["content"] or "").lower()), evs, 3)
        res["aho_py_per_event_ms"] = round(dt / len(evs) * 1000, 3)
        out["results"][f"words_{n}"] = res
    # normalize_text alone
    t0 = time.perf_counter()
    for _ in range(3):
        for e in evs:
            normalize_text(e["content"])
    out["normalize_only_per_event_ms"] = round((time.perf_counter() - t0) / 3 / len(evs) * 1000, 3)
    # Arabic semantics vectors (shipped path)
    w = ["مثابر", "احتيال"]
    vecs = [
        ("هذا منشور يحتوي على كلمة مُثابر مع التشكيل", "مثابر", True),
        ("المثابر على العمل مفتاح النجاح", "مثابر", True),
        ("وبالمثابر تصل إلى الهدف", "مثابر", True),
        ("منشور عن الاحتيال المالي", "احتيال", True),
        ("class pass assessment for ass hell", "ass", True),   # documented FP
    ]
    out["vectors"] = [{"text": t[:40], "word": wv, "expect": exp,
                       "got": shipped_match(w + ["ass"], {"content": t}) is not None}
                      for t, wv, exp in vecs]
    print(json.dumps(out, indent=1, ensure_ascii=False))

main()
