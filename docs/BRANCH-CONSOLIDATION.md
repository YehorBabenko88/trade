# One canonical main per module

Status: proposed acceptance policy, 2026-12-14. **NO_GO / RELEASE HOLD**.
This document authorizes preparation and review in `codex/*` / `claude/*` only.
It does not authorize main merges, deletion, force pushes or protection changes.

## Meaning of consolidation

The four runtime modules are unified-system, bybit-cluster-grid, math and
Terminan. Each must eventually have one canonical, buildable `main`. This does
not mean blindly merging every branch, keeping every duplicate implementation,
or deleting all other refs. Donor repositories and the custody archive are
preservation sources, not additional runtime modules. Preservation of Git
history is distinct from adoption and from preservation of installed user data.

The ownership charter is [ARCHITECTURE-4-MODULES.md](ARCHITECTURE-4-MODULES.md).
Grid owns compute distribution and cluster authority; Math owns computation and
strategy execution; UNI owns infrastructure and installation; Terminan owns UI
and user control. Older six-module assignments must not override this boundary.

## Required sequence

1. F (#156) snapshots **all** advertised branches and PR heads in all seven
   repositories with UTC time, full SHA and collection errors/pagination status.
   Historical counts (1059 branches / 702 PRs) are not current coverage evidence.
   Preserve original refs and verify a restorable bundle or equivalent immutable
   custody with commit/tree/blob reachability. Missing objects remain UNKNOWN.
2. For every ref record merge bases, ancestry, unique commits and unique functional
   changes against BOTH current main and the selected candidate. Record source
   file/symbol, canonical owner, target SHA/path, dependency, disposition and
   evidence. Dispositions: ADOPT, ALREADY_PRESENT, SUPERSEDED, NOT_ADOPTED,
   BLOCKED. Every non-adoption requires a reason and independent review. Ancestry,
   patch equivalence, age or a closed PR alone does not establish semantic parity.
3. J (#175) pins a four-repository cohort and dependency DAG. Module owners prepare
   one integration candidate per module. Resolve conflicts individually, retain
   complementary behavior, and integrate each accepted change once. No blanket
   ours/theirs resolution. Reconcile main AND all other inventoried source lines;
   main-versus-one-candidate comparison alone is insufficient.
4. Record full PRE/POST suites in the same environment, compare failing test IDs,
   and run new regression tests against the unfixed parent (inverse check).
   A known baseline failure needs an explicit owner/disposition; an unchanged
   failure does not become PASS. Separate PASS, FAIL, ERROR, SKIP and NOT_RUN.
   Build/install exact candidate artifacts, test versioned producer/consumer
   contracts and import boundaries, and verify migration/rollback paths. F audits
   independently; J cannot approve its own integrated result.
5. Before any future main PR is approved, recheck source and target SHAs, required
   hosted checks for that exact head, unresolved registry entries, compatibility,
   artifact digests and rollback instructions. Source movement invalidates the
   affected evidence. Dependency order follows the pinned API DAG, not a fixed
   repository-name order. Publish four exact refs as one cohort.
6. A main merge requires a separate authorized decision. Installation, physical
   kill-1/kill-2 acceptance, release and donor-data retirement have separate gates.
   Local simulated clusters and fixture restores cannot satisfy physical gates.
   Branch/repository deletion requires a later explicit authorization and the
   preservation/retirement gates in #115. No automatic cleanup or mass PR closure.

## Agent ownership and acceptance

| Existing thread | Deliverable / boundary |
|---|---|
| UNI F #156 | Full ref/PR registry, custody proof, per-capability dispositions; retain this duty alongside coordination/secrets work |
| UNI J #175 | Four candidate refs, dependency DAG, integration/build receipts and per-module main-PR plan; no self-approval |
| UNI B #152 | Grid main/candidate reconciliation including FloatingLeader; prepare candidate, do not wire directly into main |
| Math A #143 | Math main/candidate conflicts, compatibility shim and API registry; consume F's remaining-ref inventory |
| UNI E #155 | Grid cluster ownership / UNI infrastructure migration; no second authority; no destructive donor removal |
| CODEX-F #122 | Independent exact-head CI, imports/contracts, artifact and regression audit; Math owns strategy engine |
| UNI I #174 | Physical install/failover and DB readiness evidence, separately from synthetic tests |
| Module owners under J | UNI and Terminan all-ref reconciliation plans and regression matrices; do not assume main already includes candidates |

Every handoff identifies one owner, exact input/output SHAs, owned paths, upstream
contract version, acceptance commands and blocked dependencies. Clarify overlaps
before edits; do not repeat another agent's implementation. Missing coverage or
an unavailable original data source remains a blocker with a named next action.
