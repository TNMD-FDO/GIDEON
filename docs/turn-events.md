# Research turn events

GIDEON streams the progress and result of a Legal research turn from `POST /turn`. A frontend can show retrieved passages and provisional answer text as the server works, then use the terminal result as the final reply. Each server-sent event has an `event:` line naming its kind and a `data:` line containing a JSON object. A blank line ends the event.

## Order of events

The server sends every `passage` in passage-number order, then the `retrieve` and `generate` stages. It sends `text` events as paragraphs are released. If the server attempts to repair held sentences, it sends a `repair` stage and may release more `text`. The stream ends with exactly one `answer` or `failure`.

When retrieval finds no support, the stream goes directly from `retrieve` to `answer` without `passage`, `generate`, or `text` events. If the first generation attempt reaches its length limit before producing answer text and the server retries, it sends a second `generate` stage with `attempt` set to `2`. A failure after the stream begins sends `failure` in place of `answer`, after any events already sent.

## `passage`

| Field | Type | Meaning |
|---|---|---|
| `number` | Positive integer | The passage number within this turn. Citation entries refer to this number. |
| `chunk_id` | String | The identifier of the retrieved chunk. |
| `pool_rank` | Positive integer | The chunk's rank in the retrieval pool before reranking and final selection, or, for a turn answered from evidence supplied with the request, its place in that evidence. |
| `name` | String | The short display name for the passage. |
| `citation` | String | The server-rendered citation for the passage. An answer's citation entries can use a different form or include a pinpoint reference. |
| `document` | String | The passage text. |
| `payload` | Object | Retrieval metadata for this passage. |

## `phase`

### `retrieve`

| Field | Type | Meaning |
|---|---|---|
| `stage` | String | `retrieve` |
| `retrieval` | Object | The retrieval result: the selected passages, their support level, timings, and provenance. A turn that searched also carries the ranked pool; a turn answered from evidence supplied with the request carries none, and its provenance's `evidence` reads `frozen`. |
| `line` | String | Display text for the retrieval status. |

### `generate`

| Field | Type | Meaning |
|---|---|---|
| `stage` | String | `generate` |
| `attempt` | Positive integer | `1` for the first generation attempt or `2` for its retry. |
| `line` | String | Display text for the generation status. |

### `repair`

| Field | Type | Meaning |
|---|---|---|
| `stage` | String | `repair` |
| `sent` | Positive integer | The number of held sentences sent for repair. |
| `line` | String | Display text for the repair status. |

## `text`

| Field | Type | Meaning |
|---|---|---|
| `text` | String | The clean text of one or more checked paragraphs, or of a refusal after them. A paragraph that is citations alone can make this an empty string. |
| `sentences` | Array of sentence spans | The spans for this release, in order. Their offsets refer to this event's `text`. |

## `answer`

### Without `family`

| Field | Type | Meaning |
|---|---|---|
| `text` | String | The complete terminal text, including any closing text. |
| `end` | String | `complete`, `truncated`, `abstained`, or `unverified`. |
| `timings_ms` | Object | Durations in milliseconds. An unavailable measurement can be `null`. |
| `sentences` | Array of sentence spans | The final spans, in order, with offsets into this event's `text`. Closing text has no spans. |

### With `family`

| Field | Type | Meaning |
|---|---|---|
| `text` | String | Any retained answer text followed by the refusal and any closing text. |
| `end` | String | `tripped` |
| `family` | String | The family of the safety rule that stopped the turn. |
| `timings_ms` | Object | Durations in milliseconds. An unavailable measurement can be `null`. |
| `sentences` | Array of sentence spans | The final spans for the retained content, in order. The refusal and closing text have no spans. |

## `failure`

| Field | Type | Meaning |
|---|---|---|
| `error` | Object | The error's display `message`, error `type`, machine-readable `code`, and `param`. The `param` is a string or `null`. |

## Answer end words

| End word | Meaning for the text |
|---|---|
| `complete` | The server finished the answer. A fixed search result can also be complete without generation. |
| `truncated` | Generation reached its length limit after producing text. The answer keeps the text the server could release. |
| `tripped` | A safety rule stopped the turn. The answer retains the released prefix and includes a refusal. |
| `abstained` | Retrieval found insufficient support for an answer. The text explains the abstention. |
| `unverified` | No source claim survived verification and repair. The text carries a notice in place of the draft. |

## Sentence spans

| Field | Type | Meaning |
|---|---|---|
| `start` | Integer | The span's start in the event's clean text. |
| `end` | Integer | The span's exclusive end in the event's clean text. A citation may sit at this boundary. |
| `kind` | String | The sentence kind. |
| `shown` | String | What the span shows. |
| `details` | Array of integer pairs | Half-open ranges of details supplied by the user, with offsets into the event's text. The array is empty when there are no details to mark. |
| `citations` | Array of citation entries | The rendered citations for the span, in order. The array can be empty. |
| `quotations` | Array of quotation entries | The verified quotations for the span, in order. The array is empty for untagged sentences, placeholders, and removed sentences. |

### Sentence kinds

| Kind | Meaning |
|---|---|
| `source_claim` | A sentence with a source tag for verification against retrieved evidence. |
| `analysis` | Analysis or connective prose. |
| `user_fact` | A sentence that restates details supplied by the user. |

### Shown words

| Shown word | Meaning |
|---|---|
| `sentence` | The server displays an accepted sentence or its verified rewrite. |
| `placeholder` | The server holds the sentence pending verification or repair and displays a temporary notice. |
| `removed` | The server displays a removal notice for the sentence. |

## Citation entries

| Field | Type | Meaning |
|---|---|---|
| `offset` | Integer | The insertion point in the event's clean text, from the enclosing span's `start` through its `end`, inclusive. |
| `passage` | Positive integer | The `number` of the referenced `passage`. |
| `before` | String | The characters to insert immediately before this citation in inline composition. The string can be empty. |
| `text` | String | The citation as rendered by the server. |

## Quotation entries

| Field | Type | Meaning |
|---|---|---|
| `start` | Integer | The opening mark's offset in the event's clean text. |
| `end` | Integer | The exclusive end offset, immediately after the closing mark. The range includes both outer marks and lies within its sentence span. |
| `whole` | Boolean | Whether the quoted words form a complete sentence or cross a sentence break, according to the display rule below. |

## Offsets

All offsets count Unicode code points from zero in the decoded `text` of the same event. A half-open range includes its start and excludes its end. JavaScript string indexes count UTF-16 code units, so a frontend converts each offset before using it to index a string. The sign in the example takes one code point and two UTF-16 code units.

### Offset example

| Text | Code points before `.` | UTF-16 code units before `.` |
|---|---|---|
| `🪧 Lit.` | 5 | 6 |

```javascript
function utf16Index(text, codePointOffset) {
  return Array.from(text).slice(0, codePointOffset).join("").length;
}
```

## Clean text and `before`

The server removes resolved source tags from the prose and puts the rendered citations in `sentences`. Whitespace immediately before a run of tags moves to the run's first citation as `before`. A joined neighbour uses `; ` for `before`, which replaces the whitespace between the tags. A citation kept separate carries its own preceding whitespace. Whitespace after the run stays in the clean text. The renderer leaves a failed tag as typed, and verification can hold or remove its sentence.

## Inline composition

1. Collect the citations of every span, the spans in order and each span's citations in listed order.
2. Copy the event's `text`, and at each citation's `offset` insert its `before` followed by its `text`. Citations sharing an offset go in the order step 1 collected them.
3. Read every offset against the event's `text` as sent: an inserted citation never moves where another belongs.

For `🪧 Lit.`, two citations just before the period can carry `before` values of `" "` and `"; "`. With citation strings `Fictitious Quay [1]` and `Fictitious Beacon [2]` in that order, the composed result is `🪧 Lit Fictitious Quay [1]; Fictitious Beacon [2].`

## Span extent

A span runs from its first displayed piece to its last. Each piece is either non-space text or a citation's insertion point. A citation at the start or end of a sentence can set that span boundary. Two spans can touch, with one span's `end` equal to the next span's `start`. A span consisting entirely of citations can have `start == end` and still be sent as a `text` event, even when the event's clean text is empty.

## Whole quotations

The rule reads the words between the outer marks and ignores surrounding whitespace. A sentence opening begins with an uppercase letter or a digit after any opening quotation marks, brackets, or markup.

1. A quotation is whole when it begins with a sentence opening and closes with `.`, `?`, `!`, or `…` before any closing marks or brackets. A single period that belongs to an abbreviation does not end a sentence.
2. A quotation is also whole when an end mark inside it is followed by whitespace and another sentence opening. For this interior break, a single period after an abbreviation or an uppercase-initial word of five letters or fewer does not count. This keeps a period inside a reporter or court abbreviation from causing a quotation to display as a whole sentence.

| Quoted words | `whole` | Reason |
|---|---|---|
| `We review for clear error.` | `true` | An uppercase opening and a sentence end. |
| `clearly erroneous` | `false` | A phrase. |
| `[T]he district court erred.` | `true` | The bracketed capital opens the sentence. |
| `[t]he district court erred.` | `false` | The bracketed lowercase letter does not open a sentence. |
| `We reverse. The judgment is vacated.` | `true` | Two sentences. |
| `reviewed de novo. The judgment stands.` | `true` | There is a sentence break after a lowercase opening. |
| `We reverse` | `false` | The quotation has no end mark. |
| `See Fed. R. Crim. P.` | `false` | The closing period belongs to an abbreviation, and the earlier periods do not count as interior breaks. |
| `under Fed. R. Crim. P. 11 and its notes` | `false` | The rule citation contains no sentence break. |
| `We defer to the Court.` | `true` | The short uppercase-initial word rule applies only to interior breaks. |

## Placeholders and the final answer

Each `text` event's text follows the one before it, so a frontend appends them in order. A `text` event can show a placeholder while the server checks a held sentence. The terminal `answer` carries the complete result with repairs and removal notices applied. Replace the provisional text with the terminal answer so the page reflects those changes.

## Additional fields

Ignore fields you do not recognize so the server can add information without interrupting existing readers.
