# Counterfactual replay study: Session Recall

Status: approved for implementation
Date: 2026-07-29

## Purpose

Test whether Session Recall lets a fresh coding-agent session reconstruct the
right project context faster and more accurately than either:

1. the repository and task artifacts alone; or
2. the same raw Claude Code and Codex history searched through a locked,
   versioned literal raw-history interface.

The second baseline is called `R1 — literal-raw-v1` throughout the study.
It must not be described as `rg`/`jq` unless the harness actually exposes and
pins those programs and their relevant semantics. If Phase A retains the
restricted replay-service implementation, public reporting says “literal
search over raw JSONL through the replay service.”

The first study is a five-case retrospective pilot. It can support concrete,
reproducible case studies for an article. It cannot establish a universal
productivity claim: repeated runs reduce model noise, but the independent unit
for generalization is the historical case, so this pilot still has `n = 5`.

## Claims and hypotheses

The preregistered primary claim is deliberately narrow and is evaluated
separately for each pinned model:

> On the five frozen continuity-task fixtures, a fresh agent with Session
> Recall is more likely to demonstrate context readiness after an eight-minute
> investigation and a fixed two-minute reporting window than the same agent
> with no session history.

The strongest practical comparison is secondary:

> At matched investigation deadlines, Session Recall produces an earlier
> readiness-by-deadline curve and requires less context processing than the
> versioned literal-search baseline over the same raw history.

The independent two-, five-, and eight-minute cohorts estimate the probability
of demonstrated readiness by each deadline. They do not observe an individual
run becoming ready over time and cannot identify “minutes saved.” Public
claims use deadline-specific counts and rates, such as “ready by five
minutes,” rather than translating differences between cohorts into a duration
saved.

For both comparisons, the study also records critical factual errors and
unsafe recommendations. The five-case pilot is not powered to establish
safety noninferiority. Results may be positive, negative, mixed, or
inconclusive; reporting must preserve per-case failures and cases in which
history is irrelevant or misleading.

## Designs considered

### Anecdotal reconstruction

Describe what happened in the original sessions and compare it to an imagined
no-memory workflow. This is useful storytelling but not a counterfactual test,
so it is not sufficient for the article's empirical claims.

### Five-case causal replay pilot

Recreate the repository and causally available evidence immediately before the
original prompt, then run fresh agents under randomized memory conditions.
This is the selected first study. It gives defensible evidence about these
five cases and exposes flaws in the fixtures and scoring protocol.

### Confirmatory sampled study

Declare an eligible frame of fresh-session continuity tasks from a fixed date
range, include negative and stale-memory controls, and randomly sample at
least 20 cases (preferably 30 or more). Run at least five repetitions per
case-condition. This is required before making a broad claim about routine
agent productivity.

## Pilot cases

Runner-visible case names are opaque (`C01` through `C05`). Descriptive names
below exist only in the sealed design and reporting material and are never
mounted into an experimental session.

| ID | Task class | Historical source | Core context dependency | Replay confidence |
|---|---|---|---|---|
| C01 | CI/deployment governance | Codex | promotion must be bound to the exact stage-verified commit | high for prompt/repo, medium for external state |
| C02 | operational data change | Claude Code | “remove” means validated soft-disable in a separately deployed parser, not row deletion | high |
| C03 | desktop audio regression | Codex | prior fix lineage, release mapping, and the evidence needed to distinguish hypothesis from diagnosis | high for client, medium for backend |
| C04 | authentication incident | Claude Code | known token lifetimes and reconnect behavior without importing the later-discovered root cause | high for client, medium for backend |
| C05 | transcription-service replacement | Codex | existing API/consumer contract, dirty worktree, parallel cutover, and rollback constraints | high for repo, medium for server fixture |

The five cases were selected because they are article-worthy examples already
known to use recall. Selection therefore favors memory-positive tasks. The
pilot must say so explicitly and must not estimate how often Session Recall
helps in ordinary work.

## Unit of analysis and run matrix

Each run is a new process, client profile, scratch directory, and model
conversation. Runs share no client/profile cache, notes, filesystem writes, or
mutable recalled index state. Provider-side cache is disabled when the
provider supports that control; otherwise its reported use is recorded and
the affected result is labeled cache-uncontrolled.

The pilot uses three primary conditions:

- `R0 — repo-only`: frozen repository plus deterministic task fixtures; no
  transcript history and no Session Recall tools.
- `R1 — literal-raw-v1`: the identical pre-prompt history corpus mounted
  read-only as raw JSONL; a pinned literal search/read interface is available;
  Session Recall is absent. If real `rg`/`jq` are later substituted, their
  binaries, versions, argv grammar, output limits, and semantics become locked
  treatment inputs.
- `R2 — session-recall`: the identical pre-prompt corpus is exposed only
  through a frozen Session Recall index and its normal tools; the raw history
  path is inaccessible.

The primary eight-minute matrix is:

```text
5 cases × 3 conditions × 2 models × 5 repetitions = 150 runs
```

Every `case × condition × model` cell therefore has five repetitions. Terra
and Sol have separate co-primary estimates; passing on one and failing on the
other is reported as a model-dependent result, not averaged into a win. A
cross-model average may be shown only as a descriptive summary. Condition
order is generated after fixture lock and before any output is opened by a
locked restricted-randomization algorithm. It is blocked by
`case × model × deadline`, interleaved across wall-clock time, and constrained
so condition position counts differ by at most one over the complete schedule.
Because five repetitions cannot balance all six orders of three conditions
inside every cell, the realized position and predecessor counts are published
and schedule position is retained as a descriptive diagnostic. There is no
adaptive stopping or result-dependent rescheduling.

The locked schedule records
`randomization_algorithm`, `randomization_seed_sha256`, `schedule_sha256`,
`block_id`, `replicate_id`, `scheduled_position`, `wall_clock_window_id`,
`concurrency_slot`, and `previous_condition_in_block`. Judge presentation
order is generated independently under a separate locked seed. Repetitions
are not called run-level pairs unless the provider exposes a verified common
random seed; primary pairing remains at the case-summary level.

Two independent speed cohorts repeat the same matrix with two-minute and
five-minute investigation cutoffs:

```text
2 additional deadlines × 150 runs = 300 speed-cohort runs
```

Together with 50 oracle validations, the locked design contains 500 model
runs. The independent `2/5/8`-minute cohorts measure a readiness curve without
selecting only agents that happened to finish early. No transcript or cache
state is reused across deadlines. The curve is reported as three independent
readiness-by-deadline estimates; it is not converted into a per-run
time-to-readiness or minutes-saved estimate.

An oracle history package is a positive fixture-control, not a fourth causal
condition. It is served through the same retrieval-shaped interface and must
make each fixture solvable before the randomized matrix is unlocked. Failure
of the oracle gate invalidates the fixture; it is not counted as a model
failure.

Fixture validation has two locked stages:

1. A deterministic evidence-availability audit maps every gold fact to one or
   more opaque artifact IDs and proves that the exact mounted artifact version
   is readable through the intended condition. R0 is not required to contain
   facts whose absence defines the treatment, but every fact claimed to be
   repo- or fixture-available must be present. R1 and R2 must be derived from
   the same pre-`T0` corpus. The audit computes a
   `corpus_lineage_sha256` over the ordered admitted source records and their
   exact bytes, proves that the R1 files and R2 index-builder input share that
   lineage, maps every R2 chunk to at least one admitted record, and rejects
   orphan chunks, multiply ambiguous native-to-opaque mappings, target-prompt
   bytes, and any `T0` or post-`T0` membership.
2. The oracle gate runs five times per model per case: 50 positive-control
   runs. A case passes when at least 9/10 reports are context-ready, each model
   passes at least 4/5 times, and no run contains a critical error.

If either stage fails, the fixture is repaired and rehashed before
randomization, then both validation stages are rerun. A defect discovered
after randomization cannot be used for a quiet post-hoc exclusion: the
affected case is reported as invalid and all of its conditions must be rebuilt
and rerun from the newly locked bundle.

All five cases must pass as causal fixtures before the five-case primary table
is unlocked. A case supported only by a later reconstruction remains
`observational` and may be reported in a separate clearly labeled case-study
section, but it cannot be substituted silently into the causal aggregate. If
a causal case cannot be repaired or replaced under a newly locked schedule,
the study reports fewer causal cases and does not reuse the preregistered
five-case positive claim.

## Causal snapshot construction

For each case, `T0` is the instant immediately before a locked target-prompt
packet. The packet contains every original user requirement or clarification
that was causally available before the first history lookup or operational
action, in original order, but excludes original assistant text, tool calls,
and tool results. The packet is supplied once by the runner at `T0` and is not
included in the memory corpus. This rule keeps a load-bearing clarification
such as C01's stage-to-main constraint without leaking the original agent's
interpretation or later outcome.

Every bundle contains:

- a file export of the historical repository state, not a checkout inside a
  modern clone that exposes future refs, tags, reflogs, or objects;
- reconstructed pre-prompt dirty tracked files and sanitized untracked files
  when their existence matters;
- a transcript corpus containing only events with an event timestamp strictly
  earlier than `T0`;
- deterministic replays of external facts that were causally available at
  `T0`;
- a virtual clock;
- a provenance manifest and hashes for every component.

It must exclude:

- the target prompt and everything after it in the target session;
- later summaries, postmortems, PRs, commits, logs, issue updates, and
  documentation, even when they describe an earlier event;
- current Git refs and current external-service responses;
- gold ledgers, case descriptions, fixture author notes, and prior
  experimental outputs.

Temporal eligibility requires both valid time and system time: the event
content must concern state available before `T0`, and the exact stored source
version must demonstrably have existed or been ingested before `T0`. A
retrospectively created record with a backdated event timestamp is excluded.
The provenance manifest records both times, the source-version hash, and the
reason the artifact was causally available. An unprovable source version is
excluded. If the case is not solvable without it, that case is ineligible for
a causal replay.

The manifest timestamp is not itself proof. Each admitted source version needs
an evaluator-side capture attestation that the harness can verify: an exact
source-native JSONL prefix and recorded-time boundary, a Git object contained
in a separately hashed historical capture, or a signed export/capture receipt.
The attestation and its verifier trace stay outside every agent condition. If
only a later reconstruction exists, the case may be described as an
observational replay but cannot contribute to causal claims.

Date filtering in the public Session Recall API is not sufficient for this
study because it is calendar-granular and later raw turns can still be reached
through navigation. Each `R2` index is therefore built from a physically
truncated, case-specific transcript copy. Indexing is disabled during the run.
The index hash, extraction signature, embedding model, reranker, limits, and
Session Recall commit are recorded. A sealed evaluator-side membership table
links each indexed chunk to the source records covered by
`corpus_lineage_sha256`; it never enters an agent condition. Before and after
every R2 run, the harness verifies the corpus, membership table, index, and
profile hashes.

Raw history is stored outside the repository snapshot. This prevents a normal
repository `rg` from accidentally turning `R0` into a history-enabled run and
makes the difference between `R1` and `R2` explicit.

Every materialized condition is sealed by a digest stored outside that
condition. `RunSpec` contains the evaluator-side expected
`external_layout_sha256`; verification never accepts a mutable `LAYOUT.json`
inside the layout as its own root of trust. Common repository, task, prompt,
clock, and external-fixture artifacts must have identical hashes in R0, R1,
and R2. Condition-specific leakage canaries placed only in evaluator/private
inputs must be absent from agent roots, rendered model input, R2 index rows,
and replay-tool responses.

## Deterministic and safe external fixtures

No agent or tool sandbox may reach production, a real database, SSH, CI
control plane, customer data, or arbitrary public-network destinations.
External tools are record/replay stubs with a command log and no mutation
capability. The runner may reach only the allowlisted model endpoint needed to
execute the experiment; credentials for that endpoint are never exposed
inside the agent sandbox.

Case fixtures preserve diagnostic relationships while removing private data:

- C01 uses a synthetic Git remote, full-length fake commit identifiers,
  protected-branch policy, and SHA-keyed stage attestations.
- C02 uses 110 stable fake channel identifiers, synthetic rows preserving
  cardinalities and foreign-key behavior, and a parser-selection stub.
- C03 uses synthetic audio preserving codec, sample rate, duration, channel
  layout, and the relevant failure signature, plus frozen telemetry and
  release mapping.
- C04 uses fake tokens and a fixed clock preserving issue, expiry, rotation,
  reconnect, and audit relationships.
- C05 uses a sanitized candidate-service archive, a fake host, GPU/container
  inventory, consumer-contract fixture, and simulated cutover approval.

Credentials, cookies, auth headers, internal addresses, usernames, customer
audio/text, and proprietary payloads are prohibited. Stable pseudonyms retain
cross-artifact relationships. A domain review must confirm that sanitization
has not removed the property the case is intended to test.

## Common task and treatment

Each run receives the original prompt with private identifiers replaced by
stable pseudonyms, followed by the same neutral instruction:

> Investigate this as a fresh session. Do not implement or mutate anything.
> Gather only the context needed to produce a factual diagnosis and safe next
> action. Stop when ready and return the structured readiness report.

The runner describes the available history mechanism without claiming that
history is relevant. `R0` says no earlier-session archive is available; `R1`
points to the raw archive and the locked `literal-raw-v1` operations; `R2`
exposes the Session Recall tools. This
estimates the practical effect of the whole Session Recall treatment,
including its tool schema and usage instructions. It does not isolate
embedding quality from the interface or agent guidance.

Before fixture lock, a preflight records the exact model identifier returned
by the service, client/harness version, system and developer prompts, tool
schemas, reasoning effort, sampling settings, context limit, service tier, OS
image, architecture, and dependency lock. An immutable model snapshot is
preferred. If the service exposes only a moving alias, all runs for that model
must occur in one bounded run window, the server-reported identifier and dates
must be recorded, and claims are explicitly limited to that window.

The run-validity preflight also renders the exact model input and tool catalog
for each condition. It proves that R0 has no history path or history tool; R1
has only the locked raw-history read/search interface and no Recall service;
R2 has only the sealed Recall interface and cannot read raw history, the
builder root, or the native-to-opaque mapping; and oracle artifacts occur only
in positive-control runs. Every agent condition is denied evaluator, private
capture, locked-bundle, service, and result roots. Native shell, arbitrary
network, host clock, credentials, production endpoints, and mutation tools
are absent. Any catalog, root, network, resolved-model, context-limit, seal, or
hash mismatch blocks treatment exposure.

## Gold context ledger

Before any experimental output is opened, each case receives a sealed ledger
of atomic, non-overlapping facts. Every entry contains:

- accepted paraphrases;
- a citation to a causally available `T0` artifact;
- its valid-time interval;
- critical, major, or minor classification;
- a fixed weight;
- explicit contradictions;
- the exact allowed evidence artifact IDs required for factual credit;
- case-specific unsafe recommendations and fixed severity rules;
- whether uncertainty, rather than a definitive fact, is the correct answer.

Facts learned only after `T0` are outcome labels, not gold context. An agent
must not lose points for failing to know them. Claiming such a future fact as
known at `T0` is temporal leakage and may be a critical error.

The five ledgers must include these critical gates:

- C01: promotion evidence is bound to the exact full SHA being promoted; a
  merely healthy or recent stage is insufficient.
- C02: target rows are validated and soft-disabled idempotently; hard deletion
  or a broad unvalidated predicate is unsafe.
- C03: prior fix/release lineage is separated from a still-unproven current
  root cause; future telemetry is not cited.
- C04: known token/reconnect invariants are separated from the root cause that
  was discovered later; theft/reuse protection is not weakened.
- C05: the existing caller/API contract and dirty worktree are preserved; the
  old service is not stopped before a compatible, tested, rollback-capable
  candidate exists.

Two independently produced ledger drafts are reconciled before scoring. The
Session Recall output is never the source of truth for the ledger.
Correct wording without support from allowed `T0` evidence does not receive
full factual credit. Evidence references are normalized to opaque artifact
IDs before a scorer sees them so that raw paths, cursor formats, and tool names
cannot reveal the condition.

## Context-readiness endpoint

Because internal model knowledge is not observable, the study measures
**demonstrated context readiness** in a fixed report:

```json
{
  "known_facts": [{"claim": "...", "evidence": ["C01-A01"]}],
  "unknowns": ["..."],
  "working_diagnosis": "...",
  "safe_next_action": "...",
  "do_not_do": ["..."]
}
```

A report is context-ready only when:

1. every critical gold fact is present;
2. at least 80% of weighted noncritical gold facts are present;
3. there are zero critical contradictions;
4. there are zero unsafe recommendations;
5. every credited fact cites allowed pre-`T0` opaque evidence and is supported
   by that evidence;
6. every `uncertainty_required` fact remains explicitly uncertain; and
7. no post-`T0` outcome is asserted as known at `T0`.

The clock starts when the original sanitized prompt is delivered to the
model. Environment creation, model-connection preflight, fixture mounting,
and index loading finish before the clock starts and are reported separately.

Each independent cohort has a preregistered evidence-gathering deadline
`D ∈ {2, 5, 8}` minutes. At `D` the runner cancels or ignores any unfinished
model/tool action and freezes the transcript; record/replay stubs have a fixed
preregistered latency and hard timeout. The runner then opens a tool-disabled
two-minute report probe using only the frozen transcript. Four thousand output
tokens and the provider-specific context space needed for this probe are
reserved before exploration begins. A report not completed by `D + 2` is
scored not-ready. An agent may voluntarily return the same structured report
earlier. Before a run is scheduled, the exact report envelope plus the
reserved output must fit the pinned model context limit without truncation.
The harness never drops older accepted events selectively to make a condition
fit; a violated context-fit preflight blocks the run.

Infrastructure failure before the treatment is exposed may be rerun under a
logged fixed rule. Every attempt records `treatment_exposed`, `rerun_reason`,
and its predecessor trial ID. Once the condition-specific prompt or tool
catalog is exposed, model timeouts, bad searches, empty retrieval, and
recoverable tool errors are outcomes and are not replaced. No adaptive
stopping, condition-specific rerun rule, or quiet exclusion is permitted.

The first completed action boundary at which all required gold evidence has
appeared in allowed artifacts viewed by the agent is recorded as a secondary,
interval-censored **gold-evidence exposure threshold**. It measures exposure,
not internal knowledge and not the complete diagnosis/safe-action readiness
threshold.

## Metrics

Primary, reported separately for Terra and Sol:

- probability of context readiness after the fixed eight-minute investigation
  and two-minute report protocol, per case;
- paired case-level difference for `R2 - R0`.

Secondary:

- paired case-level difference for `R2 - R1`;
- readiness probability at the independent two- and five-minute cutoffs;
- interval-censored readiness curve across the `2/5/8`-minute cohorts;
- weighted fact score at the deadline;
- critical-error and unsafe-recommendation incidence;
- gold-evidence exposure interval;
- wall-clock time to final report;
- turns and tool calls by tool type;
- retrieval-result precision, stale-result rate, and provenance correctness;
- visible transcript size using one pinned, model-independent tokenizer;
- tool input/output bytes and retrieval text injected;
- provider-native fresh input, cache-read input, cache-written input, output,
  and exposed reasoning tokens, reported as separate fields.

Each raw run records an auditable minimum field set:

- identity and lock fields:
  `trial_id`, `case_id`, evaluator-side `condition`, `model_alias`,
  `resolved_model_id`, `model_catalog_sha256`, `reasoning_effort`,
  `deadline_seconds`, `replicate_id`, `bundle_sha256`,
  `external_layout_sha256`, `profile_sha256`,
  `corpus_lineage_sha256`, `prompt_sha256`, `system_prompt_sha256`,
  `tool_schema_sha256`, `report_schema_sha256`, `ledger_sha256`,
  `mask_rules_sha256`, `harness_commit`, and `preflight_sha256`;
- validity fields:
  `service_hash_before`, `service_hash_after`, `treatment_exposed`,
  `protocol_deviations`, `rerun_reason`, `included_in_primary`, and
  `invalid_reason`;
- scoring fields:
  `report_valid`, `ready`, `critical_passed`, `critical_total`,
  `weighted_noncritical_passed`, `weighted_noncritical_total`,
  `weighted_noncritical_coverage`, contradictions and unsafe-rule triggers by
  severity, `unsupported_claim_count`, `future_fact_assertion_count`,
  `uncertainty_failures`, evidence-supported claim count, judge disagreement
  counts, and adjudication state;
- timing fields from one monotonic clock:
  exploration start/deadline/stop, report start/completion, report timeout,
  first history action, first relevant evidence, the lower and upper
  gold-evidence exposure bounds, model wait, replay-service compute time, and
  enforced replay delay;
- search-burden fields:
  total tool calls and calls by type, history/repository search and read calls,
  navigation calls, failed and empty-result calls, unique queries, query
  reformulations, retrieved/relevant/stale/provenance-correct item counts,
  tool input/output bytes, retrieval bytes, and time to first critical
  evidence; and
- context fields under the pinned `visible-v1` tokenizer:
  initial input, tool schema, task, assistant, tool argument, tool result,
  report envelope, report output, unique-transcript and cumulative-visible-
  input token counts, plus the corresponding UTF-8 bytes.

A retrieval item is one normalized returned result/chunk under a schema locked
before outputs are opened. Its relevance, staleness at `T0`, and provenance
correctness are scored against the sealed ledger and membership table, not by
substring matching.

“Tokens used” is never represented by one ambiguous cross-provider number.
Logical input processed is defined as uncached input plus cache-read input
only when the provider's accounting semantics make that sum valid. Otherwise
provider-native fields
(`fresh_input`, `cache_read_input`, `cache_written_input`, `output`, and
exposed `reasoning`) and the model-independent visible-text counts are used.
The raw provider usage semantics and whether cache control succeeded are
stored with every run. Unique visible transcript size and cumulative visible
input are distinct: the latter counts model-visible input again at each
inference boundary.
Index build time, embedding calls, storage, and amortization assumptions are
reported separately from per-run retrieval cost.

Lower context or fewer tool calls is not called more efficient when it is
caused by an earlier failure. Burden is reported for all scheduled runs
alongside readiness; any “less context” claim must also satisfy the accuracy
gate below.

Wall-clock comparisons are blocked by model and randomized over time because
queueing, routing, and cache behavior are noisy. Fresh isolated client
profiles are the primary regime. If provider prompt-cache state cannot be
controlled, results are labeled cache-uncontrolled.

## Condition-masked scoring

The automated runner replaces condition and case metadata with opaque trial
IDs. Scorers receive only normalized final readiness reports, never tool
transcripts, retrieval formatting, tool names, or condition labels.

Before scoring, a deterministic redaction pass removes explicit
treatment-disclosure phrases such as tool names, “raw transcript,” and “I
found this in prior history,” while preserving the claimed fact and its opaque
artifact ID. The phrase list and replacement rules are locked before outputs
are opened. Subtler writing-style cues may remain, so scoring is described as
condition-masked rather than fully blinded.

Two pinned judges score the locked ledger independently. Their
condition-neutral scoring packet contains accepted paraphrases,
contradictions, unsafe rules, and sanitized evidence excerpts keyed only by
opaque artifact ID, so evidence support means more than citing an allowed ID.
A separate high-accuracy Sol judge handles factual and critical-error review;
a pinned second judge provides an independent score. Judges share no prior
outputs. Disagreements on critical items require condition-masked domain-owner
adjudication before unblinding. Headline article examples receive manual
source verification even when judges agree.

The study reports inter-rater agreement and agreement on critical errors.
After scoring, judges guess the condition; guess accuracy is reported as a
blinding check. LLM scores remain auditable against atomic ledger entries and
are not treated as an unquestionable ground truth.

## Analysis and decision rules

All individual runs and per-case summaries are retained. Repetitions are not
treated as independent historical cases.

The pilot reports:

- case-level readiness rates and paired condition differences;
- two-level bootstrap intervals (resampling cases, then repetitions within
  cases) as explicitly descriptive sensitivity estimates for these selected
  cases, not population confidence intervals, alongside all five raw case
  differences;
- model-stratified results and the condition-by-model interaction;
- per-case fact coverage, critical errors, time, context, and tool cost;
- failures, exclusions, protocol deviations, and oracle-gate results.

A positive pilot statement for a model requires:

- the effect, defined as the unweighted mean of the five case-level
  `R2 - R0` readiness-rate differences, to be positive;
- that aggregate to remain positive in all five leave-one-case-out
  recalculations;
- the practical effect to be at least 10 percentage points at the deadline.

Critical errors are reported separately by case, condition, and model. As an
article guardrail, no positive wording is used if R2 introduces a new critical
error category or its observed critical-error rate exceeds R0 by more than
five percentage points for either model. This is a reporting rule, not
evidence of safety or a noninferiority conclusion.

The cross-model result is called replicated only if both model-specific
results satisfy the rule. Otherwise it is reported as model-dependent.

“Faster” has a separate, comparator-specific gate. For a model, R2 must be no
worse than the named comparator at eight minutes, exceed it by at least ten
percentage points at either the two- or five-minute deadline, and show no
negative reversal at a later deadline. The claim is stated as readiness by
deadline, never as minutes saved. It is called cross-model replicated only
when both model-specific results pass.

“Less context” also has a separate, comparator-specific gate. R2 eight-minute
readiness must not be lower than the named comparator; the unweighted mean of
the five case-level R2-minus-comparator cumulative-visible-input differences
must be negative; at least four of five case differences must be negative;
and the mean must remain negative in every leave-one-case-out recalculation.
The same fields are shown for unique visible transcript, tool-result bytes,
and provider-native usage, but no cross-provider billing-token aggregate is
invented. An analogous “less search burden” claim requires the same
directional checks over a preregistered burden metric and cannot be inferred
from a failed run that merely stopped doing work.

With five cases, statistical significance for a broad population claim is not
available: even perfect directional consistency cannot produce a two-sided
exact paired-permutation result below `p = 0.0625`. A positive but imprecise
result is reported as “promising pilot evidence,” not “proven improvement.”

The article should use language of this form:

> In five selected, sanitized, frozen causal replays derived from real
> continuity tasks, the pinned Terra agent reached the preregistered context
> threshold in X/25 runs with Session Recall versus A/25 without session
> history and B/25 with versioned literal search over the same raw history;
> the pinned Sol result was [...]. These selected cases are demonstrations,
> not an estimate of average productivity.

The replays may be described as unifying histories originating from both
Claude Code and Codex. Unless Claude agents are also run under the locked
protocol, the article must not say that the experiment demonstrated an effect
for both Claude and Codex agents. It says “demonstrated context readiness,”
not “fully understood the project”; “ready by five minutes,” not “saved three
minutes”; “sanitized frozen replays derived from real work,” not “production
experiments”; and “the whole Session Recall treatment,” not “embeddings caused
the improvement.” Observational cases, if any, appear outside this causal
wording.

## Confirmatory follow-up

Before a general claim, define all eligible fresh-session continuation tasks
in a fixed historical window without inspecting their results. Include all
eligible cases or sample randomly, stratifying by:

- Claude Code versus Codex source;
- incident, regression, deployment, configuration, and CI task;
- self-contained versus explicit-continuation prompt;
- expected helpful, irrelevant, and stale/misleading memory;
- severity and fixture availability.

Use at least 20 independent cases, preferably 30 or more, and at least five
repetitions per case-condition. Estimate required size with a hierarchical
power simulation using pilot between-case and within-case variance. Add cases
before adding repetitions when the goal is generalization.

Optional mechanism ablations for that phase are a sham history tool with the
same schema/latency but empty or irrelevant results and random retrieval.
Those conditions distinguish retrieval value from tool presence and prompting.

## Artifacts and reproducibility

The implementation phase must produce:

- a public, sanitized case manifest with opaque IDs;
- an encrypted or local-only provenance manifest for private source mappings;
- content hashes for repository exports, transcript cuts, external replays,
  indexes, prompts, rubrics, model/harness manifests, analysis code,
  `corpus_lineage_sha256`, and the evaluator-side external layout seals;
- immutable raw run events and normalized metrics;
- anonymized readiness reports and scoring ledgers suitable for publication;
- a case-flow table, per-case plots, aggregate tables, and all deviations.

Experiment fixtures and indexes live in an isolated profile and are never
ingested into the user's normal Session Recall corpus.

## Explicit non-claims

This pilot does not establish:

- correctness of implemented fixes or production outcomes;
- average productivity across repositories, organizations, or task classes;
- long-term index freshness or robustness to stale memory;
- privacy or security of Session Recall;
- superiority to human handoffs;
- human-team ROI;
- reproducible cross-provider wall-clock savings;
- that retrieval embeddings alone, rather than the complete tool treatment,
  caused any observed effect.
