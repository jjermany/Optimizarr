# Implementation plan for shared download identity

The [design](../specs/2027-01-01-download-media-identity-design.md) covers five stages. The checklist below records the original plan.

## Implementation notes

The [historical baseline](2027-01-01-download-media-identity-baseline.md) records the pre-change results. The shared case table lives in `tests/test_media_identity.py` so each row can use the actual reason enum. `tests/test_download_identity_paths.py` applies the same cases to discovery and import. `tests/test_identity_recovery.py` exercises ownership, stale bindings, duplicate reconciliation and recovery side effects.

The monitor keeps its existing entry points. Search, recovery and import migrated together because changing one decision in isolation can cause a later step to retry a valid download. The client no longer needs its ASCII key normalizer. The monitor keeps the original key format for persisted retries and pending submissions. D9's reordered title now fails the ordered-word rule. D12's library job deduplication remains outside this change.

Run from the repository root in PowerShell. Use the temporary database setup in `tests/conftest.py`, fake client snapshots, `tmp_path` and stubbed probes. Never exercise a live download client.

```powershell
$python = '.venv/Scripts/python.exe'
$downloads = @(
  'tests/test_media_identity.py',
  'tests/test_download_identity_paths.py',
  'tests/test_identity_recovery.py',
  'tests/test_release_matching_safety.py',
  'tests/test_download_monitor_service.py',
  'tests/test_download_client_service.py',
  'tests/test_download_client_actions.py',
  'tests/test_direct_submit.py',
  'tests/test_recovery_refusals.py',
  'tests/test_download_ownership.py'
)
& $python -m pytest -q @downloads
```

Record unrelated failures before editing. For each task run the focused tests first, observe the intended failure, implement the change, then run the download suite and `git diff --check`. Add new test files to `$downloads` as they land. In the steps below, monitor and client refer to `app/services/download_monitor_service.py` and `app/services/download_client_service.py`.

## 1. Characterize the existing decisions

- [ ] Create `tests/test_download_identity_paths.py` and shared data in `tests/fixtures/download_identity.json`. Give each variant a unique ID under its audit number, full source path, job release name or explicit absence, candidate, optional folder, expected verdict and reason. Preserve sparse names and parent folders. D12 checks a boundary and D15 describes several routes. Neither was a single name pair.

### Audit crosswalk at eaed65e

The observations below come from the supplied audit. Unmarked observations were run with real helpers and stubbed clients. “Read” means code inspection and “inferred” means an untested consequence. A key hit alone does not demonstrate an import. Targets refer to the proposed comparison.

| ID | Inputs | Audit observation | Target |
| --- | --- | --- | --- |
| D1 | Animal Farm (2026), release `Animal Farm 1080p`, candidate `Animal.Farm.2025.1080p` | Finder and root/history keys accept. Relevance, client item, SAB queue, NZO lookup and assessment reject. Score 65. qBit retry inferred from code. | YEAR_MISMATCH |
| D2 | 28 Years Later (2025) / `28.Years.Later.The.Bone.Temple.2026`. Also Ghosts 2019/2021 S01E01, Metropolis 1927/2010 and Toy Story 1995/4 (2019) | Bare root and history keys accept all. Finder, relevance and key matchers reject Bone Temple. | TITLE_MISMATCH for sequels, YEAR_MISMATCH for remakes |
| D3 | Toy Story (1995) / `Toy.Story.4.2019` | Finder accepts after dropping 4. Relevance rejects. | TITLE_MISMATCH |
| D4 | D2 Bone Temple without year and `Toy.Story.2.1080p`. Also `Toy.Story.2.1995` | Yearless sequels pass relevance (73) and finder, fail client matching and get held at import. Same-year sequel gets high confidence. | TITLE_MISMATCH for all |
| D5 | `It (2017)/It.mkv` vs Split.2016 and Up.mkv vs Supergirl.2016. Repeat with dated stems for It vs Split.2016 and It.Follows.2014, Up vs Upgrade | Finder accepts the short stems. Root/history keys accept the dated-stem examples while finder and relevance reject. | TITLE_MISMATCH |
| D6 | Toy Story (1995) / `Story.of.Your.Life.2016` | Hash fallback returns the unrelated item. Other refusals inferred. | TITLE_MISMATCH |
| D7 | `Dune.Part.Two.2024.1080p` / SAB slot `Dune` | Reverse substring returns an NZO ID. Pre-submit borrowing follows by inspection. | TITLE_MISMATCH |
| D8 | Amélie (2001) / Amelie.2001 | Relevance and assessment accept. Finder, root, SAB history, client item and SAB queue reject. | MATCH |
| D9 | Star Wars Rogue One / Rogue.One.A.Star.Wars.Story.2016 | Relevance and finder accept. Keys, client item and root reject. Rescue by correct release name inferred. | TITLE_MISMATCH under ordered words. Test with and without the release name. Document lost alias coverage. |
| D10 | Wonder Woman 1984 (2020) / Wonder.Woman.1984.2020, no release name | Relevance and finder accept. Client item and SAB queue use 1984 as year and reject. | MATCH with year 2020 |
| D11 | Ghosts (2019) S01E01 / Ghosts.S01E01 and Ghosts.2021.S01E01 | Client item and relevance accept undated show, finder rejects. Missed remake in stored-ID guard inferred. | MATCH without series year, YEAR_MISMATCH for 2021 |
| D12 | Show - 1x02 / Show.S01E02 | Job key absent for NxNN, TV release key works. Cross-path dedupe limitation inferred. | MATCH in download comparator. Characterize job dedupe separately without changing it. |
| D13 | `Fallout - S01E06 - The Trap.mkv` and `Fallout (2024) - S01E06 - The Trap.mkv` / `Fallout.S01E06.1080p.WEB` | Relevance passes, scores 40 and 73. Torrent veto follows by inspection. | MATCH for both |
| D14 | Брат 2 (2000) / Такси.2.2000 | Finder accepts via ASCII key 22000. Client item and relevance reject. | TITLE_MISMATCH |
| D15 | Read only. Construct a standard movie versus a different explicit cut and reverse the pair. | Finder, SAB queue, adoption and assessment check edition. Exact-name recovery, stored hash and client-item helper lack that check. | Extra or conflicting cut gives EDITION_MISMATCH. Missing required cut gives MISSING_EDITION. |

### Additional controls and baseline capture

- [ ] Keep Animal Farm 2026 exact, 2027 and yearless controls. Add Toy.Story.4.1995, Story.of.Your.Life.1995, sole recent Heat.1995 with no release name, empty name, and Fallout S01E06 without year or episode title (75) plus wrong S01E07. Exercise both S01E02 and 1x02 against a movie source.

- [ ] Add rows for every other reason, including TV/movie crossover, wrong series year, wrong season, missing episode, packs, multi-episode, Roman sequels, short and repeated words, non-Latin titles, numeric titles, remasters, undated movies, ambiguous dates, contractions, dotted acronyms, edition aliases, omitted and extra cuts. Include yearless files with matching and conflicting parents.
- [ ] In the path tests, parameterize adapters over the same data. Capture actual search eligibility and score, qBit finder and fallback, completed folder, each SAB history loop, queue and release lookup, stored-ID progress and import assessment. For name-only adapters record the evidence actually supplied. Use a missing release name and a single recent torrent for the sole-recent branch. Mock only I/O and stop before submission, import or client mutation.
- [ ] Record results by ID and path in a separate historical Markdown matrix beside this plan with the baseline commit and fixture assumptions. Distinguish skip, adopt, review and retry. Mark unreachable paths with a reason. Never encode historical mistakes as permanent expected verdicts. Keep passing controls and use strict expected failures for confirmed disagreements until their migration.
- [ ] Verify all three Fallout scores (40, 73, 75) and Dune false hit in both queue and history. Confirm a broken SAB response returns None. Run `& $python -m pytest -q -rxX tests/test_download_identity_paths.py` and review each expected failure.

## 2. Implement the comparator in isolation

- [ ] Create `tests/test_media_identity.py`. Load the same JSON cases and assert verdict and primary reason. Add parser tests for Windows and POSIX paths, folder evidence, unknown versus conflicting fields and stable precedence. Check the tracking truth table for both binding states.
- [ ] Create `app/services/media_identity.py` with the design's records, enums and four functions. Port tested parsing rules from `_source_year_position`, `_source_identity_for_matching`, `_fold_title_for_matching` and episode helpers. Reuse edition labels from `movie_edition.py`. Keep short tokens. Test known aliases individually. Avoid imports from monitor and client.
- [ ] Compare all known fields before returning UNKNOWN. Exercise a conflicting year with missing edition and a different title with no year. Verify that a technical suffix alone cannot identify a title.
- [ ] Run `& $python -m pytest -q tests/test_media_identity.py tests/test_release_matching_safety.py`. No production call sites change in this commit.

## 3. Close borrowing shortcuts

- [ ] Exercise startup and post-scan recovery with a downloading job and a different completed SAB history ID. Preserve a live binding even for the same media. Defer if the client cannot be read. Test confirmed missing and terminal items separately. Assert no repointing, cleanup or retry on an uncertain snapshot.

- [ ] In monitor, gate `_find_completed_download_match`, `recover_completed_artifact_for_source`, `_recover_sab_completed_for_waiting_queue_jobs` and `_recover_sab_completed_for_existing_download_jobs` on MATCH. Replace substring acceptance with comparison before selecting or consuming an item. Keep profile and video checks. Test a sequel first, correct item second, and no correct item.
- [ ] Gate every return from `_recover_qbt_hash_for_job`, including the delegated finder. Delete single-word scoring. In `_check_download_progress` require MATCH for any new name-based or recent binding. Test the single unrelated recent item without a release name. Preserve waiting and timeout behavior.
- [ ] Split `test_check_download_progress_recovers_completed_qbit_torrent_from_sparse_release_tokens` into same-year success and wrong-year refusals when this path changes. Assert no hash adoption, failed key, import, client mutation or immediate retry on refusal. Remove only the corresponding expected failures.

## 4a. Migrate qBittorrent and SABnzbd lookups

- [ ] Filter candidates before ranking in `_find_qbt_torrent_for_release`. Test wrong-year exact release name, same-year numeric sequel, conflicting tagged torrent and a later valid candidate. Preserve tagged/newest ordering among eligible items.
- [ ] Trace `_find_existing_qbt_torrent_for_release`, `_submit_torrent_release` and `_borrow_existing_qbt_torrent`. Require MATCH before borrowing even on hash hits. A conflicting existing hash must not cause a duplicate add or mutation. Test startup, progress, replacement and `_import_completed_qbt_candidates` with the same fixtures.
- [ ] In client, replace both substring tests in `find_sab_nzo_for_release`. Supply source context from `_submit_usenet_release` and both progress lookups, updating test doubles. Keep the release-specific lookup conservative when several encodes share an identity. Preserve ID, empty string and None outcomes. Test queue miss then history hit, unreadable queue/history, and Dune followed by the correct item.
- [ ] Gate `_find_sab_queue_item_for_download_job` and `_client_item_name_matches_download_job` before percentage sorting. Assert the complete submission path adds the intended release once when only the shorter title exists.

## 4b. Protect existing bindings and duplicate reconciliation

- [ ] Replace TV-only mismatch guards with comparisons for both kinds. For UNKNOWN polling require the job's existing client/ID pair, `download_ownership_service.get_owned_item` and, for qBit, the existing timestamp reuse check via `qbt_torrent_is_owned`. The ownership table is keyed by client and ID and has no job foreign key. Never use a newly discovered ID to establish its own proof. Leave ambiguous bindings for review.
- [ ] Test owned unknown, borrowed unknown, legacy tag alone, reused hash, stale NZO and owned conflict. Verify that pending submission recovery still uses its submission evidence and cannot silently upgrade name matches to ownership.
- [ ] In both `_reconcile_duplicate_*` paths use identity keys only for grouping. Check the retained and displaced candidates against affected jobs before `_retarget_download_jobs_to_client_item` or removal. Skip ambiguous groups. Preserve independent ownership checks and conservative cleanup vetoes. Run the ownership, client actions and matching safety suites.

## 4c. Make search eligibility independent of ranking

- [ ] Test `_do_search` with dated and undated Fallout sources through actual selection and mocked submission. Include a higher-seeded wrong episode, a pack and a wrong-year movie. Update the year-or-confidence Usenet test to exercise the common dated-movie rule.
- [ ] In `_select_best_release` filter by MATCH before ranking. Keep profile, protocol, exclusion and availability filters. Drop confidence ordering from `_rank_candidates`, both confidence vetoes from `_do_search` and the 90-point early stop. Stop on the first pass with an eligible best release. Continue bounded fallback on empty passes and preserve outage handling.
- [ ] Verify first-pass success, second-pass hints, failed keys, profile mismatch and protocol exclusions. Check the incorrect candidate never reaches a client.

## 4d. Require independent payload evidence

- [ ] In `_assess_download_for_import` compare release and file separately. Pass only a relevant payload folder to the file parser. Test correct release with yearless file, matching folder, conflicting folder, wrong file, obfuscated name, missing edition and a conflicting cut. Keep existing probe and candidate-count checks.
- [ ] In `_import_file` route unresolved identity to `_hold_download_for_review` for both clients. Keep independent proven failure handling. Derive decisions from structured results instead of searching review prose. Preserve the review response fields and manual approval flow.
- [ ] Verify UNKNOWN alone causes no failed key, retry, move, purge or deletion. Confirm known mismatches block import and the correct single video still imports. Run the path matrix with no remaining migration-related expected failures.

## 5. Remove duplicates and verify

- [ ] Search definitions, imports, string patch targets and callers before deleting helpers.

```powershell
git grep -nE '_extract_title_tokens|_title_tokens_for_matching|_normalize_release_key|_extract_year_from_path|_years_named|_source_year_position|_match_confidence|_build_completed_root_match_keys' -- app tests
```

- [ ] Delete unused token, year, confidence and substring logic. Delegate remaining parsing wrappers to the shared module. Preserve year sorting and query construction tests. Keep title-only tests distinct from full edition eligibility.
- [ ] Consolidate the two ASCII release key normalizers in `app/core/release_keys.py` if both still have callers. Pin old outputs for persisted failed keys and pending submissions. Keep these keys separate from media comparison. Leave GUID hashing and library job keys unchanged.
- [ ] Run `& $python -m pytest -q @downloads`, then `& $python -m pytest -q` and `git diff --check`. Review the historical matrix against the final path tests. Document any remaining differences in available evidence or downstream policy. Confirm no schema, frontend or unrelated monitor restructuring in the diff.
