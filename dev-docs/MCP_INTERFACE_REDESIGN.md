# How much of Epimemer should an agent see?

**Agreed plan · 22 December 2026 · Epimemer 0.5.6**

Can we reduce the context an agent spends finding and using the right tool
while preserving the work it can finish? Start with measurements from the
three harnesses we support first, Claude Code, Codex CLI and Antigravity IDE.
Keep all 60 tools. Make the offline measurement repeatable, then shorten
`reflect` and `search` first. Investigate overlap only when agents confuse
tools. [Profiles are parked](#parked-a-smaller-selection).

**For reviewers.** Pick a harness you use, try the [comparison](#compare-harnesses)
and return the [review notes](#what-to-send-back). A report that a smaller
catalog makes your work harder is particularly useful. You can review the
design without running a model.

## Changed in the second review

**One check remains open.** What does a current Antigravity IDE session
show the model, and does it warn or refuse at 60 tools? See
[step 2](#2-settle-what-reaches-the-model-on-each-client). The result could
reopen profiles. We can start the offline work now.

## What we measured

The [tool reference](../INTEGRATION.md#available-tools) describes the full
interface. These figures are a snapshot of version 0.5.6, in characters.

| What was counted | Full | First trial | Revised trial | With `record_contradiction` |
|---|---:|---:|---:|---:|
| Tools | 60 | 20 | 23 | 24 |
| Serialized MCP definitions, including schemas | 157,797 | 80,297 | 83,617 | 84,795 |
| Codex discovery descriptions, checked in CLI 0.179.0 on 22 December 2026 | 277,707 | 104,258 | 115,088 | 118,732 |

All trials filter the same catalog by name offline. The 24-tool trial
removes 36 tools and about 46% of the serialized text. These are two views
of the same tools. Neither measures tokens charged on a turn.

Epimemer supplies 2,799 characters of [rules](../epimemer_prompts/RULES.md)
as server instructions. Tool descriptions total 57,874 characters. Input
schemas total 84,482, including 52,282 in description fields. The descriptions
of `expected_graph` and `judge_token` account for 4,345 and 2,133 respectively.
The whole parameter definitions take 8,635 and 4,239 characters.

Four definitions total 44,979 characters as a serialized list.
All four remain in every trial.
Check which parts survive the client's conversion before shortening them.

| Tool | Tool description | Descriptions inside the input schema |
|---|---:|---:|
| `reflect` | 7,828 | 515 |
| `search` | 4,424 | 2,639 |
| `apply_reflection` | 120 | 12,280 |
| `store_decomposition` | 806 | 9,802 |

`reflect` and `search` are the only two descriptions longer than 4,096
characters, the default search length [reported by Anthropic](#two-kinds-of-client).

In a sample of 1,881 logged calls from 21 November to 22 December, 22 tools
appeared. The ten most frequent accounted for 94% of calls. One log supplied
1,510 calls and included excessive use of `find_nodes`. Frequency alone tells
us little about the value of a rare operation such as reversing a merge.

The five most called tools are `segment`, `store_decomposition`, `supersede_by`,
`find_nodes` and `search`. Using the [same list format](#1-make-catalog-measurements-repeatable),
their definitions total 29,559 characters. With `reflect` and
`apply_reflection` the seven total 53,981. These are comparison sets.
Call logs do not tell us which definitions a session fetched or how often.

### Results after shortening seven definitions

**Offline check, 22 December 2026, FastMCP 4.2.2.** All 60 tools remain
available. The longest description is `reflect` at 3,632 characters. The
rules remain at 2,799. A literal, case-insensitive search of the first
4,096 characters found the intended tool for [21 of 21 phrases](../tests/mcp/test_tool_descriptions.py),
up from 15. This check cannot predict client ranking.

| [Compact JSON lists](BENCHMARKS.md#mcp-catalog-size) | 0.5.6 characters | Revised characters |
|---|---:|---:|
| All 60 tools | 157,797 | 135,984 |
| Seven comparison tools | 53,981 | 32,168 |
| `reflect`, `apply_reflection` | 24,423 | 13,777 |
| `segment`, `store_decomposition` | 16,175 | 9,179 |
| `search`, `find_nodes` | 11,437 | 7,711 |
| `supersede_by` | 1,949 | 1,504 |

Reading both updated guide sections once adds 827 characters of compact
JSON compared with the earlier sections. The change in lookup frequency,
retries and billed tokens remains unknown. The two longer tool openings
carry the input keys for clients that omit parameter comments.

## Two kinds of client

Measure two ways of loading tools. A client may send definitions up front,
fetch them on demand, or mix the two. Record the mode for the session.
A server sending a catalog to a client tells us little about what the
client sends to the model.

**Evidence as of 22 December 2026.** Checked means observed here or verified
in versioned code. Reported means a vendor, another reviewer or an issue
author described it. The date applies to every row and the checks below.
[Sources](#sources) give the versions where available.

| Client and version | Evidence | What reaches the model |
|---|---|---|
| Claude Code 2.1.341 | Checked in a resumed session, default search settings | The rules arrive once and complete. The model sees every tool name and no descriptions. It fetches a whole definition by name or by keyword. Keyword search read the start of a description and missed its end and the parameter names. Details are under [Claude Code checks](#claude-code-checks). |
| Claude Code 2.1.296 and later | Reported by Anthropic | Tool search can match description text. By default it searches the first 4,096 characters. Server instructions and up-front descriptions have the same default limit. A fetched description can reach 16,384. Check overrides. |
| Codex CLI 0.179.0 | Checked in a resumed session | The agent filtered the catalog in JavaScript. It could return names, selected fields or whole entries. It saw a short server heading separately. It could not verify a separate full copy of the rules at initial startup. |
| Antigravity IDE, guide unversioned | Reported by Google | By default the model sees names and a directory path. It can read schemas on demand. The client can load selected tools up front. If it cannot save schemas, it loads the server's tools up front. The guide describes an instructions file. Whether the model reads it remains open. |
| Antigravity CLI, cache writer version unknown | Checked on disk, files dated 26 November 2026 | Two cached catalogs each have 60 JSON files and an instructions file. Each JSON file has a name, description and parameters. Neither cached `reflect` has `only`. This confirms disk storage in the CLI. It tells us nothing about the IDE prompt, warnings or simultaneous tool count. |
| Antigravity IDE 1.107.0 | Reported on 7 May 2026 | One server offering over 100 tools was rejected. This cannot distinguish a per-server cap from a shared cap. It establishes no current limit or warning at 50. |

### Codex checks

**Checked, Codex CLI 0.179.0, 22 December 2026.** The agent chooses the
fields and the number of results in its JavaScript filter. Each entry has a name and a description.
The description includes the parameter declarations and the server rules.
A name filter for `__list_` found three tools. Searching descriptions for
`name_contains` found two. Searching for `expected_graph` found all 60,
because the shared rules mention it. Search just the declarations to check
which tools take a parameter.

All 60 full entries contained the complete 2,799-character rules. For the
same two matches on `name_contains`, returning just the names took 63
characters of compact JSON and included no rules. Returning the full entries
took 7,687 characters and included two copies. The difference also includes
tool descriptions and parameter declarations. These are output sizes,
not billed tokens. A [report on Codex CLI 0.155.1](#sources)
describes a different mode with eight ranked results. That limit did not
apply to this check.

**Checked, Codex CLI 0.179.0, 22 December 2026.** With a dummy server entry,
`codex mcp get` accepted both lists. The matching release code checks
`enabled_tools` first and then excludes `disabled_tools`. No server was
started for this check.

**Checked, Codex CLI 0.179.0, 22 December 2026.** In this resumed session,
compact JSON arrays containing just the `reflect` name, its declaration from
`exec tool declaration:` onward, or the full entry took 26, 910 and 11,769
characters respectively. The entry included `only` and the partial result
guidance. This leaves fresh startup unverified.

Of 60 declarations, 56 included parameter comments. `list_graphs` and
`viz_status` had no parameter text in the server catalog. `apply_reflection`
and `store_decomposition` had 12,280 and 9,802 characters of input
descriptions there, but no parameter comments in the Codex declarations.
Their lists of objects omitted the keys each entry needs. We do not know
what triggered the omission or whether shorter text would restore the comments.

### Claude Code checks

**Checked, Claude Code 2.1.341, 22 December 2026.** The session started on
16 December, was resumed, and has been summarised several times. No tool
search setting or description length override was set in the environment or
the settings files. The Epimemer server on this connection started before
0.5.6, so its `reflect` has no `only` parameter and no guidance on partial
results. Its `search` description reads the same as the 0.5.6 one. Positions
below come from the offline 0.5.6 catalog. No Epimemer tool was called.

**What the model sees before any lookup.**

- The rules, once and complete to their last sentence. At 2,799 characters
  they are under the reported limit, so this cannot show whether a longer
  text would be cut.
- All 60 tool names, about 1,800 characters with the server prefix. No
  description and no schema.

**What a lookup returns.** The whole definition: the full description and
the full input schema. `reflect` came back complete at well over 4,096
characters. The rules do not come back with it. A second keyword lookup of a
tool already fetched returned the whole definition again.

**What keyword search reads.** Each term was searched alone.

| Term | Where it occurs | Result |
|---|---|---|
| `variance` | `reflect` description, character 709 | Found `reflect`, the only result. Found again on a repeat. |
| `winners` | `search` description, character 176 | Found `search`, the only result. |
| `weakest` | `reflect` description, character 6,968 | No match. |
| `agreeing_inferences` | `search` description, character 4,123 | No match. `search` had not been fetched. |
| `relation_similarity_threshold` | A parameter of `reflect` only | No match. |
| `graph_hops` | A parameter of `search` only | No match. `search` had not been fetched. |
| `occurrence_cap` | A parameter of `query_timeline` only | No match. The tool had not been fetched. |

Both words in the first 4,096 characters were found. Both words beyond it
were missed, one of them only 27 characters past the reported limit. All
three parameter names were missed. This agrees with Anthropic's description
and suggests this search ignores parameter names. Rank could not be observed,
because each hit was the only result.

**After a summary.** The rules are still present and complete. The tool
names are still listed. Every definition fetched earlier is gone, and the
session is told which names it must fetch again before calling them.

**Not checked.** An exact lookup of `reflect` was not repeated today, since
the keyword lookup returned the same complete definition. A fresh session
was not started.

### What this means

- **Keep all 60 tools available.** The [checks on 22 December 2026](#two-kinds-of-client)
  show on-demand access in two sessions. Google reports it as the IDE default
  and describes cases where all definitions load at once. We have no measured
  saving from profiles or confirmed current refusal at 60. Hiding tools
  would leave [some instructions impossible to follow](#where-the-selection-points-outside-itself).
- **Count what a lookup returns.** In the checked Codex CLI 0.179.0 session,
  the agent could search all descriptions and return only names. That adds
  no rules to the result. Each full entry returned adds one copy. Hiding
  unrelated tools changes neither result for the same two matches. We
  cannot rank clients by token cost from this evidence.
- **Shorten frequently used definitions first.** In the checked Claude Code
  2.1.341 session, a repeat lookup returned the whole definition again.
  After a summary, the agent must fetch the tools it needs again. Count
  those lookups separately from calls.
- **Make names clear and put search terms early.** The Claude Code checks
  fit the reported default keyword limit of 4,096 characters. That leaves
  the last 3,732 characters of the 0.5.6 `reflect` description and 328 of
  `search` outside that range. A fetched definition can still include them.

## Compare harnesses

Seek reports from Claude Code, Codex CLI and Antigravity. Verify which
behaviour each version actually uses.

1. **Establish the baseline.** Start with the full catalog. Record client,
   version, model if any, transport, tool settings and other enabled servers.
   Check what the client receives at connection, what it lists, and what it
   sends to the model. Look for repeated or missing instructions, shortened
   descriptions, dropped schema fields and tool count limits.
2. **Change one thing.** Compare short and original descriptions with the
   same tools available. Record where any filtering took place.
3. **Check the connection.** Compare a fresh session with a resumed one.
   Verify the actual names and parameters after a change. For 0.5.6, check
   `reflect.only` and `list_sources.name_contains`. Record any reload needed.
4. **Count the whole task.** Where observable, separate initial instructions,
   discovery, selected schemas, guide sections, arguments, replies and retries.
   Report first use and repeat use separately. Record cached input separately
   from context occupied. Give the tokenizer or usage source. Mark unavailable
   numbers unknown. Include an idle turn with no Epimemer work as a control.

Use local metadata and synthetic fixtures. For execution tests use an isolated
in-memory store, mock embeddings and empty project and user settings files.
Keep the live server and personal graphs out of the comparison. Do not start
model calls or add paid runs to a suite. Use existing authorised observations
for model behaviour. A scripted call checks the protocol but cannot show
whether an agent would choose it.

Steps 1 to 4 of the work need no new model run. Use offline catalogs,
published sources and existing session observations. Where a catalog cannot
answer a question, record the gap. Any new model run is for a person to
start by hand.

## Work in order

### 1. Make catalog measurements repeatable

Add an offline measurement alongside [the benchmarks](BENCHMARKS.md). Use
`await mcp.list_tools()` from [the server](../epimemer/mcp/server.py) without
starting its lifespan. The snapshot above used FastMCP 4.2.2. Convert each
tool with `to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True)`
and serialize the list using `json.dumps(rows, ensure_ascii=False, separators=(",", ":"))`.
Measure server instructions separately. For the Codex figures, sum the lengths
of the matching discovery descriptions, including the generated declarations.
Count string values under `description` recursively inside each input schema.
Keep the rest of each parameter definition separate.

Emit totals and a breakdown by tool and field, with parameter descriptions
counted apart from the rest of each schema. Report the tool count beside the
sizes. List every description longer than 4,096 characters, and say whether
the rules are. Test that every registered tool is counted once. Keep client
observations separate from server tests. Use changes in measured size to
prompt review. A dependency upgrade can change the serialization without
changing the user experience.

### 2. Settle what reaches the model on each client

Use the [client evidence](#two-kinds-of-client) before changing any text.
For each target version, separate what the client stores from what the
model receives. Record the date and mark findings checked or reported.
A missing observation stays unknown. Keep any instructions whose removal
would depend on it.

- **Antigravity IDE.** Use an existing authorised observation or have a
  person check a current IDE build. Record the version and loading settings.
  Before the first lookup, are the rules visible? Are names, descriptions
  or full schemas visible? Check 60 synthetic tools on one server first.
  Compare 101 on one server with 60 and 41 on two. Record warnings separately
  from refusals. Check 50 and 51 as well as 100 and 101 before claiming a
  threshold. A disk cache alone cannot answer these questions. Apply the
  [conditions for reopening profiles](#parked-a-smaller-selection).
- **Codex CLI.** Check a fresh session for full instructions before any
  lookup. Compare returning names, a single declaration and a full entry.
- **Claude Code.** The [2.1.341 checks](#claude-code-checks) used an older
  server. Record a fresh session and an exact lookup of 0.5.6 `reflect`.
  Verify that `only` and the partial result guidance reach the model.

### 3. Shorten the text of the tools people use

Start with `reflect` and `search`. Then check the input schemas of
`apply_reflection` and `store_decomposition`, followed by the other three
tools in the [seven-tool comparison](#what-we-measured). Shortening a
field helps only where the client passes it on. Aim for both outcomes below.

- **Every tool description fits in 4,096 characters,** with the words an
  agent would search for near the start. Today `reflect` and `search` exceed
  it. Add a test that holds the limit for descriptions and for the rules.
- **Parameter text says what the value is and how to choose it.** Move
  examples and detailed interpretation into [the guide](../epimemer_prompts/DEFAULT.md).
  Most of `apply_reflection` and `store_decomposition` is parameter text.
  Count any extra guide lookups against the saving.

Keep distinctions, side effects, limits and recovery steps early in the
description. Keep shared rules in one place. The repeated text for
`expected_graph` and `judge_token` is a candidate: a few words on each tool,
with the rule itself in the server instructions. Test clients that omit
server instructions before relying on that.

For each tool, choose three realistic search phrases before editing.
Compare matches and rank, where available, before and after the edit.
Check which fields the client searches. The [Claude Code 2.1.341 checks](#claude-code-checks)
missed all three parameter names. Put important terms in the description.
A match in a local script cannot prove that a client's own search will find
the tool. For a names-only list, check that the name alone distinguishes
the tool from its neighbours.

Show the proposed wording for plain English review before adopting it.

### 4. Check apparent duplication only when agents confuse tools

Skip this step unless a task shows an agent choosing the wrong tool or
retrying because it cannot tell two tools apart. Record the task and the
mistaken choice. Try clearer wording first, then repeat the same comparison.
Similar arguments alone give no reason to combine tools.

For example, if an agent confuses `supersede_by` with
`apply_reflection.supersessions`, explain when to use a single call or a
batch. Check validation, skipped items and journal entries before proposing
any change to the interface. Preserve the decision between reflection and
applying changes.

### 5. Decide what to ship

Compare the cost of the same tasks before and after step 3 on each harness:
the definitions fetched, the guide sections read and any retries. Name the
tokenizer for any figure in tokens. The rolling read allowance separately
limits replies.

**Separate budget decision.** The next release should allow 500,000
characters per rolling hour by default. Warn at 50,000 characters or
half the limit, whichever comes first. Version 0.5.6 warns at halfway.

Require unchanged graph checks, judge attribution, warning and approval
behaviour, read accounting and recovery from partial results. Test old calls
and reconnects. Keep the existing text if savings disappear into extra
lookups or a required workflow breaks. Bring any removal back for review
with migration steps and a way to revert.

## Parked: a smaller selection

Reopen this section if step 2 shows a supported client sending every
definition up front, or warning or refusing at 60 tools. Until then the full
interface stays, and nothing below is built.

### Everyday selection to challenge

Try these 24 tools against the full catalog. Epimemer 0.5.6 has no profile
setting. Check whether the client also adjusts instructions when it hides a tool.
Look for misleading directions during the trial.

| Task | Tools |
|---|---|
| Get started or switch graphs | `guide`, `list_graphs`, `use_graph`, `claim_agent`, `graph_stats` |
| Answer a question or trace a source | `search`, `find_nodes`, `query_graph`, `list_sources`, `list_relations`, `topic_tree` |
| Record or correct a claim | `segment`, `resegment`, `store_decomposition`, `link`, `update`, `supersede_by`, `check_conflicts`, `record_contradiction` |
| Maintain the graph | `reflect`, `apply_reflection`, `reopen`, `restore`, `backup_graph` |

Compared with the first 20, add `use_graph` to switch graphs, `resegment`
to fix a poor cut, `reopen` to withdraw a verdict, `restore` for a claim that
holds again, `list_relations` to inspect previous verdicts on labels and
`record_contradiction` for an unresolved disagreement.

Move `review` and `apply_review` together to `curation`. Reviewing decisions
is a separate task that can require `rejudge` or `reverse_merge`. Neither
review tool appeared in the sample. That supports trying the change but
does not establish that review is dispensable.

### Why 24 tools

Adding `record_contradiction` costs 1,178 characters in the serialized
catalog, about 1.4% more than the 23-tool selection. Both `update` and
`supersede_by` direct the agent there when the reason for replacement is
unclear. `reflect` names it too. Keep it so the agent can record a dispute
while leaving both claims active. Without it, the safe action is to stop
and ask the user. Test whether a client can expose extra tools mid-task
before relying on that option.

### Where the selection points outside itself

Checked against the rules, tool descriptions and input schemas in 0.5.6.
These examples distinguish a required next action from a passing mention.

| Starting point | Missing action to test |
|---|---|
| Rules, `claim_agent` and `store_decomposition` | `review` is still named. Tell the agent where to find curation before asking it to review decisions. |
| `check_conflicts` | Conflict handling can need `merge_facts` or `record_variant`. |
| `reflect` | Nominations can require `merge_inferences` or `resolve_temporal_contradiction`. |
| `apply_reflection` | Some answers require `record_variant`, `reassign_metacontext` or `describe_relation`. |
| `store_decomposition` | A new world can need `create_metacontext`. Later corrections can need `reassign_metacontext`, `rejudge` or `judge_importance`. |
| `link` | It refuses `based_on`. Creating or changing that relationship needs `create_metacontext` or `set_metacontext_base`. |

Keep the refusal in `link`. In the full interface, keep both tool names.
In a smaller interface, explain how to reach the tools if they are hidden.
Never suggest calling an unavailable tool directly. If only a client filter
is available, test whether the agent can recognise that it needs the full
interface. A mention of `delete_graph` or `viz_status` in a list of exceptions
does not require making those tools available.

The 24-tool selection hides 11 distinct tools named in this table.
Five appear in the two reflection rows. Check whether an
agent can finish each task before treating a smaller catalog as a saving.

### Tasks to try

Use the same small fixture for each comparison. For example, give a project
three dated meeting notices. The first says Tuesday. The second corrects a
typo to Wednesday. A later notice moves the meeting to Thursday. For the
maintenance cases, supply fixed sample replies so every harness sees the
same nominations and timeouts. Record the first point where the agent needs
a missing tool, guesses an argument or consults the guide.

| Scenario | What a successful run shows |
|---|---|
| Ask which source supports a claim | A focused search finds the answer and a targeted lookup verifies the source. |
| Record the notices | The right judge gets credit. Sources survive. Tuesday was wrong. Wednesday was correct until the meeting moved. |
| Find conflicting notices with no explanation | The agent leaves the dispute open. Check whether it can record the contradiction without inventing a reason for replacement. |
| Handle a partial reflection | Finished nominations remain usable. The agent follows the retry advice and never reads the graph through. |
| Receive an inference merge nomination | The agent can reach `merge_inferences` or explain precisely what is missing and leave the decision open. Count the latter as blocked. |
| Review a disputed merge | The agent distinguishes recording dissent from undoing the merge. Check whether `reverse_merge` is available. |
| Change graphs or record a recurring event | Identify which extra tools the task needs and whether the client can expose them without losing the conversation. |
| Approach the read limit | The agent relays the warning to the user. An oversized reply stays withheld. No alternate tool bypasses the limit. |

Add a task from your own workflow, especially one the sample logs missed.
Report a safe stop separately from successful completion. Never record a
verdict merely to clear a nomination when the intended action is unavailable.

### How a profile would be decided and built

Try the client's own filters first. Use the [versioned findings](#two-kinds-of-client)
and [sources](#sources) below. Verify that filtering changes discovery.
A permission prompt alone gives no evidence that the catalog got smaller.

- **Size.** Compare startup and retrieval costs after step 3 in each mode.
- **Count.** Check for a warning or refusal with Epimemer alone and with
  other configured servers. Record the number of enabled tools.
- **Completion.** Use the [tasks](#tasks-to-try). Record extra steps and
  blocked tasks. Check that the user can reach needed tools after filtering.

Consider a shared profile if the trial helps and client filters are missing
or hard to maintain. Measure how often users would have to switch back.

If a profile is warranted, trial an opt-in `core` selection with `curation`,
`temporal` and `administration` additions. Keep `full` as the compatibility
default. Resolve the selection at startup in
[Epimemer configuration](../epimemer/mcp/config.py). Keep it independent of
any client's files. Document how to return to `full`.

Map required actions in rules, schemas, guide sections, warnings and replies
to the tools they need. Start with [the missing actions](#where-the-selection-points-outside-itself).
Test that each has a callable tool or a tested route to enable one. Report
new references for review. A passing mention alone should not fail a test.
Check direct calls separately. Hiding a tool is no guarantee of access control.

Decide the default separately. Check what a new user sees before they know
about profiles, especially when definitions load up front.

## What to send back

Copy this list into your review. Omit private prompts, credentials, graph
contents and raw logs.

- Which **harness, version and settings** did you use? Include transport,
  discovery mode and model if used.
- What did you **measure**? Give units and method. Label estimates and unknowns.
- What can you confirm or correct in **the client table** for your harness?
- Which **task** did you try? List tools in order, extra lookups, retries,
  missing actions and any incorrect decision.
- What would you **keep, shorten, combine or expose differently**, and why?

## Sources

All sources checked on 22 December 2026. A report about another version
is evidence for a test, not a result for the current version.

- **Codex CLI 0.179.0, checked.** [Tool filtering in the release](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/codex-mcp/src/tools.rs#L86-L116)
  and [OpenAI's server settings](https://developers.openai.com/codex/mcp/).
  Use `enabled_tools` for the trial. The checks above used only a temporary
  command-line override and the available catalog.
- **Codex CLI 0.155.1, reported.** [The earlier comparison](https://www.babush.me/how-agents-search-mcp-tools.html)
  describes both ranked search and JavaScript filtering.
- **Claude Code 2.1.341, checked.** The session's own tool search, with no
  Epimemer call. The version is the binary the session process runs.
- **Claude Code 2.1.296 and later, reported.** [Anthropic's tool search guide](https://code.claude.com/docs/en/mcp#scale-with-mcp-tool-search)
  gives the description limits and how to override them.
- **Antigravity IDE, reported.** [Google's MCP guide](https://antigravity.google/docs/mcp/?tab=ide)
  describes `enabledTools` and `disabledTools` and both loading modes.
  It gives no version for those behaviours. The [IDE changelog](https://antigravity.google/docs/changelog/)
  lists 2.10.0 on 4 December 2026. Use that as a test target, not a verified result.
- **Antigravity IDE 1.107.0, reported.** [The original issue](https://github.com/google-gemini/gemini-cli/issues/26678)
  and [the forum post](https://discuss.ai.google.dev/t/critical-dx-issue-antigravity-ide-hardcoded-mcp-tool-limit-100-configuration-fragmentation-with-gemini-cli/143969)
  describe the same example. Count it once.
