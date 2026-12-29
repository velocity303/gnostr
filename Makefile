# Dev task runner (curator-key-ops-v1 §7). The real build is Meson/Flatpak;
# this file only carries dev-side tasks that need network or generation steps
# CI must never run.

PYTHON ?= python3
UPSTREAM_URL := https://raw.githubusercontent.com/dsojevic/profanity-list/c27924319aa9bd6f917e3782b4f4b6604a50b652/en.json
UPSTREAM_JSON := build/upstream-en.json

.PHONY: wordlists
wordlists: ## regenerate data/wordlists from the pinned upstream (dev builds)
	@mkdir -p $(dir $(UPSTREAM_JSON))
	@test -f $(UPSTREAM_JSON) || curl -fsSL -o $(UPSTREAM_JSON) $(UPSTREAM_URL)
	$(PYTHON) scripts/build_wordlists.py --upstream $(UPSTREAM_JSON) --out data/wordlists

FP_CORPUS_DIR := scripts/fp-corpus
FREQ_BASE := https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018

.PHONY: fp-corpus
fp-corpus: ## fetch FP-probe frequency corpora (not committed — §7 word-free tree)
	@mkdir -p $(FP_CORPUS_DIR)
	curl -fsSL -o $(FP_CORPUS_DIR)/en.txt $(FREQ_BASE)/en/en_50k.txt
	curl -fsSL -o $(FP_CORPUS_DIR)/ar.txt $(FREQ_BASE)/ar/ar_50k.txt
