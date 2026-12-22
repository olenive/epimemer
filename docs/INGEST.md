# Storing a document

“We chose SQLite because the app runs on one laptop.” A later reader
may need both the decision and the reason. Keep them in the same passage
so the reader can check what the source actually said.

Storing a document, or **ingest**, takes two calls. Epimemer saves the
original and divides it into passages. The agent reads them and records
claims. Check the passages **before** storing the claims. Once a claim
cites a passage, that passage becomes part of the evidence.

## Example

These examples show MCP arguments in Python notation. Substitute the
graph you intend to use for `my-project`. First [claim a judge](ATTRIBUTION.md)
and use the returned `judge_token` as `token` on writes that accept it.

Check `get_metacontexts` for `the-real`. If this graph lacks a
metacontext for real-world claims, create it once. Repeating this call
for an existing ID can change its wording.

```python
create_metacontext(
    expected_graph="my-project",
    metacontext_id="the-real",
    content="The real world",
)
```

Now store the meeting note.

```python
segment(
    expected_graph="my-project",
    judge_token=token,
    source="Design meeting",
    content="We chose SQLite because the app runs on one laptop.",
)
```

Check `active_graph` and `doubts` in the result. The ordered `segments`
list gives each passage's `segment_id` and `char_count`. Read the text
from your original. Here there is one passage. Use its ID and the
returned `document_id` in the second call.

```python
store_decomposition(
    expected_graph="my-project",
    judge_token=token,
    document_id=document_id,
    metacontext_id="the-real",
    segments=[
        {
            "segment_id": segment_id,
            "topics": [
                {
                    "content": "Database choice",
                    "description": "How the team chooses storage for the app.",
                }
            ],
            "facts": [
                {"content": "The team chose SQLite.", "claim_kind": "event"},
                {"content": "The app runs on one laptop.", "claim_kind": "state"},
            ],
        }
    ],
)
```

Keep the source's statements in `facts` and your own conclusions in
`inferences`. Leave out uncertain classifications. Supply a
`confidence_basis` if you give a confidence score. Describe any new tags
in `tag_descriptions`. Use one [metacontext](../SUMMARY.md#which-world-does-the-answer-describe)
per call and only dates the document supports.

[Search](RETRIEVAL.md) can return both the stored claims and the original
passages. The claim's `source_id` identifies its passage.

## How Epimemer chooses passages

Set `segmentation_strategy` for one call or
`EPIMEMER_SEGMENTATION_STRATEGY` for the server. Neither strategy calls an LLM.

| Strategy | Where it splits | Watch for |
|---|---|---|
| `paragraph` (default) | Blank lines | Long transcripts without breaks, lists split into fragments |
| `semantic` | A sharp drop in similarity between adjacent sentences | Dialogue, headings, tables, code or a single abrupt change of subject |

The server reports possible problems under `doubts`. Each entry has a
`kind` and a `detail` identifying the passages. The document is already
stored. The agent can accept the split or replace it.

| Kind | Trigger |
|---|---|
| `single_passage` | One passage longer than 1,200 characters |
| `fragments` | At least four passages and more than half under 40 characters |
| `outsized` | At least three passages and one over four times the median length |
| `mid_sentence` | Missing terminal punctuation followed by a lower-case start, excluding headings and short single lines |

## Choosing your own passages

Keep a question with its answer, a heading with its clause, and a table
with the sentence introducing it. In a chat, start a new passage when
the subject changes. Keep qualifications with the claims they qualify.

Pass `cuts` to `segment` instead of `segmentation_strategy`, or replace a
poor split with `resegment`. Each **anchor** is the exact beginning of
one passage in the document. For example, split a stored transcript at two questions.

```python
resegment(
    expected_graph="my-project",
    judge_token=token,
    document_id=transcript_id,
    cuts=["INTERVIEWER: Where were you", "INTERVIEWER: Let us turn"],
)
```

- Start at the first non-whitespace text. One anchor there creates one
  passage covering the whole document.
- Use at least three words or twelve characters per anchor. For a short
  heading, include the newline and the start of the next line.
- Epimemer takes the first occurrence after the previous anchor. Lengthen
  repeated text to make the intended occurrence unique.
- Each passage runs to the next anchor or the end. Surrounding whitespace
  is trimmed. The stored span points to the exact text.

Epimemer skips automatic doubts for your own cuts. Invalid anchors, empty
passages or an unknown document produce an error before any changes.

## After a replacement

| Result | Next step |
|---|---|
| `resegmented: true` | Use the new `segments` IDs. The old passages have been deleted. `replaced` counts them. |
| `resegmented: false` | Check `citing_nodes` and `refused`. The original passages remain. To use different passages, store a new document. |

The check and replacement happen in one transaction. Even a retired
claim counts as a citation. The document's `metadata["segmentation"]`
records the current strategy (`paragraph`, `semantic` or `agent`),
passage count and previous splits in `history`, oldest first. Each
replacement records when it happened and the judge if known. Older
documents may have a null previous strategy. These changes stay on the
document, outside the decision journal.

[Tool list](../INTEGRATION.md#available-tools) · [User guides](README.md)
