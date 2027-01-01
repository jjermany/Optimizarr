# Download identity before the refactor

This is a historical comparison for the [implementation plan](2027-01-01-download-media-identity.md). The plan records the supplied audit and the intended decisions. The table below records **separate local runs** of the old helpers from an archive of `c53d173`, whose application code matches `eaed65e`. It is not an acceptance test.

Each row used one candidate. Source stems had a `.mkv` suffix under `/library/`. The completed root held a folder and one MKV with the candidate name. Video probes returned 1920×1080. The run used a temporary test database, synthetic query rows, stubbed client snapshots and passing profile checks. History adoption stopped at a stubbed import. No live client, submission, file replacement, retry or deletion was exercised.

### Reading the table

Y means the helper accepted or selected the candidate. A dash means it did not. The title column shows relevance and the independently computed score, including for rejected titles. Search also applied other filters. Assessment shows the import confidence returned with an independently inspected file.

- **Find** is the qBittorrent finder. **Hash** is hash recovery, which tried Find before single-word fallback. **Disk** is the completed-root lookup.
- **Item** is the client-item name check. **Queue** is the SAB queue matcher.
- **History** shows three decisions in order, for per-source recovery, a waiting queue job and an existing downloading SAB job with a different NZO ID. Y means the code reached the import stub.

| Audit | Source → candidate | Title | Find | Hash | Disk | Item | Queue | History | Assessment |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D1 | Animal Farm (2026) → Animal.Farm.2025.1080p | – 65 | Y | Y | Y | – | – | YYY | low |
| D2 | 28 Years Later (2025) → 28.Years.Later.The.Bone.Temple.2026 | – 65 | – | Y | Y | – | – | YYY | low |
| D2 | Metropolis (1927) → Metropolis.2010 | – 65 | – | Y | Y | – | – | YYY | low |
| D2/D3 | Toy Story (1995) → Toy.Story.4.2019 | – 65 | Y | Y | Y | – | – | YYY | low |
| D4 | 28 Years Later (2025) → 28.Years.Later.The.Bone.Temple.1080p | Y 73 | Y | Y | Y | – | – | YYY | medium |
| D4 | Toy Story (1995) → Toy.Story.2.1080p | Y 73 | Y | Y | Y | – | – | YYY | medium |
| D4 | Toy Story (1995) → Toy.Story.2.1995 | Y 90 | Y | Y | Y | – | – | YYY | high |
| D5 | It (2017)/It → Split.2016 | – 0 | Y | Y | Y | – | – | YYY | low |
| D5 | Up (2009)/Up → Supergirl.2016 | – 0 | Y | Y | Y | – | – | YYY | low |
| D5 | It (2017)/It (2017) → Split.2016 or It.Follows.2014 | – 0 | – | – | Y | – | – | YYY | low |
| D5 | Up (2009)/Up (2009) → Upgrade | – 0 | – | – | Y | – | – | YYY | low |
| D6 | Toy Story (1995) → Story.of.Your.Life.2016 | – 22 | – | Y | – | – | – | ––– | low |
| D7 | Dune Part Two (2024) → Dune | – 23 | – | Y | – | – | – | YYY | low |
| D8 | Amélie (2001) → Amelie.2001 | Y 90 | – | Y | – | – | – | ––– | high |
| D9 | Star Wars Rogue One → Rogue.One.A.Star.Wars.Story.2016 | Y 55 | Y | Y | – | – | – | ––– | high |
| D9 | Star Wars Rogue One (2016) → same candidate, no release name | Y 70 | Y | Y | – | – | – | ––– | high |
| D9 | Star Wars Rogue One (2016) → same candidate, exact release name | Y 70 | Y | Y | Y | Y | Y | ––Y | high |
| D10 | Wonder Woman 1984 (2020) → Wonder.Woman.1984.2020 | Y 90 | Y | Y | Y | – | – | YYY | high |
| D11 | Ghosts (2019) - S01E01 → Ghosts.S01E01 | Y 73 | – | Y | Y | Y | Y | YYY | high |
| D2/D11 | Ghosts (2019) - S01E01 → Ghosts.2021.S01E01 | – 65 | – | Y | Y | – | – | YYY | low |
| D12 | Show - 1x02 → Show.S01E02 | Y 32 | – | Y | – | Y | Y | ––– | high |
| D13 | Fallout - S01E06 - The Trap → Fallout.S01E06.1080p.WEB | Y 40 | – | Y | – | Y | Y | ––– | high |
| D13 | Fallout (2024) - S01E06 - The Trap → same candidate | Y 73 | – | Y | Y | Y | Y | YYY | high |
| D13 | Fallout - S01E06 → same candidate | Y 75 | Y | Y | Y | Y | Y | YYY | high |
| D14 | Брат 2 (2000) → Такси.2.2000 | – 0 | Y | Y | Y | – | – | YYY | low |
| D15 | Animal Farm (2026) → Animal.Farm.2026.Extended.1080p | Y 90 | – | Y | – | Y | – | ––– | low |
| D15 | Animal Farm (2026) Extended → Animal.Farm.2026.1080p | Y 90 | – | Y | – | – | – | ––– | low |
| Control | Animal Farm (2026) → Animal.Farm.2026.1080p | Y 90 | Y | Y | Y | Y | Y | YYY | high |

### Evidence that changes the result

The job had no release name except in D1 (`Animal Farm 1080p`), D7 (`Dune.Part.Two.2024.1080p`), the exact-name D9 row, the first D15 row and the control. Those last three used the candidate itself. Per-source and waiting-job recovery always constructed their own probes without a release name.

- D7's separate `find_sab_nzo_for_release` returned the shorter item's ID both from the queue and from history with an empty queue. D1 returned an empty string. This lookup requires a requested release, so it was omitted for rows without one.
- D11's SAB stored-ID guard returned false for a remake with the actual ID in the synthetic queue. D12's job-level `media_identity_key` returned None despite the matching client-item key.
- D15 uses constructed examples for the audit's code-reading finding. Direct exact-name polling and the stored movie hash bypass were not exercised. Neither was the unrelated sole-recent fallback in live polling.
- Assessment was run separately for every row, even when discovery rejected the candidate. The audit's predicted retry and cleanup consequences come from code inspection. They cannot be inferred from confidence alone without the client type, ownership and job state.
