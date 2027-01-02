# Research turn events

GIDEON streams the progress and result of a Legal research turn from `POST /turn`. A frontend can show retrieved passages and provisional answer text as the server works, then use the terminal result as the final reply. Each server-sent event has an `event:` line naming its kind and a `data:` line containing a JSON object. A blank line ends the event.

## Order of events

The server sends every `passage` in passage-number order, then the `retrieve` and `generate` stages. It sends `text` events as checked text is released. If the server attempts to repair held sentences, it sends a `repair` stage and may release more `text`. The stream ends with exactly one `answer` or `failure`.

When retrieval finds no support, the stream goes directly from `retrieve` to `answer` without `passage`, `generate`, or `text` events. If the first generation attempt reaches its length limit before producing answer text and the server retries, it sends a second `generate` stage with `attempt` set to `2`. A failure after the stream begins sends `failure` in place of `answer`, after any events already sent.

## `passage`

| Field | Type | Meaning |
|---|---|---|
| `number` | Positive integer | The passage number within this turn. Citation entries refer to this number. |
| `chunk_id` | String | The identifier of the retrieved chunk. |
| `pool_rank` | Positive integer | The chunk's rank in the retrieval pool before reranking and final selection, or, for a turn answered from evidence supplied with the request, its place in that evidence. A passage cited earlier in the conversation and carried into this turn, or found by searching the cases the last answer cited, that the retrieval pool lacks takes a place after the pool's last entry. |
| `name` | String | The short display name for the passage. |
| `citation` | String | The server-rendered citation for the passage. An answer's citation entries can use a different form or include a pinpoint reference. |
| `document` | String | The passage text. |
| `attribution` | String | The source heading shown to the model. For case law it includes the case name, court, year, authority tier, and section when available. |
| `risk_state` | String or `null` | `negative` or `caution` when the passage has a treatment signal. |
| `risk_parenthetical` | String or `null` | The rendered treatment parenthetical. |
| `badges` | Array of strings | The applicable badge keys in display order. The array can be empty. |
| `bare_citation` | String | The full-form citation with any section label retained and the treatment parenthetical, badges, and passage marker omitted. |
| `writing_label` | String or `null` | The citation's section label for a concurrence, dissent, concurrence-dissent, plurality, syllabus, or headmatter, including the author and the byline's form when shown. A footnote whose recorded parent is one of these sections carries its parent's label without the footnote mark. All other sections carry `null`. |
| `treatment_panel` | Object or `null` | The panel's `heading` string and `paragraphs` array of strings in display order. |
| `opinion_path` | String or `null` | The path to the full opinion, relative to the frontend's address. Matter passages carry `null`. Other passages carry `null` unless `chunk_id` consists of exactly 64 lowercase hexadecimal characters. |
| `asserted_citations` | Object or `null` | The matter document's citation reading and case entries for this passage, or `null` for a listing, case law, or a frozen passage. |
| `payload` | Object | Retrieval metadata for this passage, including its `doc_id` and `section_type`. Passages from the same case share `case`. Passages from the same writing within that case share `writing` when that writing's label is also the same. A footnote with a labelled parent takes its parent's `writing`. All other footnotes use the value “footnote”. Group passages into sources by `case` and `writing` together. |

When `opinion_path` is a string, it consists of `/o/` followed by the passage's `chunk_id`. The page requires the reader's frontend session. Show the path as one link per source.

The two risk fields are `null` together when there is no signal to display. When the fields are set, `citation` still includes the same parenthetical.

The `citation` field still includes the displayed badges. The `bare_citation` field can be an empty string when the record supplies no case name, reporter citation, or docket number.

The panel is `null` for frozen evidence, when treatment display is off, or when the generation has no recorded treatment or was built without pattern signals, since then no citing language was read. When the server reads treatment for an `unchecked` case, the passage carries a panel and both risk fields are `null`.

## Matter passages

Use `payload.authority_tier` to identify a matter passage. Its value is `matter`. The `seat` field records how the passage was selected. A reserved seat gives `matter`, and selection by score gives `score`. In the payload, `case` equals `doc_id` and `writing` is `document` for every section of that document. The `section_type` field identifies the part as `heading`, `body`, `table`, `caption`, `footnote`, or `unknown`.

The server shows the file name when all files for the document agree on it and a granted matter has a file-backed binding. In the displayed name, square brackets become parentheses, vertical bars become slashes, and whitespace runs become single spaces. When the name is unavailable, the server uses `Matter document`.

For `name`, the server removes the final extension once if it appears in the list below and the remaining name contains a non-whitespace character. The comparison ignores ASCII case. The extension controls only the display name. The server detects the file type from the contents, so the rule also applies when the extension and type disagree. The passage number distinguishes files with the same short name.

For example, passage 3 from a table in `Inventory.txt` has `name` equal to `Inventory [3]`, `citation` equal to `Inventory.txt [matter] [3]`, and `bare_citation` equal to `Inventory.txt [matter]`. The full and short citation forms are identical and carry no page number.

The `attribution` joins the displayed file name when available, `Matter document`, and the section's label, `Heading`, `Table`, `Caption`, or `Footnote`, with a vertical bar surrounded by spaces. A `body` or `unknown` section adds no label. An unnamed passage therefore starts with `Matter document`. The `badges` array is empty. The fields `risk_state`, `risk_parenthetical`, `writing_label`, `treatment_panel`, and `opinion_path` are all `null`.

Every matter passage carries `file_type`, `source_facts`, `file_created`, and `file_author` in its `payload`. These keys are absent from case-law passages.

### Asserted citations

The top-level `asserted_citations` field describes the cases the matter document cites in this passage. An entry records what the document asserts. It is never a source of the answer and does not affect a case's treatment. A citation that crosses two passages appears on both, with the same pin even when the pin falls outside the displayed text.

A case-law passage, a passage in a frozen turn, and a container listing each carry `null`. Otherwise the value is an object with these fields.

| Field | Type | Meaning |
|---|---|---|
| `state` | String | Whether the server read the document's citations. |
| `document` | String | The displayed file name, including its extension, or `Matter document` when unnamed. |
| `line` | String or `null` | The sentence for an unread document, otherwise `null`. |
| `entries` | Array | One entry per distinct reporter coordinate, in order of first appearance. All mentions without a coordinate share one entry. |

#### Citation states

| Word | Meaning |
|---|---|
| `read` | The server read the document's citations. An empty array means no case citation overlaps this passage. |
| `unread` | “The citations in this document were not read.” The array is empty and the presence of citations is unknown. |

#### Citation entries

| Field | Type | Meaning |
|---|---|---|
| `reading` | String | How the coordinate matches the corpus pinned for this turn. |
| `coordinate` | String or `null` | The reporter volume, reporter name, and first page, or `null` when unresolved. |
| `citation` | String or `null` | The server-rendered citation for a held case, without a pin, treatment, or passage marker. Otherwise `null`. |
| `opinion` | String or `null` | For a held case, the opinion's document id, never a link. Otherwise `null`. |
| `line` | String or `null` | The sentence explaining the reading, or `null` for a held case. |
| `mentions` | Array | Occurrences in document order, each with its own form and pin. |

#### Citation readings

| Word | Meaning |
|---|---|
| `held` | Exactly one case matches. This says nothing about whether the document cites it correctly or how it stands. |
| `not_held` | “GIDEON does not hold this case.” No case in the pinned corpus matches the coordinate. |
| `unknown` | With a shared coordinate, “GIDEON holds more than one case at this citation and cannot tell which is meant.” With no coordinate, “GIDEON cannot tell which case this citation means.” Neither reading selects an opinion. |

#### Citation mentions

| Field | Type | Meaning |
|---|---|---|
| `form` | String | The citation form found in the document. |
| `pin` | String or `null` | The complete page or page list, including ranges and notes, with whitespace folded. An absent or unfinished pin gives `null`. |

#### Mention forms

| Word | Meaning |
|---|---|
| `full` | A full reporter citation. |
| `short` | A shortened reporter citation. |
| `id` | A reference to the preceding authority using “Id.” An orphan “Id.” has no coordinate. |
| `supra` | A reference back to an earlier citation using “supra”. |
| `reference` | A reference to a case by name. |

### File types

`file_type` is one of the strings below or `null`. A document read before the server began storing types has a null type when its anchors cannot identify the format. A ZIP listing also has a null type because the server writes the listing itself. Each member has its own type. The display rule also recognizes `.zip`.

| Word | File contents | Display extensions |
|---|---|---|
| `text` | Plain text | `.txt`, `.md`, `.log` |
| `delimited` | Delimited rows | `.csv`, `.tsv` |
| `excel` | Excel workbook | `.xlsx` |
| `pdf` | PDF document | `.pdf` |
| `word` | Word document | `.docx` |
| `powerpoint` | PowerPoint presentation | `.pptx` |
| `html` | Web page | `.html`, `.htm` |

### File metadata

These values come from the file's own record of its creation. Either can be wrong. The server never sends the last-saved date or the last editor.

| Key | Type | Meaning |
|---|---|---|
| `file_created` | String or `null` | The calendar day written in the file, in `YYYY-MM-DD` form. |
| `file_author` | String or `null` | The recorded author, with runs of whitespace folded to single spaces and leading and trailing spaces removed, up to 100 characters. |

The server keeps the recorded day without converting time zones. Word, Excel, and PowerPoint usually record UTC. A PDF usually records its writer's local time.

Both values are `null` for plain text, delimited files, web pages, ZIP listings, and documents read before this release. Both are also `null` when the server skipped the metadata read or the read failed while the upload still finished.

Either value can be `null` independently when the file omits it. The server drops an author that is empty after cleaning. It drops an invalid creation date or one on or before 1980-01-01, a common default for an unset date. If the file gives a time and zone, the server drops the date when that instant falls after the upload began. With only a day to compare, the server allows one day ahead of the upload's UTC date because the writer's time zone may already be on the next day.

A `null` means no value reached the turn. The file may still contain one.

### Source facts

`source_facts` is an array of strings in the order shown. Each key appears at most once. The array is empty when no fact applies. A passage can carry facts even when its file type is unknown.

| Key | Meaning |
|---|---|
| `hidden_row` | The passage overlaps a hidden spreadsheet row. |
| `hidden_column` | The passage overlaps a cell in a hidden column. |
| `hidden_sheet` | The passage overlaps a row on a hidden or very hidden sheet. |
| `hidden_text` | The passage overlaps text marked hidden in a Word document. |
| `scanned_text` | The passage overlaps a scanned PDF page with a text layer. |

## Badges

The server sends applicable keys in the order shown. A passage can carry at most one publication-status key.

| Key | Meaning |
|---|---|
| `persuasive` | The source comes from a court outside the home jurisdiction the server is configured for. |
| `unpublished` | The record identifies the opinion as unpublished. |
| `unknown` | The record leaves the opinion's publication status unknown. |

## `phase`

### `retrieve`

| Field | Type | Meaning |
|---|---|---|
| `stage` | String | `retrieve` |
| `retrieval` | Object | The retrieval result: the selected passages, their support level, timings, and provenance. A turn that searched also carries the ranked pool; a turn answered from evidence supplied with the request carries none, and its provenance's `evidence` reads `frozen`. |
| `line` | String | Display text for the retrieval status. When passages are found by searching the cases the last answer cited, the count of passages selected for this question is followed by `{count} from cases cited earlier`. When passages are carried from an earlier answer, `{count} from the last answer` follows. |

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
| `text` | String | The clean text of one or more checked sentences, or of a refusal after them. The release's `sentence` unit sends sentences as they are checked, so an event can end inside a paragraph. An evaluation turn can select the `paragraph` unit, which sends whole paragraphs. A shown heading is sent with the first sentence shown under it, and a heading with no sentence shown under it contributes no text or span. Sentences that are citations alone can make this an empty string. |
| `sentences` | Array of sentence spans | The spans for this release, in order. Their offsets refer to this event's `text`. |

The terminal `answer` carries the same refusal as a closing part.

## `answer`

### Without `family`

| Field | Type | Meaning |
|---|---|---|
| `text` | String | The clean answer text, or a notice when the server replaces the reply as a whole. |
| `end` | String | `complete`, `truncated`, `abstained`, or `unverified`. |
| `timings_ms` | Object | Durations in milliseconds. An unavailable measurement can be `null`. |
| `sentences` | Array of sentence spans | The final spans, in order, with offsets into this event's `text`. |
| `parts` | Array of closing parts | The labelled paragraphs that close the answer. The array can be empty. |

The terminal answer can include a heading absent from earlier `text` events when a repaired sentence is the first shown under it.

### With `family`

| Field | Type | Meaning |
|---|---|---|
| `text` | String | The clean text of any retained part of the answer, which can end inside a paragraph under the `sentence` unit. The string can be empty. |
| `end` | String | `tripped` |
| `family` | String | The family of the safety rule that stopped the turn. |
| `timings_ms` | Object | Durations in milliseconds. An unavailable measurement can be `null`. |
| `sentences` | Array of sentence spans | The final spans for the retained content, in order, with offsets into this event's `text`. |
| `parts` | Array of closing parts | The refusal followed by any other closing paragraphs. |

## `failure`

| Field | Type | Meaning |
|---|---|---|
| `error` | Object | The frontend shows the `message` exactly as sent. Several failure states can share a message. Each state keeps its own machine-readable `code`. The object also carries the error `type` and `param` (a string or `null`). |

## Answer end words

| End word | Meaning for the text |
|---|---|
| `complete` | The server finished the answer. A fixed search result can also be complete without generation. |
| `truncated` | Generation reached its length limit after producing text. The answer keeps the text the server could release. |
| `tripped` | A safety rule stopped the turn. The answer retains the released prefix and includes a refusal. |
| `abstained` | Retrieval found insufficient support for an answer. The text explains the abstention. |
| `unverified` | No source claim survived verification and repair. The text carries a notice in place of the draft. |

## A reply replaced whole

A reply replaced whole carries a notice in `text` and an empty `sentences` array. This happens when the end word is `abstained` or `unverified`, or when the end word is `complete` and the stream went directly from `retrieve` to `answer`. An `abstained` or direct `complete` reply can carry `attachments`, `matter_documents`, or both. Its notice already names the courts it concerns. Most such notices list the courts searched when there are any. When the server declines to answer because a question names only courts outside the corpus, the `abstained` reply instead carries a notice listing every court the corpus holds, which includes courts the turn did not search, because the reader needs to know what a question without the court would search. A direct `complete` reply to such a question still lists the courts searched. An `unverified` reply carries a `reach` part if there are searched courts to list.

An `abstained` or direct `complete` notice also names the references the server looked for in normalized form or by kind, and an `abstained` notice ends with suggestions for asking again.

## Closing parts

Each closing part carries one labelled paragraph. Its text is separate from the answer's sentence spans. A checked sentence is shown when a final span has `shown` set to `sentence`. The answer cites a source when such a span has a non-empty `citations` array. An answer with a checked sentence carries the corpus notes if it cites a source, if the turn uses the `existence` route, or if the question asks for every instance.

| Field | Type | Meaning |
|---|---|---|
| `kind` | String | The kind of closing paragraph. |
| `text` | String | The paragraph's text, with no separator before it. Reply composition adds any blank line. |
| `reasons` | Array of removal reason entries | Present on `removals`. Each entry gives the count for a reason found in the answer's removed spans. |
| `counts` | Object | Present on `matter_documents`. Gives the document counts across all named matters. |
| `failed` | Array of objects | Present on `matter_documents`. Lists the failed documents and archives named in the paragraph. |
| `failed_more` | Object | Present on `matter_documents`. Counts the remaining failed documents by reason. |

### Closing part kinds

The server sends the applicable parts in this order.

| Kind | When sent | Meaning |
|---|---|---|
| `refusal` | The end word is `tripped`. | The safety refusal. |
| `thin_support` | The answer carries the corpus notes and the support level is `thin`. | A notice about how few passages met the server's threshold. |
| `cut_short` | The end word is `truncated`. | A notice that generation reached its length limit. |
| `removals` | At least one final span has `shown` set to `removed`. | The number of sentences removed and why they were removed. |
| `attachments` | On any end word when at least one named file was not searched. | Gives counts in order for files still being prepared, files that could not be read, and files left out for lack of room. Omits empty groups and file identifiers. |
| `matter_documents` | On any end word when the turn searched at least one named matter. | Gives the number of matter documents ready for the search, how many were still processing, and which could not be read. |
| `reach` | The answer carries the corpus notes, a reply with no checked sentence has searched courts to list, or there are references not searched or left out for length. | Names references not searched or left out for length by count. A checked answer without corpus notes lists those counts alone. The other forms list searched courts and the case-law date when available. With the corpus notes, the part also describes the limits of the answer and gives any closing sentence. |
| `statutes` | A shown, checked sentence cites a source, and the question, the shown answer, or a cited passage names a section of the United States Code. | Names up to three sections, and says when there are others. Says the service holds no statutes and Congress may have changed them since the cited opinions were decided, and tells the reader to check the statutes' text. It gives the year of the newest cited opinion that cites any of the sections, the unnamed ones included, unless one of those opinions has no known decision date. |
| `footer` | The answer carries the corpus notes. | The corpus used for verification, what the checks do not establish (support for the proposition, the court's holding, and contrary authority), and the limits of the treatment signals. |

### Removal reason entries

The entries follow the order of the Removal reasons table below. The server includes only reasons that occur in the final removed spans.

| Field | Type | Meaning |
|---|---|---|
| `reason` | String | The reason word shared by the counted spans. |
| `count` | Positive integer | The number of removed spans with this reason. |

## Matter documents

The server takes a snapshot before it sends the first matter search request. A document counts as ready only if its state was `ready` and its binding to the matter was `indexed` in that snapshot. A document that finishes indexing during the search contributes no passages from that matter to this answer.

The `matter_documents` part covers all named matters together. A document shared by several matters counts once. It counts as ready if it was ready in any of them. The figures exclude chat attachments. A turn using frozen evidence or searching only a chat's files has no `matter_documents` part.

An upload to a matter counts as `processing` while GIDEON reads it and as `failed` if the read fails, even before the frontend adds the file to the matter. A file read in full still counts as `processing` while it awaits the frontend's link because search requires an indexed binding.

The `counts` object holds four non-negative integers.

| Field | Meaning |
|---|---|
| `ready` | Documents available to the search, whether or not they produced a hit. |
| `processing` | Documents still being read or waiting for a complete binding. |
| `failed` | Documents that could not be read, including each refused file inside a ready archive. |
| `total` | The sum of `ready`, `processing`, and `failed`. |

The `failed` array lists up to five entries in name order, with document id breaking ties. An entry has a display `name` (`Matter document` when there is no agreed name), a boolean `container`, and a `reasons` object mapping reason words to positive integer counts. When `container` is false, the entry describes one failed document. When true, the name belongs to an archive and the counts cover its unread files. The archive takes one place in the list however many files failed inside it.

The `failed_more` object maps each remaining reason word to the number of documents left out for that reason. Adding these counts to the counts in every listed entry gives `counts.failed`. With no failures, `failed` is an empty array and `failed_more` is an empty object.

### Matter failure reasons

| Reason | Phrase |
|---|---|
| `media` | an audio or video file |
| `case-file` | a phone extraction report |
| `database` | a database file |
| `disk-image` | a disk image |
| `program` | a program or a system file |
| `encrypted` | encrypted |
| `empty` | nothing in it to read |
| `zeros` | only zero bytes |
| `unlisted` | a type of file not read in this release |
| `undecodable` | not readable as text |
| `unparseable` | could not be read |
| `damaged` | damaged |
| `split` | one part of a split archive |
| `members` | more files than one archive may hold |
| `pages` | more pages than one file may hold |
| `memory` | too large or too complex to read |
| `cpu` | too large or too complex to read |
| `wall` | too large or too complex to read |
| `written` | too large or too complex to read |
| `scratch` | too large or too complex to read |
| `processes` | too large or too complex to read |
| `nesting` | too large or too complex to read |
| `deadline` | not ready in time, send it again |
| `interrupted` | interrupted, send it again |
| `room` | no room for more files right now |
| `path` | its path inside the archive cannot be shown |
| `archive-nesting` | an archive inside too many others to open |
| `ratio` | it expands too far for its size |
| `too-large` | larger than accepted |
| `unsupported` | stored in a way that is not read |
| `withdrawn` | withdrawn |

A link to an archive nested too deeply uses `archive-nesting`. A document whose internal structure is too complex uses `nesting`.

### Matter search provenance

In the `retrieve` phase, each searched matter's `retrieval.provenance.matters.by_kb[<id>].documents` holds the same four figures for that matter alone. A shared document can count in more than one matter, so adding the per-matter figures can overstate the distinct total. A request with `stop_after` set to `retrieve` returns these figures in the retrieval result's provenance and has no closing parts.

Each group in the matter's `copies` object counts copies besides the selected chunk. The server checks the listed copies against the same snapshot and drops each copy that was not ready from both `members` and `count`. The `unchecked` number is the remainder beyond the list that the server could not check. It is included in `count`. Only a group with `unchecked` equal to zero has a fully checked count.

## Sentence spans

| Field | Type | Meaning |
|---|---|---|
| `start` | Integer | The span's start in the event's clean text. |
| `end` | Integer | The span's exclusive end in the event's clean text. A citation may sit at this boundary. |
| `kind` | String | The sentence kind. |
| `shown` | String | What the span shows. |
| `details` | Array of integer pairs | Half-open ranges of details supplied by the user, with offsets into the event's text. Each range lies within its sentence's `start` and `end`. The array is empty when there are no details to mark. |
| `citations` | Array of citation entries | The rendered citations for the span, in order. The array can be empty. |
| `quotations` | Array of quotation entries | The verified quotations for the span, in order. The array is empty for untagged sentences, placeholders, and removed sentences. |
| `reason` | String or `null` | A reason word for a removed sentence. The value is `null` for a displayed sentence or a placeholder. |

A sentence span can hold line breaks and blank lines when its quotation runs over several paragraphs under one source tag. A shown heading and the first sentence shown under it arrive in the same event, and a heading with no sentence shown under it has no text or span.

### Sentence kinds

| Kind | Meaning |
|---|---|
| `source_claim` | A sentence with a source tag for verification against retrieved evidence. |
| `analysis` | Analysis or connective prose. A shown heading carries the kind determined by its own text. |
| `user_fact` | A sentence that restates details supplied by the user. |

### Shown words

| Shown word | Meaning |
|---|---|
| `sentence` | The server displays an accepted sentence or its verified rewrite. |
| `placeholder` | The server displays a temporary notice while the sentence awaits verification or repair, or while the sentence it depends on is held. |
| `removed` | The server displays a removal notice for the sentence. |

## Removal reasons

Each removed span carries one reason. If several checks fail, the server uses the first reason from the first failing check in the order it checks the sentence. A sentence that passed its own checks and was removed because it depended on a removed sentence carries `leaned_on_removed`. The summary uses the phrase for each reason it counts.

| Reason | Phrase |
|---|---|
| `cited_without_passage` | cited a case without pointing to a passage it found |
| `case_without_passage` | named a case without pointing to a passage it found |
| `figure_without_passage` | gave a date or number without pointing to a passage it found |
| `quote_without_passage` | quoted words without pointing to the passage they came from |
| `source_not_found` | pointed to a source Legal did not find |
| `quote_not_in_passage` | quoted words that are not in the passage it cited |
| `detail_not_in_question` | stated a detail that is not in your question |
| `citation_written_out` | wrote out a citation itself instead of pointing to a passage |
| `case_only_mentioned` | named a case that the cited opinion only mentions |
| `figure_not_in_passage` | gave a date or number that is not in the passage it cited |
| `web_address_written` | gave a web address that is not in your question or in a passage it quoted |
| `leaned_on_removed` | depended on a sentence Legal removed |

## Citation entries

| Field | Type | Meaning |
|---|---|---|
| `offset` | Integer | The insertion point in the event's clean text, from the enclosing span's `start` through its `end`, inclusive. |
| `passage` | Positive integer | The `number` of the referenced `passage`. |
| `before` | String | The characters to insert immediately before this citation in inline composition. The string can be empty. |
| `text` | String | The citation as rendered by the server. |
| `form` | String | The citation form the server chose for this mention. |
| `bare_text` | String | The citation with any pinpoint reference and section label retained and the un-pinciteable line, treatment parenthetical, badges, and passage marker omitted. |
| `unpinciteable_line` | String or `null` | The line displayed when a full citation uses a reporter citation and the server cannot compute a pinpoint reference. |
| `pages` | String or `null` | The pinpoint page text as rendered for this mention, if found. |
| `pincite` | String | Whether a pinpoint reference was found for this mention. |
| `full_bare_text` | String | The full-form bare citation carrying this mention's pinpoint reference, if found. |

The `text` field includes all the parts omitted from `bare_text`. The server sends `unpinciteable_line` as `null` for short forms and for citations that use a docket number in place of a reporter citation.

### Citation forms

| Form | Meaning |
|---|---|
| `full` | The first displayed citation to a case in the answer. |
| `short` | A later displayed citation to the same case. |

### Pincite words

| Word | Meaning |
|---|---|
| `found` | A reporter citation is shown and the server computed a pinpoint reference. |
| `unavailable` | A reporter citation is shown and the server could not compute a pinpoint reference. |
| `none` | No reporter citation is shown, or the mention has no pincite reading. |

The server sends all three fields on both forms, with `pages` a string exactly when `pincite` is `found` and `full_bare_text` equal to `bare_text` on a full form.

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

The server removes resolved source tags from the prose and puts the rendered citations in `sentences`. Whitespace immediately before a run of tags moves to the run's first citation as `before`. A joined neighbour uses `; ` for `before`, which replaces the whitespace between the tags. A citation kept separate carries its own preceding whitespace. Whitespace after the run stays in the clean text. The renderer leaves a failed tag as typed, and verification can hold or remove its sentence. Each frontend applies its own display rule so an address in an answer's text never becomes a link.

## Inline composition

1. Collect the citations of every span, the spans in order and each span's citations in listed order.
2. Copy the event's `text`, and at each citation's `offset` insert its `before` followed by its `text`. Citations sharing an offset go in the order step 1 collected them.
3. Read every offset against the event's `text` as sent: an inserted citation never moves where another belongs.

For `🪧 Lit.`, two citations just before the period can carry `before` values of `" "` and `"; "`. With citation strings `Fictitious Quay [1]` and `Fictitious Beacon [2]` in that order, the composed result is `🪧 Lit Fictitious Quay [1]; Fictitious Beacon [2].`

## Reply composition

To get the final reply as one text, apply inline composition and then read the closing parts in the order the server sends them. An absent or empty `parts` array leaves the inline result as the reply.

1. Apply inline composition to `text` and `sentences`.
2. For `refusal`, append its text. Put a blank line (`\n\n`) before it if the original `text` contains a non-whitespace character or any span lists a citation.
3. For `thin_support`, `reach`, `statutes`, and `footer`, append a blank line followed by the part's text.
4. Skip `cut_short`, `removals`, `attachments`, `matter_documents`, and any unrecognized kind in this composition.

Suppose a truncated answer has `The log lists a hearing.` as its text and a span that places `Fictitious Quay [1]` at offset `23` with one space as `before`. Its `cut_short` part gives the length-limit notice. Its `reach` and `footer` parts supply the two closing paragraphs in the composed reply below.

```text
The log lists a hearing Fictitious Quay [1].

Searched the fictitious court records.

Corpus checked for this example.
```

## Span extent

A span runs from its first displayed piece to its last. Each piece is either non-space text or a citation's insertion point. A citation at the start or end of a sentence can set that span boundary. Two spans can touch, with one span's `end` equal to the next span's `start`. A span consisting entirely of citations can have `start == end` and still be sent as a `text` event, even when the event's clean text is empty.

## Whole quotations

The rule reads the words between the outer marks and ignores surrounding whitespace. A sentence opening begins with an uppercase letter or a digit after any opening quotation marks, brackets, or markup.

1. A quotation is whole when it begins with a sentence opening and closes with `.`, `?`, `!`, or `…` before any closing marks or brackets. A single period that belongs to an abbreviation does not end a sentence.
2. A quotation is also whole when an end mark inside it is followed by whitespace and another sentence opening. For this interior break, a single period after an abbreviation or an uppercase-initial word of five letters or fewer does not count. This keeps a period inside a reporter or court abbreviation from causing a quotation to display as a whole sentence.
3. A quotation is also whole when its words, after the surrounding whitespace is ignored, hold a line break.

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

Each `text` event's text follows the one before it, so a frontend appends them in order. The next event continues a paragraph the last one left open, and the whitespace in the events' own text is the only separator between them. A frontend that lays the answer out in blocks, such as one box for neighbouring sentences on the same source, should compose all the text received so far at each event, with each event's offsets moved by the length of the text before it, and by the same composition it applies to the answer. A block that two events share is then drawn once and grows, where composing each event alone would split it. A `text` event can show a placeholder while the server checks a held sentence. The terminal `answer` carries the complete result with repairs and removal notices applied. Replace the provisional text with the reply composition of the terminal answer so the page reflects those changes.

## Additional fields

Ignore fields you do not recognize so the server can add information without interrupting existing readers.
