# Chat models

The models `/setModel` offers, and what happens to the ones that leave.
The registry is `MODEL_SPECS` in `uniborg/llm_models.py`. The menu is kept
short on purpose: any other model still works as a custom model id.

## The menu

- **Gemini Helium**, `gemini-helium`, shortcut `.f`: Google's fast general
  model, and the best one a free API key can use. It is the bot's default model.
- **Gemini 4 Neon**, `gemini-4-neon`, shortcut `.g`: stronger, and needs a paid
  API key. Its default effort is high; the other models' is medium.
- **Gemini Flash Lite (Latest)**, shortcut `.fl`: Google's alias for its cheapest line.
- **GPT Sol** and **GPT Astra**: the newest of each family, named after it. See
  [codex_models.md](codex_models.md).
- **DeepSeek Flash (Latest)**, `deepseek-flash`, shortcut `.d`: DeepSeek serves its newest
  Flash under this id.
- **Mistral Large (Latest)**, `mistral-large-latest`.
- **Luna Reserve**, for users with Codex access.

Two models are registered but kept out of the menu (`hidden`): Gemini 4 Carbon,
and Gemini Flash (Latest), which image requests on Google's agent and the STT
bot still use.

## Free Gemini API keys

From [Google's pricing page](https://ai.google.dev/gemini-api/docs/pricing),
read on 2026-12-26: Helium, the Flash models and Flash Lite are free of charge
on a free key. Neon, Carbon and 3.1 Pro are not available there. On the free
tier Google uses the content to improve its products, and there is no Google
Search quota for the Gemini 3 and newer models. A paid key gets 5,000 searches
a month free, then pays $14 per 1,000.

Search is on by default in this bot. Nothing tells a free key from a paid one
in advance, so the bot sends the request with search. If Google refuses it, the
bot sends it again without search, and leaves search out for that key and model
for an hour (`GEMINI_SEARCH_DISABLED_DURATION`). A free key's refusal, tested on
2026-12-26, is a 429 that names no quota and takes about 0.1 s, so any 429 is
retried this way. If the second request fails too, its error is the one shown,
and nothing is remembered.

## Retired models

`RETIRED_MODELS` maps an id that left the registry to its replacement, and
saved settings load with the replacement. Moved on 2026-12-26:

- Gemini 2.5 Pro, 2.0 Flash and 4 Hydrogen to Helium. Google names Helium
  Hydrogen's successor.
- Gemini Flash (Latest) to Helium. Google still serves the alias, but its
  newest Flash is 3.8, which Google calls previous-generation.
- Gemini 2.5 Flash to Flash Lite (Latest), as Google itself now routes it.
- Gemini 3 Pro, which Google shut down, to Neon.
- DeepSeek Chat and Reasoner, whose ids DeepSeek retired, to DeepSeek Flash.
- Mistral Medium (deprecated), Magistral and Pixtral (both retired) to Mistral
  Large, the replacement Mistral names for Medium.

Gemini 3 Flash left the menu without a replacement, since Google still serves
it; a saved choice keeps working.

## Extra-high effort on Gemini

litellm 1.104.0 refuses `reasoning_effort="xhigh"` for Gemini, though Helium and
Neon take that level. `_reasoning_kwargs` in `llm_chat.py` sends Gemini's own
`thinkingConfig` for it instead.
