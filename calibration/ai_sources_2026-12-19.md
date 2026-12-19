# AI sources check, 19 December 2026

For the News page's AI tab (owner 2026-12-19). Why the tab needs its own sources: in the 17–18 December scan
the Nvidia and AI headlines scored well (Spiegel's Nvidia investigation 8, BBC's Lutnick hearing on Nvidia chip
exports 7, Anthropic's chip financing and GPT-6.3 at 6), but each came from one outlet, and an event needs two to
be shown; the few AI events that formed ranked 309th to 469th, past the 200 events.json keeps. The national
general-news outlets EuroLens reads rarely cover the same AI story twice.

## What was added to sources.yaml

- One Google News search per edition (en-GB, DE, AT, FR, ES, IT, NL, PL, PT, SE, CZ, RO, GR, HU, FI): local
  words for AI, the main AI companies, ChatGPT, Nvidia and the local word for chips or semiconductors, `when:1d`.
- Three European tech and research outlets through `site:` searches: Sifted, Tech.eu, Science|Business.
- Country "—" for all of them: an edition mixes in foreign publishers (Infobae under ES, O Globo and Exame
  under PT, Norwegian VG and E24 under DK), so the edition's country would misplace them. Items are named by
  their publisher, "Le Figaro (via Google News)".
- Excluded in every query: `vietnam.vn` and `unite.ai` (English AI aggregators that filled the smaller
  editions' results, up to 37 of 100 in the Danish one), `youtube.com`, `jooble.org` (job ads), `chatgpt.com`.

## The check (verify_sources.check, 19 Dec, about 15:00 UTC)

Every feed parses and is current. A search returns at most 100 items; overlap is how many of its titles were
already in the archive of the last 7 days (almost none: these reach outlets EuroLens does not read).

| Feed | Items | Newest | Publishers | Already in archive | Main publishers |
|---|---|---|---|---|---|
| ai_gnews_en | 100 | 2026-12-19T14:02 | 38 | 6 | BBC 17, Anthropic 10, The Guardian 9, OpenAI 9 |
| ai_gnews_de | 100 | 2026-12-19T14:29 | 58 | 0 | heise online 6, t3n 6, Spiegel 4, Handelsblatt 4 |
| ai_gnews_at | 100 | 2026-12-19T14:54 | 56 | 1 | Der Standard 8, heise online 7, Spiegel 4, Golem.de 4 |
| ai_gnews_fr | 100 | 2026-12-19T14:49 | 60 | 0 | Numerama 5, BFM 5, Le Figaro 4, Les Numériques 4 |
| ai_gnews_es | 100 | 2026-12-19T14:49 | 55 | 0 | ABC 5, Computer Hoy 5, Xataka 4, EL PAÍS 4 |
| ai_gnews_it | 100 | 2026-12-19T14:15 | 46 | 0 | Borsa Italiana 16, ANSA 12, Hardware Upgrade 5, Il Sole 24 ORE 4 |
| ai_gnews_nl | 100 | 2026-12-19T14:35 | 43 | 0 | Headliner.nl 29, AD.nl 5, Bright 5, bnr.nl 4 |
| ai_gnews_pl | 100 | 2026-12-19T14:15 | 58 | 1 | Business Insider Polska 10, Money.pl 8, Spider's Web 4, Benchmark.pl 3 |
| ai_gnews_pt | 100 | 2026-12-19T14:26 | 49 | 0 | Observador 8, SAPO 7, Público 5, Jornal Económico 5 |
| ai_gnews_sv | 100 | 2026-12-19T14:55 | 52 | 0 | Omni – Alla nyheter. Alla perspektiv. 10, OpenAI 7, Svenska Dagbladet 5, Aftonbladet 4 |
| ai_gnews_cs | 100 | 2026-12-19T14:45 | 57 | 0 | Svět hardware 7, Živě.cz 5, Flowee.cz 5, iDNES.cz 4 |
| ai_gnews_ro | 99 | 2026-12-19T14:49 | 24 | 1 | Stirile ProTV 20, Digi24 8, Economica.net 8, Adevarul.ro 7 |
| ai_gnews_el | 100 | 2026-12-19T14:25 | 51 | 1 | In.gr 7, ProtoThema 5, News 24/7 5, iefimerida.gr 4 |
| ai_gnews_hu | 0 |  | 0 | 0 |  |
| ai_gnews_fi | 100 | 2026-12-19T14:45 | 25 | 0 | HS.fi 26, Ilta-Sanomat 19, Kaleva 9, Iltalehti 6 |
| ai_gnews_da | 0 |  | 0 | 0 |  |
| ai_sifted_gnews | 30 | 2026-12-18T05:06 | 1 | 0 | Sifted 30 |
| ai_techeu_gnews | 34 | 2026-12-18T16:43 | 1 | 0 | Tech.eu 34 |
| ai_scibiz_gnews | 37 | 2026-12-19T05:38 | 1 | 0 | Science|Business 37 |

The Hungarian and Danish searches failed in the third round of checks (Google rate limit after about 60 requests
in a few minutes) and answered 100 items each a minute later (Portfolio.hu, hvg.hu, Telex; ABC Nyheter, VG).

## The Danish search, removed (owner 2026-12-19)

The DK edition's search (`ai_gnews_da`) answered 100 items on 19 December, every one from a Norwegian outlet (ABC
Nyheter 29, VG 10, Finansavisen 6, E24 5, NRK 2 ...): "kunstig intelligens" is the same in Danish and Norwegian, and
Google ranks the Norwegian outlets first. The owner chose to limit it to Danish sites. Two forms were checked:

- `site:dk` added to the query: 11 items, from visitnorway.dk (6), a job board, a web shop and two Danish papers
  (Fyens.dk, Århus Stiftstidende): too few, and mostly not news.
- The AI words with an OR of eleven Danish news and tech sites (dr.dk, tv2.dk, politiken.dk, berlingske.dk,
  jyllands-posten.dk, borsen.dk, version2.dk, computerworld.dk, ing.dk, information.dk, altinget.dk): 16 items,
  all from Berlingske, none about AI and all older than `when:1d` (Google News does not apply an OR of sites).

So the search was removed, as the plan said for a search returning too little. Danish AI news still reaches the AI
tab through the Danish outlets' own feeds, tagged by `tag.py`. The 100 items it collected on 19 December stay in the
archive under country "—".

## Expected effect

- About 15 searches of up to 100 items every 30 minutes (after the Danish one was removed); most items repeat between polls (ids are Google's
  article links), so the new headlines a day are a few hundred to scoring, at Haiku batch prices a few cents.
- Scoring judges relevance to Europe as for every headline; the `ai` strand (strands.yaml) tags AI stories, and
  stories.py writes the AI tab's events (site/ai.json): headlines tagged `ai` from relevance 3 join the events,
  and an AI event is listed with 2 or more outlets or relevance 6 or more.
- The run log will list these feeds under `possibly_missed` on their first poll (every item new).

## GDELT

`B_ai` was added to the GDELT probe's topic axis (`gdelt.py` AXIS_B: AI, Nvidia, OpenAI, Anthropic, semiconductors,
chipmakers or the AI Act, with Europe or European). It could not be measured on 19 December: GDELT answered this
machine with HTTP 429 on every query, the existing `B_trade` included. The `gdelt-probe` workflow measures it once
run from GitHub. GDELT is not part of collection, so this adds no headlines.
