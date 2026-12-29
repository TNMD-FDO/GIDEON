# The `extraction` cases

## What a case is

A case is one message to the Legal chat and every exact object in it,
labelled by hand: the measure of the extraction grammar and the image's case-citation adapter, the `extraction` category of the `build-gates` suite. Their objects are scored against the case's `expected` objects, per type:
precision at least 0.95 and recall at least 0.90 for every landed type.
`gideon/extraction/scoring.py` is the measure and
`tests/test_extraction_set.py` the gate.

The cases live one JSON object per line in four files beside this page, two pairs: a file of written questions and the file of variants derived from it.

- `extraction.jsonl` — the forty prototype-harvest questions, one case per harvest record in the harvest's id order, a record with no object a case like any other. The export omits it until the CSAs rule on publishing harvest-derived material, so a public tree has this page and not the file.
- `extraction-variants.jsonl` — the variants of those forty, harvest text and so omitted from the export with it.
- `extraction-invented.jsonl` — questions written for the set, attorney-style and invented whole: no client, matter, or office value, and nothing derived from the harvest. They carry the forms the harvest lacks — Guidelines ids, the Federal Rules, a rule with no set, the five families of the grammar's second half — and questions with no object at all, so every landed type has labels in every tree. The public tree keeps it.
- `extraction-invented-variants.jsonl` — the variants of the invented cases, kept in the public tree, so the gate there measures every landed type respelled as well as as typed.

## The variants

A **variant** is a parent case's question with its objects respelled along one **axis** — a code token, a section sign present or absent, spacing, a rule cited long or short, a docket's marker, letter case — every other character kept. Its labels are its parent's: the same type, key, and `subsections`, with `start`, `end`, and `text` recomputed from the edits, so a variant measures how people type and never what a pattern happens to read. An axis respells the construction and never the section: an object's section token and its designators stay byte for byte, because a letter's and a designator's case is meaning, not spelling.

`python3 -m tools.variants <parents> <variants>` is the authority: it re-derives every committed variant from its parent and refuses by id on any difference, and names every (parent, current axis version) pair its file lacks. `--sheet` prints those for a person to read; `--write --reviewer <role id> --on <date>` appends them with the next ids, the date an argument and never the clock. A write takes the next ids from the whole series, so it reads every file `series.txt` beside these cases names, and refuses when one of them is absent — which is what an export tree is, and why a write is a development-tree step. A new case file joins that manifest in the commit that creates it. A variant is **derived once and never regenerated**: a later axis or a later parent is an append. The axes, versioned as patterns are (`sign-absent@1`), are the registry in `tools/variants/axes.py`, which keeps every version ever held, so a committed variant re-derives for as long as the file holds it while generation reads each axis's current version alone.

The axis vocabulary, each axis label-preserving under the guide below and applied wherever it changes at least one object:

| Axis | What it respells |
|---|---|
| `code-dotted`, `code-bare`, `code-word` | the code token: `U.S.C.` or `C.F.R.`; `USC` or `CFR`; `U.S. Code` (a U.S.C. object alone). The annotated edition (`U.S.C.A.`) is left as typed |
| `sign-present` | a section sign put before a titled statute, a regulation, a Guidelines id, or a bare section that has none |
| `sign-absent` | the singular marker removed from a titled statute, a regulation, a Guidelines id, and a bare section **with** a subsection — never a plural marker, never a dotted bare section, whose standing needs its marker, and never an appendix or habeas form |
| `spacing-tight`, `spacing-nbsp` | the space after a section sign removed; every space in the span made a no-break space |
| `form-long-short` | a Federal Rule between `Fed. R. Crim. P. 41(b)` and `Federal Rule of Criminal Procedure 41(b)`, a habeas rule between its long form and `§ 2254 Rule 6`, a Supreme Court Rule between `Sup. Ct. R. 13` and `Supreme Court Rule 13` |
| `docket-marker` | a district number gains or loses `No.`; a two-part number's marker moves to the next of `No.`, `Case No.`, `Docket No.`, `Dkt.`, wrapping, and is never removed, since without it the number is no object |
| `lower-case` | the construction's words — the code token, a rule set's name, `Rule`, `Section`, `Guideline` — and nothing of the section, its letter, a Guidelines id, or a designator |

A variant retires with its parent: the measure retires, transitively, a case whose `parent` is retired, so correcting a parent takes its variants out with it and the successor's variants are a plain new append.

## The id list

`../slices/README.md` is the authority on the id lists and their rules. The `extraction` slice has one list per side of the export boundary: `../slices/extraction/invented.ids` carries the ids of `extraction-invented.jsonl` and `extraction-invented-variants.jsonl`, the pair a public tree keeps, and `../slices/extraction/harvest.ids` those of `extraction.jsonl` and `extraction-variants.jsonl`, the pair the export omits, which leave with them.

## The rule

A case is never edited. A correction is a new line with a new id whose `supersedes` names the id it replaces, the old line kept byte for byte; the measure reads the active cases, a case another case supersedes contributing no hit, miss, or false hit. `tests/test_extraction_set.py` pins each file's committed lines by prefix — a line count and the SHA-256 of that many leading lines, one pair per append — so an edit fails CI.

## The shape

Each line's keys, in this order:

- `id` — `extraction-001` onward, one series across the four files: the forty first, the invented cases after them, then each pair's variants. An id names a case, never its file.
- `suite`, `category`, `branch` — always `build-gates`, `extraction`, and `legal`.
- `question` — the message: a harvest case's is its record's question with the surrounding whitespace stripped and nothing else changed, since the offsets index it. Extraction reads only the current message, so a follow-up's earlier turns are no part of a case.
- `expected` — `{"objects": [...]}`, the labels ordered by `start`, each `{type, start, end, text, key, subsections}`: `key` exactly on the keyed types, `subsections` exactly on the section-like types.
- `labels` — a closed vocabulary: the origin first, `harvest`, `invented`, or `variant`. An invented case carries the origin alone; a harvest case carries exactly two, its record's type second, `doctrinal`, `statute`, `case-specific`, or `other`; a variant exactly two, the versioned axis that derived it second (`lower-case@1`).
- `seed` — a harvest case's harvest id (`HARV-NNN`); absent otherwise, a variant included.
- `parent` — a variant's parent id: an earlier case of the id series, never itself a variant; absent on any other origin, where the key is a shape refusal. Its file is the one on its parent's side of the export boundary.
- `cluster_id` — `harvest-chat-<chat hash>` for a harvest case; an invented case is its own cluster, its `cluster_id` its `id`; a variant carries its parent's, so a statistic clusters it with its parent.
- `review` — `by`, a role id (`CSA-1`), never a name; `on`, the ISO date of the read that froze the labels.
- `supersedes` (optional) — the earlier id this line corrects; on a variant, the same parent's variant under the axis's previous version, so one axis never counts twice for one parent.
- `notes` — a short process note, or empty; never question content.

## The label guide

A label records what the **text** states, not what a lawyer knows.

**The objects.** An exact object is a citation, a statute section, a Guidelines id, a rule cite, a docket number, or a party name present verbatim in the message. A named jurisdiction or court, a year or a date, a quantity (months, days, grams, dollars, an offense level, a criminal history category), an act's popular name, a record or page cite, and a redaction placeholder are not.

**The types.** Eleven types are landed: ten by the grammar and `case_cite` by the image's eyecite adapter. The other two are labelled so the set is whole and a later family edits no label. `case_cite` is measured on the box through the image; the hosted gate reports it as unlanded.

| Type | What the text states | Key |
|---|---|---|
| `statute` | a U.S. Code section with its title: `18 U.S.C. § 3663A`, `21 USC 802(58)`, `18 U.S. Code 3145` | `/us/usc/t<title>/s<section>` |
| `bare_section` | a section with no title: `§ 2511(2)(c)`, `section 2255`, `922(g)`, a number the sentence uses as a section (`under 2254`), a dotted section under its marker (`§ 1308.11`) | none |
| `guideline` | a Guidelines id, with or without `USSG`, `U.S.S.G.`, or `§`: `§2B1.1(b)(1)`, `USSG 4B1.2(b)` | `ussg/<id>`, the id upper-cased |
| `court_rule` | a Federal Rule with its set named, short or long: `Fed. R. Crim. P. 41(b)`, `FRE 404(b)`, `Rule 16 of the Federal Rules of Criminal Procedure` | `/us/usc/t18a/courtRules/Crim/rule<N>`, `/us/usc/t28a/courtRules/{Civil,App,Evid}/rule<N>` |
| `bare_rule` | a rule number with no set named: `Rule 41`, `Rule 404(b)`, `Habeas Rule 6` | none |
| `regulation` | a C.F.R. section with its title: `28 C.F.R. § 2.20`, `21 CFR 1308.11(d)`, `17 C.F.R. § 240.10b-5` | `cfr/<title>/<section>` |
| `appendix_statute` | a section of an appendix compilation the table below names: `18 U.S.C. app. 3 § 6`, `18 U.S.C. App. III, § 4` | its USLM path, `/us/usc/t18a/pl/<congress>/<law>/s<section>` |
| `habeas_rule` | a rule of the § 2254 or § 2255 Rules with its set named, long or short, the set's section written `§` or `Section`: `Rule 4 of the Rules Governing Section 2254 Cases`, `Rule 12 of the Rules Governing § 2255 Proceedings`, `§ 2254 Rule 6`, `Section 2255 Rule 8(c)` | `rules/2254/rule<N>`, `rules/2255/rule<N>` |
| `scotus_rule` | a Supreme Court Rule: `Supreme Court Rule 13`, `Sup. Ct. R. 14.1(a)`, `Rule 10 of the Rules of the Supreme Court` | `rules/scotus/rule<N>` |
| `docket` | a docket number: a district number (`3:21-cr-00123`, `3:21-cr-00123-ABC-2`), or a two-part number under `No.`, `Case No.`, `Docket No.`, or `Dkt.` (`No. 21-5123`) | none |
| `case_cite` | a full case reporter citation: `721 U.S. 418`, `291 S. Ct. 731`, `209 F.2d 634`, `487 F.3d 215`, `126 F.4th 547`, `674 F. App'x 283`, `835 F. App’x 492`, `603 F. App’x. 375`, `918 F. Supp. 3d 264`; a parallel cite, `603 U.S. 375, 144 S. Ct. 628`, is two | none |
| `state_code` | a state code section: `Tenn. Code Ann. § 39-17-417`, a bare `39-17-417` | none |
| `caption` | a party name standing for a case with no reporter cite beside it: `Strickland`, `Wong Sun` | none |

A section is a `statute` only when its own citation construction states a title, whatever title it plainly belongs to; a rule is a `court_rule` or a `habeas_rule` only when its construction names the set. A bare section and a bare rule never carry a key: deterministic code never guesses the authority (`Rule 41` is a rule of three sets, and `Habeas Rule 6` names neither the § 2254 nor the § 2255 Rules, so it is a `bare_rule`). A dotted section under a marker with no title (`§ 1308.11`) is a `bare_section`; a markerless dotted number is no object.

**The families' own rules.** An appendix compilation is keyed from a fixed table, title and ordinal, the ordinal arabic or roman (`app. 2` is `App. II`): title 18's 2 is the Interstate Agreement on Detainers Act (`pl/91/538`) and its 3 the Classified Information Procedures Act (`pl/96/456`). A compilation outside the table (`5 U.S.C. App. 3 § 6`) is no object, and neither is the section inside it, since no key can be derived. A C.F.R. part cite (`28 C.F.R. pt. 2`) names no section and is no object. A Supreme Court Rule's key is the rule's; a dotted paragraph is inside the span and carried in `subsections` in order, `Sup. Ct. R. 14.1(a)` being `rules/scotus/rule14` with `["1", "a"]` — the dot a paragraph there, where `Fed. R. Crim. P. 32.1` is a rule. A docket's span is the number alone, its marker (`No.`, `Case No.`, `Docket No.`, `Dkt.`) outside: a district number (division, year, case type, number, then any judge's initials and a defendant's suffix, `4:23-cr-00212-GHI-JKL-3`) is a docket with or without a marker; a two-part number (`24-5871`) only under one of the four markers, and never inside a public-law cite (`Pub. L. No. 115-391`); a three-part number (`39-17-417`) is a state-code section, never a docket.

**The span.** The words as typed, from the construction's first token — a title number, a code or manual token (`U.S.C.`, `USSG`), a set's name, a section marker (`§`, `§§`, `sec.`, `section`), or the designator word (`Rule`, `Guideline`) — through its last designator, the parenthesised ones included. Surrounding words (`under`, `the`), punctuation, and markup are outside; an abbreviation's own period is inside (`U.S.C.`). Nothing is respelled: spacing, a non-breaking space, a line break, a curly apostrophe, and letter case are kept as typed. A `case_cite` uses eyecite's `span()`: the volume, reporter, and first page, with the reporter's trailing period inside when typed before the page and any apostrophe exactly as typed. Its pincite, year, court, and party names are outside that span. A parallel cite is one object per reporter. A short form (`Alder, 719 U.S. at 429`) and an `Id.` are no `case_cite` object. A `caption` spans the party name as typed, with its year cue outside. Objects never overlap: a construction that contains a section (`Rule 4 of the Rules Governing Section 2254 Cases`) is one object, the outer one.

A case name typed beside its reporter cite, full or short form, belongs to that citation and has no separate `caption` label. A full cite labels only its `case_cite` span; a short form and an `Id.` label nothing for that reference. A party name standing for a case with no reporter cite beside it, such as `Kelvren` alone, is a `caption`.

**The key.** At section level: `18 U.S.C. § 2511(2)(c)` is `/us/usc/t18/s2511`. A U.S. Code section keeps its letter as typed and its hyphenated part (`/us/usc/t18/s3663A`, `/us/usc/t42/s2000e-5`), since the letter's case cannot be derived from the text and key comparison folds case; a Guidelines id is upper-cased, as every Manual prints it; a rule number keeps its decimal part (`/us/usc/t18a/courtRules/Crim/rule32.1`).

**The subsections.** The parenthesised designators after the section, in order, each without its parentheses and as typed: `§ 2511(2)(c)` is `["2", "c"]`, `3553(a)(2)(A)` is `["a", "2", "A"]`, and none is `[]`.

**Lists and ranges.** A list under one title is one object per member: `18 U.S.C. §§ 922(g) and 924(c)` is `18 U.S.C. §§ 922(g)` and `924(c)`, each a `statute` carrying the list's title, a later member's span its own words; a C.F.R. list is the same, each member a `regulation` (`28 C.F.R. §§ 523.42(c)` and `523.44(d)`). A hyphen after a letter joins one hyphenated section (`2000e-5`, `78u-4`, `240.10b-5`). A hyphen or an en dash between two all-digit numbers is a range only under a plural marker (`§§`, `sections`, `secs.`): its two endpoints as typed, the sections between them not in the text — `18 U.S.C. §§ 3553-3554` is `18 U.S.C. §§ 3553` and `3554`; under a singular marker or none it is one hyphenated section (`50 U.S.C. § 403-1`).

# The `segmenter-300` cases

## What a case is

Each case is one staged tranche-1 opinion, identified by its opinion id, court,
decade, and first nonblank text source. A case contains no opinion text. The
sample comes from stage `corpus-2026-10-07`, snapshot `caselaw-2026-09-30`,
whose staged opinion counts are 111,396 for the Sixth Circuit and 521,837 for
the Supreme Court. An opinion with no text source is
counted as skipped and cannot enter the sample.

## The draw

The draw takes 150 opinions per court. Within each court it splits seats equally
among text sources present; a source with fewer rows contributes all its rows,
and the shortfall is spread over the others in proportion to their rows. Within a source, decades receive seats in
proportion to their counts by largest remainder, with at least one in every
nonempty decade. Within each court/source/decade cell, the tool shuffles opinion
ids sorted ascending under the fixed seed and takes the first allocated ids.
Case lines are ordered by court, text source, decade, and opinion id.

The seed is `20261008`, 150 per court, over stage `corpus-2026-10-07`, snapshot `caselaw-2026-09-30`. Rows with no text column: ca6 6, scotus 2; opinions with no dated cluster: ca6 0, scotus 0. Each cell is the staged opinions, then the drawn cases, as `population / drawn`; a blank cell is an empty stratum.

The tables are the draw as run. A case retired since is recorded under
"Retirements" below with its successor, and the active cases stay 300.

**ca6**

| Decade | `xml_harvard` | `html_lawbox` | `html` | `plain_text` |
|---|---:|---:|---:|---:|
| 1860s | 1 / 1 |  |  |  |
| 1890s | 613 / 1 |  |  |  |
| 1900s | 1004 / 1 |  |  |  |
| 1910s | 1168 / 1 |  |  |  |
| 1920s | 1894 / 2 | 18 / 2 |  |  |
| 1930s | 2369 / 2 | 52 / 4 |  |  |
| 1940s | 1965 / 2 | 50 / 3 | 1 / 1 |  |
| 1950s | 2259 / 2 |  | 357 / 1 |  |
| 1960s | 3111 / 2 |  | 595 / 1 |  |
| 1970s | 4012 / 3 |  | 4694 / 5 |  |
| 1980s | 5755 / 3 |  | 16780 / 15 |  |
| 1990s | 5376 / 3 |  | 14631 / 13 |  |
| 2000s | 16976 / 8 | 338 / 17 | 1250 / 2 | 4861 / 12 |
| 2010s | 11678 / 6 | 224 / 12 |  | 3194 / 9 |
| 2020s |  |  |  | 6164 / 16 |
| total | 58181 / 37 | 682 / 38 | 38308 / 38 | 14219 / 37 |

**scotus**

| Decade | `xml_harvard` | `html_lawbox` | `html` | `plain_text` |
|---|---:|---:|---:|---:|
| 1750s | 1 / 1 |  |  |  |
| 1760s | 6 / 1 |  | 5 / 1 |  |
| 1770s | 6 / 1 |  | 3 / 1 |  |
| 1780s | 86 / 1 | 4 / 1 | 11 / 1 |  |
| 1790s | 103 / 1 | 56 / 1 | 33 / 1 |  |
| 1800s | 204 / 1 | 99 / 1 | 67 / 1 |  |
| 1810s | 379 / 1 | 60 / 1 | 68 / 1 |  |
| 1820s | 396 / 1 | 73 / 1 | 18 / 1 |  |
| 1830s | 514 / 1 | 71 / 1 | 21 / 1 |  |
| 1840s | 456 / 1 | 39 / 1 | 23 / 1 |  |
| 1850s | 907 / 1 | 89 / 1 | 24 / 1 |  |
| 1860s | 988 / 1 | 178 / 1 | 86 / 1 |  |
| 1870s | 2565 / 1 | 199 / 1 | 121 / 1 |  |
| 1880s | 2972 / 1 | 146 / 1 | 72 / 1 |  |
| 1890s | 2860 / 1 | 226 / 2 | 87 / 1 |  |
| 1900s | 3683 / 1 | 224 / 2 | 59 / 1 |  |
| 1910s | 4322 / 1 | 182 / 1 | 45 / 1 |  |
| 1920s | 6053 / 1 | 183 / 1 | 57 / 1 |  |
| 1930s | 9814 / 1 | 212 / 2 | 144 / 1 |  |
| 1940s | 14888 / 1 | 568 / 2 | 72 / 1 |  |
| 1950s | 16836 / 1 | 683 / 2 | 70 / 1 |  |
| 1960s | 28014 / 2 | 1175 / 3 | 171 / 1 |  |
| 1970s | 42870 / 2 | 1180 / 3 | 356 / 1 |  |
| 1980s | 64919 / 2 | 1228 / 3 | 485 / 1 |  |
| 1990s | 112576 / 3 | 751 / 2 | 4581 / 3 |  |
| 2000s | 72063 / 3 | 1053 / 3 | 24132 / 11 | 111 / 3 |
| 2010s | 89073 / 3 | 6 / 1 | 1 / 1 | 628 / 13 |
| 2020s | 3037 / 1 |  |  | 1008 / 21 |
| total | 480591 / 37 | 8685 / 38 | 30812 / 38 | 1747 / 37 |

## The labels file

`segmenter-300.labels.jsonl` is created by the first intake. Each line has
`case_id`, `text` (`sha256`, canonical code-point `length`), `sections` (ordered
`start`, `end`, `type` spans), and `signed` (`by` role id, `on` ISO date).
The sections are nonempty and tile the canonical text: the first starts at 0,
each end meets the next start, and the last ends at `length`. A missing label
leaves its case unsigned and out of the measure.

## The label guide

The checker's mark guide:

| Type | Mark when the text says |
|---|---|
| `syllabus` | an official case summary begins |
| `headmatter` | caption, case details, or a participation line appears before the opinion |
| `majority` | a byline or heading begins the court's majority opinion |
| `plurality` | a byline or heading begins the court's plurality opinion |
| `per_curiam` | a byline or heading begins the court's per curiam opinion |
| `concurrence` | a separate concurrence begins at its byline or heading |
| `dissent` | a separate dissent begins at its byline or heading |
| `concurrence_dissent` | a separate opinion both concurs and dissents |
| `footnote` | a footnote body begins, wherever the dump placed it; each footnote starts its own section |
| `appendix` | appended material begins |
| `order` | a court order begins |
| `unknown` | the text itself does not establish a type |

## The check

A bare byline without a new opinion continues the running type. A record
holding one separate opinion alone, as a dissent filed as its own opinion
does, carries that type from its first paragraph. The text has lost the
footnote numbers that tie a closing paragraph to its mark, so each sheet
names the opinion's reporter cites and links the public original by the first
printed one, where the checker reads the footnotes and bylines; a case the
checker cannot settle stays unsigned rather than guessed. The checker uses the
whole numbered paragraphs beside each draft sheet to read the text, corrects
bracketed transition marks on the sheet, and signs through intake. The kit
commands are `tools.segmenter.draw`, `tools.segmenter.draft`, and
`tools.segmenter.intake`. Draft sheets and full text stay outside the checkout;
only the person's checked marks become committed label spans.
Leave an unsettled case out of the intake selection and name it in the check
record; never mark it.

The labels follow these conventions, so the set stays consistent:

1. **Caption blocks.** In a slip opinion, each opinion's front block — from its
   `Cite as:` page-head line through the court name, docket number, caption,
   "on writ of certiorari" lines, and date — is `headmatter`: its first
   paragraph is marked `headmatter` and the rest `-`. This holds for the
   syllabus's block, the opinion of the Court's, and each separate opinion's.
2. **Running heads and page furniture.** A running head (`Opinion of the
   Court`, `BREYER, J., dissenting`, `Syllabus`, a bare page number, a
   `Cite as:` line that starts no caption block), a circuit PDF's page header
   line, and a divider rule continue the section: `-`.
3. **Opinions begin at a byline or heading.** `JUSTICE BREYER delivered the
   opinion of the Court.` is `majority`, `PER CURIAM.` is `per_curiam`,
   `JUSTICE ALITO, concurring.` is `concurrence`; a heading such as `OPINION`
   or `DISSENT` printed before the byline takes the mark and the byline after
   it is `-`. A participation line inside a front block is `-`.
4. **Syllabus.** The summary begins at its first summary paragraph after the
   caption block, before or at `Held:`. The notice at the top of the syllabus
   page, like the notice on an opinion's first page that it is subject to
   formal revision, sits inside the front block: `-`.
5. **A paragraph that merges two things.** The text sometimes runs a page's
   last body lines and a footnote's start into one paragraph, or a running
   head into the body line after it. A paragraph takes one mark: the part that
   carries more of its text, or the first part when the two are equal. The
   next paragraph is judged on its own.
6. **Footnotes.** A footnote body is the small-font text at a page's foot,
   after the divider; each numbered or starred footnote starts its own
   `footnote` section and its later paragraphs are `-`. When the body resumes
   after a footnote block, its first paragraph is re-marked with the running
   opinion's type, even mid-sentence. A footnote continued at the next page's
   foot after body text starts a new `footnote` section there. A `NOTES`
   heading before a footnote block is `-`; the first footnote body takes the
   mark.
7. **A record holding one separate opinion alone**, as a dissent from a denial
   of certiorari published on its own, carries that type from its first
   paragraph, its caption block and the one-line denial order included.
8. **Bylines.** A bare byline that begins no new opinion (`Mr. Justice DANIEL
   dissented.`) is `-`. A byline whose opinion exists begins that opinion's
   section even when its body did not survive in the record.
9. **Early reports.** The reporter's statement of the case and counsel's
   arguments before the opinion continue the `headmatter`; the opinion begins
   at its byline. `BY THE COURT.` or `The Court,` opening an unsigned opinion
   is `per_curiam`. A one-line disposition at the end (`Affirmed.`) continues
   the opinion; a bare certiorari denial is `order`.
10. **Appendix.** Appended material under an `APPENDIX` heading is `appendix`
    at the heading.
11. **`unknown`** only where the original itself does not establish the type:
    an unsigned, unheaded opinion, or a writing the vocabulary lacks, such as
    a statement respecting the denial of certiorari, which is neither a
    concurrence nor a dissent.

```text
sudo python3 -B -m tools.segmenter.draw <stage-root> --seed <seed> --out <sample-file>
python3 -m tools.segmenter.draw --write <sample-file> --reviewer <role-id> --on <date>
sudo .venv/bin/python -B -m tools.segmenter.draw <stage-root> --seed <seed> --out <successor-file> --retire <case-id> [--retire <case-id> ...]
python3 -m tools.segmenter.draw --write <successor-file> --reviewer <role-id> --on <date>
sudo python3 -B -m tools.segmenter.draft --out <sheets-dir> [--force]
python3 -m tools.segmenter.intake <manifest> <sheets-dir> --signer <role-id> --on <date> [--case <id> ...]
```

The draft judges the quiet window at its `engine` stage, after it claims the
engine lock, and prints a `window:` row when the start passes. Started outside
the window, it refuses with `outside the quiet window` and the next opening.
`--force` starts it in an announced window.

## The pin and the rule

`tests/test_segmenter_set.py` pins committed case, id-list, and label bytes by
line count and SHA-256 prefix (`PINNED_PREFIXES`). A case or label line is never
edited. Correct a case with a new case line whose `supersedes` names the old id,
and a new label line for the new id; keep the old pair unchanged. The id lists
change only by append.

A retired case's successor is the next opinion in its cell's seeded order that
is no case's, active or retired, and that the ingest's legibility check
accepts. The successor form of the draw replays the draw over the same stage
and seed, refusing when the replay differs from the first 300 case lines, and
walks the cell's shuffled ids past the drawn prefix. A cell with no such
opinion falls back to the same court and text source at the nearest decade
that has one, the earlier on a tie. Its `--write` appends the successor case
lines, `slices/segmenter-300/sample.ids`, and its `build-gates` mirror
together, the new ids continuing the series. The successor form runs the
ingest's own parser, so it runs under the checkout's development interpreter,
`.venv/bin/python`, which carries the parser's dependencies.

## Retirements

Each row is a retired case, its successor, and the successor's cell. The six
retired cases held no readable opinion: a glyph cipher, one also a two-up
booklet, or a scraped error page. The Supreme Court's 2010s `html` cell held
one staged opinion, the retired case itself, so its successor came from the
nearest decade.

| Retired | Successor | Opinion | Court | Source | Decade | Why |
|---|---|---:|---|---|---|---|
| `segmenter-077` | `segmenter-301` | 2977285 | ca6 | `plain_text` | 2000s | cipher |
| `segmenter-078` | `segmenter-302` | 2971020 | ca6 | `plain_text` | 2000s | cipher |
| `segmenter-079` | `segmenter-303` | 2971183 | ca6 | `plain_text` | 2000s | cipher |
| `segmenter-080` | `segmenter-304` | 2978260 | ca6 | `plain_text` | 2000s | cipher, two-up booklet |
| `segmenter-081` | `segmenter-305` | 2969299 | ca6 | `plain_text` | 2000s | cipher |
| `segmenter-188` | `segmenter-306` | 139875 | scotus | `html` | 2000s | error page; fallback from 2010s |

# The `count-gates` cases

## What a case is

A case in `count-gates.jsonl` is one rule over the resolved generation's build
report, independent of its collection. The three rules require every court of
the generation's lockfile to have a staged opinion count, recorded documents
at or above staged opinions, and no document still processing with every
failed document's reason named. The cases contain no opinion or question text
and stay in the public tree. Every active rule counts without a sign-off.

## The shape

Each line's keys, in this order:

- `id` — `count-gates-<rule>-<NN>`, a lowercase rule name whose words are joined
  by single hyphens, followed by a two-digit number within that rule's series.
- `suite`, `category`, `branch` — always `build-gates`, `count-gates`, and `legal`.
- `rule` — a non-empty, single-line statement with no surrounding whitespace.
- `labels` — exactly `["spec"]`: each rule restates the specification's count
  requirement, every staged opinion a document or a named failure.
- `cluster_id` — the case's own `id`.
- `review` — `by`, a role id (`CSA-1`), and `on`, the ISO date of the review.
- `supersedes` (optional) — an earlier id in the same rule's series.

There is no `question` or `notes` field.

## The rule and the id list

A rule is never edited. A reworded rule is a new line with its series' next
number and `supersedes` naming the old id; it runs the same judge. A new rule
starts a new series, with its judge added to the runner in the same release.
The runner refuses any series it does not know.

`../slices/count-gates/rules.ids` selects the rules and changes only by append,
with a superseding rule appended after its predecessor. The old case and id
stay unchanged; the loader selects active cases. `../slices/README.md` is the
authority on frozen id lists.

# The `discovery-50` cases

## What a case is

A case in `discovery-50.jsonl` is one public PDF bearing existing page
stamps, or one unstamped control. Its line records the source, the right to
hold the document, the hash and size of its bytes, the page count, and the
shapes it holds. The measures this sample serves are Bates capture at or
above 0.98 and page anchors at 1.00.

The document's bytes live in the `discovery-50/` directory beside this page,
one PDF per case, named by its id. The export omits the directory because it
holds third parties' pages, so a public tree has this page, the case lines, the
page marks, and the id list, without the PDFs or the transcriptions. The slice
counts the documents and pages and reports unproven until a reader exists.

## The collections and rights

The governing texts below were read on 2026-12-20. The evidence grades mark
the publisher's own text as [P], a secondary reading as [S], and an inference
as [I]. A search excerpt or a summarized reading is identified as such.

| Collection | Publisher | Rights | Governing text |
|---|---|---|---|
| `ucsf-idl` | UC San Francisco Library's Industry Documents Library | `public-access` | The library's [Copyright and Fair Use](https://www.industrydocuments.ucsf.edu/help/copyright/) page says the companies or individuals who created the information “may still hold the rights” [P, search excerpt]. Its [AWS repository page](https://ucsf-idl-dataset.s3.amazonaws.com/index.html) says “ownership of the copyright in these documents has not changed” [P]. Its [FAQ](https://beta.industrydocuments.ucsf.edu/help/faq) says “You can use these materials for a non-commercial project if it falls under 'Fair Use'” [S, search excerpt]. |
| `fbi-vault` | FBI's public reading room | `government-work` for federal works, `public-access` for third-party matter | The [DOJ policy](https://www.justice.gov/legalpolicies) says “Unless otherwise indicated, information on Department of Justice websites is in the public domain and may be copied and distributed without permission” and for a third-party source “permission to copy these materials must be obtained from the original source” [P]. The Vault links to the policy, and its application to the Vault is an inference [I]. |
| `recap` | Free Law Project's CourtListener RECAP Archive of federal court filings and exhibits | `public-access`; `government-work` for a filing a federal agency wrote whole | The [CourtListener terms](https://wiki.free.law/c/terms/courtlistener/courtlistenercom-terms-of-service-and-policies) say “judicial opinions, motions, and other filings are generally in the public domain”, while “other court filings may contain third-party copyrighted works” [P, summary]. |
| `nara-jfk` | National Archives, President John F. Kennedy Assassination Records Collection, 2021 release | `government-work` for federal works, `public-access` for third-party matter | The Archives' [release notes](https://www.archives.gov/research/jfk/release-2025) say “Some of these materials may be subject to copyright. Researchers are responsible for obtaining any necessary permissions from copyright holders” [P]. |
| `govinfo` | US Government Publishing Office's GovInfo collection | `government-work` for the unstamped controls | [GovInfo's policies](https://www.govinfo.gov/about/policies) warn that publications “may contain copyrighted material which was used with permission of the copyright owner” [P, summary]. |

The right word is decided per document. `government-work` applies only when
every page was written by officers or employees of the United States government
in their official duties, whichever agency wrote it or released it. A file
holding any third-party matter carries `public-access`. This word records a
public release with copyright retained by its owner. The pages are held for
a non-commercial accuracy test and never republished.

The collection never decides the word; the pages do. Every UCSF document is
`public-access`, its pages written by companies. A RECAP exhibit is
`public-access` unless a federal agency wrote every page of it: the three
one-page native-file slipsheets a federal agency produced, `discovery-040` to
`discovery-042`, are `government-work`.

## The content rule

No document enters if it shows a private person's date of birth, home address,
or like identifier, or sexual content. Epstein-related releases and dockets
are excluded by subject. Every page is rendered and read whole at full
resolution for the content rule and the shape words before a document enters.
The hash, byte size, and page count are measured from the downloaded PDF. A
reviewer's acceptance of the sample is recorded on each case.

## The draw

The sample holds fifty PDFs, with 900 to 1100 pages in all and no document
above 100 pages. Each of the seven page-kind words is held by at least three
documents. At least three stamp-corner words and at least three stamp-format
words are each held by at least three documents. At least three documents
are unstamped. Each of the five collections is represented, with GovInfo
supplying unstamped controls.

## Tallies

The accepted draw of 2026-12-20 has the following active-case totals. The
shape counts are numbers of documents holding each word. A document can
hold more than one shape.

| Measure | Word | Count |
|---|---|---:|
| Sample | Documents | 50 |
| Sample | Pages | 975 |
| Sample | Largest document (pages) | 92 |
| Collection | `ucsf-idl` | 29 |
| Collection | `nara-jfk` | 8 |
| Collection | `fbi-vault` | 2 |
| Collection | `recap` | 9 |
| Collection | `govinfo` | 2 |
| Rights | `public-access` | 37 |
| Rights | `government-work` | 13 |
| Page kind | `clean-print` | 3 |
| Page kind | `scan-text-layer` | 30 |
| Page kind | `scan-no-text-layer` | 20 |
| Page kind | `fax` | 9 |
| Page kind | `rotated-page` | 17 |
| Page kind | `table` | 32 |
| Page kind | `handwriting` | 29 |
| Stamp corner | `stamp-bottom-right` | 24 |
| Stamp corner | `stamp-bottom-left` | 15 |
| Stamp corner | `stamp-bottom-centre` | 3 |
| Stamp corner | `stamp-top` | 3 |
| Stamp corner | `stamp-margin-vertical` | 13 |
| Stamp format | `format-digits` | 15 |
| Stamp format | `format-prefix-digits` | 13 |
| Stamp format | `format-prefix-separator` | 3 |
| Stamp format | `format-spaced` | 10 |
| Stamp format | `format-release-stamp` | 8 |
| Stamp format | `format-several` | 8 |
| Control | `unstamped` | 5 |

## The shape

Each line's keys, in this order:

- `id` — `discovery-001` onward, one series.
- `suite`, `category`, `branch` — always `build-gates`, `discovery-50`, and
  `legal`.
- `source` — an object with `collection`, `ref`, `url`, `name`, and
  `retrieved` in that order. The collection is one of `ucsf-idl`, `fbi-vault`,
  `recap`, `nara-jfk`, and `govinfo`. `ref` is the collection's own document
  identifier. `url` is the HTTPS address the bytes came from. `name` is the
  released file's own name, and `retrieved` is the ISO
  date of the fetch. The reference and name are non-empty single-line strings.
- `rights` — `government-work` or `public-access`, as defined above.
- `file` — an object with `sha256`, `bytes`, and `pages` in that order.
  The hash is the SHA-256 of the bytes in 64 lowercase hex digits. The byte
  size and page count are positive integers.
- `shapes` — a non-empty, sorted list of distinct words from the vocabulary:
  - Page kinds: `clean-print`, `scan-text-layer`, `scan-no-text-layer`, `fax`,
    `rotated-page`, `table`, `handwriting`.
  - Stamp corners: `stamp-bottom-right`, `stamp-bottom-left`,
    `stamp-bottom-centre`, `stamp-top`, `stamp-margin-vertical`.
  - Stamp formats: `format-digits`, `format-prefix-digits`,
    `format-prefix-separator`, `format-spaced`, `format-release-stamp`,
    `format-several`.
  - `unstamped`, which excludes every stamp-corner and stamp-format word.
- `labels` — exactly `["public"]`.
- `cluster_id` — the case's own id.
- `review` — `by`, the accepting person's role id, and `on`, the ISO date of
  acceptance.
- `notes` — a one-line process remark, or empty.
- `supersedes` (optional) — an earlier id of the series.

The two scan words are decided page by page from scanned pages alone. A page
is a scan when a page image covers it, as measured by `pdfimages` and checked
by reading the page. The words describe the document's own text. UCSF adds a
`Source:` footer as text on every page, including image-only scans. The measure
subtracts that footer where it occurs, so a page whose only text is the footer
has no text layer. A document carries `scan-text-layer` when it has a scanned
page with text, and `scan-no-text-layer` when it has a scanned page without
text. Both words occur only when it has a scanned page of each kind. A
born-digital page contributes neither scan word.

`clean-print` requires a visible stamp on a born-digital page that carries text.
An unstamped born-digital control carries `unstamped` and never `clean-print`.

## The page marks

`discovery-50.marks.jsonl` holds one line per document and a mark for every
page of it, drafted from the page images and checked by a person. The page is
the file's own, counted from 1. A line's keys, in this order:

- `case_id` — the case it marks.
- `file` — `sha256` and `pages`, the case's own.
- `pages` — one object per page, in order:
  - `page` — the number, from 1.
  - `kinds` — the page-kind words that hold, sorted. The list may be empty.
  - `numbers` — every stamped number on the page, sorted by text. Each has
    `text`, the number as printed; `what`, `production-stamp` or
    `release-stamp`; and `where`, the stamp-corner words for its place.
  - `expected` — the answer a reader should give. `state` is `number`, `none`,
    or `unreadable`, and `any_of` lists the numbers any of which is right.
  - `drafted` — only on a page the person corrected: the drafted value of each
    of `kinds`, `numbers`, and `expected` that changed.
- `signed` — `by`, the checker's role id, and `on`, the ISO date.

### What a number is

- **The page is the only source.** A number is copied from what the page
  prints, never from a catalogue or a load file, whose numbers can differ from
  the page.
- **As printed.** Every leading zero, letter, hyphen, and underscore is kept. A
  gap is written as one space. Several numbers printed side by side are
  several numbers.
- **Read whole or left out.** A number is entered only when every character can
  be read on that page. It is never completed from the pages around it. A stamp
  partly covered or broken is entered only when every character of it is read
  on that page, and one not settled at a glance is left out.
- **Printed twice is one number**, with both places listed. Two printings that
  differ in a character or a space are two numbers.
- **An archive's release stamp is recorded and never expected.** The National
  Archives' `NW 66000 DocId:32271919 Page 2` is a release stamp: it numbers a
  public release, not a party's production.
- **Not a number at all:** a confidentiality or source legend, a court's filing
  header, a library's footer, a fax line or its page counter, the document's
  own page, form, or file number, a received or date stamp, a number written by
  hand, and a number in the page's own text. `discovery-047`'s privilege logs
  list hundreds of production numbers, and none of them is that page's number.
  A numbering machine's stamp from the office that wrote the document, as on
  page 45 of `discovery-035`, is the document's own numbering and not a
  production's.
- **The place** is one of the five stamp-corner words, the nearest one as the
  file shows the page. A number reading sideways along either side is
  `stamp-margin-vertical`.

### Which number is expected

Where a page carries one production's number, that number is expected. Where it
carries several, the latest production's is, decided from the set's files alone
by three signs: its series runs on across documents, it is typed over the scan
rather than part of it, or it sits at the page's outer edge.

- `discovery-043` shows all three. `USACE0000323` is typed at the outer corner
  over `0016000_001276`, and its series runs on from `discovery-040` through
  `discovery-044`, so the `USACE` number is expected.
- `discovery-003` prints three numbers on one line, and the files show none of
  them later than the others, so any of the three is right.

A page with no production number expects `none`. A page whose expected stamp is
there and cannot be read whole expects `unreadable`. A second, older stamp that
cannot be read is left out and changes nothing.

### What each page kind means

- `scan-text-layer`, `scan-no-text-layer` — an image covers the page, with or
  without text of the document's own beneath it. A library's footer and a
  court's filing header are laid over the page and are not the document's text.
- `clean-print` — a born-digital page that carries a stamp. A born-digital page
  with no stamp takes neither this word nor a scan word.
- `fax` — the page shows a fax machine's transmission line, or is a
  transmission report or a fax's cover sheet.
- `rotated-page` — the page has to be turned to read its text, or its sheet
  lies landscape. This is read from the page and never from the PDF's rotation
  flag, which no page sets.
- `table` — rows and columns of data, ruled or not: each row reads across as
  one record, in two or more aligned columns over three or more rows. Ditto
  marks count as cells. A contents list, a glossary, a roster, an address
  block, a list of one item a line, and a plain list run in two columns are not
  tables.
- `handwriting` — any letter, word, or figure written by hand, a single one
  and a signature among them. A drawn symbol, a bracket, an arrow, a strike,
  or an underline alone is not.

## The transcriptions

`discovery-50.transcriptions.jsonl` holds the checked text of 48 pages, eight
for each of six sample words. The export omits it, because its words are third
parties' pages. A line's keys, in this order: `case_id`; `page`; `kind`, the
sample word the page was drawn for; `text`; `drafted`, the drafted text, only
where the person corrected it; and `signed`, as above.

A page is admitted to a sample word by its own mark:

| Sample word | The page's mark |
|---|---|
| `fax`, `rotated-page`, `table`, `handwriting` | holds that word |
| `typed-scan` | holds a scan word and none of the four above |
| `born-digital` | holds neither scan word |

**The draw** is code's, under the seed 69. A page serves one word. The words are
taken in order of fewest eligible pages. Within a word, each document that has
an eligible page gives one a round, in an order the seed fixes, until eight are
drawn, and a document gives a page free of the other three marks first. A drawn
page that shows no legible word of its own, a stamp and a library's footer
apart, is passed, and its place goes to the word's next page. The first page of
`discovery-025`, a blank sheet with a stamp, is the one page passed.

**The text** is what the page shows, word for word:

- Everything legible is copied: the body, stamps, legends, headers, footers, fax
  lines, and handwriting. Nothing is corrected, expanded, or explained.
- The order is the reading order of the page, header first. Two columns are
  read one after the other.
- A line on the page is a line of text. A table's row is one line, each cell read
  whole and the cells separated by one space. A word broken at a line's end stays
  broken.
- A word struck out that can still be read is copied in its place, and one
  written in above the line is copied where it is inserted. A word blotted out
  beyond reading, a blank to fill in, a leader, a ruled or dashed line, and a
  redaction's empty box are left out.
- Turned text is written as it reads upright. Margin text and stamps come after
  the body. The order of those trailing items — stamps, legends, footers, and
  seals — among themselves is not a correction, and a reading should not be
  scored on it.
- A word takes its best careful reading. A word nobody can read, one with a
  character in doubt among them, is `[illegible]`, one for each such word. A
  figure readers disagree on, or one not clear, is `[illegible]` unless it is
  read clearly. Line 15 of `discovery-022`'s first page holds the token
  attached to a figure's prefix, as the check approved.
- A printed symbol is copied as printed. A raised digit or sign is written as
  its superscript character, and a raised letter with no superscript form is
  written on the line.
- Spacing is not kept: one space between words, none at a line's ends, and no
  tabs. Blank lines are left out.

## The check

The marks and transcriptions were drafted from the page images and checked in
one workbook by the role `CSA-1`, returned whole on 2026-12-27 with every
document and every drawn page checked, and imported that day. Both files'
lines are signed `CSA-1` on 2026-12-27. A first pass read every page against
the draft. Agents that never saw the drafts read 207 of the pages again blind,
code compared the three readings, and every disagreement went to the person.
An audit of 89 pages drawn at random found no misread number.

A corrected page keeps its drafted value beside the checked one, and the counts
below are taken from those lines. A page counts once for each field corrected.

| Measure | Word | Count |
|---|---|---:|
| Pages | Checked | 975 |
| Pages | Corrected | 34 |
| Page field corrected | `kinds` | 13 |
| Page field corrected | `numbers` | 22 |
| Page field corrected | `expected` | 1 |
| Transcriptions | Checked | 48 |
| Transcriptions | Corrected | 14 |
| Transcription corrected | `typed-scan` | 0 |
| Transcription corrected | `fax` | 2 |
| Transcription corrected | `rotated-page` | 2 |
| Transcription corrected | `table` | 5 |
| Transcription corrected | `handwriting` | 5 |
| Transcription corrected | `born-digital` | 0 |

## Where the pages and the case differ

A case's shape words were read at acceptance. The marks are the checked reading
of each page, and each case line stays as accepted. The table lists each
document whose pages' kinds, taken together, differ from its case's page-kind
words, and each whose numbers' places differ from its stamp-corner words. No
document's `unstamped` word differs from whether its pages hold a number.

| Case | Words | Pages alone | Case alone |
|---|---|---|---|
| `discovery-002` | Stamp corner | `stamp-top` | — |
| `discovery-005` | Page kind | `handwriting` | — |
| `discovery-013` | Stamp corner | `stamp-top` | `stamp-bottom-right` |
| `discovery-016` | Page kind | — | `table` |
| `discovery-033` | Page kind | — | `table` |
| `discovery-038` | Page kind | — | `table` |

The place words are the five corners alone, so a stamp at the middle of a top
edge, as on the first page of `discovery-013`, is `stamp-top`.

## What the set lacks

No document holds a parenthesised stamp format, so that format is absent from
the vocabulary. The three `clean-print` documents are one-page born-digital
native-file slipsheets bearing the producing agency's stamp as text. The Vault
supplies two unstamped scans and no litigation stamp. The set has no TIFF files.

## The pin and the rule

A case line and its document are frozen on acceptance. `tests/test_discovery_set.py`
holds the original fifty lines by SHA-256 prefix, the id series and list, the
draw rule, the tallies, and each present PDF's hash and size. A document is
never edited or replaced in place. A correction appends a case and its
`supersedes` field names the earlier id, with the new document under the new
id and the old line kept byte for byte. The active sample continues to meet
the draw rule.

A document found to break the content rule is withdrawn by superseding its
case, with the withdrawn document's bytes deleted in the same commit. The
old case line stays. A private tree may lack a PDF only when its case has
been superseded.

`../slices/discovery-50/sample.ids` lists each case id in file order and changes
only by append, with a superseding id appended after its predecessor. The
loader counts every active case without a sign-off.

`discovery-50.marks.jsonl` and `discovery-50.transcriptions.jsonl` change only
by append, and a line is never edited. `tests/test_discovery_set.py` holds each
file's first lines by SHA-256 prefix, a marks line for every active case and a
mark for every page, no page expecting a release stamp, eight transcriptions to
each sample word, and the two tables above, counted from the lines. The export
keeps the marks and omits the transcriptions.
