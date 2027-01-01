# One media identity decision for downloads

Proposed for review · 2027-01-01 · baseline `eaed65e`

Optimizarr should decide once what counts as the same film or episode. Search, client recovery and import each supply their own evidence. Each must use the same comparison and explain any refusal. The goal is to prevent wrong imports and avoid downloading a release that a later check must reject.

## Where the paths disagree

The supplied read-only audit covers the 8,039-line monitor at this baseline. The [implementation plan](../plans/2027-01-01-download-media-identity.md) maps D1–D15 to regression cases and distinguishes executed checks from code inspection and inference. Local probes confirmed the following examples.

| Request and candidate | Observed behavior |
| --- | --- |
| Toy Story (1995) and `Toy.Story.4.2019` | The qBittorrent finder accepts it. The search title check rejects it. |
| Animal Farm (2026) and `Animal.Farm.2025` | Same disagreement. The finder can accept larger gaps too. An existing recovery test expects this adoption with import mocked. |
| Fallout S01E06 and `Fallout.S01E06.1080p.WEB` | With “The Trap” in the source filename the score is 40 without the series year and 73 with (2024). Both fall below 75. Omitting both the year and episode title scores 75. |
| Dune Part Two (2024) and queued `Dune` | SABnzbd release lookup returns the shorter item's NZO ID. |

Code inspection also found bare-title substring checks in completed folders and three SAB history loops, single-word hash recovery and an unchecked sole recent torrent. Startup and post-scan history recovery can select downloading jobs. A matching title alone must never replace a live binding. Verify that the current item is absent or terminal before replacement. If the client is unreadable, defer.

## Contract

Add a pure Python module at `app/services/media_identity.py`. It has no database, filesystem, client, profile or monitor dependencies. Use immutable records and enums. Keep I/O and orchestration in the existing services.

- `parse_source(path)` produces the requested identity from the library filename and relevant parent context. Keep movie or episode kind, ordered title tokens, release or series year, season, episode, pack markers and normalized edition set. Represent missing evidence explicitly.
- `parse_candidate(name, *, folder=None)` reads a release, client name or payload basename. An optional folder is the actual containing release folder. Preserve the origin of supplementary evidence and any conflict.
- `compare(expected, candidate)` returns a verdict and stable primary reason. Evaluate all available conflicts before reporting missing evidence. Break ties in the order kind, pack, title, year, episode, edition. Never make one missing field hide another field's contradiction.
- `allows_tracking(result, *, verified_binding)` permits a match or a verified unknown. All new selections, adoptions and automatic imports require a match. Callers retain their existing additional safeguards.

| Verdict | Meaning | Representative reason codes |
| --- | --- | --- |
| MATCH | Required evidence agrees | SAME_MEDIA |
| NO_MATCH | A known fact conflicts or a pack cannot satisfy a single episode | KIND_MISMATCH, PACK, TITLE_MISMATCH, YEAR_MISMATCH, EPISODE_MISMATCH, EDITION_MISMATCH |
| UNKNOWN | Evidence is insufficient or cannot be parsed reliably | UNREADABLE_TITLE, MISSING_YEAR, MISSING_EPISODE, MISSING_EDITION, AMBIGUOUS_YEAR |

Log operation, job ID, verdict and reason at the decision point. Keep existing human-readable review explanations. Avoid raw indexer links, credentials and per-candidate info logs. Review and retry logic reads structured fields.

## Comparison rules

1. Parse boundaries before comparing tokens. Handle both path separators, extensions, known technical suffixes, release groups and TV episode descriptions. Fold case and accents while preserving non-Latin letters. Keep short words, repeated words, digits and Roman numerals in order. No subset, prefix, overlap or edit-distance fallback. Preserve tested apostrophe, dotted acronym and numeric punctuation variants. Keep existing tested aliases such as The OA/OA and Marvels Agents of SHIELD/Agents of SHIELD explicit and covered. Do not allow arbitrary extra prefixes or infer Roman-to-Arabic equivalence.
2. Distinguish title numbers from dates. Prefer a marked release year, recognize the release boundary before technical or remaster metadata, and preserve titles such as 1917, 1984 (1984), 2001 A Space Odyssey and Blade Runner 2049. Ambiguous parses stay unknown. Compare the identified years exactly, including series years when both are present. A remaster date cannot rescue an incorrect release date.
3. A dated movie needs its year on the candidate. Missing means UNKNOWN, even if the title matches. This preserves the payload safeguard in `eaed65e`. For a genuinely undated movie source, require the full title and edition and impose no invented date. An omitted TV series year is fine. A single episode requires matching show, season and episode. An absent episode marker gives UNKNOWN for an otherwise matching show, while another episode, an explicit season pack or multiple episodes give NO_MATCH. An explicit episode cannot satisfy a movie.
4. Reuse `movie_edition.py` for movie labels and aliases, including uncut/uncensored. Parse title numbers independently of that helper's base title. Equal sets, including two empty sets, pass. An unmarked candidate for a specified cut is UNKNOWN. A different explicit cut or an extra cut on a standard request is NO_MATCH. Skip edition checks for TV.
5. Compare against the library source throughout. The selected release is independent evidence, never a substitute source. A payload file needs its own matching title and, for TV, episode. A clearly corresponding immediate release folder may supply a missing movie year or edition. Ignore generic roots. A conflicting release folder or file blocks automatic import even if the other matches. Never copy a year from the job's requested release to the payload.

## Decisions and side effects

| Operation | MATCH | UNKNOWN | NO_MATCH |
| --- | --- | --- | --- |
| Select a release | Apply profile and rank | Skip | Skip |
| Borrow or rebind by name | Continue existing guards | Skip | Skip |
| Poll an existing binding | Continue | Only with verified ownership | Refuse association |
| Import automatically | Continue file and probe checks | Hold for review | Block import |

A verified binding requires the job's recorded client and hash or NZO ID **and** a corresponding ownership record for that submission. Check qBittorrent hash reuse against the actual item. A borrowed ID can be stored on a job. Tags, category, a single recent candidate or an ownership record for another job alone cannot establish this binding. Keep pending submission reconciliation by unique token or submission evidence separate from name recovery. Ownership never licenses importing an unknown file. Media equality never grants permission to tag, move, delete or purge.

Discovery may still narrow candidates by ID, path, exact name or index. Validate every candidate before choosing a winner, including exact and partial fast paths. A rejected first item must not hide a later match. Retain existing profile, availability, duplicate, failed-release and ownership constraints. Preserve SAB lookup's three transport outcomes of found ID, empty string for successful absence and None for unreadable client. If an existing hash blocks a fresh add but fails identity, leave it untouched and follow the safe conflict path.

Search filters by identity before quality, codec, resolution, seed count and size ranking. Remove confidence as a second identity test, including protocol-specific vetoes. Keep bounded query expansion and stop only on an eligible result under the documented search strategy.

At import, evaluate the selected release when present and the actual payload independently. With no release name use the actual release folder or file as available. Require one suitable video and verified dimensions as today. Preserve probe failures, multiple files and uncertain identity for review. A skipped discovery candidate never fails a release. An unknown identity alone must never cause retry, blacklisting or purge. Preserve existing client-specific handling for proven failures subject to ownership and review protections. Keep manual review available.

## Rollout and boundaries

1. Capture current decisions separately from the desired cases, including both reported live bugs.
2. Build and test the pure comparator without changing runtime behavior.
3. Protect completed folders, SAB history, active bindings and weak hash recovery first.
4. Migrate the finder, client paths, search and import in independently tested increments.
5. Remove redundant parsing and decision code after checking remaining callers and patch targets.

Keep `download_monitor_service.py` in place. Do not change database schemas, persisted release keys, submission tokens, API contracts, library deduplication or ownership policy. Exact release keys distinguish individual downloads of the same film and still serve retry and reconciliation. Preserve tested entry points with thin adapters where needed.

The release criterion is agreement on the same evidence across migrated paths. Test different evidence separately, especially an accurate requested release paired with a yearless or conflicting file. Run the full backend suite and verify that rejected candidates cause no client mutations. Each migration can be reverted independently without data conversion.
