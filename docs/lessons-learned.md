# Lessons learned

This is the personal part of the repo. As I worked through bugs, I realized that I need to keep a log of things that broke while the system ran unattended, as well as every health-check finding I acted on or dismissed. This page tried to summarize that log, including lessons learned. Everything below was written by the AI as a summary. My suggestion would be to point your Coding agent to this list so that it is aware of the issues I ran into.

## Failures that make no noise

### A failure written only to a log has not been reported

In December I found that the nightly search-index update had been failing since about mid-November, leaving 23 papers and 78 notes out of search. The error was logged every night, and I found it only when an intake step failed in front of me.

What changed: the nightly sync now writes a plain `ERROR` line when the index update fails, and says that new papers are not searchable until it is fixed. Any other failed step, including the PaperQA2 index, gets the same kind of line, and the sync exits with an error at the end instead of always reporting success. The health checker lists every `ERROR` line from the latest sync run, so a failure like this one now appears in its next report, within a few days. There is still no immediate alert unless you add one that watches the sync's exit code: only the health checker writes a status file that something else can watch.

### An agent told to call a tool that does not exist carries on without it

In June I found that three skills told Claude to call a PubMed tool server that had never been connected. Nothing errored. The search skill returned vault-only results as if it had searched PubMed, and the critique skill's main job, checking each cited PMID against PubMed, had never run.

What changed: PubMed access goes through one script that calls NCBI's E-utilities directly, [`pubmed-helper.py`](../vault-pipeline/scripts/pubmed-helper.py).

### A failed lookup should never look like an ordinary result

The intake script reported a Europe PMC server error as "no full text available", so a temporary failure looked like a fact about the paper. Two preprints that hit bioRxiv rate limits were saved as abstract-only, and nothing in the pipeline would ever have re-fetched them.

What changed: network calls retry with backoff, a lookup that still fails is logged as `LOOKUP FAILED` and listed at the end of the run, and a nightly step retries a few preprint stubs.

## A tool that updates itself underneath your cron jobs

### A per-user CLI can be missing when cron needs it

Several nightly steps call the Claude Code CLI (`claude -p`). It is installed per user, outside cron's default path, and it updates itself, so a scheduled job can fail to find it. This hit me four times.

- In May the health checker missed three runs in a row with "command not found". A separate assistant that does not use this CLI flagged each missing report. The checker could not, because the job meant to notice dead jobs was the dead job.
- From early June cluster labelling crashed nightly because cron could not find the binary. The topic maps were 30 days stale before it was fixed.
- In October the CLI updated itself mid-loop. 4 of 10 papers failed, and the job status said ok.
- In November another long-running session re-installed the CLI every 30 minutes, leaving the path empty for about 3 seconds, and a labelling call landed in that gap.

What changed: scheduled jobs and the long-running session run with auto-update off, and jobs find the binary at run time. The nightly vault steps and the health checker retry once if it disappears mid-run; the digest re-scores a failed batch on its next weekly run.

## Mistakes that cost money or data

### Route every embedding call through one wrapper, and make the store refuse to drop data

In early May the vector store lost almost everything: 155 rows left against 16,474 in QMD's log table. The likely cause was one embedding command run without the wrapper that sets the model. QMD fell back to a default model with a different vector size, and its response to a size mismatch was to drop and recreate the vector table, silently. That night clustering saw 8 papers, and the paper-neighbor file shrank from 1,218 entries to 8.

Before paying for a second full re-embed in a week, I asked why the store had broken and had another session check the diagnosis. The re-embed cost about $1.42; the larger cost was a few days of broken topic maps. It also left 70 chunks missing after API errors, which QMD would never have retried, because it checks only each document's first chunk. Weeks later I found one likely source: my local intake skill had called QMD directly, skipping the wrapper, since the day I wrote it.

What changed: [patched QMD](../vault-pipeline/qmd-patches/README.md) refuses to drop a populated vector table without an override variable, and every call goes through [`qmd-openrouter.sh`](../vault-pipeline/scripts/qmd-openrouter.sh). [`sync-vault.sh`](../vault-pipeline/scripts/sync-vault.sh) compares stored and logged rows after every embed and checks for gaps in each document's chunks. [`relate-papers.sh`](../vault-pipeline/scripts/relate-papers.sh) refuses to shrink the neighbor file by more than half once it holds 100 or more entries. When the QMD guard fires, find the call that skipped the wrapper; setting the override would wipe the store.

### Measure a process before you limit it

After the search tool ran away with memory four times (once to 13.7 GB on a 15 GB laptop), a 4 GB ceiling was added without measuring normal use. Vector search needs about 6.4 GB, so every interactive vector search was killed, and a defect in how the cap was applied made every scheduled index run fail for nine nights. The first repair exited cleanly everywhere while quietly removing the ceiling from the longest-running search process.

What changed: my ceiling is 10 GB, set from a measured working set, and is checked by reading the live limit off a running process. In this repo the ceiling is optional: `QMD_MEM_MAX` is unset by default.

## The health checker needs checking

The vault-librarian agent audits the pipeline twice a week. It finds real problems and produced most of the noise in my log.

### Keep a fix log, and make the checker read it

By late April the checker had been re-listing the same four or five issues for a month. One complete preprint had been flagged eight times as a failed enrichment: an old script version had stamped "failed" on it for lacking a PMID, and fixing the script left the wrong value in the file.

What changed: I started the log this page is drawn from. Before acting on a report we search it, and after acting we record what was found and whether the item should come back. Fixing a script that wrote bad data now includes cleaning up that data.

### Expect confident, specific claims that are wrong

- It called a paper an orphaned index entry and recommended a cleanup command. The file existed under a normalized path.
- It filed a Critical about a second copy of itself running. The rival was its own parent process.
- It reported 35 papers missing from the neighbor file. 35 was exactly the number of filenames with accented characters, which its text search could not match in escaped JSON.

What changed: since October, scheduled runs start with a plain script that runs every shell check and writes the results to a file, and the AI reports from that file. A wrong check is now a bug in a tested script.

### A monitor that runs in one place cannot see failures elsewhere

The checker runs from cron, so it missed the interactive half of the memory failure for nine days. Its own runs (639, 549 and 674 seconds) sat on a 600-second default limit on background work, and the 639-second run was killed before writing its report. The limit is now 30 minutes.

## Untrusted text

### Scheduled AI jobs that read paper text should run with no tools

In October I reviewed what each scheduled AI call could do. The flag I had used to remove tools did nothing, so the steps that read paper text, which I do not control, ran as full agents, and the checker had shell, database-write and web access. The integration script also pasted the model's JSON reply into Python source, so a crafted reply could have run code.

What changed: those steps run with no tools, untrusted text is wrapped in markers that identify it as data, and the integration script passes the model's JSON to its patcher as a file. The checker has no shell or web access and writes only to its reports folder. Digest scoring cost per candidate paper roughly halved afterwards, which fits calls that no longer carry tool definitions.

## PubMed and preprint metadata

### Treat every identifier as a claim to check

- Given DOIs in place of PMIDs, PubMed's fetch service returned PMID 10, a 1975 paper, instead of an error, and intake built a stub for it.
- A PMID I supplied from memory belonged to a different paper, one where the intended author was a co-author. Checking title and authors before writing caught it.
- A plan to fetch Europe PMC full text by PMID assumed an endpoint that returns 404 for every PMID. One test request showed this before anything was built.

Full text is also scarcer than I assumed: 733 of 1,358 papers were abstract-only, about 97% of them from publishers whose text cannot be fetched automatically.

What changed: intake resolves DOIs to PMIDs and skips what it cannot resolve, and a PMID someone supplies is checked against PubMed before it is written.

### Run deduplication after the metadata is cleaned

A paper added from a PDF came back as a duplicate the night after I deleted it. Duplicates were checked right after PDF conversion, while the title was still the PDF extraction, and an AI step cleaned the title afterwards.

What changed: [`sync-vault.sh`](../vault-pipeline/scripts/sync-vault.sh) runs a second duplicate check after enrichment.

## Fixes that were not fixes

### Write the log entry after re-reading the code

A May entry recorded a guard in the enrichment script as done. It had never been written, and for about four months the log asserted a protection that did not exist. In August a closed-access paper with no PMID was re-stamped "failed" every night, and the report proposed the remedy that had seemed to work in May, editing the status field. The script checks for a missing PMID before it reads that field; the May paper had gone quiet only because it acquired a PMID in July. A log that exists to stop re-raised items will hide a real problem when an entry is false.

What changed: the guard was written, tested against a seven-case truth table and a dry run over all 1,387 papers, and confirmed the next night. Accepted papers awaiting publication still keep checking for a PMID. Entries that claim a code change are written after re-reading the file.

### "It ran without errors" is not verification

The memory ceiling worked when tested, then broke scheduled runs for nine nights. An earlier QMD patch matched an error message QMD never produced. Now I check the first unattended night after each significant change against written expectations; in November that check found the cluster-labelling crash above.

## Metrics that misled

### The cluster-size alarm measured the wrong layer

In July the checker flagged clusters of 203 and 144 papers as incoherent, and a clustering redesign was planned around them. Measured directly, the communities topped out at 47 papers. The checker's count added each cluster's looser "related" papers to its core: one cluster went from 110 to 203 to 31 while its core stayed around 15 to 20. The redesign's main change, which would have rewritten the clustering stage and paid for about 50 new AI labels, was withdrawn.

What changed: reports show core and total separately, and a high total-to-core ratio is its own flag.

### Check which way a setting turns before turning it

From July to October the log and the checker said to raise the soft-membership percentile to tighten loose clusters. A lower value tightens, so the advice would have loosened them. A dry run moving it from 60 to 50 took the clusters over the threshold from five to zero. The same holds in this repo's `cluster-vault-graph.py`: lower `--percentile` means tighter soft membership.

### Repeated readings of an unchanged system count once

Clustering is deterministic, so with no new papers it gives the same result every night. In September four reports escalated four clusters during ten days with no new papers: one measurement, read four times. Reports also escalated the days since the PaperQA2 index was rebuilt (98, 105, 108) against a schedule that did not exist; by size per paper, the index was at 98% of its post-rebuild baseline.

What changed: escalation requires the vault to have changed between reports, and the index check measures size per paper.

## Three weeks unattended

In September I was away for about three weeks. All seven scheduled health reports arrived, none had a Critical finding, and every job status read ok. One checker run took about 660 seconds and still finished, the first real test of the longer time limit. The two problems I found on return were in the checker itself, the accented-filename bug and its log in a directory wiped at reboot, and it had noted both in its own report three weeks earlier.

## If I were starting again

- Have every scheduled job record its outcome where a second, independent check reads it, and treat a missing result as a failure.
- Put one wrapper in front of anything that spends money or writes to the vector store, and patch tools so destructive defaults raise errors.
- Give scheduled AI calls no tools, pass them untrusted text as data, and let plain scripts do the reading and writing.
- Keep a fix log from the first week, and have the health checker read it.
- Check every identifier and every claimed fix against its source: PubMed for a PMID, the file itself for a code change.
- Before acting on a metric, confirm what it counts and which way each setting moves it.
- Turn off self-updating for any command-line tool that scheduled jobs call, and have jobs locate it at run time.
