# FP-probe corpora (curator/CI data — not installed at runtime)

Word corpora used by `scripts/fp_probe.py` to detect accidental substring hits
(spec keyword-filter-v1 §3.4, §10).

| File | Words | Source |
| --- | --- | --- |
| `en.txt` | top 30k | hermitdave/FrequencyWords `en_50k` (MIT), derived from OpenSubtitles; counts stripped, lowercase alpha tokens >=2 chars, sorted unique |
| `ar.txt` | top 5k | hermitdave/FrequencyWords `ar_50k` (MIT), same derivation; Arabic-script tokens only |

Rebuild (only when refreshing the lists):

```sh
curl -sL -o en_50k.txt https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/en/en_50k.txt
curl -sL -o ar_50k.txt https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/ar/ar_50k.txt
awk '{print $1}' en_50k.txt | head -30000 | grep -E "^[a-z']{2,}$" | sort -u > en.txt
awk '{print $1}' ar_50k.txt | grep -P "^[\x{0600}-\x{06FF}]{2,}$" | head -5000 | sort -u > ar.txt
```

The bundled set (~34k words) is the deterministic CI corpus. The spec's
publication gate (>=100k words) is met on curator machines by adding
`/usr/share/dict/*` automatically (probe does this when present) and running
with `--strict-corpus`.
