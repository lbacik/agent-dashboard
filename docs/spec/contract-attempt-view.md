# Contract Attempt view: spec

The contract Attempt page (`contract_attempt.html`) renders one Attempt of a
contract instance as a single action timeline, following the legacy Attempt
log page (`attempt-log-view.md` §6.2) instead of the two unrelated tables it
replaced (ADR 0018, amending ADR 0017).

## 1. Scope

- One merged timeline: Contract Events plus tool-call / model-output
  artifact actions, with an "open" action on the event row and the content in
  a slot under the row, "open call" / "open result" pairing included.
- The archive manifest below the timeline, collapsed, listing only the files
  no action refers to, with the complete manifest downloadable.
- The Activity widget's Now / Last call panes read from the same action
  model on contract 1.2 archives.
- A fallback for 1.0/1.1 archives without action fields keeps today's
  parsers (native event text, then the transcript) with heuristic
  `paired by order` pairs.

Out of scope: changes to the legacy Attempt log page.

## 2. Routes

All routes are `GET`, HTML only, behind the existing Host guard. `{name}`
is a managed instance name resolved against the in-memory fleet (never used
in argv); `{attempt_id}` is an opaque Attempt ID validated before any argv
exists (shape, then membership: the instance must have listed it).

| Route | Returns |
|---|---|
| `/instances/{name}/attempt/{attempt_id}` | Full page: header, merged timeline, collapsed manifest. Query: `level`, `event`, `q`, `page` |
| `/instances/{name}/attempt/{attempt_id}/artifact?path=…` | htmx fragment: preview of one manifest artifact, verified per slot. Query: `raw=1` for the unformatted text |
| `/instances/{name}/attempt/{attempt_id}/artifact/download?path=…` | The whole verified artifact as an attachment |
| `/instances/{name}/attempt/{attempt_id}/transcript?file=…` | htmx fragment: one transcript-derived Evidence fragment (fallback only). Query: `download=1` for the whole fragment |
| `/instances/{name}/attempt/{attempt_id}/manifest` | The complete archive manifest as a JSON download, served exactly as the authorized Attempt show reply carried it (re-serialized JSON equality: unknown fields and quarantined original values included) |

Entry point: the Attempt history row links to the Attempt page. Unlike the
history handlers (which read fleet state), these handlers call the gateway
on demand; the container ID comes from the fleet row for `{name}`.

## 3. Data sources

- **Header and manifest** come from `attempts show <attempt-id>` (with the
  sealed state, marked "still changing" while the Attempt is not sealed).
- **Contract Events** come from the `events.jsonl` member (kind `events`) of
  the archive, fetched with `attempts export <attempt-id> --path <path>`.
- **Action rows** on a 1.2 archive come from the show manifest itself (the
  `at`, `call_id`, `tool`, `origin`, `conversation` link fields), so no
  member bytes are needed to build the timeline. Artifact bytes are fetched
  only when the operator opens a slot.
- **Fallback actions** on a 1.0/1.1 archive come from the archive event rows
  naming Evidence files (or the transcript's synthetic rows when the events
  name none), paired FIFO per `(tool, thread)` and labelled
  `paired by order`. The fallback Last call shows the time-unknown note
  when the selected complete call has no parseable call timestamp. The
  transcript member is verified against its manifest entry first; its
  synthetic files are served only through the fragment path, which names
  the verified source and never claims an independent `sha256`.

## 4. Timeline rules

- **Action model.** One `tool_call` plus one `tool_result` sharing one
  equal, nonempty `call_id` is one paired action; every `model_output` entry
  is its own action. Missing, unmatched or ambiguous (duplicated) IDs stay
  separate: each renders its own row with its available slot and metadata,
  never silently FIFO-paired. Heuristics never fill a gap in an ID-based
  action.
- **Ordering.** Valid timestamps normalize to UTC; dated rows order
  chronologically, events before actions at a tie, then event line number /
  manifest index within each source. Rows with missing or invalid timestamps
  sort after dated rows in source order without implying chronology. An
  action takes its call timestamp, or its result timestamp when there is no
  call; fallback actions use their source event or transcript timestamp.
  Contract Events are preserved even when an artifact appears to describe
  the same activity.
- **Row layout.** Rows render under `#/Time/Level/Kind/Detail`: event rows
  carry their level badge (plain text for unknown levels) and action rows
  carry an `INFO` badge, matching the level filter's action-is-`INFO`
  semantics. Each action row shows the tool, conversation and origin
  tags when supplied, and an "open" action (`open call` / `open result` for
  pairs, `open` for model outputs). Call and result open together in slots
  under the row. Exact `call_id` pairs carry no `paired by order` note;
  heuristic fallback pairs do.
- **Paging and filters.** The merged action+event rows page at 200 rows with
  the shared level, event and text filters. An action row reads like the
  legacy page's tool rows: level `INFO`, and its artifact kinds
  (`tool_call`, `tool_result`, `model_output`) as event names, which the
  event select offers alongside the Contract Event names. The `q` filter
  also matches action tool, path, conversation, origin and kind. The hint
  under active filters counts the matching rows against all rows. The
  paging line reads `page X/Y, N rows, M events`.

## 5. Manifest panel

Below the timeline a closed `<details>` section lists the complement of
artifact paths no action refers to (so unknown kinds and unrepresented
artifacts stay discoverable), with sizes; every manifest artifact keeps its
Preview / download links. The complete-manifest download serves the show reply's manifest unchanged
(re-serialized JSON equality, unknown fields and quarantined original
values included); a path-filtered export is never assumed complete.

## 6. Verification and tolerance

- Every manifest artifact preview verifies per slot (size and `sha256`
  against its manifest entry, 256 KiB preview cap naming the true size,
  full verified download). An unsealed mismatch retries once, then shows
  the still-changing message; a sealed mismatch is a verification error
  without retry. One slot failure renders inline in that slot and leaves
  the sibling intact.
- Malformed or unknown replies render a clear message, never an exception;
  unknown fields are ignored. A validation failure confined to optional
  action metadata quarantines just those fields (with a warning banner) and
  re-validates the sanitized document; a failure in a path, kind, size or
  hash rejects the whole manifest.
- Nothing about the unsealed archive is kept between reads (the Sealed-only
  cache rule is unchanged).

## 7. Activity widget (1.2)

Now / Last call derive from the same manifest action model with the same
exact pairing. The refresh runs a fresh complete Attempt show for the
manifest, then one multi-member export for the selected previews (two
execs). The latest dated action (source-order tie-break) decides Now: an
unambiguous unmatched call reads as awaiting result, a paired call or a
model output means no active call was observed (not necessarily idle), and
an unmatched result or an ambiguous ID is never a running call (a
duplicated `call_id` quarantined while parsing the manifest stays
ambiguous). Last call
is the latest dated complete uniquely paired call by call time; with no
dated pair the latest complete pair in source order wins with a time-unknown
note. No actions means no activity observed. The 1.0/1.1 path keeps the
native-then-transcript behavior with `paired by order` only on heuristic
pairs. A running attempt whose show reply declares a contract older than
1.2 is remembered as 1.0/1.1 and later refreshes skip the show exec; a
manifest without action entries under a 1.2 (or unknown) contract is
checked again on every refresh, never pinned to the heuristic path.

## 8. Testing approach

- Parser tests use the pinned `agent-operator-contract` package data at
  test time (never copied): the `attempts-show-tool-calls` 1.2 fixture for
  both backends, plus synthetic variants for the edges the package fixtures
  do not cover (fallback, tie/missing timestamps, ambiguous IDs, 200-row
  paging, manifest and transcript downloads, isolated per-slot failures,
  malformed optional metadata, core-manifest rejection).
- `TestClient` fragment tests cover the Attempt page timeline (exact pairing
  without the heuristic note, per-slot preview verification, the collapsed
  manifest and its download) and the transcript fallback (verified source
  first, bounded fragment, provenance line).
- `tests/test_contract_parity.py` covers the Activity widget's Now / Last
  call panes from the manifest action model on both backends.
